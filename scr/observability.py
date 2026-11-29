"""Safe, low-cardinality observability primitives.

Callers may report operational stages and opaque correlation identifiers, but
never prompt text, request bodies, URLs, headers, cookies, or error messages.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime
import asyncio
import json
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import sys
from threading import Event, Thread
import time
from typing import Any, Iterator, Literal, Mapping
from uuid import uuid4

from scr.telemetry import otel as operational_otel
from scr.telemetry.settings import OtelSettings
from scr.telemetry.vocabulary import REDIS_OPERATIONS, QDRANT_OPERATIONS
from scr.operational_metrics import metrics_active, scrape_registry as scrape_registry

import structlog

logger = logging.getLogger("rag.metrics")


_HANDLER_MARKER = "rag_safe_utc_console"
_SCHEMA_VERSION = "1"
_SERVICE_NAME = "raven"
_ENVIRONMENT = "unknown"
_REDACTED = "[redacted]"
_EVENTS = frozenset({"answer_check", "ingestion_stage", "ingestion_completed", "ingestion_failed", "library_audit", "medmo_gateway", "medmo_generation", "qdrant_search", "reranker", "stage_begin", "stage_end", "stage_failure"})
_STAGES = frozenset({"accepted", "admission", "analytics_bind", "analytics_finish", "analytics_reconcile", "analytics_start", "callback", "claimed", "cleanup", "chunking", "delivery", "dispatch", "embedding", "extraction", "first_content_received", "first_transport_byte", "generation", "http_request", "indexing", "job_accept", "job_delivery", "job_generation", "library_retrieval", "memory_write", "metadata_event", "metadata_feedback", "neighbor_lookup", "pending", "preparing", "qdrant_query", "query_embedding", "query_rewrite", "queued", "readiness", "rerank", "rerank_grouped", "response_headers", "retry", "sql_connection_acquire", "sql_pool_wait", "sql_query", "sql_transaction", "sql_transaction_scope", "stream", "stream_closed", "turn_analysis", "attachment_reference", "unknown", "upstream_headers", "upstream_response", "body_received"})
_OUTCOMES = frozenset({"success", "failure", "cancelled"})
_STATUSES = frozenset({"accepted", "answered", "cancelled", "claimed", "deduplicated", "delivered", "failed", "generating", "pending", "ready", "recorded", "uncertain"})
_SAFE_OPAQUE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_TRACE = re.compile(r"^[0-9a-f]{32}$")
_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_UTC_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_SAFE_FIELDS = frozenset({"attempts", "bytes_received", "cache_hit", "cached_tokens", "chunk_count", "completion_tokens", "count", "duration_ms", "elapsed_from_subscription_ms", "error_class", "error_code", "error_type", "failure_kind", "finish_reason", "has_image", "health_http_total_ms", "http_status", "input_candidates", "job_id", "job_phase", "kind", "latency_ms", "lock_wait_ms", "model", "outcome", "prompt_tokens", "provider", "queue_delay_ms", "reply_message_id", "request_id", "retrieved_candidates", "retrieved_exam", "retrieved_material", "retrieved_private", "retry_count", "run_id", "selected", "source_collection", "source_group", "source_id", "source_revision", "span_id", "sql_boundary", "sql_operation", "stage", "status", "subject_type", "timestamp_utc", "total_tokens", "trace_id", "transport_result"})
_INTEGER_FIELDS = frozenset({"attempts", "bytes_received", "cached_tokens", "chunk_count", "completion_tokens", "count", "duration_ms", "elapsed_from_subscription_ms", "health_http_total_ms", "http_status", "input_candidates", "latency_ms", "lock_wait_ms", "prompt_tokens", "queue_delay_ms", "retrieved_candidates", "retrieved_exam", "retrieved_material", "retrieved_private", "retry_count", "selected", "source_revision", "total_tokens"})
_OPAQUE_ID_FIELDS = frozenset({"error_code", "job_id", "reply_message_id", "request_id", "run_id", "source_id", "span_id"})
_FINITE_VALUES = {
    "failure_kind": frozenset({"cancelled", "gateway_admission", "incomplete_provider_output", "invalid_provider_response", "source_denied", "timeout", "transport", "unknown"}),
    "kind": frozenset({"answer", "summary", "title", "unknown"}),
    "model": frozenset({"bge-m3", "bge-m3-hybrid-v1", "bge-reranker-v2-m3", "medmo", "medmo-8b", "medmo-8b-fp8", "unknown"}),
    "provider": frozenset({"frappe", "gateway", "medmo", "qdrant", "redis", "unknown"}),
    "source_collection": frozenset({"academic_resources", "private_uploads", "unknown"}),
    "source_group": frozenset({"academic_resources", "private_uploads", "unknown"}),
    "subject_type": frozenset({"academic_resource", "private_file", "unknown"}),
    "finish_reason": frozenset({"length", "stop", "unknown"}),
    "transport_result": frozenset({"closed", "consumer_closed", "stream_error", "close_error", "unknown"}),
    "sql_operation": frozenset({"select", "insert", "update", "delete", "ddl", "other"}),
    "sql_boundary": frozenset({"commit_enter", "rollback_enter"}),
    "job_phase": frozenset({"accept", "claim", "prepare", "memory", "gateway", "persist", "native_first_delta", "delivery_claim", "delivery_callback", "delivery_receipt", "delivery", "preview_snapshot_publish", "preview_started_publish", "preview_delta_publish", "preview_generation_finished_publish", "preview_committed_publish", "preview_failed_publish", "preview_uncertain_publish", "native_history", "native_memory_load", "native_memory_assemble", "native_model_call", "native_persist"}),
}
_EXCEPTION_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_APP_CODE_ROOT = Path(__file__).resolve().parent
_ERROR_MODULE = re.compile(r"^scr(?:\.[A-Za-z_][A-Za-z0-9_]*)+$")
_ERROR_LOCATION_FIELDS = frozenset({"error_module", "error_function", "error_line"})
_SAFE_FIELDS = _SAFE_FIELDS | _ERROR_LOCATION_FIELDS
# M8.2 (2026-10-12): the ``library_audit`` event replaces the dropped
# ``rag_library_audit`` table (``scr/stores/library/audit_log.py``).  The ids
# are prefixed so they never collide with the trace vocabulary's own
# ``resource_id``/``version_id`` (``scr/trace_redaction.py``).  No actor field.
_AUDIT_ACTION = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_CANONICAL_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_AUDIT_UUID_FIELDS = frozenset({"audit_resource_id", "audit_version_id", "audit_node_id"})
_SAFE_FIELDS = _SAFE_FIELDS | _AUDIT_UUID_FIELDS | {"audit_action"}
# Plan P3 (2026-11-02): the v10 answer check (``scr/shared/answer_check.py``),
# counts, flags and two scripts only -- never the answer or question text.
_ANSWER_CHECK_INTEGER_FIELDS = frozenset({"plan_sub_question_count", "answer_section_count", "uncited_section_count", "citation_marker_count"})
_ANSWER_CHECK_BOOLEAN_FIELDS = frozenset({"sections_match_plan", "script_matches"})
_BOOLEAN_FIELDS = frozenset({"has_image", "cache_hit"}) | _ANSWER_CHECK_BOOLEAN_FIELDS
_INTEGER_FIELDS = _INTEGER_FIELDS | _ANSWER_CHECK_INTEGER_FIELDS
_FINITE_VALUES["question_script"] = _FINITE_VALUES["answer_script"] = frozenset({"arabic", "latin", "none"})
_SAFE_FIELDS = _SAFE_FIELDS | _ANSWER_CHECK_INTEGER_FIELDS | _ANSWER_CHECK_BOOLEAN_FIELDS | {"question_script", "answer_script"}
# W5-c (2026-11-05): the Raven inbox's poll, reconcile and cold-start
# summaries (``scr/integrations/frappe_rest/inbox.py``): counts and two flags,
# never a message, a channel or a student.
_INBOX_EVENTS = frozenset({"raven_inbox_poll", "raven_inbox_reconcile", "raven_inbox_cold_start"})
_INBOX_INTEGER_FIELDS = frozenset({
    "inbox_read", "inbox_accepted", "inbox_skipped", "inbox_placeholders", "inbox_notices",
    "inbox_files_staged", "inbox_files_finished", "inbox_open_jobs", "inbox_cancelled", "inbox_superseded",
    "inbox_waiting_jobs", "inbox_cold_start_notices", "inbox_threads_opened",
})
_INBOX_BOOLEAN_FIELDS = frozenset({"inbox_leased", "inbox_unavailable"})
_EVENTS = _EVENTS | _INBOX_EVENTS
_INTEGER_FIELDS = _INTEGER_FIELDS | _INBOX_INTEGER_FIELDS
_BOOLEAN_FIELDS = _BOOLEAN_FIELDS | _INBOX_BOOLEAN_FIELDS
_SAFE_FIELDS = _SAFE_FIELDS | _INBOX_INTEGER_FIELDS | _INBOX_BOOLEAN_FIELDS
# Plan 2026-11-08 (track A): the turn analysis's two flags and its shape
# (A2/A7), and the citation-support counts (A6) -- closed enum values, flags
# and counts only, never a message or an answer.
_TURN_BOOLEAN_FIELDS = frozenset({"refers_to_attachment", "refers_to_selected_material"})
# 2026-11-10: the attachment-reference question's P(yes), as an integer per mille.
_TURN_INTEGER_FIELDS = frozenset({
    "sub_question_count", "citation_supported_count", "citation_low_support_count", "attachment_probability_permille",
})
_FINITE_VALUES["question_scope"] = frozenset({"passage", "whole_document", "whole_course"})
_FINITE_VALUES["citation_support_status"] = frozenset({"off", "scored", "unavailable"})
_BOOLEAN_FIELDS = _BOOLEAN_FIELDS | _TURN_BOOLEAN_FIELDS
_INTEGER_FIELDS = _INTEGER_FIELDS | _TURN_INTEGER_FIELDS
_SAFE_FIELDS = (
    _SAFE_FIELDS | _TURN_BOOLEAN_FIELDS | _TURN_INTEGER_FIELDS | {"question_scope", "citation_support_status"}
)
# Plan 2026-11-10 (phase 1): one ``job_transition`` line per durable job state
# change (accept, claim, reschedule, fail, complete, deliver), so a job's whole
# life is readable from the log.  The values are code identifiers: the
# repository method, the stored failure kind and a result label -- lowercase
# snake_case, bounded, never free text.
_CODE_LABEL = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CODE_LABEL_FIELDS = frozenset({"transition", "transition_failure_kind", "transition_result", "refusal_reason", "route_label"})
_EVENTS = _EVENTS | {"job_transition", "mobile_refusal", "raven_inbox_message", "frappe_call", "retrieval_counts"}
_SAFE_FIELDS = _SAFE_FIELDS | _CODE_LABEL_FIELDS
# Plan 2026-11-10 (phase 1), the remaining per-step lines: the GPU server's
# per-request line, the retrieval funnel counts, a Frappe call's timing and
# the client's own request id (an opaque UUID, never echoed back as text).
_EVENTS = _EVENTS | {"gpu_request"}
_PHASE1_INTEGER_FIELDS = frozenset({
    "batch_size", "queue_wait_ms", "candidates_in", "after_floor", "after_diversity", "near_duplicates_dropped",
    "neighbors_added", "sub_queries", "kept", "sql_queries", "sql_ms", "sql_slowest_ms",
})
_INTEGER_FIELDS = _INTEGER_FIELDS | _PHASE1_INTEGER_FIELDS
_OPAQUE_ID_FIELDS = _OPAQUE_ID_FIELDS | {"client_request_id", "message_id"}
_SAFE_FIELDS = _SAFE_FIELDS | _PHASE1_INTEGER_FIELDS | {"client_request_id", "message_id", "sql_slowest_name"}
_CODE_LABEL_FIELDS = _CODE_LABEL_FIELDS | {"sql_slowest_name"}
# The allowlist sync test (``test/scr/test_observability_allowlist_sync.py``)
# found these emitted names missing, so their lines became ``unknown`` or lost
# fields; they are registered here once.
_EVENTS = _EVENTS | {"prompt_window_estimate_exceeded", "pending_files", "prompt_tokenizer_fallback"}
_STAGES = _STAGES | {"native_image_prompt", "prompt_budget"}
_CODE_LABEL_FIELDS = _CODE_LABEL_FIELDS | {"counter", "fallback"}
_INTEGER_FIELDS = _INTEGER_FIELDS | {"file_count", "ready_count"}
_SAFE_FIELDS = _SAFE_FIELDS | {"counter", "fallback", "file_count", "ready_count"}
_FINITE_VALUES["job_phase"] = _FINITE_VALUES["job_phase"] | {
    "native_attachment_reference", "native_question_plan", "native_turn_analysis",
}
_EVENTS = _EVENTS | {"job_sql_summary"}
# Plan 2026-11-23 (Part 4): the replay store's nonce write -- a retry, a retry
# that found its own earlier write, or every attempt failed.  A code label, the
# attempt count, the time and an exception class; never the nonce or the key.
_EVENTS = _EVENTS | {"replay_store"}
_STAGES = _STAGES | {"redis_request", "qdrant_request", "embeddings", "qdrant_upsert", "publish", "lms_sync"}
_STAGES = _STAGES | {"lms_catalogue_read", "lms_catalogue_import", "lms_withdrawal", "lms_resource_sync", "lms_reindex"}
_FINITE_VALUES["http_method"] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "unknown"})
_FINITE_VALUES["redis_operation"] = REDIS_OPERATIONS | {"unknown"}
_FINITE_VALUES["qdrant_operation"] = QDRANT_OPERATIONS | {"unknown"}
_SAFE_FIELDS = _SAFE_FIELDS | {"http_method", "redis_operation", "qdrant_operation"}
# Plan 2026-11-23, Part 3 (أ): one pinned connection for a database-only stretch.
_STAGES = _STAGES | {"db_connection_pin", "lease_release", "claimed_worker"}
_CODE_LABEL_FIELDS = _CODE_LABEL_FIELDS | {"sql_name"}
_SAFE_FIELDS = _SAFE_FIELDS | {"sql_name"}
_MAX_ERROR_FRAMES = 64


def _safe_exception_location(error: BaseException) -> dict[str, str | int]:
    """Find the deepest app frame in a bounded scan, without rendering a traceback.

    Only code metadata under this installed ``scr`` package is eligible.
    External paths, source lines, exception text, locals and chained exception
    values are never read or emitted. Diagnostics must not alter error handling.
    """

    location: dict[str, str | int] = {}
    try:
        frame = error.__traceback__
        for _ in range(_MAX_ERROR_FRAMES):
            if frame is None:
                break
            code = frame.tb_frame.f_code
            try:
                relative = Path(code.co_filename).resolve().relative_to(_APP_CODE_ROOT)
            except (OSError, RuntimeError, ValueError):
                frame = frame.tb_next
                continue
            if relative.suffix == ".py":
                candidate = {
                    "error_module": "scr." + ".".join(relative.with_suffix("").parts),
                    "error_function": code.co_name,
                    "error_line": frame.tb_lineno,
                }
                if all(_safe_scalar(key, value) not in (None, _REDACTED) for key, value in candidate.items()):
                    location = candidate
            frame = frame.tb_next
    except Exception:
        pass
    return location

# A request/task owns this immutable mapping.  It intentionally holds only
# opaque identifiers already accepted by the allowlist below; neither a prompt
# nor an exception object can enter ambient log context.
_CORRELATION_FIELDS: ContextVar[dict[str, str]] = ContextVar("rag_correlation_fields", default={})
_TRACE_LINK: ContextVar[dict[str, str]] = ContextVar("rag_trace_link", default={})


def operational_stages_enabled() -> bool:
    return metrics_active() or operational_otel.get_provider() is not None


@dataclass(frozen=True, slots=True)
class CorrelationBinding:
    """Opaque handle returned by :func:`bind_correlation_context`."""

    token: Token[dict[str, str]]


def bind_correlation_context(**fields: Any) -> CorrelationBinding:
    """Bind validated correlation identifiers for this task/request context.

    The API deliberately accepts the same tiny field vocabulary as
    ``log_metric`` and drops every other value.  Call ``reset`` in a finally
    block (or use ``correlation_context``) to avoid leaking identity across a
    reused worker task.
    """

    merged = dict(_CORRELATION_FIELDS.get())
    for key, value in fields.items():
        if key not in _SAFE_FIELDS:
            continue
        safe = _safe_scalar(key, value)
        if isinstance(safe, str) and safe != _REDACTED:
            merged[key] = safe
    return CorrelationBinding(_CORRELATION_FIELDS.set(merged))


def reset_correlation_context(binding: CorrelationBinding) -> None:
    """Restore the context that preceded a successful bind."""

    _CORRELATION_FIELDS.reset(binding.token)


def current_correlation_context() -> Mapping[str, str]:
    """Return a copy of the safe ambient identifiers for durable hand-off."""

    result = dict(_CORRELATION_FIELDS.get())
    result.update(_TRACE_LINK.get())
    return result


@dataclass(slots=True)
class ObservabilitySpan:
    """A local OTel span and its durable W3C child link."""

    span: Any
    traceparent: str
    trace_id: str
    _binding: CorrelationBinding
    _trace_token: Token[dict[str, str]]
    _otel_detach: Any
    _otel_token: Any
    _ended: bool = field(default=False, init=False, repr=False)

    def mark_error(self, error: BaseException) -> None:
        """Mark a span failed without ending or resetting its context."""

        from opentelemetry.trace.status import Status, StatusCode
        self.span.set_status(Status(StatusCode.ERROR))
        self.span.set_attribute("error.class", type(error).__name__)

    def end(self, error: BaseException | None = None) -> None:
        if self._ended:
            return
        self._ended = True
        if error is not None:
            try:
                self.mark_error(error)
            except Exception:
                pass
        try:
            self.span.end()
        except Exception:
            pass
        try:
            self._otel_detach(self._otel_token)
        except Exception:
            pass
        try:
            _TRACE_LINK.reset(self._trace_token)
        except Exception:
            pass
        try:
            reset_correlation_context(self._binding)
        except Exception:
            pass

    def __enter__(self) -> "ObservabilitySpan":
        return self

    def __exit__(self, _type: Any, value: Any, _traceback: Any) -> bool:
        self.end(value if isinstance(value, BaseException) else None)
        return False


class _FallbackOtelSpan:
    """No-op local span used only when OTel construction is unavailable."""

    def set_status(self, _status: Any) -> None:
        return None

    def set_attribute(self, _key: str, _value: Any) -> None:
        return None

    def end(self) -> None:
        return None


def _fallback_observability_span(*, traceparent: str | None, fields: Mapping[str, Any]) -> ObservabilitySpan:
    parent = validate_traceparent(traceparent)
    trace_id = parent.split("-")[1] if parent else uuid4().hex
    local_traceparent = f"00-{trace_id}-{uuid4().hex[:16]}-01"
    trace_token = _TRACE_LINK.set({"traceparent": local_traceparent, "span_id": local_traceparent.split("-")[2]})
    log_metric("stage_failure", stage="unknown", outcome="failure", error_class="ObservabilityUnavailable", error_code="telemetry_degraded")
    return ObservabilitySpan(
        span=_FallbackOtelSpan(),
        traceparent=local_traceparent,
        trace_id=trace_id,
        _binding=bind_correlation_context(trace_id=trace_id, **fields),
        _trace_token=trace_token,
        _otel_detach=lambda _token: None,
        _otel_token=None,
    )


def start_observability_span(name: str, *, traceparent: str | None = None, **fields: Any) -> ObservabilitySpan:
    """Create a real OTel span, falling back to safe local correlation.

    A persisted traceparent is reconstructed as a remote parent in a worker.
    No exporter endpoint is selected here. Any SDK failure is isolated from
    request and worker control flow; the fallback keeps a valid local trace
    link without claiming an exported distributed span.
    """

    if not isinstance(name, str) or not _SAFE_OPAQUE_ID.fullmatch(name):
        name = "unknown"
    span: Any | None = None
    otel_context: Any | None = None
    otel_token: Any | None = None
    try:
        from opentelemetry import context as imported_context, trace
        from opentelemetry.propagate import inject
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        otel_context = imported_context
        if trace.get_tracer_provider().__class__.__name__ == "ProxyTracerProvider":
            trace.set_tracer_provider(TracerProvider())
        parent = validate_traceparent(traceparent)
        parent_context = TraceContextTextMapPropagator().extract({"traceparent": parent}) if parent else None
        provider = operational_otel.get_provider() or trace.get_tracer_provider()
        if operational_otel.get_provider() is not None and safe_field_value("request_id", fields.get("request_id")) is None and not _CORRELATION_FIELDS.get().get("request_id"):
            fields["request_id"] = uuid4().hex
        span = provider.get_tracer("raven.observability").start_span(name, context=parent_context)
        context = span.get_span_context()
        trace_id = f"{context.trace_id:032x}"
        span_context = trace.set_span_in_context(span, parent_context)
        otel_token = otel_context.attach(span_context)
        carrier: dict[str, str] = {}
        inject(carrier, context=span_context)
        child_traceparent = validate_traceparent(carrier.get("traceparent"))
        if child_traceparent is None:
            raise RuntimeError("OpenTelemetry produced an invalid traceparent")
        trace_token = _TRACE_LINK.set({"traceparent": child_traceparent, "span_id": f"{context.span_id:016x}"})
        return ObservabilitySpan(
            span=span,
            traceparent=child_traceparent,
            trace_id=trace_id,
            _binding=bind_correlation_context(trace_id=trace_id, **fields),
            _trace_token=trace_token,
            _otel_detach=otel_context.detach,
            _otel_token=otel_token,
        )
    except Exception:
        if otel_context is not None and otel_token is not None:
            try:
                otel_context.detach(otel_token)
            except Exception:
                pass
        if span is not None:
            try:
                span.end()
            except Exception:
                pass
        return _fallback_observability_span(traceparent=traceparent, fields=fields)

def outbound_trace_headers() -> Mapping[str, str]:
    """Return the active traceparent for a trusted signed outbound request.

    This is unsigned correlation metadata and does not extend the service-auth
    envelope. Callers add it before transport; receivers validate and use it
    only after existing service authentication succeeds.
    """

    traceparent = _TRACE_LINK.get().get("traceparent")
    headers = {"traceparent": traceparent} if validate_traceparent(traceparent) else {}
    if headers and operational_otel.get_provider() is not None:
        for field in ("request_id", "job_id"):
            value = safe_field_value(field, _CORRELATION_FIELDS.get().get(field))
            if isinstance(value, str):
                headers[f"x-rag-{field.replace('_', '-')}"] = value
    return headers


def trusted_trace_fields(headers: Mapping[str, str]) -> dict[str, str]:
    """Validate correlation metadata only AFTER existing service authentication."""
    if operational_otel.get_provider() is None:
        return {}
    fields = {}
    for field in ("request_id", "job_id"):
        value = safe_field_value(field, headers.get(f"x-rag-{field.replace('_', '-')}"))
        if isinstance(value, str):
            fields[field] = value
    return fields


@contextmanager
def correlation_context(**fields: Any) -> Iterator[None]:
    """Scope safe correlation identifiers to one synchronous/async context."""

    binding = bind_correlation_context(**fields)
    try:
        yield
    finally:
        reset_correlation_context(binding)


def _safe_log_site(record: logging.LogRecord) -> dict[str, str | int]:
    """The code site of a plain log call, only when it lives in this package."""

    try:
        relative = Path(record.pathname).resolve().relative_to(_APP_CODE_ROOT)
    except (OSError, ValueError, TypeError):
        return {}
    module = ".".join(("scr", *relative.with_suffix("").parts))
    site: dict[str, str | int] = {}
    if len(module) <= 256 and _ERROR_MODULE.fullmatch(module):
        site["log_module"] = module
    function = record.funcName
    if isinstance(function, str) and _EXCEPTION_NAME.fullmatch(function):
        site["log_function"] = function
    if isinstance(record.lineno, int) and 0 < record.lineno <= 10_000_000:
        site["log_line"] = record.lineno
    return site


def _ambient_identifiers() -> dict[str, int | str | bool]:
    """The safe correlation identifiers bound to the current context."""

    merged: dict[str, Any] = dict(_CORRELATION_FIELDS.get())
    merged.update(_TRACE_LINK.get())
    ambient: dict[str, int | str | bool] = {}
    for key, value in merged.items():
        if key in _SAFE_FIELDS:
            safe = _safe_scalar(key, value)
            if safe is not None and safe != _REDACTED:
                ambient[key] = safe
    return ambient


class _JsonMetricFormatter(logging.Formatter):
    """Emit one JSON object and never render a raw log message or exception."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "event": "application_log",
            "level": record.levelname.lower(),
            "logger": record.name if _SAFE_OPAQUE_ID.fullmatch(record.name) else "unknown",
            "timestamp_utc": _utc_timestamp(),
        }
        # ``log_metric`` uses this exact controlled shape.  Any other logger
        # message is intentionally represented without its message/arguments.
        if record.msg == "rag_metric %s" and record.args:
            try:
                candidate = json.loads(record.args[0])
                if isinstance(candidate, dict):
                    event = candidate.pop("event", "unknown")
                    payload = _safe_payload(event, candidate)
            except (TypeError, ValueError):
                pass
        else:
            # Plan 2026-11-10 (phase 1): a plain ``LOGGER.x(...)`` line used to
            # leave only ``application_log``.  It now names its code site (module,
            # function, line, all from this package, never the message or its
            # arguments) and carries the ambient request/job/trace identifiers,
            # so the source line and the request it served are both findable.
            payload.update(_safe_log_site(record))
            payload.update(_ambient_identifiers())
        if record.exc_info:
            error = record.exc_info[1]
            if error is not None:
                payload.setdefault("error_class", _safe_scalar("error_class", type(error).__name__))
                payload.update(_safe_exception_location(error))
        payload.setdefault("level", record.levelname.lower())
        payload.setdefault("logger", record.name if _SAFE_OPAQUE_ID.fullmatch(record.name) else "unknown")
        payload.setdefault("timestamp_utc", _utc_timestamp())
        payload.setdefault("schema_version", _SCHEMA_VERSION)
        payload.setdefault("service", _SERVICE_NAME)
        payload.setdefault("environment", _ENVIRONMENT)
        return structlog.processors.JSONRenderer(sort_keys=True)(None, "info", payload)


class _BoundedJsonHandler(logging.Handler):
    """Best-effort JSON sink that never blocks application work on I/O.

    A full queue drops the newest observability record.  It must never delay a
    response, worker lease, or model stream.  The process' Docker log driver
    remains responsible for retention and rotation.
    """

    def __init__(self, stream: Any, *, capacity: int = 2_048) -> None:
        super().__init__(logging.INFO)
        self._stream = stream
        self._queue: Queue[str] = Queue(maxsize=capacity)
        self._stopped = Event()
        self.dropped_records = 0
        self._worker = Thread(target=self._drain, name="safe-json-log", daemon=True)
        self._worker.start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            rendered = self.format(record)
            dropped = self.dropped_records
            if dropped:
                payload = json.loads(rendered)
                payload["dropped_records"] = dropped
                rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            self._queue.put_nowait(rendered)
            if dropped:
                self.dropped_records = 0
        except Full:
            self.dropped_records += 1
        except Exception:
            # Handler errors and saturation are intentionally invisible to the
            # request path.  Writing their text would itself be unsafe.
            return

    def _drain(self) -> None:
        # Finish work already accepted at shutdown. The caller never waits for
        # an unbounded stream flush; this daemon owns potentially slow I/O.
        while not self._stopped.is_set() or not self._queue.empty():
            try:
                item = self._queue.get(timeout=0.1)
            except Empty:
                continue
            try:
                self._stream.write(item + "\n")
                self._stream.flush()
            except Exception:
                pass
            finally:
                self._queue.task_done()

    def flush(self) -> None:
        # Never busy-wait or invoke destination I/O on a request path. The
        # daemon writer owns draining; shutdown uses the bounded join below.
        return None

    def close(self) -> None:
        self.flush()
        self._stopped.set()
        self._worker.join(timeout=0.1)
        super().close()


def configure_observability_identity(*, service_name: str, environment: str) -> None:
    """Set fixed process identity for rendered JSON records.

    Identity is never read from a request, URL, or arbitrary deployment path.
    Unknown values become a stable non-sensitive label instead.
    """

    global _SERVICE_NAME, _ENVIRONMENT
    _SERVICE_NAME = service_name if isinstance(service_name, str) and _SAFE_OPAQUE_ID.fullmatch(service_name) else "unknown"
    _ENVIRONMENT = environment if environment in {"production", "isolated", "development"} else "unknown"
    configure_sql_stage_log(SqlStageLogSettings.from_env(os.environ))
    from scr.operational_metrics import configure_private_exporter
    configure_private_exporter()
    if operational_otel.get_provider() is None:
        operational_otel.configure(OtelSettings.from_env(os.environ, service_name=_SERVICE_NAME))
    if operational_otel.get_provider() is not None:
        configure_safe_namespace_logging("opentelemetry", "grpc")


def suppress_unsafe_transport_loggers() -> None:
    """Prevent Uvicorn access/error records from serializing raw target URLs.

    Application exceptions are emitted through the safe application metrics
    path.  This function deliberately leaves SQL/HTTP client namespaces alone
    rather than enabling their verbose diagnostics globally.
    """

    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    access.disabled = True
    # Keep startup/crash diagnostics observable, but drop raw message text and
    # exception values through the same JSON formatter as application logs.
    target = logging.getLogger("uvicorn.error")
    target.disabled = False
    target.setLevel(logging.INFO)
    target.propagate = False
    if not any(getattr(handler, _HANDLER_MARKER, False) for handler in target.handlers):
        target.handlers.clear()
        handler = _BoundedJsonHandler(sys.stderr)
        setattr(handler, _HANDLER_MARKER, True)
        handler.setFormatter(_JsonMetricFormatter())
        target.addHandler(handler)


def configure_safe_namespace_logging(*names: str, stream: Any | None = None) -> None:
    """Enable INFO for selected application namespaces with UTC console output.

    This deliberately configures only callers named by the application.  It
    neither changes root logging nor enables noisy HTTP client namespaces that
    can expose request URLs, headers, or diagnostic bodies.
    """

    destination = stream if stream is not None else sys.stderr
    for name in names:
        target = logging.getLogger(name)
        # ``log_metric`` calls this on every line.  ``Logger.setLevel`` clears
        # the cache of every logger in the process under logging's global
        # lock, so it runs only when the level really changes (2026-11-10:
        # 278k cache sweeps, 8% of a burst bench's CPU, before this guard).
        if target.level != logging.INFO:
            target.setLevel(logging.INFO)
        target.propagate = False
        handler = next(
            (candidate for candidate in target.handlers if getattr(candidate, _HANDLER_MARKER, False)),
            None,
        )
        if handler is None:
            handler = _BoundedJsonHandler(destination)
            setattr(handler, _HANDLER_MARKER, True)
            handler.setFormatter(_JsonMetricFormatter())
            target.addHandler(handler)
        if handler.level != logging.INFO:
            handler.setLevel(logging.INFO)


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_trace_id(trace_id: str | None) -> str:
    if isinstance(trace_id, str) and _SAFE_TRACE.fullmatch(trace_id):
        return trace_id
    return uuid4().hex


def validate_traceparent(value: str | None) -> str | None:
    """Accept only canonical W3C v00 traceparent values with nonzero ids."""

    if not isinstance(value, str):
        return None
    matched = _TRACEPARENT.fullmatch(value)
    if matched is None:
        return None
    trace_id, span_id, flags = matched.groups()
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return f"00-{trace_id}-{span_id}-{flags}"


def _safe_scalar(key: str, value: Any) -> int | str | bool | None:
    """Return constrained metadata, never an arbitrary input representation."""
    if key == "error_module":
        return value if isinstance(value, str) and len(value) <= 256 and _ERROR_MODULE.fullmatch(value) else _REDACTED
    if key == "error_function":
        return value if isinstance(value, str) and (_EXCEPTION_NAME.fullmatch(value) or value in {"<module>", "<lambda>", "<listcomp>", "<dictcomp>", "<setcomp>", "<genexpr>"}) else _REDACTED
    if key == "error_line":
        return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 10_000_000 else None
    if key in _INTEGER_FIELDS:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    if key == "outcome":
        return value if isinstance(value, str) and value in _OUTCOMES else None
    if key == "stage":
        return value if isinstance(value, str) and value in _STAGES else None
    if key == "status":
        return value if isinstance(value, str) and value in _STATUSES else None
    if key == "timestamp_utc":
        return value if isinstance(value, str) and _UTC_TIMESTAMP.fullmatch(value) else None
    if key == "trace_id":
        return value if isinstance(value, str) and _SAFE_TRACE.fullmatch(value) else None
    if key in _CODE_LABEL_FIELDS:
        return value if isinstance(value, str) and _CODE_LABEL.fullmatch(value) else _REDACTED
    if key in {"error_class", "error_type"}:
        return value if isinstance(value, str) and _EXCEPTION_NAME.fullmatch(value) else _REDACTED
    if key in _FINITE_VALUES:
        return value if isinstance(value, str) and value in _FINITE_VALUES[key] else _REDACTED
    if key in _OPAQUE_ID_FIELDS:
        return value if isinstance(value, str) and _SAFE_OPAQUE_ID.fullmatch(value) else _REDACTED
    if key in _BOOLEAN_FIELDS:
        return value if isinstance(value, bool) else None
    if key == "audit_action":
        return value if isinstance(value, str) and _AUDIT_ACTION.fullmatch(value) else _REDACTED
    if key in _AUDIT_UUID_FIELDS:
        return value if isinstance(value, str) and _CANONICAL_UUID.fullmatch(value) else _REDACTED
    return _REDACTED


def _safe_payload(event: str, fields: dict[str, Any]) -> dict[str, int | str | bool]:
    payload: dict[str, int | str | bool] = {"event": event if event in _EVENTS else "unknown"}
    merged: dict[str, Any] = dict(_CORRELATION_FIELDS.get())
    merged.update(_TRACE_LINK.get())
    merged.update(fields)
    for key, value in merged.items():
        if key not in _SAFE_FIELDS:
            continue
        safe = _safe_scalar(key, value)
        if safe is not None:
            payload[key] = safe
    return payload


def safe_field_value(key: str, value: Any) -> int | str | bool | None:
    """Return ``value`` exactly as this module's field policy emits it, else ``None``.

    The public, read-only view of the one safe-field policy, for an outbound
    exporter that must not write a second one (``scr/trace_redaction.py``,
    plan rule ق-د).  Unknown keys, rejected values and values this policy
    would render as ``[redacted]`` all come back as ``None``: a caller can
    only drop a field, never forward a placeholder that implies a value.
    Unlike ``log_metric`` it merges no ambient correlation context.
    """

    if not isinstance(key, str) or key not in _SAFE_FIELDS:
        return None
    safe = _safe_scalar(key, value)
    return None if safe is None or safe == _REDACTED else safe


#: The per-SQL stages ``scr.DB.database`` times (connection, query, transaction).
_SQL_STAGES = frozenset({"sql_connection_acquire", "sql_pool_wait", "sql_query", "sql_transaction", "sql_transaction_scope"})
SqlStageLogMode = Literal["full", "slow"]
_SQL_STAGE_LOG_MODES: tuple[SqlStageLogMode, ...] = ("full", "slow")
_SQL_STAGE_LOG_SLOW_MS_MAX = 60_000
_LOG_DETAIL_LEVELS = ("standard", "full")


@dataclass(frozen=True, slots=True)
class SqlStageLogSettings:
    """Which per-SQL stage records reach the log (capacity review 2026-11-09, L1).

    Measured: every query, pool checkout and transaction wrote a begin and an
    end JSON line, about 370 lines and 35% of the application's CPU per
    question (``design/review/load/CAPACITY-3500-REVIEW-20261109.ar.md`` §9.2).
    ``slow`` (default) logs an SQL stage only when it ends at or above
    ``slow_ms`` or fails; ``full`` logs every begin and end as before.  Either
    way every record still reaches ``scr.operational_metrics`` (the stage
    counters and duration histograms) and the trace stage timings, so only the
    log line is skipped.
    """

    mode: SqlStageLogMode = "slow"
    #: Two orders of magnitude above the measured query time (0-1 ms locally).
    slow_ms: int = 100

    def __post_init__(self) -> None:
        if self.mode not in _SQL_STAGE_LOG_MODES:
            raise ValueError(f"RAG_SQL_STAGE_LOG must be one of {', '.join(_SQL_STAGE_LOG_MODES)}")
        if isinstance(self.slow_ms, bool) or not isinstance(self.slow_ms, int) or not 0 <= self.slow_ms <= _SQL_STAGE_LOG_SLOW_MS_MAX:
            raise ValueError(f"RAG_SQL_STAGE_LOG_SLOW_MS must be an integer 0..{_SQL_STAGE_LOG_SLOW_MS_MAX}")

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> "SqlStageLogSettings":
        # ``RAG_LOG_DETAIL=full`` (plan 2026-11-10, phase 1) is the one switch
        # for a deep-debug window: it turns every per-SQL line on unless
        # ``RAG_SQL_STAGE_LOG`` names a mode itself.
        detail = (environ.get("RAG_LOG_DETAIL") or "standard").strip()
        if detail not in _LOG_DETAIL_LEVELS:
            raise ValueError(f"RAG_LOG_DETAIL must be one of {', '.join(_LOG_DETAIL_LEVELS)}")
        mode = (environ.get("RAG_SQL_STAGE_LOG") or ("full" if detail == "full" else "slow")).strip()
        raw = (environ.get("RAG_SQL_STAGE_LOG_SLOW_MS") or "100").strip()
        try:
            slow_ms = int(raw)
        except ValueError:
            raise ValueError(f"RAG_SQL_STAGE_LOG_SLOW_MS must be an integer 0..{_SQL_STAGE_LOG_SLOW_MS_MAX}") from None
        return cls(mode=mode, slow_ms=slow_ms)  # type: ignore[arg-type]


_SQL_STAGE_LOG = SqlStageLogSettings()


def configure_sql_stage_log(settings: SqlStageLogSettings) -> None:
    """Set the process's SQL stage log policy (read once at the entry point)."""

    global _SQL_STAGE_LOG
    if not isinstance(settings, SqlStageLogSettings):
        raise TypeError("configure_sql_stage_log needs SqlStageLogSettings")
    _SQL_STAGE_LOG = settings


def _sql_stage_line_skipped(event: str, payload: Mapping[str, Any]) -> bool:
    """Whether ``slow`` mode leaves this SQL stage record out of the log."""

    settings = _SQL_STAGE_LOG
    if settings.mode == "full" or payload.get("stage") not in _SQL_STAGES or event == "stage_failure":
        return False
    if event == "stage_begin":
        return True
    duration = payload.get("duration_ms")
    if isinstance(duration, bool) or not isinstance(duration, int):
        return True
    return duration < settings.slow_ms


@dataclass(slots=True)
class SqlJobStats:
    """SQL work done for one job attempt (plan 2026-11-10, phase 1).

    The per-query lines stay off in ``slow`` mode (35% of the CPU, L1); this
    one summary per job keeps the count, the total and the slowest statement.
    """

    queries: int = 0
    total_ms: int = 0
    slowest_ms: int = 0
    slowest_name: str = ""


_SQL_JOB_STATS: ContextVar[SqlJobStats | None] = ContextVar("rag_sql_job_stats", default=None)


@contextmanager
def sql_job_summary(**fields: Any) -> Iterator[SqlJobStats]:
    """Count the SQL of this context and emit one ``job_sql_summary`` at the end."""

    stats = SqlJobStats()
    token = _SQL_JOB_STATS.set(stats)
    try:
        yield stats
    finally:
        _SQL_JOB_STATS.reset(token)
        summary: dict[str, Any] = {
            "sql_queries": stats.queries, "sql_ms": stats.total_ms, "sql_slowest_ms": stats.slowest_ms,
        }
        if stats.slowest_name:
            summary["sql_slowest_name"] = stats.slowest_name
        log_metric("job_sql_summary", **summary, **fields)


def _count_sql(event: str, payload: Mapping[str, Any]) -> None:
    stats = _SQL_JOB_STATS.get()
    if stats is None or event == "stage_begin" or payload.get("stage") != "sql_query":
        return
    duration = payload.get("duration_ms")
    if isinstance(duration, bool) or not isinstance(duration, int):
        return
    stats.queries += 1
    stats.total_ms += duration
    if duration >= stats.slowest_ms:
        stats.slowest_ms = duration
        name = payload.get("sql_name")
        if isinstance(name, str) and name != _REDACTED:
            stats.slowest_name = name


def log_metric(event: str, **fields: Any) -> bool:
    """Emit allowlisted scalar metadata and never raise on handler failure."""
    try:
        # The metrics namespace owns its single UTC handler, so workers and
        # web processes do not depend on a root logger configuration.
        configure_safe_namespace_logging(logger.name)
        payload = _safe_payload(event, fields)
        try:
            operational_otel.observe_stage(payload, traceparent=_TRACE_LINK.get().get("traceparent"))
        except Exception:
            pass
        from scr.operational_metrics import observe_safe_event
        observe_safe_event(payload)
        _count_sql(event, payload)
        if _sql_stage_line_skipped(event, payload):
            return True
        is_failure = event == "stage_failure" or payload.get("outcome") == "failure"
        # A slow SQL stage reaching here in ``slow`` mode is always worth a line,
        # even from a background loop with no request or job bound (it was
        # demoted to DEBUG and lost).  Only ``full`` mode demotes idle SQL.
        idle_sql = (
            _SQL_STAGE_LOG.mode == "full"
            and payload.get("stage") in _SQL_STAGES
            and "request_id" not in payload
            and "job_id" not in payload
        )
        emit = logger.error if is_failure else logger.debug if idle_sql else logger.info
        emit("rag_metric %s", json.dumps(payload, sort_keys=True, separators=(",", ":")))
    except Exception:
        # Telemetry must not make a request, worker, or callback fail.
        return False
    return True


@dataclass(slots=True)
class SafeStageTimer:
    """Emit a begin and a single terminal record with monotonic duration."""

    stage: str
    trace_id: str
    _started_ns: int = field(repr=False)
    _begin_fields: dict[str, Any] = field(default_factory=dict, repr=False)
    _finished: bool = field(default=False, init=False, repr=False)

    @classmethod
    def begin(cls, stage: str, /, *, trace_id: str | None = None, **fields: Any) -> "SafeStageTimer":
        safe_stage = stage if isinstance(stage, str) and stage in _STAGES else "unknown"
        ambient_trace_id = current_correlation_context().get("trace_id")
        if operational_otel.get_provider() is not None and ambient_trace_id and not (isinstance(trace_id, str) and _SAFE_TRACE.fullmatch(trace_id)):
            # Older API adapters supplied a UUID request id as trace_id.
            # In export mode keep the established API trace instead.
            trace_id = ambient_trace_id
        payload = dict(fields)
        for reserved in ("stage", "trace_id", "outcome", "duration_ms", "timestamp_utc"):
            payload.pop(reserved, None)
        timer = cls(
            stage=safe_stage,
            trace_id=_new_trace_id(trace_id if trace_id is not None else ambient_trace_id),
            _started_ns=time.monotonic_ns(),
            _begin_fields=payload,
        )
        log_metric("stage_begin", stage=safe_stage, trace_id=timer.trace_id, timestamp_utc=_utc_timestamp(), **payload)
        return timer

    def end(self, *, outcome: Literal["success", "failure", "cancelled"] = "success", **fields: Any) -> bool:
        """Emit the first terminal state; repeated terminal calls are ignored."""
        if self._finished:
            return False
        self._finished = True
        duration_ms = max(0, (time.monotonic_ns() - self._started_ns) // 1_000_000)
        payload = dict(self._begin_fields)
        payload.update(fields)
        for reserved in ("stage", "trace_id", "outcome", "duration_ms", "timestamp_utc"):
            payload.pop(reserved, None)
        return log_metric(
            "stage_end" if outcome != "failure" else "stage_failure",
            stage=self.stage,
            trace_id=self.trace_id,
            outcome=outcome,
            duration_ms=duration_ms,
            timestamp_utc=_utc_timestamp(),
            **payload,
        )

    def fail(self, error: BaseException | None = None, **fields: Any) -> bool:
        """Log class and bounded app location; never error messages or locals."""
        fields.pop("outcome", None)
        if error is not None:
            fields["error_type"] = error.__class__.__name__
            fields.update(_safe_exception_location(error))
        return self.end(outcome="failure", **fields)

    def __enter__(self) -> "SafeStageTimer":
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, _traceback: Any) -> bool:
        if exc is None:
            self.end()
        elif isinstance(exc, asyncio.CancelledError):
            self.end(outcome="cancelled")
        else:
            self.fail(exc)
        return False
