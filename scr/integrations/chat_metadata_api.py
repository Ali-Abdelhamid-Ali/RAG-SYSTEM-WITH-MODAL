"""Canonical owner-scoped event and feedback endpoints.

Both supported callers resolve through ``chat_access`` before this router opens a
short database transaction.  A browser never supplies an owner or Raven
channel in a request body.  Native Raven writes use only a configured,
server-side source resolver; they never fall back to legacy Chat/Message UUIDs.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request

from scr.integrations.api_contracts import (
    AnalyticsReceipt,
    ApiErrorResponse,
    ChatEventPayload,
    MessageFeedbackPayload,
)
from scr.integrations.chat_access import resolve_chat_access
from scr.integrations.chat_api import document_chat_access_headers
from scr.integrations.chat_resources import configured_native_read_facade
from scr.integrations.raven_native_source import RavenNativeSourceDenied, RavenNativeSourceUnavailable
from scr.observability import SafeStageTimer
from scr.DB.schemas.raven_provenance import RavenConversationRef
from scr.stores.access.backend_client import StudentAccessContext


router = APIRouter()

_CANONICAL_ERRORS = {
    401: {"model": ApiErrorResponse, "description": "The local cookie or Raven bridge authority is missing or invalid."},
    403: {"model": ApiErrorResponse, "description": "Loopback Origin validation failed."},
    404: {"model": ApiErrorResponse, "description": "The chat or message is absent or outside the resolved owner scope."},
    422: {"model": ApiErrorResponse, "description": "Shared-app validation, safe domain, or standalone FastAPI validation envelope."},
    503: {"model": ApiErrorResponse, "description": "The required chat runtime is not configured."},
}
_CANONICAL_SECURITY = [{"LocalAnonymousCookie": []}, {"RavenServiceSignature": []}]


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
    except RuntimeError as exc:
        timer.fail(exc)
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc

    def write() -> dict[str, str]:
        if native is not None:
            from scr.DB.crud.native_analytics import NativeAnalyticsRepository
            from scr.DB.schemas.native_analytics import NativeChatEventCreate

            reference = _native_conversation_reference(access, native)
            with access.session_factory() as session:
                with session.begin():
                    status, _ = NativeAnalyticsRepository(session).record_event(
                        reference=reference,
                        payload=NativeChatEventCreate(**payload.model_dump()),
                    )
                    return {"status": status}

        from scr.DB.crud.analytics import AnalyticsRepository
        from scr.DB.schemas.analytics import ChatEventCreate

        with access.session_factory() as session:
            with session.begin():
                receipt = AnalyticsRepository(session).record_chat_event(
                    owner=access.owner,
                    payload=ChatEventCreate(chat_id=access.chat_id, **payload.model_dump()),
                )
                return {"status": receipt.status}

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
        from scr.DB.crud.analytics import AnalyticsRateLimited
        from scr.DB.crud.native_analytics import NativeAnalyticsConflict, NativeAnalyticsRateLimited

        if isinstance(exc, (AnalyticsRateLimited, NativeAnalyticsRateLimited)):
            raise HTTPException(status_code=429, detail="event_rate_limited", headers={"Retry-After": "15"}) from exc
        if isinstance(exc, NativeAnalyticsConflict):
            raise HTTPException(status_code=409, detail="native_event_conflict") from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=422, detail="invalid_event") from exc
        raise
    timer.end()
    return response


@router.patch(
    "/v1/chats/{chat_id}/messages/{message_id}/feedback",
    response_model=AnalyticsReceipt,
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
    access = await resolve_chat_access(request, chat_id, state_changing=True)
    timer = SafeStageTimer.begin("metadata_feedback", trace_id=getattr(request.state, "request_id", None))
    try:
        native = configured_native_read_facade(request, access=access)
    except RuntimeError as exc:
        timer.fail(exc)
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc

    def write() -> None:
        if native is not None:
            from scr.DB.crud.native_analytics import NativeAnalyticsRepository
            from scr.DB.schemas.native_analytics import NativeMessageFeedbackUpsert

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
                    NativeAnalyticsRepository(session).set_feedback(
                        source=source,
                        payload=NativeMessageFeedbackUpsert(**payload.model_dump()),
                    )
            return

        try:
            legacy_message_id = UUID(message_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid legacy message id") from exc
        from scr.DB.crud.analytics import AnalyticsRepository
        from scr.DB.schemas.analytics import MessageFeedbackUpsert

        with access.session_factory() as session:
            with session.begin():
                AnalyticsRepository(session).set_message_feedback(
                    owner=access.owner,
                    payload=MessageFeedbackUpsert(
                        chat_id=access.chat_id,
                        message_id=legacy_message_id,
                        **payload.model_dump(),
                    ),
                )

    try:
        await anyio.to_thread.run_sync(write)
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
        from scr.DB.crud.native_analytics import NativeAnalyticsConflict, NativeAnalyticsNotFound

        if isinstance(exc, (NativeAnalyticsNotFound,)):
            raise HTTPException(status_code=404, detail="not_found") from exc
        if isinstance(exc, NativeAnalyticsConflict):
            raise HTTPException(status_code=409, detail="native_feedback_conflict") from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=422, detail="invalid_feedback") from exc
        raise
    timer.end()
    return {"status": "updated"}


def install_chat_metadata_routes(app: Any) -> None:
    app.include_router(router)
