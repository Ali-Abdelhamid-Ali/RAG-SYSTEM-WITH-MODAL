"""Signed HTTPS client for WP5's private generation gateway, with no fallback."""
from __future__ import annotations

import json
import os
import secrets
import ssl
import stat
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from contracts.assistant_v2.models import EncryptedResult, ErrorCode, Refusal
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, parse_json, validate_inference_bytes, validate_result_digests
from contracts.assistant_v2.wake_auth import headers as wake_headers
from contracts.assistant_v2.wake_auth import key_from_ring
from scr.shared.service_auth import ServiceAuthRequest, ServicePurpose, sign_http_request


class HttpGenerationGateway:
    def __init__(self, endpoint, auth_settings, *, transport=None):
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.path != "/v1/chat/completions" or parsed.query or parsed.fragment:
            raise ValueError("gateway_endpoint_invalid")
        self.endpoint = endpoint
        self.parsed = parsed
        self.auth = auth_settings
        self.client = httpx.Client(verify=ssl.create_default_context(cafile=os.getenv("SSL_CERT_FILE")), trust_env=False, follow_redirects=False,
                                   timeout=httpx.Timeout(25, connect=2), transport=transport)

    def readiness(self, *, site):
        # Opt-in callers require a separately mounted purpose-specific key.
        # Neither the original question nor any binding is sent by this path.

        path = Path(os.environ['ASSISTANT_WAKE_KEYRING_FILE'])
        if not path.is_absolute():
            raise ContractRefusal(ErrorCode.UNAVAILABLE)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 65536:
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
            with os.fdopen(fd, closefd=False) as stream:
                ring = json.load(stream)
            key_from_ring(ring)
        finally:
            os.close(fd)
        endpoint = 'https://' + self.parsed.netloc + '/v1/wake'
        try:
            with self.client.stream('POST', endpoint, content=b'{}',
                    headers=wake_headers(ring, site, int(time.time()), secrets.token_hex(16)),
                    timeout=httpx.Timeout(7, connect=2)) as response:
                if response.status_code == 200:
                    return 'ready'
                if response.status_code == 202:
                    return 'warming'
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
        except httpx.HTTPError:
            raise ContractRefusal(ErrorCode.UNAVAILABLE) from None

    def generate(self, request):
        remaining = (request.deadline_ms - time.time_ns() // 1_000_000) / 1000
        if remaining <= 0:
            raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
        body = canonical_json(request.model_dump(mode="json"))
        validate_inference_bytes(body)
        p = self.parsed
        b = request.manifest.binding
        facts = ServiceAuthRequest("POST", "https", p.netloc, p.path, "", {}, body)
        headers = sign_http_request(facts, key=self.auth.signing_key(purpose=ServicePurpose.GATEWAY, site=b.site),
                                    owner_user_id=b.owner_pseudonym, channel_id=b.channel_id, nonce=secrets.token_urlsafe(24))
        # Stream transport bytes into a bounded buffer; never accept an
        # unbounded JSON/error response or log its potentially sensitive text.
        try:
            with self.client.stream("POST", self.endpoint, content=body, headers={**headers, "content-type": "application/json"},
                                    timeout=httpx.Timeout(remaining, connect=min(2, remaining))) as response:
                if response.headers.get("content-encoding"):
                    raise ContractRefusal(ErrorCode.UNAVAILABLE)
                chunks, total = [], 0
                for chunk in response.iter_raw():
                    total += len(chunk)
                    if total > 1_048_576:
                        raise ContractRefusal(ErrorCode.SIZE_LIMIT)
                    chunks.append(chunk)
            payload = parse_json(b"".join(chunks))
            if response.status_code != 200:
                raise ContractRefusal(Refusal.model_validate(payload).code)
            result = EncryptedResult.model_validate(payload)
            validate_result_digests(result)
            if (result.result_id != request.request_id or result.manifest != request.manifest or result.dependency_hash != request.dependency_hash
                    or (result.provenance is not None and result.provenance.permit_id != request.permit.permit_id)):
                raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
            return result
        except ContractRefusal:
            raise
        except Exception as error:
            raise ContractRefusal(ErrorCode.UNAVAILABLE) from error

    def close(self):
        self.client.close()
