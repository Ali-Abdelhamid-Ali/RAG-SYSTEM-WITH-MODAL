"""``POST /v1/admin/lms-sync/notify``: the bridge says LMS content changed (M13, T13).

The bridge's ``doc_events`` hooks (``raven_chat_bridge/lms_sync_notify.py``)
post one ``LmsSyncNotice`` per changed ``LMS Course``, ``Course Chapter``,
``Course Lesson`` or lesson ``File``, after the university's transaction
commits.  This route authenticates it and hands it to the requester the
composition root installed; it reads nothing from the LMS and indexes nothing.

Who may call it (decision ق-R)
------------------------------
* ``_route_policy`` (``scr/integrations/service_auth.py``) routes
  ``/v1/admin/lms-sync/`` to the ``library-admin`` purpose *before* the
  ``/v1/admin/`` catch-all, with ``require_owner=True`` and
  ``allow_owner_without_channel=True`` and a small body cap
  (``LMS_SYNC_NOTICE_MAX_BYTES``).  So the middleware has already verified the
  signature and the owner-only claim before a body byte reaches FastAPI.
* The claim must be owner-only: a signature that also carries a channel
  claim is 401.
* The owner claim must equal ``RAVEN_LMS_SYNC_PRINCIPAL`` (the bench's
  ``raven_chat_bridge_lms_sync_principal``), compared in constant time.  A
  signed request for any other owner -- a student, a moderator -- is 403.  An
  API without a well-formed principal answers 503 ``lms_sync_not_configured``
  rather than accepting any owner.

What it answers
---------------
* 202 ``{"accepted": true}`` once the requester recorded the notice.  Many
  notices in a row are each accepted; the requester merges them into one
  sync (``scr/stores/library/lms_sync_ports.py``).
* 422 for a body that is not exactly an ``LmsSyncNotice`` (``extra="forbid"``);
  the canonical validation envelope never echoes the input.
* 503 ``lms_sync_unavailable`` when no requester is installed (the runtime
  without the library, or before T12 wires one) or the requester raised.

This module is ``raven`` (the bridge-facing side, beside ``lms_contract`` and
``lms_reader``): it imports only ``raven`` and ``platform``.  It does not
import the library's port; it duck-types ``app.state.lms_sync_requester``.
"""

from __future__ import annotations

import hmac
import logging
import os
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from scr.integrations.api_contracts import ApiErrorResponse
from scr.integrations.lms_contract import LmsSyncNotice, validate_lms_sync_principal
from scr.integrations.service_auth import (
    LMS_SYNC_NOTICE_MAX_BYTES,
    LMS_SYNC_ROUTE_PREFIX,
    require_service_request,
)
from scr.shared.service_auth import ServicePurpose

__all__ = [
    "LMS_SYNC_NOTICE_MAX_BYTES",
    "LMS_SYNC_NOTIFY_PATH",
    "LMS_SYNC_PRINCIPAL_ENV",
    "LMS_SYNC_ROUTE_PREFIX",
    "LmsSyncAccepted",
    "install_lms_sync_routes",
    "lms_sync_router",
]

# Frozen with the bridge (``lms_sync_notify.LMS_SYNC_NOTIFY_PATH``): an
# RFC 9421 signature covers the request target.
LMS_SYNC_NOTIFY_PATH = f"{LMS_SYNC_ROUTE_PREFIX}notify"
LMS_SYNC_PRINCIPAL_ENV = "RAVEN_LMS_SYNC_PRINCIPAL"

logger = logging.getLogger("rag.library.api")

lms_sync_router = APIRouter()


class LmsSyncAccepted(BaseModel):
    """The 202 body: the notice was recorded (WS5: an explicit response model)."""

    model_config = ConfigDict(extra="forbid")

    accepted: Literal[True] = True


async def _require_lms_sync_principal(request: Request) -> str:
    """The verified owner claim, if and only if it is the configured principal.

    A FastAPI dependency, so it runs before the body is validated: an
    unauthorized caller learns nothing about the body schema.
    """

    settings = getattr(request.app.state, "raven_chat_settings", None)
    site = getattr(settings, "site", None)
    if not isinstance(site, str) or not site:
        raise HTTPException(status_code=503, detail="lms_sync_unavailable")
    principal = await require_service_request(
        request,
        purpose=ServicePurpose.LIBRARY_ADMIN,
        expected_site=site,
        legacy_token=getattr(settings, "service_token", None),
        require_owner_channel=False,
        require_owner=True,
        allow_owner_without_channel=True,
    )
    if principal.channel_id is not None:
        # Owner-only (decision ق-R): the bridge never signs a notice for a
        # channel, so a channel-bearing signature is not one of its notices.
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        configured = validate_lms_sync_principal(os.getenv(LMS_SYNC_PRINCIPAL_ENV, "").strip())
    except ValueError as error:
        raise HTTPException(status_code=503, detail="lms_sync_not_configured") from error
    owner = principal.owner_user_id
    if (
        not isinstance(owner, str)
        or not owner.isascii()
        or not hmac.compare_digest(owner.encode("ascii"), configured.encode("ascii"))
    ):
        # The claim is never echoed or logged.
        raise HTTPException(status_code=403, detail="forbidden")
    return configured


@lms_sync_router.post(
    LMS_SYNC_NOTIFY_PATH,
    tags=["admin-lms-sync"],
    operation_id="notify_lms_change",
    summary="Accept one bridge notice that LMS content changed; the sync itself runs later",
    response_model=LmsSyncAccepted,
    status_code=202,
    responses={
        202: {"description": "Recorded; notices are merged into one later sync."},
        403: {"model": ApiErrorResponse, "description": "The owner claim is not the LMS sync principal."},
        503: {
            "model": ApiErrorResponse,
            "description": "No LMS sync requester is installed, or the principal is not configured.",
        },
    },
)
async def notify_lms_change(
    notice: LmsSyncNotice,
    request: Request,
    _principal: str = Depends(_require_lms_sync_principal),
) -> LmsSyncAccepted:
    requester: Any = getattr(request.app.state, "lms_sync_requester", None)
    submit = getattr(requester, "request", None)
    if not callable(submit):
        raise HTTPException(status_code=503, detail="lms_sync_unavailable")
    try:
        await run_in_threadpool(submit, notice)
    except Exception as error:
        logger.warning("lms_sync_notice_refused error_type=%s", type(error).__name__)
        raise HTTPException(status_code=503, detail="lms_sync_unavailable") from error
    return LmsSyncAccepted()


def install_lms_sync_routes(app: Any) -> None:
    """Mount the notice route.  Without a requester on ``app.state`` it answers 503."""

    app.include_router(lms_sync_router)
