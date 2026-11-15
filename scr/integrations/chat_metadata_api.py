"""Canonical owner-scoped event and feedback endpoints.

The bridge caller resolves through ``chat_access`` before this router opens a
short database transaction.  A browser never supplies an owner or Raven
channel in a request body.  Native Raven writes use only a configured,
server-side source resolver; the legacy Chat/Message UUID arm was retired with
the non-native persistence mode.

The writers are the ``conversation`` slice's own
(``scr/DB/crud/conversation_activity.py``, since 2026-10-11).  Feedback also
needs proof that the reply is a delivered native answer, which ``answering``
owns; the composition root passes that slice's verifier to
``install_chat_metadata_routes``, so this module never imports ``answering``.

Since M8.2 (2026-10-12) a UI event is not stored: ``chat_events`` was a
logging table and was dropped.  The event route still creates the
conversation's ``conversation_state`` row and wakes the model on a committed
``open``; the event itself is reported as the ``metadata_event`` stage event
(``status`` ``recorded``/``deduplicated``), and its replay/rate rules are
kept by the process-local ``NativeConversationEventLedger`` that
``install_chat_metadata_routes`` installs.
"""

from __future__ import annotations

import asyncio
import os
from scr.shared.service_auth import ServicePurpose
from typing import Any, Callable
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request

from scr.DB.crud.conversation_activity import (
    ConversationActivityConflict,
    ConversationActivityNotFound,
    ConversationActivityRateLimited,
    DeliveredAnswerVerifier,
    NativeConversationActivityRepository,
    NativeConversationEventLedger,
)
from scr.DB.schemas.conversation_activity import NativeChatEventCreate, NativeMessageFeedbackUpsert
from scr.integrations.api_contracts import (
    AnalyticsReceipt,
    ApiErrorResponse,
    ChatEventPayload,
    MessageFeedbackPayload,
    NativeSourceFeedbackReceipt,
)
from scr.integrations.chat_access import resolve_chat_access
from scr.integrations.chat_api import document_chat_access_headers
from scr.integrations.chat_resources import configured_native_read_facade
from scr.integrations.raven_native_source import RavenNativeSourceDenied, RavenNativeSourceUnavailable
from scr.observability import SafeStageTimer
from scr.DB.schemas.raven_provenance import RavenConversationRef
from scr.stores.access import StudentAccessContext


router = APIRouter()

_CANONICAL_ERRORS = {
    401: {"model": ApiErrorResponse, "description": "The Raven bridge authority is missing or invalid."},
    404: {"model": ApiErrorResponse, "description": "The chat or message is absent or outside the resolved owner scope."},
    422: {"model": ApiErrorResponse, "description": "Shared-app validation, safe domain, or standalone FastAPI validation envelope."},
    503: {"model": ApiErrorResponse, "description": "The required chat runtime is not configured."},
}
_CANONICAL_SECURITY = [{"RavenServiceSignature": []}]


def _configured_delivered_answers(request: Request) -> Callable[[Any], DeliveredAnswerVerifier]:
    """Return the installed delivered-answer verifier factory, or refuse.

    ``install_chat_metadata_routes`` always installs it; a missing one is a
    composition fault, answered like a missing native reader (503).
    """

    factory = getattr(request.app.state, "chat_metadata_delivered_answers", None)
    if not callable(factory):
        raise RuntimeError("delivered-answer verifier is not configured")
    return factory


def _configured_event_ledger(request: Request) -> NativeConversationEventLedger:
    """Return the installed event ledger, or refuse like a missing reader."""

    ledger = getattr(request.app.state, "chat_metadata_event_ledger", None)
    if not isinstance(ledger, NativeConversationEventLedger):
        raise RuntimeError("native event ledger is not configured")
    return ledger


def _native_conversation_reference(access: Any, facade: Any) -> RavenConversationRef:
    """Resolve bridge channel ownership before a metadata-only native write."""

    if access.owner_kind != "raven" or not isinstance(access.owner, StudentAccessContext) or not access.channel_id:
        raise PermissionError("native Raven metadata requires bridge access")
    conversation = facade.conversation_reference(access=access.owner, channel_id=access.channel_id)
    return RavenConversationRef(
        owner_user_id=conversation.owner_user_id,
        site=conversation.site,
        channel_id=conversation.conversation_channel_id,
    )


@router.post(
    "/v1/chats/{chat_id}/events",
    response_model=AnalyticsReceipt,
    tags=["chat-activity"],
    operation_id="record_chat_event",
    summary="Record one bounded owner-scoped chat UI event",
    responses={
        **_CANONICAL_ERRORS,
        429: {
            "model": ApiErrorResponse,
            "description": "The server event bucket is full; retry after the supplied interval.",
            "headers": {"Retry-After": {"schema": {"type": "string"}, "description": "Seconds before retrying."}},
        },
    },
    openapi_extra={"security": _CANONICAL_SECURITY},
    dependencies=[Depends(document_chat_access_headers)],
)
async def record_chat_event(
    chat_id: UUID,
    payload: ChatEventPayload,
    request: Request,
) -> dict[str, str]:
    access = await resolve_chat_access(request, chat_id, state_changing=True)
    timer = SafeStageTimer.begin("metadata_event", trace_id=getattr(request.state, "request_id", None))
    try:
        native = configured_native_read_facade(request, access=access)
        ledger = _configured_event_ledger(request)
    except RuntimeError as exc:
        timer.fail(exc)
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc

    opened: list[RavenConversationRef] = []
    outcome: list[str] = []

    def write() -> dict[str, str]:
        reference = _native_conversation_reference(access, native)
        event = NativeChatEventCreate(**payload.model_dump())
        admitted = False
        try:
            with access.session_factory() as session:
                with session.begin():
                    status, _ = NativeConversationActivityRepository(session).record_event(
                        reference=reference, payload=event, ledger=ledger, identity_epoch=access.owner.identity_epoch,
                    )
                    admitted = status == "recorded"
        except BaseException:
            # The conversation-state transaction did not commit, so the
            # admission must not count as a replay or against the bucket.
            if admitted:
                ledger.forget(event.event_id)
            raise
        outcome.append(status)
        if status == "recorded" and payload.event_type == "open":
            opened.append(reference)
        return {"status": status}

    try:
        response = await anyio.to_thread.run_sync(write)
    except asyncio.CancelledError:
        timer.end(outcome="cancelled")
        raise
    except RavenNativeSourceUnavailable as exc:
        timer.fail(exc)
        raise HTTPException(
            status_code=503,
            detail="native_source_unavailable",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except (PermissionError, RavenNativeSourceDenied) as exc:
        timer.fail(exc)
        raise HTTPException(status_code=404, detail="not_found") from exc
    except Exception as exc:
        timer.fail(exc)
        if isinstance(exc, ConversationActivityRateLimited):
            raise HTTPException(status_code=429, detail="event_rate_limited", headers={"Retry-After": "15"}) from exc
        if isinstance(exc, ConversationActivityConflict):
            raise HTTPException(status_code=409, detail="native_event_conflict") from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=422, detail="invalid_event") from exc
        raise
    timer.end(**({"status": outcome[0]} if outcome else {}))
    if opened:
        _notify_conversation_opened(request, opened[0])
    return response


def _notify_conversation_opened(request: Request, reference: RavenConversationRef) -> None:
    """Hand a committed chat ``open`` to the composition root's hook, if any.

    The hook is the model wake-on-open (first-question fixes, 2026-10-11):
    it receives only the owner/site/channel identifiers the event already
    committed, never a body, title or message.  It is installed by the
    composition root, so this slice imports nothing for it, and it can never
    change this route's response: it must not block, and any error is
    swallowed here.
    """

    hook = getattr(request.app.state, "chat_conversation_opened", None)
    if not callable(hook):
        return
    try:
        hook(owner_user_id=reference.owner_user_id, site=reference.site, channel_id=reference.channel_id)
    except Exception:  # noqa: BLE001 - a wake is best-effort and never a route failure
        return


@router.patch(
    "/v1/chats/{chat_id}/messages/{message_id}/feedback",
    response_model=NativeSourceFeedbackReceipt | AnalyticsReceipt,
    tags=["chat-feedback"],
    operation_id="set_chat_message_feedback",
    summary="Set or clear owner-scoped assistant feedback",
    responses=_CANONICAL_ERRORS,
    openapi_extra={"security": _CANONICAL_SECURITY},
    dependencies=[Depends(document_chat_access_headers)],
)
async def set_chat_message_feedback(
    chat_id: UUID,
    message_id: str,
    payload: MessageFeedbackPayload,
    request: Request,
) -> dict[str, str]:
    principal=getattr(request.state,'raven_service_auth_principal',None)
    native=payload.native_source_revision is not None
    if native:
        key_id=os.getenv('RAVEN_NATIVE_FEEDBACK_KEY_ID','')
        if not key_id or getattr(principal,'purpose',None)is not ServicePurpose.NATIVE_FEEDBACK or getattr(principal,'key_id',None)!=key_id:
            raise HTTPException(status_code=403,detail='native_feedback_authority_required')
    elif getattr(principal,'purpose',None)is ServicePurpose.NATIVE_FEEDBACK:
        raise HTTPException(status_code=422,detail='native_feedback_revision_required')
    access = await resolve_chat_access(request, chat_id, state_changing=True)
    timer = SafeStageTimer.begin("metadata_feedback", trace_id=getattr(request.state, "request_id", None))
    try:
        native = configured_native_read_facade(request, access=access)
        delivered_answers = _configured_delivered_answers(request)
    except RuntimeError as exc:
        timer.fail(exc)
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc

    def write() -> dict | None:
        if access.owner_kind != "raven" or not isinstance(access.owner, StudentAccessContext) or not access.channel_id:
            raise PermissionError("native Raven feedback requires bridge access")
        source = native.resolve_message(
            access=access.owner,
            channel_id=access.channel_id,
            message_id=message_id,
            expected_role="assistant",
        )
        with access.session_factory() as session:
            with session.begin():
                return NativeConversationActivityRepository(session).set_feedback(
                    source=source,
                    payload=NativeMessageFeedbackUpsert(**payload.model_dump()),
                    delivered_answers=delivered_answers(session),
                )

    try:
        result=await anyio.to_thread.run_sync(write)
    except asyncio.CancelledError:
        timer.end(outcome="cancelled")
        raise
    except RavenNativeSourceUnavailable as exc:
        timer.fail(exc)
        raise HTTPException(
            status_code=503,
            detail="native_source_unavailable",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except (PermissionError, RavenNativeSourceDenied) as exc:
        timer.fail(exc)
        raise HTTPException(status_code=404, detail="not_found") from exc
    except Exception as exc:
        timer.fail(exc)
        if isinstance(exc, (ConversationActivityNotFound,)):
            raise HTTPException(status_code=404, detail="not_found") from exc
        if isinstance(exc, ConversationActivityConflict):
            raise HTTPException(status_code=409, detail="native_feedback_conflict") from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=422, detail="invalid_feedback") from exc
        raise
    timer.end()
    return result if payload.native_source_revision is not None else {"status":"updated"}


def install_chat_metadata_routes(
    app: Any, *, delivered_answers: Callable[[Any], DeliveredAnswerVerifier]
) -> None:
    """Mount the event and feedback routes.

    ``delivered_answers`` builds, for one database session, the verifier the
    feedback writer needs; the composition root passes ``answering``'s
    ``AnswerReadModel``.  It also installs the process-local UI event
    ledger.
    """

    app.state.chat_metadata_delivered_answers = delivered_answers
    # One process-local event ledger per app (M8.2): the replay and rate
    # rules the dropped ``chat_events`` unique keys used to enforce.
    app.state.chat_metadata_event_ledger = NativeConversationEventLedger()
    app.include_router(router)
