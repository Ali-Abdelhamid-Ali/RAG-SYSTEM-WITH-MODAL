"""Bounded, verified HTTPS and exact offline REST replay. Never record bodies."""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import ssl
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from contracts.assistant_v2.models import PromptManifest
from contracts.assistant_v2.rules import dependency_hash
from scr.shared.service_auth import ServiceAuthConfigurationError, ServiceAuthError, ServiceAuthRequest, ServiceAuthSettings, ServicePurpose, sign_http_request, verify_http_request
from tools.raven_linkage.client import Client, LinkageError, NoRedirect, RestError, load_token

MAX_BYTES = 4 * 1024 * 1024


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


class Refused(Exception):
    """Messages are fixed local codes; never propagate remote exception text."""


@dataclass
class Reply:
    status: int
    body: dict


def expand(value, context):
    """Literal substitutions only. Path segments are quoted; nothing is evaluated."""
    if isinstance(value, str) and re.fullmatch(r"\$\{[a-z_][a-z_0-9]*\}", value):
        key = value[2:-1]
        if key not in context:
            raise Refused("missing_binding")
        return context[key]
    if isinstance(value, str):
        def replacement(match):
            if match[1] not in context:
                raise Refused("missing_binding")
            return str(context[match[1]])
        return re.sub(r"\$\{([a-z_][a-z_0-9]*)\}", replacement, value)
    if isinstance(value, dict):
        return {key: expand(item, {k: quote(str(v), safe="") for k, v in context.items()} if key == "path" else context) for key, item in value.items()}
    if isinstance(value, list):
        return [expand(item, context) for item in value]
    return value


class Replay:
    """Synthetic sanitized recordings, matched by target AND exact request."""
    def __init__(self, records):
        self.records = records
        self.position = 0
        self.calls = []

    def send(self, spec, context):
        request = expand(spec, context)
        if self.position >= len(self.records):
            raise Refused("fixture_exhausted")
        recorded = self.records[self.position]
        # Synthetic transcripts bind a fresh question digest into the actual
        # wire manifest. Derive only its canonical hash, never execute templates.
        if recorded.get("derive_manifest_digest"):
            manifest = PromptManifest.model_validate(expand(recorded["body"]["manifest"], context))
            context[manifest.answer_mode + "_manifest_digest"] = dependency_hash(manifest)
        record = expand(recorded, context)
        if record["request"] != request:
            raise Refused("fixture_request_mismatch")
        self.position += 1
        self.calls.append(request)
        return Reply(record["status"], record.get("body", {}))

    def finish(self):
        if self.position != len(self.records):
            raise Refused("fixture_not_consumed")


class NativeClient(Client):
    """Keep native HTTP status, including Frappe's DELETE 202/message envelope."""
    def request_reply(self, method, path, *, params=None, data=None):
        if not path.startswith("/api/") or "?" in path or "#" in path:
            raise Refused("invalid_rest_path")
        url = self.site + path + ("?" + urlencode(params) if params else "")
        request = Request(url, method=method, data=None if data is None else json.dumps(data).encode(), headers={
            "Authorization": "token " + self._token, "Accept": "application/json", "Content-Type": "application/json"})
        try:
            with self._opener.open(request, timeout=20) as response:
                status = response.status
                allowed = (200, 202, 204) if method == "DELETE" else (200, 201)
                if status not in allowed:
                    return Reply(status, {})
                if response.headers.get("Content-Encoding"):
                    raise Refused("compressed_response_refused")
                raw = response.read(MAX_BYTES + 1)
        except HTTPError as error:
            status = error.code
            error.close()
            return Reply(status, {})
        except (URLError, TimeoutError, OSError, HTTPException):
            raise Refused("transport_unavailable") from None
        if len(raw) > MAX_BYTES:
            raise Refused("response_too_large")
        if status == 204 and not raw:
            return Reply(status, {})
        try:
            body = json.loads(raw, object_pairs_hook=unique_object)
        except (ValueError, UnicodeError, RecursionError):
            raise Refused("invalid_response_json") from None
        if not isinstance(body, dict) or "exc" in body or "exception" in body:
            raise Refused("invalid_rest_envelope")
        return Reply(status, body)


class Live:
    def __init__(self, targets):
        self.targets = targets
        self.clients = {}
        self.response_replay = ResponseReplay()
        self.opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=ssl.create_default_context(cafile=os.getenv("SSL_CERT_FILE"))))

    def send(self, spec, context):
        spec = expand(spec, context)
        target = spec["target"]
        config = self.targets[target]
        origin = config["origin"]
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise Refused("invalid_https_origin")
        path, method = spec["path"], spec["method"]
        if not path.startswith("/") or path.startswith("//") or "?" in path or "#" in path or ".." in path:
            raise Refused("invalid_request_path")
        if target in {"admin", "student_a", "student_b"}:
            if target not in self.clients:
                self.clients[target] = NativeClient(origin, load_token(config["token_env"], config.get("token_file")))
            try:
                return self.clients[target].request_reply(method, path, params=spec.get("params"), data=spec.get("data"))
            except RestError as error:
                return Reply(error.status, {})
        if method != "GET":
            raise Refused("service_mutation_refused")
        query = urlencode(spec.get("params", {}))
        url = origin.rstrip("/") + path + ("?" + query if query else "")
        headers = {"Accept": "application/json"}
        response_auth = None
        if config.get("keyring_file"):
            auth = ServiceAuthSettings.from_keyring_file(environment="production", authority=parsed.netloc,
                keyring_file=config["keyring_file"], replay_redis_url="redis://unused.invalid/0")
            purpose = ServicePurpose(config["purpose"])
            if path.startswith('/v2/bridge/evidence') and purpose != ServicePurpose.EVIDENCE:
                raise Refused('dedicated_evidence_purpose_required')
            facts = ServiceAuthRequest("GET", "https", parsed.netloc, path, query, {}, b"")
            claims = spec.get('claims', config)
            if not config.get("response_keyring_file"):
                raise Refused("response_keyring_required")
            response_auth = ServiceAuthSettings.from_keyring_file(environment="production", authority=parsed.netloc,
                keyring_file=config["response_keyring_file"], replay_redis_url="redis://unused.invalid/0")
            headers.update(sign_http_request(facts, key=auth.signing_key(purpose=purpose, site=context["site"]),
                owner_user_id=claims["owner_pseudonym"], channel_id=claims["channel_id"], nonce=secrets.token_urlsafe(24)))
        elif target not in {"api", "gateway", "retrieval"} or path not in {"/readyz", "/v1/health/ready"}:
            raise Refused("evidence_hmac_required")
        try:
            with self.opener.open(Request(url, headers=headers, method="GET"), timeout=20) as response:
                if response.headers.get("Content-Encoding"):
                    raise Refused("compressed_response_refused")
                raw = response.read(MAX_BYTES + 1)
                status = response.status
                response_headers = list(response.headers.items())
        except HTTPError as error:
            status = error.code
            error.close()
            return Reply(status, {})
        except (URLError, TimeoutError, OSError, HTTPException):
            raise Refused("transport_unavailable") from None
        if len(raw) > MAX_BYTES:
            raise Refused("response_too_large")
        if response_auth is not None:
            normalized = {}
            for name, value in response_headers:
                if name.lower() in normalized:
                    raise Refused("duplicate_response_header")
                normalized[name.lower()] = value
            response_facts = ServiceAuthRequest("GET", "https", parsed.netloc, path, query, normalized, raw)
            try:
                principal = asyncio.run(verify_http_request(response_facts, settings=response_auth,
                    purpose=ServicePurpose.RESULT_WRITE, expected_site=context["site"], replay_store=self.response_replay,
                    require_owner_channel=True))
                if (principal.owner_user_id, principal.channel_id) != (claims["owner_pseudonym"], claims["channel_id"]):
                    raise Refused("response_binding_mismatch")
            except (ServiceAuthError, ServiceAuthConfigurationError):
                raise Refused("response_signature_refused") from None
        try:
            body = json.loads(raw, object_pairs_hook=unique_object)
        except (ValueError, UnicodeError, RecursionError):
            raise Refused("invalid_response_json") from None
        if not isinstance(body, dict):
            raise Refused("invalid_response_shape")
        return Reply(status, body)

    def finish(self):
        pass


class ResponseReplay:
    """One CLI run owns this ledger; a new run never resumes an old journal.

    Keep all verified nonces for the run, including pending responses. Refuse
    exhaustion instead of dropping replay protection. No Redis or native access.
    """
    def __init__(self):
        self.seen = set()

    async def consume(self, *, key, ttl_seconds):  # noqa: ARG002 - retain every nonce until this CLI run ends
        if key in self.seen or len(self.seen) >= 65536:
            return False
        self.seen.add(key)
        return True


TRANSPORT_ERRORS = (Refused, LinkageError, ServiceAuthError, ServiceAuthConfigurationError,
    ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, HTTPException, RecursionError)
