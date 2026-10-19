"""Signed HTTPS client for WP5's private generation gateway, with no fallback."""
from __future__ import annotations

import os
import secrets
import ssl
from urllib.parse import urlsplit

import httpx

from contracts.assistant_v2.models import EncryptedResult, ErrorCode, Refusal
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, parse_json, validate_inference_bytes, validate_result_digests
from scr.shared.service_auth import ServiceAuthRequest, ServicePurpose, sign_http_request


class HttpGenerationGateway:
    def __init__(self, endpoint, auth_settings, *, transport=None):
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.path != "/v1/chat/completions" or parsed.query or parsed.fragment:
            raise ValueError("gateway_endpoint_invalid")
        self.endpoint = endpoint
        self.parsed = parsed
        self.auth = auth_settings
        self.client = httpx.Client(verify=ssl.create_default_context(cafile=os.getenv("SSL_CERT_FILE")), trust_env=False, follow_redirects=False, timeout=25, transport=transport)

    def generate(self, request):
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
            with self.client.stream("POST", self.endpoint, content=body, headers={**headers, "content-type": "application/json"}) as response:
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
