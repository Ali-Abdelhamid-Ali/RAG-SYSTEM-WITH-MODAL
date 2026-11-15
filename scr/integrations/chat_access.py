"""Canonical chat ownership resolution: the trusted bridge, or the student's own token.

Two authorities, chosen once at startup by ``CHAT_API_AUTH_MODE``
(``ChatApiAuthSettings``, review-fix-a 2026-11-01); never both at once:

* ``service_signature`` (the default) -- the RFC 9421 S2S signature of the
  deleted Raven bridge, with the owner and channel as signed claims
  (``SignedServiceAuthMiddleware``).  Only a ``RAVEN_INTEGRATION_MODE=
  legacy_bridge`` deployment has a signer, so in ``rest`` mode these routes
  are reachable by no one; the default is kept so the published API and its
  OpenAPI document do not change.
* ``frappe_bearer`` -- ``Authorization: Bearer <Frappe OAuth token>``, the
  mobile API's check (``frappe.auth.get_logged_user`` with the sha256-keyed
  cache, ``assistant_mobile/auth.py``).  Identity comes from the token only:
  every owner/channel/signature header is refused.  ``ChatBearerGateMiddleware``
  checks the token before a body byte is read; the channel of ``chat_id`` is
  then found among the channels this student already asked in, in our own
  ledger (``ChatBearerAuthenticator.channel_for_chat``), and the native read
  facade proves the student's membership with Raven again on every read.
  Requires ``RAVEN_INTEGRATION_MODE=rest``.  The signed gate does not
  intercept ``/v1/chats*`` in this mode.

The rest of this docstring describes the ``service_signature`` mode.

The loopback local-anonymous cookie authority that used to be the second
resolution path was retired with the legacy (non-native) persistence mode: it
could only read the ``chats``/``messages`` projection, which no longer exists
at any reachable Alembic revision.

In both composed apps (``scr.main`` and the standalone chat app) a request
with no bridge credential never reaches this module: ``SignedServiceAuthMiddleware``
intercepts every ``/v1/chats*`` path and refuses it 401 ``unauthorized``
before a body byte is read.  The 404 ``not_found`` below is reachable only
when a chat router is mounted without that middleware (router-level tests);
it is a fail-closed backstop, not the deployed answer.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, get_args, runtime_checkable
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from scr.DB.validation import validate_access_user_id, validate_raven_identifier, validate_uuid
from scr.stores.access import StudentAccessContext
from scr.integrations.service_auth import (
    CHAT_BEARER_AUTH_STATE,
    error_code_for_status,
    error_envelope,
    require_claims,
    require_service_request,
)
from scr.shared.bearer_token import BearerTokenMalformed, bearer_token
from scr.shared.client_ip import client_ip
from scr.shared.service_auth import ServicePurpose

__all__ = [
    "CHAT_API_AUTH_MODES",
    "CHAT_BEARER_AUTHENTICATOR_STATE",
    "ChatApiAuthMode",
    "ChatApiAuthSettings",
    "ChatBearerAuthenticator",
    "ChatBearerDenied",
    "ChatBearerGateMiddleware",
    "ChatBearerThrottled",
    "ChatBearerUnavailable",
    "ResolvedChatAccess",
    "resolve_chat_access",
]

#: Who authenticates ``/v1/chats*`` (module docstring).
ChatApiAuthMode = Literal["service_signature", "frappe_bearer"]
CHAT_API_AUTH_MODES: tuple[str, ...] = get_args(ChatApiAuthMode)
#: ``app.state`` attribute of the installed ``ChatBearerAuthenticator``.
CHAT_BEARER_AUTHENTICATOR_STATE = "chat_bearer_authenticator"
#: ``scope["state"]`` key of the owner the gate proved from the token.
_BEARER_OWNER_STATE = "chat_bearer_owner"
_CHAT_PREFIX = "/v1/chats"
_MIN_CURSOR_SECRET_BYTES = 32
#: Headers that carry an identity claim or a signature: never with a bearer token.
_CLAIM_HEADERS = frozenset({
    "signature", "signature-input", "content-digest", "x-chat-owner", "x-raven-channel", "x-raven-owner",
    "x-raven-site", "x-raven-purpose",
})
_ENV_MODE = "CHAT_API_AUTH_MODE"
_ENV_CACHE = "CHAT_API_BEARER_TOKEN_CACHE_SECONDS"
_ENV_CHANNELS = "CHAT_API_BEARER_MAX_CHANNELS"


@dataclass(frozen=True, slots=True)
class ChatApiAuthSettings:
    """``CHAT_API_AUTH_MODE`` and the bearer mode's bounds; read once by ``create_app``.

    ``token_cache_seconds`` (``CHAT_API_BEARER_TOKEN_CACHE_SECONDS``, 0..3600,
    default 300) caches a positive token check under the token's SHA-256,
    never past the token's ``exp``; the rest of the check's bounds (allowed
    OAuth clients, negative cache, failed-check budget, client-address
    header) are the mobile API's (``assistant_mobile/settings.py``);
    ``max_channels`` (``CHAT_API_BEARER_MAX_CHANNELS``, 1..10000, default 200)
    bounds the ledger read that finds the channel of a ``chat_id``.
    """

    mode: ChatApiAuthMode = "service_signature"
    token_cache_seconds: int = 300
    max_channels: int = 200

    def __post_init__(self) -> None:
        if self.mode not in CHAT_API_AUTH_MODES:
            raise RuntimeError(f"{_ENV_MODE} must be one of {', '.join(CHAT_API_AUTH_MODES)}")
        for name, value, low, high in (
            (_ENV_CACHE, self.token_cache_seconds, 0, 3600), (_ENV_CHANNELS, self.max_channels, 1, 10_000)
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise RuntimeError(f"{name} must be an integer between {low} and {high}")

    @property
    def bearer(self) -> bool:
        return self.mode == "frappe_bearer"

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "ChatApiAuthSettings":
        env = os.environ if environ is None else environ
        mode = (env.get(_ENV_MODE) or "").strip() or "service_signature"
        return cls(
            mode=mode,  # type: ignore[arg-type]
            token_cache_seconds=_integer(env, _ENV_CACHE, 300),
            max_channels=_integer(env, _ENV_CHANNELS, 200),
        )


def _integer(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    if not raw.isascii() or not raw.isdigit():
        raise RuntimeError(f"{name} must be a whole number")
    return int(raw)


class ChatBearerDenied(RuntimeError):
    """The token proves no user (401)."""


class ChatBearerUnavailable(RuntimeError):
    """The identity source could not be asked now (503, retry later)."""


class ChatBearerThrottled(RuntimeError):
    """The client address failed too many token checks this minute (429)."""


@runtime_checkable
class ChatBearerAuthenticator(Protocol):
    """The bearer mode's port; implemented by the composition root (``chat_bearer_composition.py``).

    ``client_ip_header`` is the trusted proxy header that names the client
    address (empty: the socket peer), for the failed-check budget.
    """

    client_ip_header: str

    async def owner_for_token(self, token: str, *, client_ip: str) -> str:
        """The user the token belongs to; ``ChatBearerDenied`` / ``ChatBearerUnavailable`` / ``ChatBearerThrottled``."""
        ...

    async def channel_for_chat(
        self, *, owner_user_id: str, site: str, chat_id: UUID, chat_id_for_channel: Callable[[str], UUID]
    ) -> str | None:
        """The student's own channel whose stable chat id is ``chat_id``, or ``None``."""
        ...


def _bearer_mode(app: Any) -> bool:
    return getattr(getattr(app, "state", None), CHAT_BEARER_AUTH_STATE, False) is True


def _is_chat_path(path: str) -> bool:
    return path == _CHAT_PREFIX or path.startswith(_CHAT_PREFIX + "/")


def _refusal(scope: Any, status_code: int, detail: str) -> JSONResponse:
    request_id = scope.get("state", {}).get("request_id") if isinstance(scope.get("state"), dict) else None
    headers = {"Retry-After": "1"} if status_code == 503 else {"Retry-After": "60"} if status_code == 429 else None
    return JSONResponse(
        status_code=status_code,
        content=error_envelope(error=error_code_for_status(status_code), detail=detail, request_id=request_id),
        headers=headers,
    )


class ChatBearerGateMiddleware:
    """``frappe_bearer`` mode: prove the token before FastAPI reads a ``/v1/chats*`` body.

    A no-op in ``service_signature`` mode and for every other path.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not _is_chat_path(scope.get("path", "")) or not _bearer_mode(scope.get("app")):
            await self.app(scope, receive, send)
            return
        headers: dict[str, list[str]] = {}
        for raw_name, raw_value in scope.get("headers", []):
            headers.setdefault(raw_name.decode("latin-1").lower(), []).append(raw_value.decode("latin-1"))
        refusal: tuple[int, str] | None = None
        if any(name in _CLAIM_HEADERS for name in headers) or len(headers.get("authorization", [])) != 1:
            refusal = (401, "unauthorized")
        else:
            try:
                token = bearer_token(headers["authorization"][0])
            except BearerTokenMalformed:
                refusal = (401, "unauthorized")
        authenticator = getattr(scope["app"].state, CHAT_BEARER_AUTHENTICATOR_STATE, None)
        if refusal is None and not isinstance(authenticator, ChatBearerAuthenticator):
            refusal = (503, "chat_not_configured")
        if refusal is None:
            peer = scope.get("client")
            address = client_ip(
                authenticator.client_ip_header,  # type: ignore[union-attr]
                lambda name: (headers.get(name.lower()) or [None])[-1],
                peer[0] if isinstance(peer, (tuple, list)) and peer else None,
                # Capacity plan 2026-11-09: optional, so an older adapter keeps one hop.
                trusted_hops=getattr(authenticator, "client_ip_trusted_hops", 1),
            )
            try:
                from scr.integrations.retirement_http_barrier import retirement_http_enabled
                if retirement_http_enabled(scope):
                    principal_fn = getattr(authenticator, "principal_for_token", None)
                    if not callable(principal_fn):
                        raise ChatBearerUnavailable("identity epoch unavailable")
                    principal = await principal_fn(token, client_ip=address)
                    from scr.integrations.retirement_http_barrier import acquire_http_identity, HttpIdentityUnavailable
                    try:
                        await acquire_http_identity(scope, owner=principal.sub, epoch=principal.identity_epoch)
                    except HttpIdentityUnavailable as error:
                        raise ChatBearerUnavailable("identity admission unavailable") from error
                    owner = principal.sub
                else:
                    owner = await authenticator.owner_for_token(token, client_ip=address)
            except ChatBearerDenied:
                refusal = (401, "unauthorized")
            except ChatBearerThrottled:
                refusal = (429, "too_many_failed_attempts")
            except ChatBearerUnavailable:
                refusal = (503, "identity_unavailable")
        if refusal is not None:
            await _refusal(scope, *refusal)(scope, receive, send)
            return
        scope.setdefault("state", {})[_BEARER_OWNER_STATE] = owner
        await self.app(scope, receive, send)


_OWNER_HEADER = "X-Chat-Owner"
_CHANNEL_HEADER = "X-Raven-Channel"


@dataclass(frozen=True)
class ResolvedChatAccess:
    """A route-safe chat principal and the existing short-session factory."""

    chat_id: UUID
    owner: StudentAccessContext
    owner_kind: Literal["raven"]
    site: str | None
    channel_id: str | None
    session_factory: Any
    cursor_secret: bytes

    @property
    def owner_key(self) -> str:
        return self.owner.user_id


async def resolve_chat_access(request: Request, chat_id: UUID, *, state_changing: bool) -> ResolvedChatAccess:
    """Resolve the bridge authority; there is no other path to fall back to.

    ``state_changing`` is kept in the signature every route already passes; it
    governed only the retired local cookie's Origin check.
    """

    validate_uuid(chat_id, "chat_id")
    if _bearer_mode(request.app):
        return await _resolve_bearer_access(request, chat_id=chat_id)
    authorization = request.headers.get("authorization")
    owner_header = request.headers.get(_OWNER_HEADER)
    channel_header = request.headers.get(_CHANNEL_HEADER)
    signed_principal = getattr(request.state, "raven_service_auth_principal", None)
    if authorization is not None or signed_principal is not None:
        return await _resolve_raven_access(
            request, chat_id=chat_id, authorization=authorization,
            owner_header=owner_header, channel_header=channel_header,
        )
    if owner_header is not None or channel_header is not None:
        # Owner/channel assertions belong solely to the authenticated bridge.
        raise HTTPException(status_code=401, detail="unauthorized")
    # No bridge credential and no other authority: the same 404 the retired
    # local resolver gave whenever the local runtime was not mounted, which
    # was every signed and every deployed runtime.
    raise HTTPException(status_code=404, detail="not_found")


async def _resolve_raven_access(
    request: Request,
    *,
    chat_id: UUID,
    authorization: str | None,
    owner_header: str | None,
    channel_header: str | None,
) -> ResolvedChatAccess:
    settings, adapter, session_factory = _raven_runtime(request)
    expected = getattr(settings, "service_token", None)
    site = getattr(adapter, "site", None)
    if not isinstance(site, str) or not site:
        raise HTTPException(status_code=503, detail="chat_not_configured")
    # Signed service claims are canonical ASCII on the wire and decoded only
    # by the shared verifier. Never treat browser-provided headers as identity.
    verified=getattr(request.state,'raven_service_auth_principal',None)
    native_feedback=bool(request.method=='PATCH'and request.url.path.endswith('/feedback')and getattr(verified,'purpose',None)is ServicePurpose.NATIVE_FEEDBACK)
    principal = await require_service_request(
        request,
        purpose=ServicePurpose.NATIVE_FEEDBACK if native_feedback else ServicePurpose.CHAT_METADATA,
        expected_site=site,
        legacy_token=expected if isinstance(expected, str) else None,
        require_owner_channel=True,
    )
    owner_value, channel = principal.owner_user_id, principal.channel_id
    if not isinstance(owner_value, str) or not isinstance(channel, str):
        raise HTTPException(status_code=401, detail="unauthorized")
    from scr.integrations.frappe_rest.composition import raven_integration_for
    from scr.integrations.frappe_rest.job_identity_epoch import job_identity_epoch
    from scr.integrations.retirement_http_barrier import acquire_http_identity, HttpIdentityUnavailable
    from starlette.concurrency import run_in_threadpool
    from scr.integrations.retirement_http_barrier import retirement_http_enabled
    if retirement_http_enabled(request.scope):
        try:
            client = raven_integration_for(request.app).admission_identity_client()
            epoch = await run_in_threadpool(job_identity_epoch, client, owner_value)
            await acquire_http_identity(request.scope, owner=owner_value, epoch=epoch)
        except Exception as error:
            raise HTTPException(status_code=503, detail="identity_unavailable") from error
    try:
        owner = StudentAccessContext(
            user_id=validate_access_user_id(owner_value), role="student", course_offering_ids=(),
            identity_epoch=getattr(request.state, "retirement_identity_epoch", None),
        )
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
    try:
        # The rule the native provenance and state rows apply, so a signed
        # channel claim they would refuse is refused here as a bad claim,
        # never raised behind the route as a 500.
        validate_raven_identifier(channel, "channel_id")
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
    try:
        mapped_chat_id = adapter.chat_id_for_channel(channel)
    except Exception as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
    if mapped_chat_id != chat_id:
        raise HTTPException(status_code=404, detail="not_found")
    return ResolvedChatAccess(
        chat_id=chat_id,
        owner=owner,
        owner_kind="raven",
        site=site,
        channel_id=channel,
        session_factory=session_factory,
        cursor_secret=_raven_cursor_secret(request, settings, expected),
    )


async def _resolve_bearer_access(request: Request, *, chat_id: UUID) -> ResolvedChatAccess:
    """``frappe_bearer``: the owner the gate proved; the channel from the owner's own ledger."""

    owner_value = getattr(request.state, _BEARER_OWNER_STATE, None)
    if not isinstance(owner_value, str) or not owner_value:
        # Only reachable when a router is mounted without the gate.
        raise HTTPException(status_code=401, detail="unauthorized")
    settings, adapter, session_factory = _raven_runtime(request)
    site = getattr(adapter, "site", None)
    authenticator = getattr(request.app.state, CHAT_BEARER_AUTHENTICATOR_STATE, None)
    if not isinstance(site, str) or not site or not isinstance(authenticator, ChatBearerAuthenticator):
        raise HTTPException(status_code=503, detail="chat_not_configured")
    try:
        owner = StudentAccessContext(
            user_id=validate_access_user_id(owner_value), role="student", course_offering_ids=(),
            identity_epoch=getattr(request.state, "retirement_identity_epoch", None),
        )
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
    try:
        channel = await authenticator.channel_for_chat(
            owner_user_id=owner.user_id, site=site, chat_id=chat_id, chat_id_for_channel=adapter.chat_id_for_channel,
        )
    except ChatBearerUnavailable as exc:
        raise HTTPException(status_code=503, detail="identity_unavailable", headers={"Retry-After": "1"}) from exc
    if channel is None:
        raise HTTPException(status_code=404, detail="not_found")
    try:
        validate_raven_identifier(channel, "channel_id")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    secret = getattr(settings, "cursor_secret", None)
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < _MIN_CURSOR_SECRET_BYTES:
        raise HTTPException(status_code=503, detail="cursor_secret_not_configured")
    return ResolvedChatAccess(
        chat_id=chat_id,
        owner=owner,
        owner_kind="raven",
        site=site,
        channel_id=channel,
        session_factory=session_factory,
        cursor_secret=secret.encode("utf-8"),
    )


def _raven_runtime(request: Request) -> tuple[Any, Any, Any]:
    settings = getattr(request.app.state, "raven_chat_settings", None)
    service = getattr(request.app.state, "chat_service", None)
    adapter = getattr(service, "_adapter", None)
    session_factory = getattr(request.app.state, "raven_chat_session_factory", None)
    if settings is None or adapter is None or not callable(session_factory):
        raise HTTPException(status_code=503, detail="chat_not_configured")
    return settings, adapter, session_factory


def _raven_cursor_secret(request: Request, settings: Any, legacy_token: object) -> bytes:
    """Use a dedicated stable cursor secret in signed mode.

    Cursor MACs must survive S2S key rotation, so they cannot derive from an
    active request-signing key. Legacy development keeps its existing bridge
    token only under the explicit development auth mode.
    """

    auth = getattr(request.app.state, "raven_service_auth_settings", None)
    if getattr(auth, "mode", None) == "signed":
        value = getattr(settings, "cursor_secret", None)
        if not isinstance(value, str) or len(value.encode("utf-8")) < 32:
            raise HTTPException(status_code=503, detail="cursor_secret_not_configured")
        return value.encode("utf-8")
    if not isinstance(legacy_token, str) or len(legacy_token) < 32:
        raise HTTPException(status_code=503, detail="cursor_secret_not_configured")
    return legacy_token.encode("utf-8")
