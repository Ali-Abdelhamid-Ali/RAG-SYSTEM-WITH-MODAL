"""Safe runtime contracts for recording real Gateway model invocations.

The contracts deliberately carry identifiers and provider metadata only.  Prompt
and answer text stays in the chat persistence layer and is never logged here.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

import anyio

from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.observability import SafeStageTimer
from scr.stores.access.backend_client import StudentAccessContext


InvocationKind = Literal["answer", "title", "summary"]
InvocationOutcome = Literal["succeeded", "failed", "cancelled", "uncertain"]


@dataclass(frozen=True)
class PromptMessageSnapshot:
    """One exact text message rendered into a Gateway request.

    The runtime never places headers, URLs, image bytes, cache keys, or tool
    payloads in this contract.  Those values are not model prompt text and
    must not reach durable analytics storage.
    """

    role: Literal["system", "user", "assistant", "tool"]
    content: str


@dataclass(frozen=True)
class RequestParametersSnapshot:
    """The bounded request controls that accompanied the captured messages."""

    model: str
    max_tokens: int
    temperature: float | None = None


@dataclass(frozen=True)
class InputAttachmentSnapshot:
    """Safe metadata for a binary attachment sent alongside a text prompt."""

    content_type: str
    name: str
    byte_count: int


@dataclass(frozen=True)
class ModelInvocation:
    """Correlation data supplied by the authenticated runtime call site."""

    run_id: UUID
    # Native Raven work never fabricates a UUID projection.  It carries the
    # resolver-proven source reference instead.
    chat_id: UUID | None
    kind: InvocationKind
    configured_model: str
    owner: object
    provider: str = "gateway"
    logical_request_id: str | None = None
    triggering_message_id: UUID | None = None
    answer_message_id: UUID | None = None
    prompt_version: str | None = None
    prompt_messages: tuple[PromptMessageSnapshot, ...] | None = None
    request_parameters: RequestParametersSnapshot | None = None
    input_attachment: InputAttachmentSnapshot | None = None
    native_ref: RavenMessageRef | None = None
    native_source_revision: int = 0

    def __post_init__(self) -> None:
        if (self.chat_id is None) == (self.native_ref is None):
            raise ValueError("model invocation requires exactly one legacy chat_id or native_ref")
        if self.native_ref is not None and getattr(self.owner, "user_id", None) != self.native_ref.owner_user_id:
            raise ValueError("native model invocation owner does not match its verified source")
        if self.native_ref is not None and (self.triggering_message_id is not None or self.answer_message_id is not None):
            raise ValueError("native model invocation cannot carry legacy message UUIDs")
        if isinstance(self.native_source_revision, bool) or not isinstance(self.native_source_revision, int) or not 0 <= self.native_source_revision <= 2_147_483_647:
            raise ValueError("native_source_revision must be a non-negative 32-bit integer")
        if self.native_ref is None and self.native_source_revision != 0:
            raise ValueError("legacy model invocation cannot carry native_source_revision")


@dataclass(frozen=True)
class ProviderUsage:
    """Only values actually returned by the provider; unknown values stay null."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    usage_source: str | None = None


@dataclass(frozen=True)
class ModelInvocationFinish:
    outcome: InvocationOutcome
    latency_ms: int
    upstream_http_status: int | None = None
    failure_kind: str | None = None
    gateway_request_id: str | None = None
    returned_model: str | None = None
    finish_reason: str | None = None
    usage: ProviderUsage = ProviderUsage()


class ModelRunRecorder(Protocol):
    """Short-transaction recorder; implementations must never retain a DB session."""

    async def start(self, invocation: ModelInvocation) -> bool:
        """Return false when the model POST must be blocked before dispatch."""

    async def finish(self, invocation: ModelInvocation, result: ModelInvocationFinish) -> bool:
        """Best-effort terminal update after a known outcome."""

    async def bind_answer(self, invocation: ModelInvocation) -> bool:
        """Attach the reply only after the owning chat transaction committed it."""

    async def bind_native_answer(self, invocation: ModelInvocation, native_answer: RavenMessageRef) -> bool:
        """Bind only the callback-confirmed native Raven message after commit."""

    async def reconcile_native_answer(
        self, *, owner: StudentAccessContext, logical_request_id: str, native_answer: RavenMessageRef
    ) -> bool:
        """Repair one receipt-linked native run without calling the provider."""


class NullModelRunRecorder:
    """Explicit no-op for pure tests and compositions without analytics wiring."""

    async def start(self, invocation: ModelInvocation) -> bool:
        return True

    async def finish(self, invocation: ModelInvocation, result: ModelInvocationFinish) -> bool:
        return True

    async def bind_answer(self, invocation: ModelInvocation) -> bool:
        return True

    async def bind_native_answer(self, invocation: ModelInvocation, native_answer: RavenMessageRef) -> bool:
        return True

    async def reconcile_native_answer(
        self, *, owner: StudentAccessContext, logical_request_id: str, native_answer: RavenMessageRef
    ) -> bool:
        return True


class SQLAlchemyModelRunRecorder:
    """Persist analytics in short transactions, without importing it at startup.

    The lazy imports keep non-analytics test composition importable.  Production
    readiness separately requires the analytics revision before this recorder is
    installed.
    """

    def __init__(self, session_factory: object) -> None:
        self._session_factory = session_factory

    async def start(self, invocation: ModelInvocation) -> bool:
        timer = SafeStageTimer.begin("analytics_start", trace_id=invocation.run_id.hex, run_id=str(invocation.run_id), kind=invocation.kind)

        def write() -> None:
            from scr.DB.crud.analytics import AnalyticsRepository
            from scr.DB.schemas.analytics import ModelRunStart

            with self._session_factory() as session:
                with session.begin():
                    payload_values = {
                        "run_id": invocation.run_id,
                        "chat_id": invocation.chat_id,
                        "invocation_kind": invocation.kind,
                        "provider": invocation.provider,
                        "configured_model": invocation.configured_model,
                        "logical_request_id": invocation.logical_request_id,
                        "prompt_version": invocation.prompt_version,
                        "triggering_message_id": invocation.triggering_message_id,
                        "native_source_revision": invocation.native_source_revision,
                        "prompt_messages": (
                            [
                                {"role": message.role, "content": message.content}
                                for message in invocation.prompt_messages
                            ]
                            if invocation.prompt_messages is not None
                            else None
                        ),
                        "request_parameters": (
                            {
                                "model": invocation.request_parameters.model,
                                "max_tokens": invocation.request_parameters.max_tokens,
                                **(
                                    {"temperature": invocation.request_parameters.temperature}
                                    if invocation.request_parameters.temperature is not None
                                    else {}
                                ),
                            }
                            if invocation.request_parameters is not None
                            else None
                        ),
                        "input_attachment": (
                            {
                                "present": True,
                                "content_type": invocation.input_attachment.content_type,
                                "name": invocation.input_attachment.name,
                                "byte_count": invocation.input_attachment.byte_count,
                            }
                            if invocation.input_attachment is not None
                            else None
                        ),
                    }
                    if invocation.native_ref is not None:
                        payload_values["native_ref"] = invocation.native_ref
                    AnalyticsRepository(session).start_model_run(
                        owner=invocation.owner,
                        payload=ModelRunStart(**payload_values),
                    )

        try:
            await anyio.to_thread.run_sync(write)
            timer.end(outcome="success")
            return True
        except Exception as error:
            timer.fail(error)
            return False

    async def finish(self, invocation: ModelInvocation, result: ModelInvocationFinish) -> bool:
        timer = SafeStageTimer.begin("analytics_finish", trace_id=invocation.run_id.hex, run_id=str(invocation.run_id), kind=invocation.kind)
        from scr.DB.schemas.analytics import ModelRunFinish

        # Keep the terminal payload immutable across the bounded retry.  This
        # retries only the short analytics transaction; it never repeats the
        # already-dispatched Gateway request.
        payload = ModelRunFinish(
            outcome=result.outcome,
            gateway_request_id=result.gateway_request_id,
            upstream_http_status=result.upstream_http_status,
            failure_kind=result.failure_kind,
            returned_model=result.returned_model,
            latency_ms=result.latency_ms,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
            total_tokens=result.usage.total_tokens,
            cached_tokens=result.usage.cached_tokens,
            usage_source=result.usage.usage_source,
            finish_reason=result.finish_reason,
        )

        def write() -> None:
            from scr.DB.crud.analytics import AnalyticsRepository

            with self._session_factory() as session:
                with session.begin():
                    finish_values = {
                        "owner": invocation.owner,
                        "run_id": invocation.run_id,
                        "payload": payload,
                    }
                    if invocation.native_ref is not None:
                        finish_values["native_ref"] = invocation.native_ref
                        finish_values["native_source_revision"] = invocation.native_source_revision
                    AnalyticsRepository(session).finish_model_run(**finish_values)

        for attempt in range(1, 3):
            try:
                await anyio.to_thread.run_sync(write)
                timer.end(outcome="success", attempts=attempt)
                return True
            except Exception as error:
                if attempt == 2:
                    # A completed answer remains valid if the bounded terminal
                    # repair cannot reach analytics. Never repost the model call.
                    timer.fail(error, attempts=attempt)
                    return False
                await asyncio.sleep(0)
        return False

    async def bind_answer(self, invocation: ModelInvocation) -> bool:
        if invocation.answer_message_id is None:
            return True
        timer = SafeStageTimer.begin("analytics_bind", trace_id=invocation.run_id.hex, run_id=str(invocation.run_id), kind=invocation.kind)

        def write() -> None:
            from scr.DB.crud.analytics import AnalyticsRepository

            with self._session_factory() as session:
                with session.begin():
                    AnalyticsRepository(session).finalize_model_run_answer(
                        owner=invocation.owner,
                        run_id=invocation.run_id,
                        answer_message_id=invocation.answer_message_id,
                    )

        try:
            await anyio.to_thread.run_sync(write)
            timer.end(outcome="success")
            return True
        except Exception as error:
            timer.fail(error)
            return False

    async def bind_native_answer(self, invocation: ModelInvocation, native_answer: RavenMessageRef) -> bool:
        if invocation.native_ref is None:
            return False
        timer = SafeStageTimer.begin("analytics_bind", trace_id=invocation.run_id.hex, run_id=str(invocation.run_id), kind=invocation.kind)

        def write() -> None:
            from scr.DB.crud.analytics import AnalyticsRepository

            with self._session_factory() as session:
                with session.begin():
                    AnalyticsRepository(session).bind_native_model_run_answer(
                        owner=invocation.owner,
                        run_id=invocation.run_id,
                        native_answer=native_answer,
                    )

        try:
            await anyio.to_thread.run_sync(write)
            timer.end(outcome="success")
            return True
        except Exception as error:
            timer.fail(error)
            return False

    async def reconcile_native_answer(
        self, *, owner: StudentAccessContext, logical_request_id: str, native_answer: RavenMessageRef
    ) -> bool:
        """Bind the one already-succeeded native run for a confirmed receipt."""
        timer = SafeStageTimer.begin("analytics_bind", run_id=logical_request_id, kind="answer")

        def write() -> bool:
            from scr.DB.crud.analytics import AnalyticsRepository

            with self._session_factory() as session:
                with session.begin():
                    return AnalyticsRepository(session).reconcile_native_answer_run(
                        owner=owner,
                        logical_request_id=logical_request_id,
                        native_answer=native_answer,
                    ) is not None

        try:
            bound = await anyio.to_thread.run_sync(write)
            timer.end(outcome="success", status="delivered")
            return bound
        except Exception as error:
            timer.fail(error)
            return False

    async def reconcile_raven_answer_binds(
        self, *, limit: int = 16, native_only: bool | None = None
    ) -> int:
        """Repair bounded Raven-only answer bindings without calling Gateway.

        The DB resolver relies on the durable Raven job's deterministic answer
        binding.  Local sessions have no job ledger and therefore remain
        immediate-bind only instead of guessing an adjacent assistant message.
        """

        timer = SafeStageTimer.begin("analytics_reconcile")

        def write() -> int:
            from scr.DB.crud.analytics import AnalyticsRepository

            with self._session_factory() as session:
                with session.begin():
                    return AnalyticsRepository(session).reconcile_unbound_raven_answer_runs(
                        limit=limit, native_only=native_only
                    )

        try:
            repaired = await anyio.to_thread.run_sync(write)
            timer.end(outcome="success", count=repaired)
            return repaired
        except Exception as error:
            timer.fail(error)
            return 0
