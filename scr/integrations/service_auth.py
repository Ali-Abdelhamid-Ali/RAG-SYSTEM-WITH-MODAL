"""FastAPI adapters for the shared Raven service-authentication contract."""

from __future__ import annotations

import asyncio
import hmac
import os
from dataclasses import dataclass
from typing import Iterable

from fastapi import HTTPException, Request, WebSocket
from starlette.responses import JSONResponse, PlainTextResponse

from scr.shared.service_auth import (
    CHANNEL_HEADER,
    OWNER_HEADER,
    PURPOSE_HEADER,
    SITE_HEADER,
    ServiceAuthConfigurationError,
    ServiceAuthError,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceAuthUnavailable,
    ServicePrincipal,
    ServicePurpose,
    RedisReplayStore,
    SIGNED_BODY_READ_TIMEOUT_SECONDS,
    verify_http_request,
)


SERVICE_AUTH_PATH_PREFIXES = ("/v1/raven/", "/v1/chats", "/v1/admin/")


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
        stream_url = getattr(getattr(app.state, "raven_stream_settings", None), "redis_url", None)
        if stream_url == settings.replay_redis_url:
            raise ServiceAuthConfigurationError("replay Redis must not be the stream event store")
        store = RedisReplayStore.from_url(settings.replay_redis_url)
        try:
            await store.verify_durable_configuration()
        except Exception:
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
        return cached
    settings = _settings(request.app)
    if settings.mode == "development":
        _require_legacy_bearer(request.headers.get("authorization"), legacy_token)
        return ServicePrincipal(
            key_id="development-legacy",
            purpose=purpose,
            site=expected_site,
            owner_user_id=request.headers.get(OWNER_HEADER),
            channel_id=request.headers.get(CHANNEL_HEADER),
        )
    try:
        return await verify_http_request(
            _http_request(request, body=await request.body()),
            settings=settings,
            purpose=purpose,
            expected_site=expected_site,
            replay_store=getattr(request.app.state, "raven_service_auth_replay_store", None),
            require_owner_channel=require_owner_channel,
        )
    except Exception as exc:
        raise authentication_error(exc) from exc


async def require_service_websocket(
    websocket: WebSocket,
    *,
    purpose: ServicePurpose,
    expected_site: str,
    legacy_token: str | None,
) -> ServicePrincipal:
    """Authenticate the relay handshake; subscriptions remain relay-authorized."""

    settings = _settings(websocket.app)
    if settings.mode == "development":
        _require_legacy_bearer(websocket.headers.get("authorization"), legacy_token)
        return ServicePrincipal("development-legacy", purpose, expected_site, None, None)
    try:
        return await verify_http_request(
            _websocket_request(websocket),
            settings=settings,
            purpose=purpose,
            expected_site=expected_site,
            replay_store=getattr(websocket.app.state, "raven_service_auth_replay_store", None),
            require_owner_channel=False,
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


def _websocket_request(websocket: WebSocket) -> ServiceAuthRequest:
    raw_path = websocket.scope.get("raw_path", b"")
    query = websocket.scope.get("query_string", b"")
    try:
        path = raw_path.decode("ascii")
        raw_query = query.decode("ascii")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
    if path != "/v1/raven/stream":
        raise HTTPException(status_code=401, detail="unauthorized")
    return ServiceAuthRequest(
        method="GET",
        scheme=websocket.url.scheme,
        authority=_single_header(websocket.scope.get("headers", ()), "host"),
        path=path,
        query=raw_query,
        headers=_validated_headers(websocket.scope.get("headers", ())),
        body=b"",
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
    """Bound and authenticate signed HTTP bodies before FastAPI can decode them.

    Only S2S route families are intercepted. Local cookie paths without an
    Authorization header remain with their dedicated resolver; they never
    inherit an S2S principal by accident.
    """

    def __init__(self, app, *, maximum_bytes: int) -> None:
        self.app = app
        self.maximum_bytes = maximum_bytes

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        route = _route_policy(scope)
        if route is None:
            await self.app(scope, receive, send)
            return
        try:
            body = await _read_limited_body(scope, receive, self.maximum_bytes)
        except TimeoutError:
            await PlainTextResponse("", status_code=408)(scope, receive, send)
            return
        if body is None:
            await PlainTextResponse("", status_code=413)(scope, receive, send)
            return
        app = scope.get("app")
        try:
            settings = _settings(app)
            expected_site, legacy_token = _route_site_and_legacy_token(app, route.purpose)
            if settings.mode == "development":
                _require_legacy_bearer(_header_from_scope(scope, "authorization"), legacy_token)
                principal = ServicePrincipal(
                    key_id="development-legacy",
                    purpose=route.purpose,
                    site=expected_site,
                    owner_user_id=_header_from_scope(scope, OWNER_HEADER),
                    channel_id=_header_from_scope(scope, CHANNEL_HEADER),
                )
            else:
                principal = await verify_http_request(
                    _service_request_from_scope(scope, body),
                    settings=settings,
                    purpose=route.purpose,
                    expected_site=expected_site,
                    replay_store=getattr(app.state, "raven_service_auth_replay_store", None),
                    require_owner_channel=route.require_owner_channel,
                )
        except Exception as exc:
            error = authentication_error(exc)
            await JSONResponse({"detail": error.detail}, status_code=error.status_code)(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        state["raven_service_auth_principal"] = principal
        state["raven_service_auth_purpose"] = route.purpose.value
        delivered = False

        async def replay_receive():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay_receive, send)


@dataclass(frozen=True, slots=True)
class _RoutePolicy:
    purpose: ServicePurpose
    require_owner_channel: bool


def _route_policy(scope) -> _RoutePolicy | None:
    path = scope.get("path", "")
    authorization = _header_from_scope(scope, "authorization")
    if path in {"/v1/raven/jobs", "/v1/raven/jobs/status", "/v1/raven/jobs/cancel-uncertain"}:
        return _RoutePolicy(ServicePurpose.JOBS, True)
    if path.startswith("/v1/admin/"):
        return _RoutePolicy(ServicePurpose.ADMIN, False)
    signed_metadata_headers = (
        authorization is not None
        or _header_from_scope(scope, "signature") is not None
        or _header_from_scope(scope, "signature-input") is not None
        or _header_from_scope(scope, OWNER_HEADER) is not None
        or _header_from_scope(scope, CHANNEL_HEADER) is not None
    )
    if (path == "/v1/chats" or path.startswith("/v1/chats/")) and signed_metadata_headers:
        return _RoutePolicy(ServicePurpose.CHAT_METADATA, True)
    return None


def _route_site_and_legacy_token(app, purpose: ServicePurpose) -> tuple[str, str | None]:
    chat = getattr(app.state, "raven_chat_settings", None)
    site = getattr(chat, "site", None)
    if not isinstance(site, str) or not site:
        raise ServiceAuthConfigurationError("chat site is not configured")
    if purpose is ServicePurpose.ADMIN:
        admin = getattr(app.state, "raven_analytics_admin_settings", None)
        return site, getattr(admin, "token", None)
    return site, getattr(chat, "service_token", None)


async def _read_limited_body(scope, receive, maximum_bytes: int) -> bytes | None:
    raw_headers = scope.get("headers", ())
    lengths = [value for key, value in raw_headers if key.lower() == b"content-length"]
    if len(lengths) > 1:
        return None
    if lengths:
        try:
            declared = int(lengths[0].decode("ascii"))
        except (UnicodeDecodeError, ValueError):
            return None
        if declared < 0 or declared > maximum_bytes:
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
