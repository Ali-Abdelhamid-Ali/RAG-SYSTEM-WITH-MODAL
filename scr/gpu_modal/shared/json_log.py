"""Safe one-line JSON logs for the GPU service (plan 2026-11-10, phase 1).

The GPU image never imports the application's platform layer, so this module
holds the GPU's own small renderer with the same rules as
``scr.observability``: a closed field allowlist, integers only for numbers,
lowercase snake_case labels, opaque ids and 32-hex trace ids checked by
regex, and never free text (no request text, model output, URL or error
message).  Anything else is dropped or ``[redacted]``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import re
import sys

__all__ = [
    "GPU_SERVICE_NAME",
    "configure_gpu_json_logging",
    "correlation_scope",
    "emit",
    "safe_request_id",
    "trace_id_from_traceparent",
]

GPU_SERVICE_NAME = "gpu-query"
SCHEMA_VERSION = "1"
REDACTED = "[redacted]"
_CODE_LABEL = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_OPAQUE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_TRACE_ID = re.compile(r"^[0-9a-f]{32}$")
_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_EXCEPTION_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_EVENTS = frozenset({"gpu_request"})
_INTEGER_FIELDS = frozenset({
    "http_status", "duration_ms", "queue_wait_ms", "batch_size", "count",
    "prompt_tokens", "completion_tokens", "cached_tokens",
})
_LABEL_FIELDS = frozenset({"route_label", "refusal_reason"})
_OUTCOMES = frozenset({"success", "failure", "cancelled"})
_ENVIRONMENTS = frozenset({"production", "isolated", "development"})
_METRICS_LOGGER = logging.getLogger("rag.gpu_metrics")
_HANDLER_MARKER = "rag_gpu_json"
_environment = "unknown"
_CORRELATION: ContextVar[Mapping[str, str]] = ContextVar("rag_gpu_correlation", default={})


def _safe_field(key: str, value: object) -> object | None:
    if key in _INTEGER_FIELDS:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    if key in _LABEL_FIELDS:
        return value if isinstance(value, str) and _CODE_LABEL.fullmatch(value) else REDACTED
    if key == "request_id":
        return value if isinstance(value, str) and _OPAQUE_ID.fullmatch(value) else REDACTED
    if key == "trace_id":
        return value if isinstance(value, str) and _TRACE_ID.fullmatch(value) else None
    if key == "outcome":
        return value if value in _OUTCOMES else None
    if key == "error_class":
        return value if isinstance(value, str) and _EXCEPTION_NAME.fullmatch(value) else REDACTED
    return None


def _base(event: str, level: str) -> dict[str, object]:
    return {
        "event": event,
        "level": level,
        "service": GPU_SERVICE_NAME,
        "environment": _environment,
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }


def render(event: str, fields: Mapping[str, object]) -> tuple[str, bool]:
    """The JSON line for ``event`` and whether it reports a failure."""

    merged = {**_CORRELATION.get(), **fields}
    failure = merged.get("outcome") == "failure"
    payload = _base(event if event in _EVENTS else "unknown", "error" if failure else "info")
    for key, value in merged.items():
        safe = _safe_field(key, value)
        if safe is not None:
            payload[key] = safe
    return json.dumps(payload, sort_keys=True, separators=(",", ":")), failure


class _PlainMessageHandler(logging.Handler):
    """Writes an already-safe line to the current ``sys.stderr``."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            sys.stderr.write(record.getMessage() + "\n")
            sys.stderr.flush()
        except Exception:
            return


def emit(event: str, **fields: object) -> None:
    """Write one safe line; logging never fails the request."""

    try:
        if not _METRICS_LOGGER.handlers:
            _METRICS_LOGGER.addHandler(_PlainMessageHandler())
            _METRICS_LOGGER.setLevel(logging.INFO)
            _METRICS_LOGGER.propagate = False
        line, failure = render(event, fields)
        (_METRICS_LOGGER.error if failure else _METRICS_LOGGER.info)(line)
    except Exception:
        return


class _SafeRecordFormatter(logging.Formatter):
    """A plain logger record as JSON: its code site and ambient ids, never its message."""

    def format(self, record: logging.LogRecord) -> str:
        payload = _base("application_log", record.levelname.lower())
        payload["logger"] = record.name if _OPAQUE_ID.fullmatch(record.name) else "unknown"
        payload["function"] = record.funcName if _EXCEPTION_NAME.fullmatch(record.funcName or "") else "unknown"
        payload["line"] = record.lineno if isinstance(record.lineno, int) else 0
        if record.exc_info and record.exc_info[1] is not None:
            payload["error_class"] = _safe_field("error_class", type(record.exc_info[1]).__name__)
        for key, value in _CORRELATION.get().items():
            safe = _safe_field(key, value)
            if safe is not None:
                payload[key] = safe
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def configure_gpu_json_logging(*, environment: str, logger_names: Sequence[str] = ()) -> None:
    """Fix the process environment and render ``logger_names`` as safe JSON."""

    global _environment
    _environment = environment if environment in _ENVIRONMENTS else "unknown"
    for name in logger_names:
        target = logging.getLogger(name)
        target.setLevel(logging.INFO)
        target.propagate = False
        if not any(getattr(handler, _HANDLER_MARKER, False) for handler in target.handlers):
            handler = logging.StreamHandler(sys.stderr)
            setattr(handler, _HANDLER_MARKER, True)
            handler.setFormatter(_SafeRecordFormatter())
            target.addHandler(handler)


@contextmanager
def correlation_scope(*, request_id: str | None, trace_id: str | None) -> Iterator[None]:
    """Bind the request's validated ids to every line written in this context."""

    ids = {key: value for key, value in (("request_id", request_id), ("trace_id", trace_id)) if value}
    token = _CORRELATION.set(ids)
    try:
        yield
    finally:
        _CORRELATION.reset(token)


def safe_request_id(value: str | None) -> str | None:
    """The caller's opaque ``X-Request-ID``, or ``None`` when it is not one."""

    return value if isinstance(value, str) and _OPAQUE_ID.fullmatch(value) else None


def trace_id_from_traceparent(value: str | None) -> str | None:
    """The trace id of a canonical W3C v00 ``traceparent``, else ``None``."""

    if not isinstance(value, str):
        return None
    matched = _TRACEPARENT.fullmatch(value)
    if matched is None or matched.group(1) == "0" * 32 or matched.group(2) == "0" * 16:
        return None
    return matched.group(1)
