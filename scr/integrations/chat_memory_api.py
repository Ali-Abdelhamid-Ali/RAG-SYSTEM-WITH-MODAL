"""Canonical explicit-memory transport for the Raven bridge.

The request body never identifies an owner or supplies durable fact content.
Source text comes only from the configured server-side native resolver, and
every route is unavailable (503) if that resolver is absent.  The legacy
projection arm and its local-cookie caller were retired with the non-native
persistence mode.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid5

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request

from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.integrations.api_contracts import (
    ApiErrorResponse,
    MemoryFactCreatePayload,
    MemoryFactDeletedResponse,
    MemoryFactExpiryPatch,
    MemoryFactListResponse,
    MemoryFactResponse,
)
from scr.integrations.chat_access import resolve_chat_access
from scr.integrations.chat_api import document_chat_access_headers
from scr.integrations.chat_resources import configured_native_read_facade
from scr.integrations.raven_native_source import RavenNativeSourceDenied, RavenNativeSourceUnavailable
from scr.observability import SafeStageTimer
from scr.stores.access import StudentAccessContext


router = APIRouter()
_MEMORY_NAMESPACE = UUID("3c2aabfe-1f48-5ff2-9b31-5c1dd0a00cd8")
_SECURITY = [{"RavenServiceSignature": []}]
_ERRORS = {
    401: {"model": ApiErrorResponse, "description": "The Raven bridge authority is missing or invalid."},
    404: {"model": ApiErrorResponse, "description": "The chat, source message, or fact is absent or outside the resolved owner scope."},
    422: {"model": ApiErrorResponse, "description": "The source is not an owned user message, or the expiry is invalid."},
    503: {"model": ApiErrorResponse, "description": "The required chat runtime is not configured."},
}


def _native_context(access: Any, facade: Any) -> tuple[StudentAccessContext, str, str]:
    if access.owner_kind != "raven" or not isinstance(access.owner, StudentAccessContext) or not access.channel_id:
        raise PermissionError("native memory requires bridge access")
    conversation = facade.conversation_reference(access=access.owner, channel_id=access.channel_id)
    if (
        conversation.owner_user_id != access.owner.user_id
        or conversation.site != facade.site
        or conversation.conversation_channel_id != access.channel_id
    ):
        raise PermissionError("native memory conversation is not authorized")
    return access.owner, facade.site, access.channel_id


def _native_source_ref(source: Any) -> RavenMessageRef:
    return RavenMessageRef(
        owner_user_id=source.owner_user_id,
        site=source.site,
        channel_id=source.conversation_channel_id,
        message_id=source.message_id,
    )


@router.get(
    "/v1/chats/{chat_id}/memory/facts",
    response_model=MemoryFactListResponse,
    tags=["chat-memory"],
    operation_id="list_chat_memory_facts",
    summary="List active explicitly approved facts for the resolved owner",
    responses=_ERRORS,
    openapi_extra={"security": _SECURITY},
    dependencies=[Depends(document_chat_access_headers)],
)
async def list_facts(chat_id: UUID, request: Request) -> dict[str, list[dict[str, Any]]]:
    access = await resolve_chat_access(request, chat_id, state_changing=False)
    try:
        native = configured_native_read_facade(request, access=access)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc

    def read() -> list[dict[str, Any]]:
        from scr.DB.crud.memory import ChatMemoryRepository

        with access.session_factory() as session:
            owner, site, channel_id = _native_context(access, native)
            facts = ChatMemoryRepository(session).list_active_native_facts(
                access=owner, site=site, channel_id=channel_id, limit=24
            )
            return [_fact_response(fact) for fact in facts]

    try:
        return {"facts": await anyio.to_thread.run_sync(read)}
    except RavenNativeSourceUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="native_source_unavailable",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except (PermissionError, RavenNativeSourceDenied) as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_memory_request") from exc


@router.post(
    "/v1/chats/{chat_id}/memory/facts",
    response_model=MemoryFactResponse,
    tags=["chat-memory"],
    operation_id="approve_chat_memory_fact",
    summary="Explicitly approve one owned user message as durable context",
    responses={
        **_ERRORS,
        409: {"model": ApiErrorResponse, "description": "The owner already has the maximum number of active facts."},
    },
    openapi_extra={"security": _SECURITY},
    dependencies=[Depends(document_chat_access_headers)],
)
async def approve_fact(
    chat_id: UUID,
    payload: MemoryFactCreatePayload,
    request: Request,
) -> dict[str, Any]:
    access = await resolve_chat_access(request, chat_id, state_changing=True)
    timer = SafeStageTimer.begin("memory_write", trace_id=getattr(request.state, "request_id", None))
    try:
        native = configured_native_read_facade(request, access=access)
    except RuntimeError as exc:
        timer.fail(exc)
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc

    def write() -> dict[str, Any]:
        from scr.DB.crud.memory import ChatMemoryRepository

        with access.session_factory() as session:
            with session.begin():
                memory = ChatMemoryRepository(session)
                owner, site, channel_id = _native_context(access, native)
                if payload.source != "native":
                    # A ``legacy`` locator names a retired projection row.
                    raise ValueError("native Raven memory requires a native source locator")
                source = native.resolve_verified_message(
                    access=owner,
                    channel_id=channel_id,
                    message_id=payload.native_source_message_id,
                    expected_role="user",
                )
                reference = _native_source_ref(source)
                fact = memory.add_native_approved_fact(
                    access=owner,
                    fact_id=_native_fact_id(reference, payload.kind),
                    source=reference,
                    content=source.content,
                    kind=payload.kind,
                    expires_at=payload.expires_at,
                )
                return _fact_response(fact)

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
    except ValueError as exc:
        timer.fail(exc)
        if "limit reached" in str(exc):
            raise HTTPException(status_code=409, detail="memory_fact_limit") from exc
        raise HTTPException(status_code=422, detail="invalid_memory_fact") from exc
    except Exception as exc:
        timer.fail(exc)
        raise
    timer.end()
    return response


@router.patch(
    "/v1/chats/{chat_id}/memory/facts/{fact_id}",
    response_model=MemoryFactResponse,
    tags=["chat-memory"],
    operation_id="set_chat_memory_fact_expiry",
    summary="Set or clear the expiry for one owner-scoped memory fact",
    responses=_ERRORS,
    openapi_extra={"security": _SECURITY},
    dependencies=[Depends(document_chat_access_headers)],
)
async def set_fact_expiry(
    chat_id: UUID,
    fact_id: UUID,
    payload: MemoryFactExpiryPatch,
    request: Request,
) -> dict[str, Any]:
    access = await resolve_chat_access(request, chat_id, state_changing=True)
    timer = SafeStageTimer.begin("memory_write", trace_id=getattr(request.state, "request_id", None))
    try:
        native = configured_native_read_facade(request, access=access)
    except RuntimeError as exc:
        timer.fail(exc)
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc

    def write() -> dict[str, Any]:
        from scr.DB.crud.memory import ChatMemoryRepository

        with access.session_factory() as session:
            with session.begin():
                memory = ChatMemoryRepository(session)
                owner, site, channel_id = _native_context(access, native)
                fact = memory.set_native_fact_expiry(
                    access=owner, site=site, fact_id=fact_id, expires_at=payload.expires_at
                )
                return _fact_response(fact)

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
    except ValueError as exc:
        timer.fail(exc)
        raise HTTPException(status_code=422, detail="invalid_memory_fact") from exc
    except Exception as exc:
        timer.fail(exc)
        raise
    timer.end()
    return response


@router.delete(
    "/v1/chats/{chat_id}/memory/facts/{fact_id}",
    response_model=MemoryFactDeletedResponse,
    tags=["chat-memory"],
    operation_id="delete_chat_memory_fact",
    summary="Remove one owner-scoped explicit memory fact",
    responses=_ERRORS,
    openapi_extra={"security": _SECURITY},
    dependencies=[Depends(document_chat_access_headers)],
)
async def delete_fact(chat_id: UUID, fact_id: UUID, request: Request) -> dict[str, str]:
    access = await resolve_chat_access(request, chat_id, state_changing=True)
    timer = SafeStageTimer.begin("memory_write", trace_id=getattr(request.state, "request_id", None))
    try:
        native = configured_native_read_facade(request, access=access)
    except RuntimeError as exc:
        timer.fail(exc)
        raise HTTPException(status_code=503, detail="native_read_not_configured") from exc

    def write() -> None:
        from scr.DB.crud.memory import ChatMemoryRepository

        with access.session_factory() as session:
            with session.begin():
                memory = ChatMemoryRepository(session)
                owner, site, channel_id = _native_context(access, native)
                memory.delete_native_fact(access=owner, site=site, fact_id=fact_id)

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
        raise
    timer.end()
    return {"status": "deleted"}


def install_chat_memory_routes(app: Any) -> None:
    app.include_router(router)


def _native_fact_id(source: RavenMessageRef, kind: str) -> UUID:
    """Idempotency is anchored to a resolver-proven native source, never a UUID projection."""

    return uuid5(
        _MEMORY_NAMESPACE,
        f"native:{source.owner_user_id}:{source.site}:{source.channel_id}:{source.message_id}:{kind}",
    )


def _fact_response(fact: Any) -> dict[str, Any]:
    """Serialise one native fact; a projected-lineage row cannot reach here.

    Every route reads through a query scoped by ``raven_site``, and the
    ``user_memory_facts`` lineage CHECK requires ``raven_site IS NULL`` on a
    projected (``source_chat_id``) row, so such a row is never selected.  The
    ``"legacy"`` arm that used to build one is gone: ``MemoryFactResponse``
    accepts only ``source="native"`` and would have refused it with a 500.
    """

    return {
        "source": "native",
        "fact_id": fact.id,
        "source_chat_id": None,
        "source_message_id": None,
        "native_source": {
            "site": fact.raven_site,
            "conversation_channel_id": fact.raven_channel_id,
            "message_id": fact.raven_source_message_id,
        },
        "kind": fact.kind,
        "content": fact.content,
        "approved_at": _rfc3339(fact.approved_at),
        "last_used_at": _rfc3339(fact.last_used_at) if fact.last_used_at else None,
        "expires_at": _rfc3339(fact.expires_at) if fact.expires_at else None,
    }


def _rfc3339(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
