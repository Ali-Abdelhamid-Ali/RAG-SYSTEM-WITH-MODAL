"""FastAPI adapters for the shared Raven service-authentication contract."""

from __future__ import annotations

import asyncio
import hmac
import os
import re
from dataclasses import dataclass
from typing import Iterable

from fastapi import HTTPException, Request, WebSocket
from starlette.responses import JSONResponse

from scr.observability import log_metric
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
    MAX_SIGNED_BODY_BYTES,
    SIGNED_BODY_READ_TIMEOUT_SECONDS,
    signed_body_limit,
    verify_http_request,
)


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
        stream_url = getattr(getattr(app.state, "raven_stream_settings", None), "redis_url", None)
        if stream_url == settings.replay_redis_url:
            raise ServiceAuthConfigurationError("replay Redis must not be the stream event store")
        store = RedisReplayStore.from_url(
            settings.replay_redis_url, settings=settings.replay_store,
            observer=lambda event, fields: log_metric(event, **fields),
        )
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

    Only S2S route families are intercepted, and each one unconditionally:
    which family a request belongs to is decided by its path alone, never by
    the headers it chooses to carry.  (``/v1/chats*`` used to be intercepted
    only when a request carried a signature, ``Authorization`` or routing
    header, so that the loopback local-cookie caller could reach its own
    resolver.  That caller was retired with the legacy persistence mode, and
    the carve-out had become a way for an unauthenticated body to reach
    FastAPI's decoder.)

    A request that carries no credential at all is refused before a single
    body byte is received; one that does is read up to the purpose's cap
    only so the verifier can check its content digest.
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
        if _declared_length_refused(scope, route.maximum_bytes):
            await _gate_refusal(scope, status_code=413, detail="request_too_large")(scope, receive, send)
            return
        app = scope.get("app")
        try:
            # Everything that can be decided from configuration and headers is
            # decided before ``receive`` is first awaited, so a caller with no
            # credential never gets its body read (or the read deadline spent).
            settings = _settings(app)
            if route.purpose is ServicePurpose.NATIVE_FEEDBACK and settings.mode!='signed':raise ServiceAuthError('native feedback requires signed authentication')
            expected_site, legacy_token = _route_site_and_legacy_token(app, route.purpose)
            _require_credential_headers(scope, settings)
        except Exception as exc:
            error = authentication_error(exc)
            await _gate_refusal(
                scope, status_code=error.status_code, detail=error.detail, headers=error.headers
            )(scope, receive, send)
            return
        try:
            body = await _read_limited_body(scope, receive, route.maximum_bytes)
        except TimeoutError:
            await _gate_refusal(scope, status_code=408, detail="request_timeout")(scope, receive, send)
            return
        if body is None:
            await _gate_refusal(scope, status_code=413, detail="request_too_large")(scope, receive, send)
            return
        try:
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
                    require_owner=route.require_owner,
                    allow_owner_without_channel=route.allow_owner_without_channel,
                )
            _require_principal_claims(
                principal,
                require_owner_channel=route.require_owner_channel,
                require_owner=route.require_owner,
                allow_owner_without_channel=route.allow_owner_without_channel,
            )
        except Exception as exc:
            error = authentication_error(exc)
            await _gate_refusal(
                scope, status_code=error.status_code, detail=error.detail, headers=error.headers
            )(scope, receive, send)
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
    require_owner: bool = False
    allow_owner_without_channel: bool = False
    maximum_bytes: int = MAX_SIGNED_BODY_BYTES


#: review-fix-a: ``app.state`` flag set by ``create_app`` when
#: ``CHAT_API_AUTH_MODE=frappe_bearer``.  Then ``/v1/chats*`` is the student's
#: own bearer token's (``chat_access.ChatBearerGateMiddleware``) and this gate
#: does not intercept it.  The S2S chat policy below is the default
#: (``service_signature``) and only a ``RAVEN_INTEGRATION_MODE=legacy_bridge``
#: deployment has a signer for it.
CHAT_BEARER_AUTH_STATE = "chat_api_bearer_auth"


# The bridge's LMS change notice (``scr/integrations/lms_sync_api.py``).  Kept
# here, beside the route table that enforces it, so the handler imports the
# route table's facts rather than the other way round.
LMS_SYNC_ROUTE_PREFIX = "/v1/admin/lms-sync/"
# A notice is four short fields; a 140-character name of 4-byte characters is
# 560 bytes.  2 KiB leaves room for JSON escaping and nothing else.
LMS_SYNC_NOTICE_MAX_BYTES = 2048


PRE_PARSE_JOBS_PATHS = frozenset(
    {
        "/v1/raven/jobs",
        "/v1/raven/jobs/status",
        "/v1/raven/jobs/cancel-uncertain",
        # Every signed jobs route belongs here, not only the three that accept
        # or cancel work.  The four reply/citation readers below also take a
        # JSON body carrying the owner and channel they claim to speak for;
        # leaving them out meant FastAPI decoded that untrusted body before any
        # signature proved who sent it.  All four already demand both routing
        # claims in their handler, so the shared jobs policy applies unchanged
        # and no signed path is renamed.
        "/v1/raven/jobs/citations",
        "/v1/raven/jobs/citations/reply",
        "/v1/raven/jobs/relevance/reply",
        "/v1/raven/jobs/terminal/reply",
    }
)


def _route_policy(scope) -> _RoutePolicy | None:
    path = scope.get("path", "")
    if path in PRE_PARSE_JOBS_PATHS:
        return _RoutePolicy(ServicePurpose.JOBS, True)
    if path.startswith("/v1/admin/academic-resources"):
        return _RoutePolicy(
            ServicePurpose.LIBRARY_ADMIN,
            False,
            require_owner=True,
            allow_owner_without_channel=True,
            maximum_bytes=signed_body_limit(ServicePurpose.LIBRARY_ADMIN),
        )
    if path.startswith("/v1/data/") or path.startswith("/v1/processes/"):
        return _RoutePolicy(
            ServicePurpose.LIBRARY,
            False,
            require_owner=True,
            allow_owner_without_channel=True,
            maximum_bytes=signed_body_limit(ServicePurpose.LIBRARY),
        )
    if path.startswith(LMS_SYNC_ROUTE_PREFIX):
        # M13 (decision ق-R): the bridge's LMS change notice.  Before the
        # ``/v1/admin/`` catch-all, so it is the library-admin keyring, not the
        # separate administrator one.  The owner claim is the LMS sync service
        # principal (owner-only, no channel); the handler compares it with
        # ``RAVEN_LMS_SYNC_PRINCIPAL``.  A notice is four short fields.
        return _RoutePolicy(
            ServicePurpose.LIBRARY_ADMIN,
            False,
            require_owner=True,
            allow_owner_without_channel=True,
            maximum_bytes=LMS_SYNC_NOTICE_MAX_BYTES,
        )
    if path.startswith("/v1/admin/"):
        return _RoutePolicy(ServicePurpose.ADMIN, False)
    # review-fix-a: in ``CHAT_API_AUTH_MODE=frappe_bearer`` the chat routes
    # have one other authority, the student's bearer token, checked by its
    # own gate before any body byte; this gate then leaves them alone.
    if (path == "/v1/chats" or path.startswith("/v1/chats/")) and getattr(
        getattr(scope.get("app"), "state", None), CHAT_BEARER_AUTH_STATE, False
    ) is True:
        return None
    # Unconditional, like every family above.  The canonical chat routers have
    # exactly one authority, the signed bridge, so a request that presents no
    # credential is refused here instead of having its body decoded first.
    # The route family is fixed by path. Its existing signed purpose header
    # selects only the separately keyed native-feedback arm on this one PATCH.
    if scope.get('method')=='PATCH' and re.fullmatch(r'/v1/chats/[0-9a-f-]{36}/messages/[^/]{1,255}/feedback',path) and _header_from_scope(scope,PURPOSE_HEADER)==ServicePurpose.NATIVE_FEEDBACK.value:
        return _RoutePolicy(ServicePurpose.NATIVE_FEEDBACK,True,maximum_bytes=4096)
    if path == "/v1/chats" or path.startswith("/v1/chats/"):
        return _RoutePolicy(ServicePurpose.CHAT_METADATA, True)
    return None


def service_route_policy(path: str) -> _RoutePolicy | None:
    """The policy the signed gate applies to ``path``; ``None`` if it is not gated.

    The same decision ``SignedServiceAuthMiddleware`` makes, published for a
    caller that has to sign exactly what the gate will demand (the local
    development signing console, ``tools/dev_console``) instead of keeping a
    second, hand-written route table that could drift from this one.
    """

    return _route_policy({"path": path})


def _require_credential_headers(scope, settings: ServiceAuthSettings) -> None:
    """Refuse, before any body byte is read, a request that cannot authenticate.

    Presence only: the verifier still checks every value.  Signed mode needs
    both RFC 9421 headers; the explicit development mode needs its bearer.
    Configuration is validated first so a broken keyring stays a 503 and is
    never reported to the caller as a missing credential.
    """

    if settings.mode == "development":
        required: tuple[str, ...] = ("authorization",)
    else:
        settings.validate()
        required = ("signature", "signature-input")
    if any(_header_from_scope(scope, name) is None for name in required):
        raise ServiceAuthError("no service credential was presented")


def _require_principal_claims(
    principal: ServicePrincipal,
    *,
    require_owner_channel: bool,
    require_owner: bool,
    allow_owner_without_channel: bool,
) -> None:
    """Mirror verifier claim rules for middleware-cached principals."""

    if require_owner_channel and (principal.owner_user_id is None or principal.channel_id is None):
        raise HTTPException(status_code=401, detail="unauthorized")
    if require_owner and principal.owner_user_id is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    if principal.owner_user_id is None and principal.channel_id is not None:
        raise HTTPException(status_code=401, detail="unauthorized")
    if principal.owner_user_id is not None and principal.channel_id is None and not allow_owner_without_channel:
        raise HTTPException(status_code=401, detail="unauthorized")


def _route_site_and_legacy_token(app, purpose: ServicePurpose) -> tuple[str, str | None]:
    chat = getattr(app.state, "raven_chat_settings", None)
    site = getattr(chat, "site", None)
    if not isinstance(site, str) or not site:
        raise ServiceAuthConfigurationError("chat site is not configured")
    if purpose is ServicePurpose.ADMIN:
        admin = getattr(app.state, "raven_analytics_admin_settings", None)
        return site, getattr(admin, "token", None)
    return site, getattr(chat, "service_token", None)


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
