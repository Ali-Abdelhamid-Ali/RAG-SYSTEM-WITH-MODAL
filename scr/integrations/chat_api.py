"""Canonical non-RAG chat resources for local and Raven bridge callers."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request

from scr.integrations.api_contracts import (
    ApiErrorResponse,
    ChatHeaderResponse,
    ChatMessagePageResponse,
    ChatTitlePatch,
)
from scr.integrations.chat_access import resolve_chat_access
from scr.integrations.chat_resources import (
    _encode_native_cursor,
    _rfc3339,
    configured_native_read_facade,
    get_chat_resource_service,
    get_native_chat_resource_service,
)
from scr.integrations.raven_native_source import RavenNativeSourceDenied


router = APIRouter()

_COMMON_ERRORS = {
    401: {"model": ApiErrorResponse, "description": "The local session or Raven bridge credentials are invalid."},
    403: {"model": ApiErrorResponse, "description": "The local Origin validation failed."},
    404: {"model": ApiErrorResponse, "description": "The requested chat is unavailable to this caller."},
    422: {"model": ApiErrorResponse, "description": "The path, cursor, or request body is invalid."},
    503: {"model": ApiErrorResponse, "description": "The chat service is not configured."},
}
_CHAT_SECURITY = {"security": [{"RavenServiceSignature": []}, {"LocalAnonymousCookie": []}]}


def document_chat_access_headers(
    _: Annotated[
        str | None,
        Header(
            alias="X-Chat-Owner",
            description="Required only with the signed Raven service envelope. Do not send it for a local cookie session.",
        ),
    ] = None,
    __: Annotated[
        str | None,
        Header(
            alias="X-Raven-Channel",
            description="Required only with the signed Raven service envelope. Do not send it for a local cookie session.",
        ),
    ] = None,
) -> None:
    """Expose conditional S2S headers in OpenAPI; the resolver reads Request."""


@router.get(
    "/v1/chats/{chat_id}",
    response_model=ChatHeaderResponse,
    tags=["chats"],
    operation_id="get_chat_header",
    summary="Get a chat header",
    dependencies=[Depends(document_chat_access_headers)],
    responses=_COMMON_ERRORS,
    openapi_extra=_CHAT_SECURITY,
)
async def get_chat_header(chat_id: UUID, request: Request) -> ChatHeaderResponse:
    access = await resolve_chat_access(request, chat_id, state_changing=False)
    try:
        native = configured_native_read_facade(request, access=access)
        if native is not None:
            header = await get_native_chat_resource_service().get_header(access=access, facade=native)
            return ChatHeaderResponse(
                source="native",
                chat_id=None,
                native_conversation={
                    "site": header.site,
                    "conversation_channel_id": header.conversation_channel_id,
                },
                title=header.title,
                title_source=header.title_source,
                created_at=_rfc3339(header.created_at),
                last_activity_at=_rfc3339(header.last_activity_at),
                last_activity_is_creation_fallback=header.last_activity_is_creation_fallback,
            )
        header = await get_chat_resource_service().get_header(access=access)
        return ChatHeaderResponse(source="legacy", chat_id=header.chat_id, title=header.title, title_source=header.title_source)
    except RavenNativeSourceDenied as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc


@router.patch(
    "/v1/chats/{chat_id}",
    response_model=ChatHeaderResponse,
    tags=["chats"],
    operation_id="rename_chat",
    summary="Set a chat title",
    dependencies=[Depends(document_chat_access_headers)],
    responses=_COMMON_ERRORS,
    openapi_extra=_CHAT_SECURITY,
)
async def rename_chat(chat_id: UUID, payload: ChatTitlePatch, request: Request) -> ChatHeaderResponse:
    access = await resolve_chat_access(request, chat_id, state_changing=True)
    try:
        native = configured_native_read_facade(request, access=access)
        if native is not None:
            header = await get_native_chat_resource_service().rename(
                access=access, facade=native, title=payload.title
            )
            return ChatHeaderResponse(
                source="native",
                chat_id=None,
                native_conversation={
                    "site": header.site,
                    "conversation_channel_id": header.conversation_channel_id,
                },
                title=header.title,
                title_source=header.title_source,
                created_at=_rfc3339(header.created_at),
                last_activity_at=_rfc3339(header.last_activity_at),
                last_activity_is_creation_fallback=header.last_activity_is_creation_fallback,
            )
        header = await get_chat_resource_service().rename(access=access, title=payload.title)
        return ChatHeaderResponse(source="legacy", chat_id=header.chat_id, title=header.title, title_source=header.title_source)
    except RavenNativeSourceDenied as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_title") from exc


@router.get(
    "/v1/chats/{chat_id}/messages",
    response_model=ChatMessagePageResponse,
    tags=["chat-messages"],
    operation_id="list_chat_messages",
    summary="List one chat's messages",
    dependencies=[Depends(document_chat_access_headers)],
    responses=_COMMON_ERRORS,
    openapi_extra=_CHAT_SECURITY,
)
async def list_chat_messages(
    chat_id: UUID,
    request: Request,
    before: Annotated[str | None, Query(max_length=2048)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> ChatMessagePageResponse:
    access = await resolve_chat_access(request, chat_id, state_changing=False)
    try:
        native = configured_native_read_facade(request, access=access)
        if native is not None:
            page = await get_native_chat_resource_service().list_messages(
                access=access, facade=native, before=before, limit=limit
            )
            return ChatMessagePageResponse(
                messages=[
                    {
                        "source": "native",
                        "message_id": None,
                        "native_message": {
                            "site": item.site,
                            "conversation_channel_id": item.conversation_channel_id,
                            "message_channel_id": item.message_channel_id,
                            "message_id": item.message_id,
                        },
                        "role": item.role,
                        "content": item.content,
                        "timestamp": _rfc3339(item.timestamp),
                        "model_used": None,
                        "response_time_ms": None,
                        "feedback": None,
                    }
                    for item in page.messages
                ],
                next_cursor=_encode_native_cursor(page.next_cursor, access=access) if page.next_cursor else None,
                has_more=page.has_more,
            )
        page = await get_chat_resource_service().list_messages(access=access, before=before, limit=limit)
        return ChatMessagePageResponse(
            messages=[
                {
                    "source": "legacy",
                    "message_id": item.message_id,
                    "role": item.role,
                    "content": item.content,
                    "timestamp": item.timestamp,
                    "model_used": item.model_used,
                    "response_time_ms": item.response_time_ms,
                    "feedback": item.feedback,
                }
                for item in page.messages
            ],
            next_cursor=page.next_cursor,
            has_more=page.has_more,
        )
    except RavenNativeSourceDenied as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_cursor") from exc


def install_chat_api_routes(app) -> None:
    app.include_router(router)
