"""Runtime contracts for tracing real Gateway model invocations.

Until M8.2 (2026-10-12) every invocation was written to ``model_runs``.  The
owner's decision ("نشيل جداول التسجيل البحت بس") dropped that table: a model
call is now captured **in process**, at the call, and handed to the M8.1 trace
seam (``scr/trace_export.py``), which exports it to LangSmith with the job's
trace.  Nothing here writes to the database, so a database outage can no
longer block a model POST, and the receipt-time "bind the run to the reply"
repair that ``model_runs`` needed is gone with it.

What a captured run carries (``scr.trace_export.ModelRunFact``): the kind,
outcome, model (configured and returned), prompt version, request parameters
(``max_tokens``, ``temperature``), exact prompt messages (exported only in
``full`` trace mode), tokens, ``finish_reason``, latency, failure kind and
upstream HTTP status.  With tracing disabled (the default) the recorder is
handed the null sink and keeps nothing.

When it is exported: every run is filed under its job id and leaves with that
job's trace once the job reaches a terminal state -- a delivered answer at its
receipt, and a failed or uncertain job, a finished title or a finished summary
at that transition (``raven_job_service._submit_trace_after_transition``).
What is not covered: facts are in memory only, so a dispatcher restart between
a call and its job's terminal transition loses them (the trace still exports,
without those runs), and a generation whose lease expires and is quarantined
in bulk is not submitted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import threading
from typing import Callable, Literal, Protocol
from uuid import UUID

from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.trace_export import ModelRunFact, NullJobTraceSink


# Query rewriting is an optional, separately ledgered model call.  It is not
# an answer and therefore can never be bound to a Raven reply.
InvocationKind = Literal["answer", "title", "summary", "query_rewrite"]
InvocationOutcome = Literal["succeeded", "failed", "cancelled", "uncertain"]


@dataclass(frozen=True)
class PromptMessageSnapshot:
    """One exact text message rendered into a Gateway request.

    The runtime never places headers, URLs, image bytes, cache keys, or tool
    payloads in this contract.  Those values are not model prompt text and
    must not reach a trace.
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
    # The job id for native work: the trace key the run is filed under.
    logical_request_id: str | None = None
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
    """In-process capture of one model call.  Must never block, write or raise."""

    async def start(self, invocation: ModelInvocation) -> bool:
        """Return false when the model POST must be blocked before dispatch."""

    async def finish(self, invocation: ModelInvocation, result: ModelInvocationFinish) -> bool:
        """Best-effort terminal capture after a known outcome."""


class NullModelRunRecorder:
    """Explicit no-op for pure tests and compositions without a trace sink."""

    async def start(self, invocation: ModelInvocation) -> bool:
        return True

    async def finish(self, invocation: ModelInvocation, result: ModelInvocationFinish) -> bool:
        return True


_MAX_PENDING_RUNS = 4_096


class TraceModelRunRecorder:
    """Capture each model call in process and hand it to the trace sink.

    ``sink`` is the dispatcher's job-trace sink: anything with a
    ``record_model_run(job_id, fact)`` method (``BoundedJobTraceSink``).  The
    null sink (tracing disabled), or no sink, disables the recorder outright:
    no start time is noted and no fact is built.  ``start`` never blocks a POST: it
    only notes the wall-clock start.  ``finish`` builds one
    ``ModelRunFact`` and files it under ``logical_request_id`` (the job id).
    Neither ever raises; a lost trace fact is acceptable, a failed answer is
    not.
    """

    def __init__(self, sink: object | None = None, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        # The null sink accepts a fact and drops it; building one per call
        # (prompt messages included) only to drop it is wasted work.
        record = None if sink is None or isinstance(sink, NullJobTraceSink) else getattr(sink, "record_model_run", None)
        self._record = record if callable(record) else None
        self._clock = clock
        self._lock = threading.Lock()
        self._started: dict[UUID, datetime] = {}

    def __repr__(self) -> str:
        return f"TraceModelRunRecorder(enabled={self._record is not None!r})"

    async def start(self, invocation: ModelInvocation) -> bool:
        if self._record is None:
            return True
        try:
            with self._lock:
                if len(self._started) >= _MAX_PENDING_RUNS:
                    self._started.pop(next(iter(self._started)))
                self._started[invocation.run_id] = self._clock()
        except Exception:
            pass
        return True

    async def finish(self, invocation: ModelInvocation, result: ModelInvocationFinish) -> bool:
        if self._record is None:
            return True
        try:
            completed_at = self._clock()
            with self._lock:
                started_at = self._started.pop(invocation.run_id, None)
            self._record(invocation.logical_request_id, model_run_fact(
                invocation, result, started_at=started_at, completed_at=completed_at,
            ))
            return True
        except Exception:
            return False


def model_run_fact(
    invocation: ModelInvocation,
    result: ModelInvocationFinish,
    *,
    started_at: datetime | None,
    completed_at: datetime | None,
) -> ModelRunFact:
    """The trace fact for one finished invocation.  Pure; never raises on data."""

    parameters = invocation.request_parameters
    return ModelRunFact(
        run_id=invocation.run_id,
        invocation_kind=invocation.kind,
        outcome=result.outcome,
        provider=invocation.provider,
        configured_model=invocation.configured_model,
        returned_model=result.returned_model,
        prompt_version=invocation.prompt_version,
        started_at=started_at,
        completed_at=completed_at,
        latency_ms=result.latency_ms,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        total_tokens=result.usage.total_tokens,
        cached_tokens=result.usage.cached_tokens,
        finish_reason=result.finish_reason,
        failure_kind=result.failure_kind,
        upstream_http_status=result.upstream_http_status,
        usage_source=result.usage.usage_source,
        max_tokens=parameters.max_tokens if parameters is not None else None,
        temperature=parameters.temperature if parameters is not None else None,
        has_image=invocation.input_attachment is not None,
        prompt_messages=(
            tuple({"role": message.role, "content": message.content} for message in invocation.prompt_messages)
            if invocation.prompt_messages is not None
            else None
        ),
    )
