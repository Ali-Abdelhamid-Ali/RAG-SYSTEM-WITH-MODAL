"""Explicitly enabled, loopback-only anonymous chat for local UI development."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import hmac
from ipaddress import ip_address
import logging
import os
import secrets
import time
from typing import Any, Protocol
from urllib.parse import urlparse
from uuid import UUID, uuid4, uuid5

import anyio
from fastapi import APIRouter, Cookie, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from scr.integrations.api_contracts import ApiErrorResponse
from scr.integrations.local_chat_orchestration import LocalChatOrchestrator, LocalMemorySettings
from scr.integrations.raven_chat_service import (
    ChatBusyError,
    LockLostError,
    MedMoHttpChatClient,
    ModelAnswer,
    ModelUnavailableError,
    RavenChatServiceSettings,
    RedisLeaseManager,
)
from scr.integrations.raven_job_contract import GatewayAdmissionRejected
from scr.integrations.model_telemetry import ModelInvocation, SQLAlchemyModelRunRecorder
from scr.stores.access.backend_client import ChatMessage


COOKIE_NAME = "raven_local_chat_session"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LOCAL_CHAT_NAMESPACE = UUID("4c3d07cf-f46a-5cc1-b069-2933929c6275")
router = APIRouter()
LOGGER = logging.getLogger("raven.local_dev_chat")


def local_anonymous_enabled() -> bool:
    """Return whether the explicitly local-only development profile is enabled.

    Configuration systems commonly render boolean values as either ``1`` or
    ``true``.  Treat both forms consistently so a signed production app cannot
    accidentally mount the local-cookie routes because its environment used a
    different boolean spelling.
    """

    return os.getenv("RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS", "").strip().lower() in {
        "1",
        "true",
    }


class LocalDevChatStore(Protocol):
    def create_chat(self, *, session_digest: str) -> UUID: ...

    def persist_message(
        self,
        *,
        session_digest: str,
        chat_id: UUID,
        message_id: UUID,
        role: str,
        content: str,
        **metadata: Any,
    ) -> Any: ...

    def recent_messages(self, *, session_digest: str, chat_id: UUID, limit: int) -> list[Any]: ...

    def existing_message(self, *, session_digest: str, chat_id: UUID, message_id: UUID) -> Any | None: ...

    def set_user_message_error_flag(
        self, *, session_digest: str, chat_id: UUID, message_id: UUID, error_flag: bool
    ) -> bool: ...


@dataclass(frozen=True)
class LocalDevSettings:
    cookie_key: str
    trusted_docker_peer: str | None = None
    cookie_secure: bool = False
    history_limit: int = 20
    history_char_budget: int = 24_000
    request_timeout_seconds: float = 420.0
    model_name: str = "medmo-8b-fp8"

    @classmethod
    def from_environment(cls) -> "LocalDevSettings":
        key = os.getenv("RAVEN_CHAT_LOCAL_ANONYMOUS_KEY", "").strip()
        if len(key) < 32:
            raise RuntimeError("RAVEN_CHAT_LOCAL_ANONYMOUS_KEY is required when local anonymous chat is enabled")
        configured_peer = os.getenv("RAVEN_CHAT_LOCAL_DOCKER_PEER", "").strip()
        if configured_peer:
            try:
                configured_peer = str(ip_address(configured_peer))
            except ValueError as error:
                raise RuntimeError("RAVEN_CHAT_LOCAL_DOCKER_PEER must be one IP address") from error
        return cls(
            cookie_key=key,
            trusted_docker_peer=configured_peer or None,
            history_limit=int(os.getenv("RAVEN_CHAT_HISTORY_LIMIT", "20")),
            history_char_budget=int(os.getenv("RAVEN_CHAT_HISTORY_CHAR_BUDGET", "24000")),
            request_timeout_seconds=float(os.getenv("RAVEN_CHAT_REQUEST_TIMEOUT_SECONDS", "420")),
            model_name=os.getenv("MEDMO_SERVED_MODEL_NAME", "medmo-8b-fp8").strip(),
        )


class LocalChatCreateResponse(BaseModel):
    chat_id: UUID


class LocalChatMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    question: str = Field(min_length=1, max_length=12_000)


class LocalChatMessageResponse(BaseModel):
    reply: str
    reply_message_id: UUID
    replayed: bool


LOCAL_COOKIE_SECURITY = {"LocalAnonymousCookie": []}
LOCAL_ERRORS = {
    401: {"model": ApiErrorResponse, "description": "Missing or invalid local session cookie."},
    403: {"model": ApiErrorResponse, "description": "Loopback origin validation failed."},
    404: {"model": ApiErrorResponse, "description": "Local profile disabled or resource is outside this session."},
    422: {"model": ApiErrorResponse, "description": "Shared-app validation, safe domain, or standalone FastAPI validation envelope."},
}


def _loopback_request(
    request: Request,
    *,
    state_changing: bool,
    trusted_docker_peer: str | None,
) -> None:
    client = request.client.host if request.client else ""
    host = request.url.hostname or ""
    try:
        normalized_client = str(ip_address(client))
    except ValueError:
        normalized_client = client
    allowed_client = client in LOCAL_HOSTS or normalized_client == trusted_docker_peer
    # Docker may provide the configured bridge peer, but it never widens the
    # accepted Host or Origin.  Proxy-forwarded addresses are intentionally
    # ignored because they are client-controlled at this boundary.
    if not allowed_client or host not in LOCAL_HOSTS:
        raise HTTPException(status_code=404, detail="not_found")
    if not state_changing:
        return
    origin = request.headers.get("origin")
    if not origin:
        raise HTTPException(status_code=403, detail="invalid_origin")
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"} or parsed.hostname != host or parsed.netloc != request.headers.get("host"):
        raise HTTPException(status_code=403, detail="invalid_origin")
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site and fetch_site not in {"same-origin", "none"}:
        raise HTTPException(status_code=403, detail="invalid_origin")


def _sign(token: str, key: str) -> str:
    return hmac.new(key.encode(), token.encode(), hashlib.sha256).hexdigest()


def _new_cookie(key: str) -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    return token, f"{token}.{_sign(token, key)}"


def _digest_from_cookie(value: str | None, key: str) -> str:
    if not value or len(value) > 512 or "." not in value:
        raise HTTPException(status_code=401, detail="session_required")
    token, signature = value.rsplit(".", 1)
    if not token:
        raise HTTPException(status_code=401, detail="session_required")
    try:
        valid_signature = hmac.compare_digest(signature, _sign(token, key))
    except TypeError:
        valid_signature = False
    if not valid_signature:
        raise HTTPException(status_code=401, detail="session_required")
    return hashlib.sha256(token.encode()).hexdigest()


def _runtime(request: Request) -> tuple[LocalDevSettings, LocalDevChatStore, MedMoHttpChatClient, RedisLeaseManager]:
    value = getattr(request.app.state, "local_dev_chat", None)
    if not isinstance(value, tuple) or len(value) != 4:
        raise HTTPException(status_code=404, detail="not_found")
    return value


def _orchestrator(request: Request) -> LocalChatOrchestrator | None:
    value = getattr(request.app.state, "local_chat_orchestrator", None)
    return value if isinstance(value, LocalChatOrchestrator) else None


@router.post("/v1/local/session", status_code=204, tags=["chat-session"], operation_id="create_local_chat_session", summary="Create or validate a loopback chat session", responses=LOCAL_ERRORS, openapi_extra={"security": [{}, LOCAL_COOKIE_SECURITY]})
async def create_session(
    request: Request,
    session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> Response:
    settings, _, _, _ = _runtime(request)
    _loopback_request(request, state_changing=True, trusted_docker_peer=settings.trusted_docker_peer)
    if session is not None:
        _digest_from_cookie(session, settings.cookie_key)
        return Response(status_code=204)
    _, cookie = _new_cookie(settings.cookie_key)
    response = Response(status_code=204)
    response.set_cookie(
        COOKIE_NAME,
        cookie,
        httponly=True,
        samesite="strict",
        secure=settings.cookie_secure,
        path="/v1",
        max_age=8 * 60 * 60,
    )
    return response


@router.post("/v1/chats", response_model=LocalChatCreateResponse, tags=["chats"], operation_id="create_local_chat", summary="Create a cookie-owned local chat", responses=LOCAL_ERRORS, openapi_extra={"security": [LOCAL_COOKIE_SECURITY]})
async def create_chat(request: Request, session: str | None = Cookie(default=None, alias=COOKIE_NAME)) -> LocalChatCreateResponse:
    settings, store, _, _ = _runtime(request)
    _loopback_request(request, state_changing=True, trusted_docker_peer=settings.trusted_docker_peer)
    digest = _digest_from_cookie(session, settings.cookie_key)
    chat_id = await anyio.to_thread.run_sync(lambda: store.create_chat(session_digest=digest))
    return LocalChatCreateResponse(chat_id=chat_id)


@router.post("/v1/chats/{chat_id}/messages", response_model=LocalChatMessageResponse, tags=["chat-messages"], operation_id="send_local_chat_message", summary="Persist a local question and request one model reply", responses={
    **LOCAL_ERRORS,
    409: {"model": ApiErrorResponse, "description": "Idempotency or lease conflict."},
    503: {
        "model": ApiErrorResponse,
        "description": "Model or admission capacity is unavailable.",
        "headers": {"Retry-After": {"schema": {"type": "string"}, "description": "Seconds before retrying."}},
    },
}, openapi_extra={"security": [LOCAL_COOKIE_SECURITY]})
async def send_message(
    chat_id: UUID,
    payload: LocalChatMessageRequest,
    request: Request,
    session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> LocalChatMessageResponse:
    settings, store, llm, leases = _runtime(request)
    _loopback_request(request, state_changing=True, trusted_docker_peer=settings.trusted_docker_peer)
    digest = _digest_from_cookie(session, settings.cookie_key)
    LOGGER.info(
        "local_chat_request_started api_request_id=%s logical_request_id=%s chat_id=%s",
        getattr(request.state, "request_id", None),
        payload.request_id,
        chat_id,
    )
    total_started = time.monotonic()
    stage = "lease"
    lease = await leases.acquire(key=f"local-chat:{digest}:{chat_id}", lease_seconds=460)
    if lease is None:
        _stage_timing(chat_id, payload.request_id, stage, total_started, outcome="busy")
        raise HTTPException(status_code=503, detail="chat_busy", headers={"Retry-After": "1"})
    try:
        stage_started = time.monotonic()
        stage = "source_persist"
        await anyio.to_thread.run_sync(
            lambda: store.persist_message(
                session_digest=digest, chat_id=chat_id, message_id=payload.request_id,
                role="user", content=payload.question,
            )
        )
        _stage_timing(chat_id, payload.request_id, stage, stage_started)
        reply_id = uuid5(LOCAL_CHAT_NAMESPACE, f"{digest}:{chat_id}:{payload.request_id}")
        stage_started = time.monotonic()
        stage = "replay_lookup"
        replay = await anyio.to_thread.run_sync(
            lambda: store.existing_message(session_digest=digest, chat_id=chat_id, message_id=reply_id)
        )
        _stage_timing(chat_id, payload.request_id, stage, stage_started)
        if replay is not None:
            if replay.role != "assistant":
                raise HTTPException(status_code=409, detail="chat_conflict")
            _stage_timing(chat_id, payload.request_id, "total", total_started, outcome="replayed")
            return LocalChatMessageResponse(reply=replay.content, reply_message_id=reply_id, replayed=True)
        stage_started = time.monotonic()
        stage = "unresolved_run"
        analytics_factory = getattr(request.app.state, "local_dev_analytics_session_factory", None)

        def unresolved_run() -> str | None:
            from scr.DB.crud.analytics import AnalyticsRepository
            from scr.DB.crud.dev_session import DevSessionOwner

            if analytics_factory is None:
                # Pure compositions with an explicit null recorder have no
                # durable model-run ledger to inspect. Production local
                # initialization always installs this factory.
                return None
            with analytics_factory() as session:
                return AnalyticsRepository(session).unresolved_answer_run(
                    owner=DevSessionOwner(digest),
                    chat_id=chat_id,
                    triggering_message_id=payload.request_id,
                    logical_request_id=str(payload.request_id),
                )

        unresolved = await anyio.to_thread.run_sync(unresolved_run)
        _stage_timing(chat_id, payload.request_id, stage, stage_started, outcome=unresolved or "clear")
        if unresolved is not None:
            raise HTTPException(status_code=409, detail="model_outcome_unresolved")
        stage_started = time.monotonic()
        stage = "history"
        context = _orchestrator(request)
        records = (
            await anyio.to_thread.run_sync(
                lambda: store.recent_messages(session_digest=digest, chat_id=chat_id, limit=settings.history_limit)
            )
            if context is None
            else []
        )
        _stage_timing(chat_id, payload.request_id, stage, stage_started)
        started = time.monotonic()
        try:
            from scr.DB.crud.dev_session import DevSessionOwner

            invocation = ModelInvocation(
                run_id=uuid4(),
                chat_id=chat_id,
                kind="answer",
                configured_model=settings.model_name,
                owner=DevSessionOwner(digest),
                logical_request_id=str(payload.request_id),
                triggering_message_id=payload.request_id,
                answer_message_id=reply_id,
                prompt_version="local-dev-answer-v1",
            )
            context_started = time.monotonic()
            prompt_context = (
                await context.prompt_messages(
                    owner=invocation.owner,
                    chat_id=chat_id,
                    through_message_id=payload.request_id,
                )
                if context is not None
                else None
            )
            messages = (
                prompt_context.messages
                if prompt_context is not None
                else _bounded_messages(records, char_budget=settings.history_char_budget)
            )
            _stage_timing(chat_id, payload.request_id, "context", context_started, run_id=invocation.run_id)
            started = time.monotonic()
            async with asyncio.timeout(settings.request_timeout_seconds):
                stage = "gateway"
                answer = await _generate_with_telemetry(
                    llm,
                    user_id=f"local:{digest[:16]}", chat_id=chat_id,
                    messages=messages,
                    invocation=invocation,
                )
            _stage_timing(chat_id, payload.request_id, stage, started, run_id=invocation.run_id)
        except (ChatBusyError, GatewayAdmissionRejected) as exc:
            await _set_local_source_error_flag(
                store, digest=digest, chat_id=chat_id, message_id=payload.request_id, error_flag=True
            )
            _stage_timing(chat_id, payload.request_id, stage, started, outcome="busy")
            raise HTTPException(status_code=503, detail="model_busy", headers={"Retry-After": "1"}) from exc
        except (ModelUnavailableError, TimeoutError) as exc:
            await _set_local_source_error_flag(
                store, digest=digest, chat_id=chat_id, message_id=payload.request_id, error_flag=True
            )
            _stage_timing(chat_id, payload.request_id, stage, started, outcome="unavailable")
            raise HTTPException(status_code=503, detail="model_unavailable") from exc
        await lease.assert_held()
        text = answer.text if isinstance(answer, ModelAnswer) else answer
        if not isinstance(text, str) or not text.strip():
            await _set_local_source_error_flag(
                store, digest=digest, chat_id=chat_id, message_id=payload.request_id, error_flag=True
            )
            raise HTTPException(status_code=503, detail="model_unavailable")
        stage_started = time.monotonic()
        stage = "answer_persist"
        persisted = await anyio.to_thread.run_sync(
            lambda: store.persist_message(
                session_digest=digest, chat_id=chat_id, message_id=reply_id, role="assistant", content=text,
                response_time_ms=_answer_ready_elapsed_ms(total_started),
                model_used=settings.model_name,
                token_count=answer.output_tokens if isinstance(answer, ModelAnswer) else None,
            )
        )
        _stage_timing(chat_id, payload.request_id, stage, stage_started, run_id=invocation.run_id)
        await _bind_model_answer(llm, invocation)
        if context is not None and prompt_context is not None:
            await context.mark_rendered_facts_used(
                owner=invocation.owner,
                fact_ids=prompt_context.rendered_fact_ids,
            )
        await _set_local_source_error_flag(
            store, digest=digest, chat_id=chat_id, message_id=payload.request_id, error_flag=False
        )
        if (context := _orchestrator(request)) is not None:
            stage = "auxiliary_context"
            await lease.assert_held()
            await context.after_reply(
                owner=invocation.owner,
                chat_id=chat_id,
                question_message_id=payload.request_id,
                question=payload.question,
                logical_request_id=payload.request_id,
            )
        _stage_timing(chat_id, payload.request_id, "total", total_started, run_id=invocation.run_id)
        return LocalChatMessageResponse(reply=persisted.content, reply_message_id=reply_id, replayed=False)
    except PermissionError as exc:
        _stage_timing(chat_id, payload.request_id, stage, total_started, outcome="not_found")
        raise HTTPException(status_code=404, detail="not_found") from exc
    except LockLostError as exc:
        _stage_timing(chat_id, payload.request_id, stage, total_started, outcome="lease_lost")
        raise HTTPException(status_code=409, detail="chat_conflict") from exc
    except ValueError as exc:
        _stage_timing(chat_id, payload.request_id, stage, total_started, outcome="conflict")
        raise HTTPException(status_code=409, detail="chat_conflict") from exc
    except Exception:
        _stage_timing(chat_id, payload.request_id, stage, total_started, outcome="failed")
        raise
    finally:
        await lease.release()


def install_local_dev_chat(app: FastAPI) -> None:
    if local_anonymous_enabled():
        app.include_router(router)


def initialize_local_dev_chat(app: FastAPI) -> tuple[MedMoHttpChatClient, RedisLeaseManager] | None:
    if not local_anonymous_enabled():
        return None
    settings = LocalDevSettings.from_environment()
    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.DB.crud.dev_session import DevSessionChatRepository

    model_settings = RavenChatServiceSettings.from_environment()
    session_factory = create_session_factory(DatabaseSettings.from_environment())
    llm = MedMoHttpChatClient(model_settings, model_run_recorder=SQLAlchemyModelRunRecorder(session_factory))
    leases = RedisLeaseManager(model_settings.redis_url)
    app.state.local_dev_analytics_session_factory = session_factory
    app.state.local_dev_chat = (
        settings,
        DevSessionChatRepository(session_factory),
        llm,
        leases,
    )
    app.state.local_chat_orchestrator = LocalChatOrchestrator(
        session_factory=session_factory,
        llm=llm,
        model_name=settings.model_name,
        settings=LocalMemorySettings(
            recent_limit=settings.history_limit,
            context_char_budget=settings.history_char_budget,
            summary_source_limit=model_settings.summary_source_limit,
            summary_char_budget=model_settings.summary_char_budget,
            summary_max_tokens=model_settings.summary_max_tokens,
        ),
    )
    return llm, leases


def _bounded_messages(records: list[Any], *, char_budget: int) -> list[ChatMessage]:
    selected: list[ChatMessage] = []
    remaining = char_budget
    for index, row in enumerate(reversed(records)):
        content = row.content
        if len(content) > remaining and selected:
            continue
        if len(content) > remaining:
            # The newest row is the current question. Preserve it verbatim;
            # a soft history budget never rewrites user input.
            if index == 0 and row.role == "user":
                content = row.content
            else:
                content = content[-remaining:] if remaining else ""
        if content:
            selected.append(ChatMessage(role=row.role, content=content))
            remaining -= len(content)
        if remaining <= 0:
            break
    return list(reversed(selected))


async def _generate_with_telemetry(
    llm: Any,
    *,
    user_id: str,
    chat_id: UUID,
    messages: list[ChatMessage],
    invocation: ModelInvocation,
) -> Any:
    method = getattr(llm, "generate_with_telemetry", None)
    if callable(method):
        return await method(user_id=user_id, chat_id=chat_id, messages=messages, invocation=invocation)
    return await llm.generate(user_id=user_id, chat_id=chat_id, messages=messages)


async def _bind_model_answer(llm: Any, invocation: ModelInvocation) -> None:
    recorder = getattr(llm, "_model_run_recorder", None)
    bind = getattr(recorder, "bind_answer", None)
    if callable(bind):
        await bind(invocation)


async def _set_local_source_error_flag(
    store: LocalDevChatStore, *, digest: str, chat_id: UUID, message_id: UUID, error_flag: bool
) -> None:
    """Best-effort UI state only; never turns a persistence problem into a retry."""

    try:
        await anyio.to_thread.run_sync(
            lambda: store.set_user_message_error_flag(
                session_digest=digest,
                chat_id=chat_id,
                message_id=message_id,
                error_flag=error_flag,
            )
        )
    except Exception as error:
        LOGGER.warning("local_chat_source_error_flag_unavailable error_type=%s", type(error).__name__)


def _stage_timing(
    chat_id: UUID,
    request_id: UUID,
    stage: str,
    started: float,
    *,
    run_id: UUID | None = None,
    outcome: str = "completed",
) -> None:
    """Write operational timings only; never prompt, reply, or session material."""

    LOGGER.info(
        "local_chat_stage chat_id=%s request_id=%s run_id=%s stage=%s outcome=%s duration_ms=%d",
        chat_id,
        request_id,
        run_id,
        stage,
        outcome,
        int((time.monotonic() - started) * 1000),
    )


def _answer_ready_elapsed_ms(accepted_at: float) -> int:
    """Measure local acceptance through answer readiness, before reply persistence.

    This includes the local lease, durable source/context reads, and Gateway
    wait. It intentionally excludes reply persistence and post-reply title or
    summary work. Model-run latency remains the narrower Gateway-call metric;
    neither value represents GPU-only time or complete HTTP response time.
    """

    return max(0, int((time.monotonic() - accepted_at) * 1000))
