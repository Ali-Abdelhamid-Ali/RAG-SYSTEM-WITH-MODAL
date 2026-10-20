"""FastAPI adapters for the shared Raven service-authentication contract."""

from __future__ import annotations

import asyncio
import hmac
import os
from dataclasses import dataclass
from typing import Iterable

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse

from contracts.assistant_v2.models import ErrorCode
from scr.shared.service_auth import (
    CHANNEL_HEADER,
    MAX_SIGNED_BODY_BYTES,
    MAX_V2_SIGNED_BODY_BYTES,
    OWNER_HEADER,
    PURPOSE_HEADER,
    SIGNED_BODY_READ_TIMEOUT_SECONDS,
    SITE_HEADER,
    RedisReplayStore,
    ServiceAuthConfigurationError,
    ServiceAuthError,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceAuthUnavailable,
    ServicePrincipal,
    ServicePurpose,
    verify_http_request,
)
from scr.shared.v2_http import refusal_response

# The ``error`` field of the canonical envelope for a status that carries no
# domain-specific code.  A fixed vocabulary keyed on the status alone, so the
# field can never carry anything from the request.
ERROR_CODE_BY_STATUS: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    408: "request_timeout",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    503: "service_unavailable",
}


def error_code_for_status(status_code: int) -> str:
    """Map a status to the envelope's ``error`` code; unknown statuses are generic."""

    return ERROR_CODE_BY_STATUS.get(status_code, "http_error")


def error_envelope(*, error: str, detail: str, request_id: str | None) -> dict[str, str | None]:
    """The one error body every refusal uses: ``error``, ``detail``, ``request_id``.

    ``detail`` must already be a fixed code or a fixed sentence chosen by the
    server.  Callers never pass request-derived text: no student identifier,
    query, path parameter or URL may reach an error body.  ``request_id`` is
    the server-minted correlation id, never a client-supplied value.
    """

    return {"error": error, "detail": detail, "request_id": request_id}


def _gate_refusal(scope, *, status_code: int, detail: str, headers: dict[str, str] | None = None) -> JSONResponse:
    """A pre-parse refusal in the canonical envelope.

    Built from constants and the correlation id the observability middleware
    already placed in ``scope['state']``, so it stays as cheap as the empty
    body it replaces: no request body is read or parsed to produce it.
    """

    request_id = scope.get("state", {}).get("request_id")
    return JSONResponse(
        error_envelope(error=error_code_for_status(status_code), detail=detail, request_id=request_id),
        status_code=status_code,
        headers=headers,
    )


def documentation_urls() -> dict[str, str | None]:
    """Return documentation routes only for an explicitly non-production app.

    Keeping this decision next to the service-auth adapter gives the shared
    FastAPI app and the standalone Raven app the same safe default: absent
    configuration means production, where interactive documentation is off.
    """

    environment = os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "production").strip().lower()
    if environment in {"isolated", "development"}:
        return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "host",
        "content-digest",
        "signature",
        "signature-input",
        "x-raven-version",
        PURPOSE_HEADER,
        SITE_HEADER,
        OWNER_HEADER,
        CHANNEL_HEADER,
    }
)


async def initialize_service_auth(app) -> None:
    """Install a verified auth configuration before any S2S route is served."""

    settings = ServiceAuthSettings.from_environment()
    app.state.raven_service_auth_settings = settings
    if settings.mode == "signed":
        assert settings.replay_redis_url is not None
        store = RedisReplayStore.from_url(settings.replay_redis_url)
        try:
            await store.verify_durable_configuration()
        except Exception:  # noqa: BLE001 -- fail closed at the public boundary
            await store.close()
            raise
        app.state.raven_service_auth_replay_store = store
    else:
        app.state.raven_service_auth_replay_store = None


async def close_service_auth(app) -> None:
    store = getattr(app.state, "raven_service_auth_replay_store", None)
    close = getattr(store, "close", None)
    if callable(close):
        await close()


async def require_service_request(
    request: Request,
    *,
    purpose: ServicePurpose,
    expected_site: str,
    legacy_token: str | None,
    require_owner_channel: bool,
    require_owner: bool = False,
    allow_owner_without_channel: bool = False,
) -> ServicePrincipal:
    """Return the pre-body-verified principal or verify a standalone route call.

    The application middleware authenticates signed HTTP traffic before FastAPI
    parses JSON.  This fallback keeps isolated router factories usable, but is
    deliberately not described as pre-parse authentication.
    """

    cached = getattr(request.state, "raven_service_auth_principal", None)
    cached_purpose = getattr(request.state, "raven_service_auth_purpose", None)
    if isinstance(cached, ServicePrincipal) and cached_purpose == purpose.value:
        if cached.site != expected_site:
            raise HTTPException(status_code=401, detail="unauthorized")
        _require_principal_claims(
            cached,
            require_owner_channel=require_owner_channel,
            require_owner=require_owner,
            allow_owner_without_channel=allow_owner_without_channel,
        )
        return cached
    settings = _settings(request.app)
    if settings.mode == "development":
        _require_legacy_bearer(request.headers.get("authorization"), legacy_token)
        principal = ServicePrincipal(
            key_id="development-legacy",
            purpose=purpose,
            site=expected_site,
            owner_user_id=request.headers.get(OWNER_HEADER),
            channel_id=request.headers.get(CHANNEL_HEADER),
        )
        _require_principal_claims(
            principal,
            require_owner_channel=require_owner_channel,
            require_owner=require_owner,
            allow_owner_without_channel=allow_owner_without_channel,
        )
        return principal
    try:
        return await verify_http_request(
            _http_request(request, body=await request.body()),
            settings=settings,
            purpose=purpose,
            expected_site=expected_site,
            replay_store=getattr(request.app.state, "raven_service_auth_replay_store", None),
            require_owner_channel=require_owner_channel,
            require_owner=require_owner,
            allow_owner_without_channel=allow_owner_without_channel,
        )
    except Exception as exc:
        raise authentication_error(exc) from exc


def require_claims(principal: ServicePrincipal, *, owner_user_id: str, channel_id: str) -> None:
    """Ensure Pydantic body identifiers equal the signed routing claims."""

    if principal.key_id == "development-legacy":
        return
    if principal.owner_user_id != owner_user_id or principal.channel_id != channel_id:
        raise HTTPException(status_code=401, detail="unauthorized")


def _settings(app) -> ServiceAuthSettings:
    settings = getattr(app.state, "raven_service_auth_settings", None)
    if not isinstance(settings, ServiceAuthSettings):
        raise HTTPException(status_code=503, detail="service_auth_not_configured")
    return settings


def _require_legacy_bearer(value: str | None, expected: str | None) -> None:
    if not isinstance(expected, str) or len(expected) < 32 or not value or not value.isascii():
        raise HTTPException(status_code=401, detail="unauthorized")
    scheme, separator, token = value.partition(" ")
    if scheme.lower() != "bearer" or not separator or not hmac.compare_digest(token.encode("ascii"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="unauthorized")


def _http_request(request: Request, *, body: bytes) -> ServiceAuthRequest:
    raw_path = request.scope.get("raw_path", b"")
    query = request.scope.get("query_string", b"")
    try:
        path = raw_path.decode("ascii")
        raw_query = query.decode("ascii")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
    return ServiceAuthRequest(
        method=request.method,
        scheme=request.url.scheme,
        authority=_single_header(request.scope.get("headers", ()), "host"),
        path=path,
        query=raw_query,
        headers=_validated_headers(request.scope.get("headers", ())),
        body=body,
    )


def _single_header(raw_headers: Iterable[tuple[bytes, bytes]], name: str) -> str:
    values = [value for key, value in raw_headers if key.decode("latin-1").lower() == name]
    if len(values) != 1:
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        decoded = values[0].decode("ascii")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
    if not decoded or len(decoded) > 255 or any(ord(character) < 33 for character in decoded):
        raise HTTPException(status_code=401, detail="unauthorized")
    return decoded


def _validated_headers(raw_headers: Iterable[tuple[bytes, bytes]]) -> dict[str, str]:
    headers: dict[str, str] = {}
    counts: dict[str, int] = {}
    for key, value in raw_headers:
        try:
            name = key.decode("ascii").lower()
            decoded = value.decode("latin-1")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=401, detail="unauthorized") from exc
        counts[name] = counts.get(name, 0) + 1
        if name in _SENSITIVE_HEADERS and counts[name] > 1:
            raise HTTPException(status_code=401, detail="unauthorized")
        if len(name) > 128 or len(decoded) > 8_192 or any(ord(character) < 32 for character in decoded):
            raise HTTPException(status_code=401, detail="unauthorized")
        if name in _SENSITIVE_HEADERS and not decoded.isascii():
            raise HTTPException(status_code=401, detail="unauthorized")
        headers[name] = decoded
    return headers


def authentication_error(error: Exception) -> HTTPException:
    """Keep signature, nonce, and keyring failures indistinguishable to callers."""

    if isinstance(error, (ServiceAuthConfigurationError, ServiceAuthUnavailable)):
        return HTTPException(status_code=503, detail="service_auth_not_configured")
    if isinstance(error, ServiceAuthError):
        return HTTPException(status_code=401, detail="unauthorized")
    return HTTPException(status_code=401, detail="unauthorized")


class SignedServiceAuthMiddleware:
    """V2 is signed-only, bounded and authenticated before JSON decoding."""
    def __init__(self, app, *, maximum_bytes=MAX_SIGNED_BODY_BYTES):
        self.app = app
        self.maximum_bytes = maximum_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        is_control = path == "/v2/bridge/control" and scope.get("method") == "POST"
        is_file = path.startswith("/v2/bridge/files/") and scope.get("method") == "PUT"
        is_evidence = (path == "/v2/bridge/evidence" or path.startswith(("/v2/bridge/evidence/", "/v2/acceptance/"))) and scope.get("method") == "GET"
        if not is_control and not is_file and not is_evidence:
            await self.app(scope, receive, send)
            return
        principal = None
        facts = None
        try:
            settings = _settings(scope["app"])
            if settings.mode != "signed":
                raise ServiceAuthConfigurationError("v2 requires signed authentication")
            headers = _validated_headers(scope.get("headers", ()))
            purpose = ServicePurpose(headers.get(PURPOSE_HEADER, ""))
            allowed = ({ServicePurpose.EVIDENCE} if is_evidence else
                {ServicePurpose.JOBS, ServicePurpose.CHAT_METADATA, ServicePurpose.LIBRARY_ADMIN} if is_control else {ServicePurpose.LIBRARY_ADMIN})
            if purpose not in allowed:
                raise ServiceAuthError("purpose denied")
            if headers.get("content-encoding") or headers.get("transfer-encoding"):
                raise ServiceAuthError("encoded transport denied")
            if _declared_length_refused(scope, MAX_V2_SIGNED_BODY_BYTES):
                response = refusal_response(ErrorCode.SIZE_LIMIT, 413)
                await response(scope, receive, send)
                return
            _require_credential_headers(scope, settings)
            body = await _read_limited_body(scope, receive, MAX_V2_SIGNED_BODY_BYTES)
            if body is None:
                response = refusal_response(ErrorCode.SIZE_LIMIT, 413)
                await response(scope, receive, send)
                return
            if is_evidence and body:
                raise ServiceAuthError("evidence body denied")
            facts = _service_request_from_scope(scope, body)
            # Refuse encoded aliases before a framework can normalize them.
            if facts.path != path or (is_control and facts.query):
                raise ServiceAuthError("ambiguous target")
            site = headers.get(SITE_HEADER, "")
            principal = await verify_http_request(facts, settings=settings, purpose=purpose, expected_site=site,
                replay_store=getattr(scope["app"].state, "raven_service_auth_replay_store", None),
                require_owner_channel=purpose != ServicePurpose.LIBRARY_ADMIN)
            if purpose == ServicePurpose.LIBRARY_ADMIN and (principal.owner_user_id or principal.channel_id):
                raise ServiceAuthError("administrative claims must be empty")
            state = scope.setdefault("state", {})
            state["raven_service_auth_principal"] = principal
            state["raven_service_auth_purpose"] = purpose.value
            state["assistant_raw_body"] = body
            state["assistant_request_facts"] = facts
        except TimeoutError:
            response = refusal_response(ErrorCode.UNAVAILABLE, 503)
            await response(scope, receive, send)
            return
        except (ServiceAuthConfigurationError, ServiceAuthUnavailable):
            response = refusal_response(ErrorCode.REPLAY_UNAVAILABLE, 503)
            await response(scope, receive, send)
            return
        except Exception:  # noqa: BLE001 -- fail closed at the public boundary
            response = refusal_response(ErrorCode.AUTH_INVALID, 401)
            await response(scope, receive, send)
            return
        delivered = False
        async def replay_receive():
            nonlocal delivered
            if delivered:
                return {"type": "http.disconnect"}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await self.app(scope, replay_receive, send)


@dataclass(frozen=True, slots=True)
class _RoutePolicy:
    purpose: ServicePurpose
    require_owner_channel: bool
    maximum_bytes: int = MAX_SIGNED_BODY_BYTES


def service_route_policy(path):
    if path == "/v2/bridge/evidence" or path.startswith(("/v2/bridge/evidence/", "/v2/acceptance/")):
        return _RoutePolicy(ServicePurpose.EVIDENCE, True)
    if path == "/v2/bridge/control":
        return _RoutePolicy(ServicePurpose.JOBS, True)
    if path.startswith("/v2/bridge/files/"):
        return _RoutePolicy(ServicePurpose.LIBRARY_ADMIN, False)
    return None


def _declared_length_refused(scope, maximum_bytes: int) -> bool:
    """Report a missing-or-bad ``Content-Length`` verdict without reading the body."""

    lengths = [value for key, value in scope.get("headers", ()) if key.lower() == b"content-length"]
    if len(lengths) > 1:
        return True
    if lengths:
        try:
            declared = int(lengths[0].decode("ascii"))
        except (UnicodeDecodeError, ValueError):
            return True
        if declared < 0 or declared > maximum_bytes:
            return True
    return False


async def _read_limited_body(scope, receive, maximum_bytes: int) -> bytes | None:
    if _declared_length_refused(scope, maximum_bytes):
        return None
    chunks: list[bytes] = []
    total = 0
    # The deadline covers the entire ASGI body, not each fragment. Otherwise
    # an attacker can hold an authenticated worker indefinitely with empty or
    # tiny chunks that individually arrive before a fresh per-chunk timeout.
    deadline = asyncio.get_running_loop().time() + SIGNED_BODY_READ_TIMEOUT_SECONDS
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError
        message = await asyncio.wait_for(receive(), timeout=remaining)
        if message["type"] == "http.disconnect":
            return None
        if message["type"] != "http.request":
            continue
        chunk = message.get("body", b"")
        total += len(chunk)
        if total > maximum_bytes:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _service_request_from_scope(scope, body: bytes) -> ServiceAuthRequest:
    raw_path = scope.get("raw_path", b"")
    query = scope.get("query_string", b"")
    try:
        path = raw_path.decode("ascii")
        raw_query = query.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ServiceAuthError("invalid request target") from exc
    return ServiceAuthRequest(
        method=scope.get("method", ""),
        scheme=scope.get("scheme", ""),
        authority=_single_header(scope.get("headers", ()), "host"),
        path=path,
        query=raw_query,
        headers=_validated_headers(scope.get("headers", ())),
        body=body,
    )


def _header_from_scope(scope, name: str) -> str | None:
    encoded = name.encode("ascii")
    values = [value for key, value in scope.get("headers", ()) if key.lower() == encoded]
    if len(values) != 1:
        return None
    try:
        return values[0].decode("latin-1")
    except UnicodeDecodeError:
        return None


def _require_credential_headers(scope, settings):
    settings.validate()
    if settings.mode != "signed" or any(_header_from_scope(scope, key) is None for key in ("signature", "signature-input")):
        raise ServiceAuthError("signed credential required")


def _require_principal_claims(principal, *, require_owner_channel, require_owner, allow_owner_without_channel):
    if require_owner_channel and (not principal.owner_user_id or not principal.channel_id):
        raise ServiceAuthError("owner and channel required")
    if require_owner and not principal.owner_user_id:
        raise ServiceAuthError("owner required")
    if principal.channel_id and not principal.owner_user_id:
        raise ServiceAuthError("owner required")
    if principal.owner_user_id and not principal.channel_id and not allow_owner_without_channel:
        raise ServiceAuthError("paired claims required")
