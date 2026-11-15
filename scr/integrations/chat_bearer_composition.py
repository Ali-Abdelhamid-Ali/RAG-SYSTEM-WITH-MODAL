"""Composition root of the chat routes' bearer mode (review-fix-a, 2026-11-01).

``CHAT_API_AUTH_MODE=frappe_bearer`` (``chat_access.ChatApiAuthSettings``)
authenticates ``/v1/chats*`` with the student's own Frappe OAuth token.  The
port is ``chat_access.ChatBearerAuthenticator`` (``conversation``); this
module implements it from two other slices, so it sits in the composition
root:

* the token -> ``BearerIdentityVerifier`` (``assistant_mobile/auth.py``,
  ``raven``): introspection + ``frappe.auth.get_logged_user`` with the
  SHA-256-keyed caches and the failed-check budget, exactly the mobile API's
  check (its bounds from ``AssistantMobileSettings``; only the positive
  cache window is ``CHAT_API_BEARER_TOKEN_CACHE_SECONDS``).  Its principal
  carries ``channel="web"``;
* ``chat_id`` -> channel: the channels this student already asked a question
  in, read from ``rag_chat_jobs`` (``answering``), each mapped by the
  conversation adapter's own ``chat_id_for_channel``.  A channel enters the
  ledger only after the inbox proved it is the student's DM with the
  assistant, and the native read facade proves the membership with Raven
  again on every read; a mobile conversation is never a chat.

``install_chat_bearer_authenticator`` runs in the lifespan; it refuses to
start unless ``RAVEN_INTEGRATION_MODE=rest``.
"""

from __future__ import annotations

import os

from collections.abc import Callable
from typing import Any
from uuid import UUID

import anyio
from sqlalchemy import select

from scr.DB.models.rag_chat_job import RagChatJob
from scr.integrations.assistant_mobile.auth import (
    BearerIdentityVerifier,
    BearerVerificationPolicy,
    MobileAuthDenied,
    MobileAuthThrottled,
    MobileAuthUnavailable,
)
from scr.integrations.assistant_mobile.shared_auth_state import SharedAuthStateSettings, bearer_auth_state
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.chat_access import (
    CHAT_BEARER_AUTHENTICATOR_STATE,
    ChatApiAuthSettings,
    ChatBearerDenied,
    ChatBearerThrottled,
    ChatBearerUnavailable,
)
from scr.integrations.frappe_rest.composition import raven_integration_for
from scr.shared.mobile_channel import is_mobile_channel

__all__ = ["FrappeBearerChatAuthenticator", "chat_bearer_verifier", "install_chat_bearer_authenticator"]


class FrappeBearerChatAuthenticator:
    """``ChatBearerAuthenticator`` over the Frappe token check and our job ledger."""

    def __init__(
        self,
        verifier: BearerIdentityVerifier,
        session_factory: Callable[[], Any],
        *,
        max_channels: int,
        client_ip_header: str = "",
        client_ip_trusted_hops: int = 1,
        require_epoch: bool = False,
    ) -> None:
        self._verifier = verifier
        self._require_epoch = require_epoch
        self._session_factory = session_factory
        self._max_channels = max_channels
        self.client_ip_header = client_ip_header
        self.client_ip_trusted_hops = client_ip_trusted_hops

    async def principal_for_token(self, token: str, *, client_ip: str):
        try:
            principal = await anyio.to_thread.run_sync(lambda: self._verifier.verify(token, client_ip=client_ip, require_epoch=True)
                if self._require_epoch else self._verifier.verify(token, client_ip=client_ip))
        except MobileAuthDenied:
            raise ChatBearerDenied("the bearer token was refused") from None
        except MobileAuthThrottled:
            raise ChatBearerThrottled("too many failed bearer checks") from None
        except MobileAuthUnavailable:
            raise ChatBearerUnavailable("the identity source is unavailable") from None
        return principal

    async def owner_for_token(self, token: str, *, client_ip: str) -> str:
        return (await self.principal_for_token(token, client_ip=client_ip)).sub

    async def channel_for_chat(
        self, *, owner_user_id: str, site: str, chat_id: UUID, chat_id_for_channel: Callable[[str], UUID]
    ) -> str | None:
        channels = await anyio.to_thread.run_sync(lambda: self._channels(owner_user_id, site))
        for channel in channels:
            if not is_mobile_channel(channel) and chat_id_for_channel(channel) == chat_id:
                return channel
        return None

    def _channels(self, owner_user_id: str, site: str) -> list[str]:
        try:
            with self._session_factory() as session:
                rows = session.execute(
                    select(RagChatJob.owner_user_id, RagChatJob.channel_id).where(
                        RagChatJob.owner_user_id == owner_user_id,
                        RagChatJob.site == site,
                        RagChatJob.chat_id.is_(None),
                    ).group_by(RagChatJob.owner_user_id, RagChatJob.channel_id).limit(self._max_channels)
                ).all()
        except Exception as error:  # noqa: BLE001 - any database failure is an outage, never a grant
            raise ChatBearerUnavailable("the conversation ledger is unavailable") from error
        # ``utf8mb4_unicode_ci`` compares with PAD SPACE: the owner must match in Python too.
        return sorted({row.channel_id for row in rows if row.owner_user_id == owner_user_id})


def chat_bearer_verifier(
    client: Any, settings: ChatApiAuthSettings, mobile: AssistantMobileSettings, *, redis_url: str = "",
    auth_state: SharedAuthStateSettings | None = None,
    positive_cache_guard=None, identity_epoch_resolver=None,
) -> BearerIdentityVerifier:
    """The chat routes' token check: the mobile bounds with the chat cache window (state as B3)."""

    state = bearer_auth_state(
        auth_state if auth_state is not None else SharedAuthStateSettings.from_environment(os.environ),
        channel="web", per_minute=mobile.failed_auth_per_minute, redis_url=redis_url,
    )
    return BearerIdentityVerifier(
        client,
        policy=BearerVerificationPolicy(
            allowed_client_ids=frozenset(mobile.allowed_client_ids),
            cache_seconds=settings.token_cache_seconds,
            negative_cache_seconds=mobile.token_negative_cache_seconds,
            channel="web",
        ),
        limiter=state.limiter,
        positive_cache=state.positive,
        negative_cache=state.negative,
        positive_cache_guard=positive_cache_guard,
        identity_epoch_resolver=identity_epoch_resolver,
    )


def install_chat_bearer_authenticator(
    app: Any, settings: ChatApiAuthSettings, *, mobile: AssistantMobileSettings | None = None
) -> None:
    """Lifespan step: the authenticator on ``app.state`` in bearer mode, else ``None``."""

    if not settings.bearer:
        setattr(app.state, CHAT_BEARER_AUTHENTICATOR_STATE, None)
        return
    integration = raven_integration_for(app)
    if integration.mode != "rest":
        raise RuntimeError("CHAT_API_AUTH_MODE=frappe_bearer requires RAVEN_INTEGRATION_MODE=rest")
    session_factory = getattr(app.state, "raven_chat_session_factory", None)
    if not callable(session_factory):
        raise RuntimeError("CHAT_API_AUTH_MODE=frappe_bearer requires the native chat runtime")
    mobile = mobile if mobile is not None else AssistantMobileSettings.from_environment()
    barrier = getattr(app.state, "retirement_http_barrier", None)
    site = getattr(getattr(app.state, "raven_chat_settings", None), "site", None)
    if barrier is not None and (not isinstance(site, str) or not site):
        raise RuntimeError("chat bearer requires a retirement barrier site")
    from scr.integrations.frappe_rest.job_identity_epoch import job_identity_epoch
    client = integration.rest_client()
    admission_client = integration.admission_identity_client() if barrier is not None else None
    setattr(app.state, CHAT_BEARER_AUTHENTICATOR_STATE, FrappeBearerChatAuthenticator(
        chat_bearer_verifier(
            client, settings, mobile,
            redis_url=getattr(getattr(app.state, "raven_chat_settings", None), "redis_url", "") or "",
            positive_cache_guard=None if barrier is None else lambda owner, epoch: barrier.acquire_worker(site=site, owner_user_id=owner, identity_epoch=epoch),
            identity_epoch_resolver=None if admission_client is None else lambda owner: job_identity_epoch(admission_client, owner),
        ),
        session_factory,
        max_channels=settings.max_channels,
        client_ip_header=mobile.client_ip_header,
        client_ip_trusted_hops=mobile.client_ip_trusted_hops,
        require_epoch=barrier is not None,
    ))
