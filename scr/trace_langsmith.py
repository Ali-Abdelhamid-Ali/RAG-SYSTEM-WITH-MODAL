"""The LangSmith backend behind the trace redaction boundary (M8.1, 2026-10-12).

What it does
------------
It turns one :class:`~scr.trace_redaction.RedactedTrace` -- the only payload
type an exporter can receive -- into a LangSmith run tree and hands every run
to ``langsmith.Client.create_run``.  The client batches and sends on its own
background thread, so an export never waits on the network; the callers
(:class:`scr.trace_export.BoundedJobTraceSink` and
:class:`scr.trace_export.BoundedIngestionTraceSink`) already run it off the
request path, bounded and drop-when-full.

One answered question becomes::

    rag_answer_job            (chain)      question -> answer
    ├── queue_wait            (chain)
    ├── retrieval             (retriever)  search query -> documents (text, scores, source, rank, cited)
    │   ├── embedding         (embedding)
    │   ├── qdrant_search     (retriever)
    │   ├── rerank            (tool)       reranker scores
    │   └── neighbor_lookup   (tool)
    ├── query_rewrite         (llm)        the auxiliary rewrite model run
    ├── prompt_build          (prompt)     the final prompt messages
    ├── generation            (llm)        prompt -> answer, finish_reason, tokens, model
    └── delivery              (chain)

A title or summary job (M8.2) becomes ``rag_title_job`` / ``rag_summary_job``
with its ``model_run:title`` / ``model_run:summary`` runs; a ``failed`` or
``uncertain`` job carries its failure kind as the root run's error.

One library ingestion attempt becomes ``library_ingestion_job`` with
``extraction`` -> ``chunking`` (every chunk as a document, text cut to 2,000
characters), ``embeddings``, ``qdrant_upsert`` and ``publish``.  A stage the
process did not observe is absent, never invented.

What it never does
------------------
* It never sees an unredacted payload; in ``identifiers_only`` mode every text
  field is already gone before this module runs.
* It never prints, logs or ``repr``\\ s ``LANGSMITH_API_KEY``; the key lives
  only in a ``repr=False`` field and is handed straight to the client.
* It never enables LangChain's ambient auto-tracing.  ``LANGSMITH_TRACING``,
  ``LANGSMITH_TRACING_V2``, ``LANGCHAIN_TRACING`` and ``LANGCHAIN_TRACING_V2``
  set to anything but empty/``false``/``0`` refuse startup while export is
  enabled: they would send LangChain/LangGraph internals to LangSmith around
  the redaction boundary, and the boundary is the only door.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import os
from typing import Any
from uuid import UUID

from scr.trace_redaction import RedactedSpan, RedactedTrace, TraceConfigurationRefused, TraceExportSettings

ENV_API_KEY = "LANGSMITH_API_KEY"
ENV_PROJECT = "LANGSMITH_PROJECT"
DEFAULT_PROJECT = "raven-rag"
#: LangChain's ambient tracing switches.  Any of them on would trace around
#: the boundary, so they refuse startup while export is enabled.
AMBIENT_TRACING_VARIABLES = (
    "LANGSMITH_TRACING",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_TRACING",
    "LANGCHAIN_TRACING_V2",
)
_OFF_VALUES = frozenset({"", "false", "0"})
_MAX_KEY_CHARACTERS = 512
_MAX_PROJECT_CHARACTERS = 128
_CLIENT_TIMEOUT_MS = 10_000


@dataclass(frozen=True)
class LangSmithSettings:
    """Where and as whom to export.  The key never appears in any rendering."""

    endpoint: str
    project: str = DEFAULT_PROJECT
    api_key: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        if not _valid_key(self.api_key):
            raise TraceConfigurationRefused(
                f"{ENV_API_KEY} is required when RAG_TRACE_EXPORT_ENABLED=true and must be one token of "
                f"1..{_MAX_KEY_CHARACTERS} printable ASCII characters"
            )
        if (
            not isinstance(self.project, str)
            or not 1 <= len(self.project) <= _MAX_PROJECT_CHARACTERS
            or not self.project.isprintable()
            or self.project != self.project.strip()
        ):
            raise TraceConfigurationRefused(f"{ENV_PROJECT} must be 1..{_MAX_PROJECT_CHARACTERS} printable characters")
        if not isinstance(self.endpoint, str) or not self.endpoint:
            raise TraceConfigurationRefused("the LangSmith endpoint is required when RAG_TRACE_EXPORT_ENABLED=true")

    def __repr__(self) -> str:  # the key never appears, not even its length
        return f"LangSmithSettings(project={self.project!r})"

    @classmethod
    def from_environment(
        cls, trace_settings: TraceExportSettings, environ: Mapping[str, str] | None = None,
    ) -> "LangSmithSettings":
        """Read ``LANGSMITH_*`` for an enabled export; refuse ambient tracing.

        The endpoint is the one the redaction boundary already classified
        (``RAG_TRACE_ENDPOINT``, else ``LANGSMITH_ENDPOINT``, else the hosted
        default), so the classified URL is the URL that receives the runs.
        """

        env = os.environ if environ is None else environ
        refuse_ambient_langchain_tracing(env)
        if trace_settings.endpoint is None:
            raise TraceConfigurationRefused("the LangSmith endpoint is required when RAG_TRACE_EXPORT_ENABLED=true")
        project = (env.get(ENV_PROJECT) or "").strip() or DEFAULT_PROJECT
        return cls(endpoint=trace_settings.endpoint, project=project, api_key=(env.get(ENV_API_KEY) or "").strip())


def _valid_key(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= _MAX_KEY_CHARACTERS
        and value.isascii()
        and value.isprintable()
        and not any(character.isspace() for character in value)
    )


def refuse_ambient_langchain_tracing(environ: Mapping[str, str]) -> None:
    """Refuse LangChain's own tracing switches; name the variable, never its value."""

    for name in AMBIENT_TRACING_VARIABLES:
        value = environ.get(name)
        if value is not None and value.strip().lower() not in _OFF_VALUES:
            raise TraceConfigurationRefused(
                f"{name} must be unset or false: LangChain's ambient tracing would bypass the trace "
                "redaction boundary (scr/trace_redaction.py)"
            )


# ---------------------------------------------------------------------------
# RedactedTrace -> LangSmith runs (pure; no client, no network)
# ---------------------------------------------------------------------------

_RUN_TYPES: Mapping[str, str] = {
    "job": "chain",
    "ingestion_job": "chain",
    "lms_sync_job": "chain",
    "queue_wait": "chain",
    "retrieval": "retriever",
    "embedding": "embedding",
    "qdrant_search": "retriever",
    "rerank": "tool",
    "neighbor_lookup": "tool",
    "prompt_build": "prompt",
    "delivery": "chain",
    "feedback": "chain",
    "extraction": "chain",
    "chunking": "chain",
    "embeddings": "embedding",
    "qdrant_upsert": "tool",
    "publish": "chain",
}
_RUN_NAMES: Mapping[str, str] = {
    "job": "rag_answer_job", "ingestion_job": "library_ingestion_job", "lms_sync_job": "library_lms_sync_job",
}
#: Spans folded into their parent's outputs as LangSmith documents.
_DOCUMENT_SPANS: Mapping[str, str] = {"evidence": "retrieval", "chunk": "chunking"}
_EVIDENCE_METADATA = (
    "selected_rank", "cited", "vector_score", "sparse_score", "fused_rank_score", "reranker_score", "score_basis",
    "resource_id", "version_id", "page", "pages", "chunk_index", "library_scope", "source_title", "source_name",
    "text_origin", "chunk_characters", "model_run_id",
)
_CHUNK_METADATA = ("chunk_index", "chunk_characters", "token_count", "page", "pages")


def _parse_time(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _run_uuid(trace_id: str, span_id: str, start: datetime) -> UUID:
    """A deterministic UUIDv7-shaped id: start-time prefix, keyed by the span."""

    milliseconds = max(0, int(start.timestamp() * 1000)) & ((1 << 48) - 1)
    digest = hashlib.sha256(f"m81-langsmith-run-v1\x1f{trace_id}\x1f{span_id}".encode("ascii")).digest()
    raw = bytearray(milliseconds.to_bytes(6, "big") + digest[:10])
    raw[6] = 0x70 | (raw[6] & 0x0F)
    raw[8] = 0x80 | (raw[8] & 0x3F)
    return UUID(bytes=bytes(raw))


def _dotted_segment(start: datetime, run_id: UUID) -> str:
    return start.strftime("%Y%m%dT%H%M%S%fZ") + str(run_id)


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_jsonable(item) for item in value]
    return value


def _messages(value: object) -> list[dict[str, str]] | None:
    if not isinstance(value, tuple | list):
        return None
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _document(span: RedactedSpan, keys: tuple[str, ...]) -> dict[str, object]:
    attributes = span.attributes
    metadata = {key: _jsonable(attributes[key]) for key in keys if key in attributes}
    if span.name == "evidence" and isinstance(attributes.get("selected_rank"), int):
        metadata["label"] = f"S{attributes['selected_rank']}"
    return {"page_content": attributes.get("chunk_text", ""), "type": "Document", "metadata": metadata}


@dataclass
class _Run:
    span: RedactedSpan
    run_id: UUID
    start: datetime
    end: datetime
    dotted_order: str
    parent_run_id: UUID | None
    name: str
    run_type: str
    inputs: dict[str, object] = field(default_factory=dict)
    outputs: dict[str, object] = field(default_factory=dict)
    metadata: dict[str, object] = field(default_factory=dict)
    error: str | None = None


def build_langsmith_runs(trace: RedactedTrace, *, project_name: str) -> list[dict[str, Any]]:
    """Map one redacted trace to ``Client.create_run`` keyword arguments.

    Parents come before children; ids, ``trace_id`` and ``dotted_order`` are
    set explicitly, so the client's batch ingestion accepts every run and a
    re-export of the same trace yields the same run ids.
    """

    if not isinstance(trace, RedactedTrace) or not trace.spans:
        return []
    root_attributes = dict(trace.root.attributes)
    runs: dict[str, _Run] = {}
    documents: dict[str, list[RedactedSpan]] = {}
    fallback_start = _parse_time(trace.root.start_time_utc) or datetime.now(UTC)
    for span in trace.spans:
        if span.name in _DOCUMENT_SPANS:
            documents.setdefault(span.parent_span_id or "", []).append(span)
            continue
        parent = runs.get(span.parent_span_id) if span.parent_span_id is not None else None
        if span.parent_span_id is not None and parent is None:
            continue
        start = _parse_time(span.start_time_utc) or (parent.start if parent is not None else fallback_start)
        if parent is not None and start < parent.start:
            start = parent.start
        end = _parse_time(span.end_time_utc) or start
        if end < start:
            end = start
        run_id = _run_uuid(trace.trace_id, span.span_id, start)
        segment = _dotted_segment(start, run_id)
        runs[span.span_id] = _Run(
            span=span,
            run_id=run_id,
            start=start,
            end=end,
            dotted_order=segment if parent is None else f"{parent.dotted_order}.{segment}",
            parent_run_id=None if parent is None else parent.run_id,
            name=_run_name(span),
            run_type=_run_type(span),
        )
    if not runs:
        return []
    root = runs[trace.root.span_id]
    _attach_documents(trace, runs, documents, root)
    for run in runs.values():
        _fill(run, root_attributes, mode=trace.mode)
    root.metadata["redaction_mode"] = trace.mode
    root.metadata["w3c_trace_id"] = trace.trace_id
    result: list[dict[str, Any]] = []
    for run in runs.values():
        payload: dict[str, Any] = {
            "name": run.name,
            "run_type": run.run_type,
            "inputs": run.inputs,
            "outputs": run.outputs,
            "project_name": project_name,
            "id": run.run_id,
            "trace_id": root.run_id,
            "parent_run_id": run.parent_run_id,
            "dotted_order": run.dotted_order,
            "start_time": run.start,
            "end_time": run.end,
            "extra": {"metadata": run.metadata},
            "tags": ["raven-rag", f"redaction:{trace.mode}"],
        }
        if run.error is not None:
            payload["error"] = run.error
        result.append(payload)
    return result


def _run_name(span: RedactedSpan) -> str:
    if span.name == "model_run":
        kind = span.attributes.get("invocation_kind")
        if kind == "answer":
            return "generation"
        if kind == "query_rewrite":
            return "query_rewrite"
        return f"model_run:{kind}" if isinstance(kind, str) else "model_run"
    if span.name == "job":
        kind = span.attributes.get("job_kind")
        if kind in {"title", "summary"}:
            return f"rag_{kind}_job"
    return _RUN_NAMES.get(span.name, span.name)


def _run_type(span: RedactedSpan) -> str:
    return "llm" if span.name == "model_run" else _RUN_TYPES.get(span.name, "chain")


def _attach_documents(
    trace: RedactedTrace, runs: dict[str, _Run], documents: dict[str, list[RedactedSpan]], root: _Run,
) -> None:
    """Fold evidence and chunk spans into their retrieval / chunking runs."""

    for parent_span_id, items in documents.items():
        target = runs.get(parent_span_id)
        wanted = _DOCUMENT_SPANS[items[0].name]
        if target is None or target.span.name != wanted:
            # Evidence recorded without an observed retrieval stage: show it
            # on one zero-length retrieval run, marked as untimed.
            target = next((run for run in runs.values() if run.span.name == wanted), None)
            if target is None:
                target = _synthetic_run(trace, runs, root, wanted)
        keys = _EVIDENCE_METADATA if wanted == "retrieval" else _CHUNK_METADATA
        ordered = sorted(items, key=lambda item: (
            item.attributes.get("selected_rank", item.attributes.get("chunk_index", 0)),
        ))
        target.outputs.setdefault("documents", []).extend(_document(item, keys) for item in ordered)  # type: ignore[union-attr]
        if wanted == "retrieval":
            rerank = next((run for run in runs.values() if run.span.name == "rerank"), None)
            if rerank is not None:
                rerank.outputs["scores"] = [
                    {
                        "label": f"S{item.attributes['selected_rank']}",
                        "reranker_score": item.attributes.get("reranker_score"),
                    }
                    for item in ordered
                    if isinstance(item.attributes.get("selected_rank"), int)
                ]


def _synthetic_run(trace: RedactedTrace, runs: dict[str, _Run], root: _Run, name: str) -> _Run:
    span_id = hashlib.sha256(f"{trace.trace_id}:{name}:untimed".encode("ascii")).hexdigest()[:16]
    run_id = _run_uuid(trace.trace_id, span_id, root.start)
    run = _Run(
        span=root.span,
        run_id=run_id,
        start=root.start,
        end=root.start,
        dotted_order=f"{root.dotted_order}.{_dotted_segment(root.start, run_id)}",
        parent_run_id=root.run_id,
        name=name,
        run_type=_RUN_TYPES.get(name, "chain"),
        metadata={"timing": "not_observed"},
    )
    runs[span_id] = run
    return run


def _fill(run: _Run, root_attributes: Mapping[str, object], *, mode: str) -> None:
    """Split one span's attributes into inputs, outputs and metadata."""

    if run.metadata.get("timing") == "not_observed":
        return
    attributes = dict(run.span.attributes)
    name = run.span.name
    consumed: set[str] = set()

    def take(key: str) -> object:
        consumed.add(key)
        return attributes.get(key)

    if name == "job":
        if "question_text" in attributes:
            run.inputs["question"] = take("question_text")
        if "answer_text" in attributes:
            run.outputs["answer"] = take("answer_text")
        if "answer_outcome" in attributes:
            run.outputs["answer_outcome"] = attributes["answer_outcome"]
        if attributes.get("job_state") in {"failed", "uncertain"}:
            run.error = str(attributes.get("job_failure_kind") or attributes.get("job_state"))
    elif name == "ingestion_job":
        if "source_name" in attributes:
            run.inputs["source_name"] = take("source_name")
        if "source_media_type" in attributes:
            run.inputs["source_media_type"] = take("source_media_type")
        run.outputs["chunk_count"] = attributes.get("chunk_count")
        run.outputs["ingestion_outcome"] = attributes.get("ingestion_outcome")
        if attributes.get("ingestion_outcome") == "failed":
            run.error = str(attributes.get("ingestion_failure_code") or "failed")
    elif name == "lms_sync_job":
        # M13 T12: the run's counts are its outputs; nothing else to split.
        for key in ("lms_staged", "lms_unchanged", "lms_reindexed", "lms_withdrawn", "lms_failed", "ingestion_outcome"):
            if key in attributes:
                run.outputs[key] = attributes[key]
        if attributes.get("ingestion_outcome") == "failed":
            run.error = str(attributes.get("ingestion_failure_code") or "failed")
    elif name == "model_run":
        messages = _messages(take("prompt_messages"))
        if messages is not None:
            run.inputs["messages"] = messages
        kind = attributes.get("invocation_kind")
        if kind == "answer":
            answer = root_attributes.get("answer_text")
            choice: dict[str, object] = {"finish_reason": attributes.get("finish_reason")}
            if isinstance(answer, str):
                choice["message"] = {"role": "assistant", "content": answer}
            run.outputs["choices"] = [choice]
        elif kind == "query_rewrite":
            if "question" not in run.inputs and isinstance(root_attributes.get("question_text"), str):
                run.inputs["question"] = root_attributes["question_text"]
            if isinstance(root_attributes.get("rewritten_query"), str):
                run.outputs["rewritten_query"] = root_attributes["rewritten_query"]
            if "query_rewrite_status" in root_attributes:
                run.outputs["query_rewrite_status"] = root_attributes["query_rewrite_status"]
        usage = {
            "input_tokens": attributes.get("input_tokens"),
            "output_tokens": attributes.get("output_tokens"),
            "total_tokens": attributes.get("total_tokens"),
        }
        if any(value is not None for value in usage.values()):
            run.outputs["usage_metadata"] = {key: value for key, value in usage.items() if value is not None}
        model = attributes.get("returned_model") or attributes.get("configured_model")
        if model is not None:
            run.metadata["ls_model_name"] = model
        if attributes.get("provider") is not None:
            run.metadata["ls_provider"] = attributes["provider"]
        # M8.2: the request parameters, captured in process at the call.
        if attributes.get("max_tokens") is not None:
            run.metadata["ls_max_tokens"] = attributes["max_tokens"]
        if attributes.get("temperature") is not None:
            run.metadata["ls_temperature"] = attributes["temperature"]
        if attributes.get("run_outcome") in {"failed", "cancelled", "uncertain"}:
            run.error = str(attributes.get("run_failure_kind") or attributes["run_outcome"])
    elif name == "retrieval":
        if "search_query" in attributes:
            run.inputs["query"] = take("search_query")
    elif name == "prompt_build":
        messages = _messages(take("prompt_messages"))
        if messages is not None:
            run.outputs["messages"] = messages
    if name not in {"job", "ingestion_job", "lms_sync_job", "model_run"} and attributes.get("outcome") == "failure":
        run.error = "stage_failure"
    for key, value in attributes.items():
        if key not in consumed:
            run.metadata[key] = _jsonable(value)


# ---------------------------------------------------------------------------
# The exporter
# ---------------------------------------------------------------------------


class LangSmithTraceExporter:
    """Export redacted traces to LangSmith through the official SDK client."""

    def __init__(
        self,
        settings: LangSmithSettings,
        *,
        client_factory: Callable[[LangSmithSettings], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._client = (client_factory or _default_client)(settings)

    def __repr__(self) -> str:
        return f"LangSmithTraceExporter(project={self._settings.project!r})"

    def export_sync(self, trace: RedactedTrace) -> None:
        if not isinstance(trace, RedactedTrace):
            raise TypeError("the LangSmith exporter accepts only a RedactedTrace")
        for run in build_langsmith_runs(trace, project_name=self._settings.project):
            self._client.create_run(**run)

    async def export(self, trace: RedactedTrace) -> None:
        await asyncio.to_thread(self.export_sync, trace)

    def close(self) -> None:
        flush = getattr(self._client, "flush", None)
        if callable(flush):
            with suppress(Exception):
                flush(timeout=5.0)


def _default_client(settings: LangSmithSettings) -> Any:
    # Imported here so a process with tracing disabled never imports the SDK.
    from langsmith import Client  # noqa: PLC0415 - third-party, deliberately lazy

    return Client(
        api_url=settings.endpoint,
        api_key=settings.api_key,
        auto_batch_tracing=True,
        timeout_ms=_CLIENT_TIMEOUT_MS,
        omit_traced_runtime_info=True,
    )


def langsmith_trace_exporter_factory(
    settings: TraceExportSettings, *, environ: Mapping[str, str] | None = None,
) -> LangSmithTraceExporter:
    """The exporter factory both entry points compose (dispatcher and worker)."""

    return LangSmithTraceExporter(LangSmithSettings.from_environment(settings, environ))


__all__ = [
    "AMBIENT_TRACING_VARIABLES",
    "DEFAULT_PROJECT",
    "LangSmithSettings",
    "LangSmithTraceExporter",
    "build_langsmith_runs",
    "langsmith_trace_exporter_factory",
    "refuse_ambient_langchain_tracing",
]
