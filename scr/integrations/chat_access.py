"""Canonical chat ownership resolution for local and trusted Raven callers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException, Request

from scr.DB.crud.dev_session import DevSessionOwner
from scr.DB.validation import validate_access_user_id, validate_uuid
from scr.stores.access.backend_client import StudentAccessContext
from scr.integrations.service_auth import require_claims, require_service_request
from scr.shared.service_auth import ServicePurpose


_OWNER_HEADER = "X-Chat-Owner"
_CHANNEL_HEADER = "X-Raven-Channel"


@dataclass(frozen=True)
class ResolvedChatAccess:
    """A route-safe chat principal and the existing short-session factory."""

    chat_id: UUID
    owner: StudentAccessContext | DevSessionOwner
    owner_kind: Literal["raven", "local"]
    site: str | None
    channel_id: str | None
    session_factory: Any
    cursor_secret: bytes

    @property
    def owner_key(self) -> str:
        return self.owner.user_id if isinstance(self.owner, StudentAccessContext) else self.owner.digest


async def resolve_chat_access(request: Request, chat_id: UUID, *, state_changing: bool) -> ResolvedChatAccess:
    """Resolve exactly one authority path; S2S intent can never fall back to a cookie."""

    validate_uuid(chat_id, "chat_id")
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
    return _resolve_local_access(request, chat_id=chat_id, state_changing=state_changing)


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
    principal = await require_service_request(
        request,
        purpose=ServicePurpose.CHAT_METADATA,
        expected_site=site,
        legacy_token=expected if isinstance(expected, str) else None,
        require_owner_channel=True,
    )
    owner_value, channel = principal.owner_user_id, principal.channel_id
    if not isinstance(owner_value, str) or not isinstance(channel, str):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        owner = StudentAccessContext(
            user_id=validate_access_user_id(owner_value), role="student", course_offering_ids=()
        )
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
    if not channel or len(channel) > 255:
        raise HTTPException(status_code=401, detail="unauthorized")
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


def _resolve_local_access(request: Request, *, chat_id: UUID, state_changing: bool) -> ResolvedChatAccess:
    from scr.integrations.local_dev_chat import COOKIE_NAME, _digest_from_cookie, _loopback_request, _runtime

    settings, _, _, _ = _runtime(request)
    _loopback_request(request, state_changing=state_changing, trusted_docker_peer=settings.trusted_docker_peer)
    digest = _digest_from_cookie(request.cookies.get(COOKIE_NAME), settings.cookie_key)
    session_factory = getattr(request.app.state, "local_dev_analytics_session_factory", None)
    if not callable(session_factory):
        raise HTTPException(status_code=404, detail="not_found")
    return ResolvedChatAccess(
        chat_id=chat_id,
        owner=DevSessionOwner(digest),
        owner_kind="local",
        site=None,
        channel_id=None,
        session_factory=session_factory,
        cursor_secret=settings.cookie_key.encode("utf-8"),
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
