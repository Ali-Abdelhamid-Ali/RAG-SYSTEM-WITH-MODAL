"""Bounded, verified HTTPS and exact offline REST replay. Never record bodies."""
from __future__ import annotations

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

from scr.shared.service_auth import ServiceAuthConfigurationError, ServiceAuthError, ServiceAuthRequest, ServiceAuthSettings, ServicePurpose, sign_http_request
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
        record = expand(self.records[self.position], context)
        if record["request"] != request:
            raise Refused("fixture_request_mismatch")
        self.position += 1
        self.calls.append(request)
        return Reply(record["status"], record.get("body", {}))

    def finish(self):
        if self.position != len(self.records):
            raise Refused("fixture_not_consumed")


class Live:
    def __init__(self, targets):
        self.targets = targets
        self.clients = {}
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
                self.clients[target] = Client(origin, load_token(config["token_env"], config.get("token_file")))
            try:
                body = self.clients[target].request(method, path, params=spec.get("params"), data=spec.get("data"))
                return Reply(200, body)
            except RestError as error:
                return Reply(error.status, {})
        if method != "GET":
            raise Refused("service_mutation_refused")
        query = urlencode(spec.get("params", {}))
        url = origin.rstrip("/") + path + ("?" + query if query else "")
        headers = {"Accept": "application/json"}
        if config.get("keyring_file"):
            auth = ServiceAuthSettings.from_keyring_file(environment="production", authority=parsed.netloc,
                keyring_file=config["keyring_file"], replay_redis_url="redis://unused.invalid/0")
            purpose = ServicePurpose(config["purpose"])
            if path.startswith('/v2/bridge/evidence') and purpose != ServicePurpose.EVIDENCE:
                raise Refused('dedicated_evidence_purpose_required')
            facts = ServiceAuthRequest("GET", "https", parsed.netloc, path, query, {}, b"")
            claims = spec.get('claims', config)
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
        except HTTPError as error:
            status = error.code
            error.close()
            return Reply(status, {})
        except (URLError, TimeoutError, OSError, HTTPException):
            raise Refused("transport_unavailable") from None
        if len(raw) > MAX_BYTES:
            raise Refused("response_too_large")
        try:
            body = json.loads(raw, object_pairs_hook=unique_object)
        except (ValueError, UnicodeError, RecursionError):
            raise Refused("invalid_response_json") from None
        if not isinstance(body, dict):
            raise Refused("invalid_response_shape")
        return Reply(status, body)

    def finish(self):
        pass


TRANSPORT_ERRORS = (Refused, LinkageError, ServiceAuthError, ServiceAuthConfigurationError,
    ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, HTTPException, RecursionError)
