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
    │   ├── qdrant_search     (retriever)  every candidate: text, page, ids, dense/sparse/RRF
    │   ├── rerank            (tool)       every candidate: score, kept/dropped and why
    │   └── neighbor_lookup   (tool)       the chunk indexes merged into each source
    ├── model_cold_start_wait (chain)      requeued for a cold or busy model: total wait, reschedules
    ├── query_rewrite         (llm)        the auxiliary rewrite model run (retired 2026-11-02)
    ├── question_plan         (llm)        v10 call 1: the JSON question plan
    ├── prompt_build          (prompt)     the final prompt messages
    ├── generation            (llm)        prompt -> answer, finish_reason, tokens, model
    └── delivery              (chain)

A title or summary job (M8.2) becomes ``rag_title_job`` / ``rag_summary_job``
with its ``model_run:title`` / ``model_run:summary`` runs; a ``failed`` or
``uncertain`` job carries its failure kind as the root run's error.

One library ingestion attempt becomes ``library_ingestion_job`` with
``queue_wait``, ``extraction`` -> ``ocr`` (when OCR ran) and ``chunking``
(every chunk as a document, text cut to 2,000 characters), ``embeddings``,
``qdrant_upsert`` and ``publish``.  A stage the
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
import json
import logging
import os
import time
from pathlib import PurePath
import stat
from typing import Any
from uuid import UUID, uuid4

from scr.trace_export import job_root_span_identity
from scr.trace_redaction import (TraceRedactor,RedactedSpan, RedactedTrace, TraceConfigurationRefused, TraceExportSettings,
                                 text_expectation, verification_expectation_payload)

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
    #: Plan 2026-11-11 wave 5 (``RAG_TRACE_EXPORT_NO_RETRY``): the SDK sends no
    #: retry, and after a rate-limit refusal (429: the monthly quota) exports
    #: pause for ``rate_limit_pause_seconds`` and are dropped and counted.
    no_retry: bool = False
    rate_limit_pause_seconds: float = 3600.0

    def __post_init__(self) -> None:
        if not 60 <= self.rate_limit_pause_seconds <= 86_400:
            raise TraceConfigurationRefused("RAG_TRACE_EXPORT_RATE_LIMIT_PAUSE_SECONDS must be 60..86400")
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
        no_retry = (env.get("RAG_TRACE_EXPORT_NO_RETRY") or "false").strip().lower()
        if no_retry not in {"true", "false"}:
            raise TraceConfigurationRefused("RAG_TRACE_EXPORT_NO_RETRY must be true or false")
        try:
            pause = float((env.get("RAG_TRACE_EXPORT_RATE_LIMIT_PAUSE_SECONDS") or "3600").strip())
        except ValueError:
            raise TraceConfigurationRefused("RAG_TRACE_EXPORT_RATE_LIMIT_PAUSE_SECONDS must be a number") from None
        return cls(endpoint=trace_settings.endpoint, project=project, api_key=(env.get(ENV_API_KEY) or "").strip(),
                   no_retry=no_retry == "true", rate_limit_pause_seconds=pause)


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
    # Tracing coverage (2026-11-01).
    "model_cold_start_wait": "chain",
    "ocr": "tool",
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


def job_root_run_id(job_id: UUID, traceparent: str | None, accepted_at: datetime) -> UUID:
    """Reuse the root's exact existing trace/span/start formula, never re-export."""
    trace_id, span_id = job_root_span_identity(job_id, traceparent)
    return _run_uuid(trace_id, span_id, accepted_at.replace(tzinfo=UTC) if accepted_at.tzinfo is None else accepted_at)


class _StudentFeedbackSDKLogFilter(logging.Filter):
    def filter(self, record):
        if record.funcName == 'create_feedback':
            record.msg='student feedback SDK transport unconfirmed';record.args=()
            record.exc_info=None;record.exc_text=None;record.stack_info=None
        return True


class StudentFeedbackRemoteConflict(ValueError):
    """Fixed metadata binding did not match; no answer trace is written."""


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


def _candidate_document(item: object) -> dict[str, object]:
    """One search candidate as a LangSmith document (text only in ``full`` mode)."""

    values = dict(item) if isinstance(item, Mapping) else {}
    text = values.pop("chunk_text", "")
    return {"page_content": text, "type": "Document", "metadata": _jsonable(values)}


@dataclass(repr=False)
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
    # 2026-11-05 (owner): LangSmith threads.  Every run of a trace -- the
    # root and each child -- carries ``thread_id`` so LangSmith groups one
    # conversation's turns (a Raven DM or thread, a mobile conversation) and
    # counts its tokens and cost together.  The value is the conversation
    # pseudonym the root already carries, never the channel id itself.
    thread_id = root.metadata.get("conversation_pseudonym")
    if isinstance(thread_id, str) and thread_id:
        for run in runs.values():
            run.metadata["thread_id"] = thread_id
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
        if kind == "answer_plan":
            return "question_plan"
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
            run.outputs["final_answer"] = take("answer_text")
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
        if "prompt_context" in attributes:
            run.inputs["context"] = take("prompt_context")
        raw_completion = take("raw_completion")
        kind = attributes.get("invocation_kind")
        if kind == "answer":
            answer = raw_completion
            choice: dict[str, object] = {"finish_reason": attributes.get("finish_reason")}
            if isinstance(answer, str):
                choice["message"] = {"role": "assistant", "content": answer}
            run.outputs["choices"] = [choice]
        elif kind == "answer_plan":
            # v10 call 1: the raw JSON plan the answer call was given.
            if isinstance(raw_completion, str):
                run.outputs["plan"] = raw_completion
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
    # Tracing coverage (2026-11-01): the candidate lists.
    if name in {"retrieval", "qdrant_search"} and "search_candidates" in attributes:
        # Every search candidate before rerank, as LangSmith documents.
        run.outputs["candidates"] = [_candidate_document(item) for item in take("search_candidates") or ()]
    if name in {"retrieval", "rerank"} and "rerank_candidates" in attributes:
        run.outputs["rerank"] = _jsonable(take("rerank_candidates"))
    if name in {"retrieval", "neighbor_lookup"} and "neighbor_merges" in attributes:
        run.outputs["merged_chunks"] = _jsonable(take("neighbor_merges"))
    if name == "ingestion_job" and "resource_title" in attributes:
        run.inputs["resource_title"] = take("resource_title")
    if name not in {"job", "ingestion_job", "lms_sync_job", "model_run"} and attributes.get("outcome") == "failure":
        run.error = "stage_failure"
    for key, value in attributes.items():
        if key not in consumed:
            run.metadata[key] = _jsonable(value)


# ---------------------------------------------------------------------------
# The exporter
# ---------------------------------------------------------------------------


def _receipt_canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _receipt_hash(value):
    return hashlib.sha256(_receipt_canonical(value)).hexdigest()


def _receipt_uuid(value, *, nullable=False):
    if nullable and value is None:
        return None
    if type(value) is UUID:
        return str(value)
    if type(value) is str and len(value) == 36 and str(UUID(value)) == value:
        return value
    raise ValueError("invalid receipt identity")


def _outbound_context_expectation(sources):
    if type(sources) is not list or len(sources) > 20:
        raise ValueError("invalid outbound context")
    values = []
    for source in sources:
        if type(source) is not dict or type(source.get("text")) is not str:
            raise ValueError("invalid outbound source")
        metadata = source["metadata"]
        parts = source["parts"]
        if type(parts) is not list or not 1 <= len(parts) <= 3:
            raise ValueError("invalid outbound parts")
        part_values = []
        for part in parts:
            if type(part.get("start")) is not int or type(part.get("end")) is not int \
                    or not 0 <= part["start"] < part["end"] <= len(source["text"]) \
                    or part["text"] != source["text"][part["start"]:part["end"]]:
                raise ValueError("invalid outbound excerpt")
            part_values.append({"chunk_index": part["chunk_index"], "start": part["start"], "end": part["end"],
                                **text_expectation(part["text"])})
        values.append({"rank": source["rank"], "label": source["label"], **text_expectation(source["text"]),
                       "parts": part_values, "pages_count": len(metadata["pages"]),
                       "source_spans_count": len(metadata["source_spans"])})
    return {"source_count": len(sources), "part_count": sum(len(value["parts"]) for value in values),
            "text_utf8_bytes": sum(value["utf8_bytes"] for value in values),
            "ordered_text_sha256": _receipt_hash(values), "items": values}


def _outbound_prompt_expectation(messages):
    if type(messages) is not list or not 1 <= len(messages) <= 64:
        raise ValueError("invalid prompt shape")
    prompt = []
    for message in messages:
        if type(message) is not dict or set(message) != {"role", "content"}:
            raise ValueError("invalid prompt message")
        prompt.append({"role": message["role"], **text_expectation(message["content"])})
    return prompt


def _outbound_raw_completion(outputs):
    choices = outputs["choices"]
    if type(choices) is not list or len(choices) != 1 or choices[0]["message"].get("role") != "assistant":
        raise ValueError("invalid completion shape")
    raw = choices[0]["message"]["content"]
    if type(raw) is not str:
        raise ValueError("invalid completion text")
    return text_expectation(raw)


def _receipt_completeness(payloads, *, mode):
    reasons = set()
    root = payloads[0]
    expected = root.get("extra", {}).get("metadata", {}).get("verification_expectation")
    if mode != "full":
        reasons.add("full_mode_required")
    if expected is None:
        return {"complete": False, "reasons": sorted(reasons | {"expectation_missing"}), "expected": None}
    # Revalidate the text-free boundary shape; malformed metadata is never proof.
    expected = verification_expectation_payload(expected)
    if expected["lifecycle_started"] is not True or expected["loss_detected"] is not False:
        reasons.add("lifecycle_incomplete")
    for actual, wanted in ((root.get("inputs", {}).get("question"), expected["question"]),
                           (root.get("outputs", {}).get("final_answer"), expected["final_answer"])):
        if type(actual) is not str or wanted is None or text_expectation(actual) != wanted:
            reasons.add("root_text_incomplete")
    starts = {value["run_id"]: value for value in expected["starts"]}
    finishes = {value["run_id"]: value for value in expected["completions"]}
    models = {}
    model_count = 0
    for payload in payloads:
        metadata = payload.get("extra", {}).get("metadata", {})
        if metadata.get("invocation_kind") is None:
            continue
        model_count += 1
        models[_receipt_uuid(metadata.get("run_id"))] = payload
    if len(starts) != len(expected["starts"]) or len(finishes) != len(expected["completions"]) \
            or len(models) != model_count or not (set(starts) == set(finishes) == set(models)):
        reasons.add("invocation_set_mismatch")
    for run_id, started in starts.items():
        finished = finishes.get(run_id)
        model = models.get(run_id)
        metadata = {} if model is None else model.get("extra", {}).get("metadata", {})
        if finished is None or finished["kind"] != started["kind"] \
                or metadata.get("invocation_kind") != started["kind"] \
                or metadata.get("run_outcome") != finished["outcome"]:
            reasons.add("invocation_outcome_mismatch")
        if model is None or finished is None:
            continue
        inputs, outputs = model.get("inputs", {}), model.get("outputs", {})
        if started["prompt"] is not None:
            try:
                if started["prompt_snapshot_complete"] is not True or metadata.get("prompt_snapshot_complete") is not True \
                        or _outbound_prompt_expectation(inputs.get("messages")) != started["prompt"]:
                    reasons.add("prompt_incomplete")
            except (KeyError, TypeError, ValueError):
                reasons.add("prompt_incomplete")
        if started["context"] is not None:
            try:
                if _outbound_context_expectation(inputs.get("context")) != started["context"]:
                    reasons.add("context_incomplete")
            except (KeyError, TypeError, ValueError):
                reasons.add("context_incomplete")
        if finished["raw_completion"] is not None:
            try:
                if started["kind"] != "answer" or _outbound_raw_completion(outputs) != finished["raw_completion"]:
                    reasons.add("raw_completion_incomplete")
            except (KeyError, TypeError, ValueError):
                reasons.add("raw_completion_incomplete")
    final_id = expected["expected_final_invocation_id"]
    if expected["no_answer_reason"] is not None:
        if final_id is not None or expected["final_binding_id"] is not None \
                or any(value["kind"] == "answer" for value in (*starts.values(), *finishes.values())):
            reasons.add("no_answer_evidence_mismatch")
    elif final_id is None or final_id != expected["final_binding_id"]:
        reasons.add("final_binding_missing")
    else:
        # A non-final answer run failed, or was rejected as degenerate and
        # regenerated once (2026-11-08, recorded by the dispatcher).
        rejected = set(expected.get("rejected_answer_ids") or ())
        if any(value["kind"] == "answer" and run_id != final_id and value["outcome"] != "failed"
               and run_id not in rejected
               for run_id, value in finishes.items()):
            reasons.add("prior_answer_outcome_invalid")
        start, finish, model = starts.get(final_id), finishes.get(final_id), models.get(final_id)
        if start is None or finish is None or model is None or start["kind"] != "answer" or finish["outcome"] != "succeeded":
            reasons.add("final_invocation_missing")
        elif start["prompt_snapshot_complete"] is not True or start["prompt"] is None \
                or start["context"] is None or finish["raw_completion"] is None:
            reasons.add("final_capture_incomplete")
    return {"complete": not reasons, "reasons": sorted(reasons), "expected": expected}


def build_verification_receipt(payloads, *, mode):
    if type(payloads) is not list or not payloads or len(payloads) > 1024:
        raise ValueError("invalid receipt payload count")
    root = payloads[0]
    root_id = _receipt_uuid(root["id"])
    if root["parent_run_id"] is not None or _receipt_uuid(root["trace_id"]) != root_id:
        raise ValueError("invalid receipt root")
    rows, seen = [], set()
    for payload in payloads:
        run_id = _receipt_uuid(payload["id"])
        parent = _receipt_uuid(payload["parent_run_id"], nullable=True)
        if run_id in seen or _receipt_uuid(payload["trace_id"]) != root_id \
                or (run_id != root_id and parent not in seen):
            raise ValueError("invalid receipt graph")
        seen.add(run_id)
        metadata = payload.get("extra", {}).get("metadata", {})
        kind = metadata.get("invocation_kind")
        rows.append({"id": run_id, "trace_id": root_id, "parent_run_id": parent,
                     "name": payload["name"], "dotted_order": payload["dotted_order"],
                     "invocation_id": _receipt_uuid(metadata.get("run_id"), nullable=True) if kind is not None else None,
                     "invocation_kind": kind, "inputs_sha256": _receipt_hash(payload["inputs"]),
                     "outputs_sha256": _receipt_hash(payload["outputs"])})
    return {"schema": "raven-langsmith-export-attempt/1", "verification_scope": "final_answer_with_prompt_context",
            "state": "prepared", "root_run_id": root_id,
            "job_id": _receipt_uuid(root["extra"]["metadata"]["job_id"]), "redaction_mode": mode,
            "payloads_sha256": _receipt_hash(rows), "runs": rows,
            "completeness": _receipt_completeness(payloads, mode=mode)}


def publish_verification_receipt(directory, receipt):
    """Exclusive publication through held directory FDs; no symlink traversal."""
    if type(directory) is not str or not directory.startswith("/"):
        raise ValueError("receipt directory must be absolute")
    parts = PurePath(directory).parts
    if any(part in (".", "..") for part in directory.split("/")):
        raise ValueError("invalid receipt directory components")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open("/", flags)
    temporary = None
    try:
        for part in parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("receipt directory must be owned and private")
        root_id = _receipt_uuid(receipt["root_run_id"])
        digest = receipt["payloads_sha256"]
        if type(digest) is not str or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("invalid receipt filename digest")
        name = f"{root_id}.{digest}.json"
        candidate = f".{root_id}.{uuid4().hex}.tmp"
        payload = _receipt_canonical(receipt)
        output = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=descriptor)
        temporary = candidate  # Cleanup only the file this invocation actually created.
        with os.fdopen(output, "wb") as handle:
            handle.write(payload)
            handle.flush()
        # link is atomic and fails if the final name already exists; rename would overwrite.
        os.link(temporary, name, src_dir_fd=descriptor, dst_dir_fd=descriptor, follow_symlinks=False)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary, dir_fd=descriptor)
            except FileNotFoundError:
                pass
        os.close(descriptor)


def private_project_fingerprint(settings: LangSmithSettings) -> str:
    """Bind private evidence to endpoint, project and credential without exposing them."""
    key_hash = hashlib.sha256(settings.api_key.encode()).hexdigest()
    return hashlib.sha256(json.dumps([settings.endpoint, settings.project, key_hash],
        separators=(',', ':')).encode()).hexdigest()


class LangSmithTraceExporter:
    """Export redacted traces to LangSmith through the official SDK client."""

    def __init__(
        self,
        settings: LangSmithSettings,
        *,
        client_factory: Callable[[LangSmithSettings], Any] | None = None,
        receipt_directory: str | None = None,
    ) -> None:
        self._settings = settings
        self._private_client = None
        sdk_logger=logging.getLogger('langsmith.client')
        if not any(isinstance(f,_StudentFeedbackSDKLogFilter) for f in sdk_logger.filters):
            sdk_logger.addFilter(_StudentFeedbackSDKLogFilter())
        self._receipt_directory = receipt_directory
        self._paused_until = 0.0
        self.rate_limited = 0
        if client_factory is not None:
            self._client = client_factory(settings)
        elif settings.no_retry:
            self._client = _default_client(settings, on_error=self.note_send_error)
        else:
            self._client = _default_client(settings)

    def __repr__(self) -> str:
        return f"LangSmithTraceExporter(project={self._settings.project!r})"

    def student_feedback_scope(self, trace_settings) -> str:
        # Sticky private digest only; never logs a key or exports this digest.
        raw = json.dumps([self._settings.endpoint, self._settings.project,
            hashlib.sha256(self._settings.api_key.encode()).hexdigest(),
            hashlib.sha256(trace_settings.pseudonym_key).hexdigest()],separators=(',',':')).encode()
        return hashlib.sha256(raw).hexdigest()

    def deliver_student_feedback(self, event: Mapping[str, Any], trace_settings, *, owner_user_id: str) -> None:
        """Immutable revision event on an existing root. No score, text or run write."""
        from langsmith.utils import LangSmithNotFoundError
        job_id=UUID(event['job_id']);root_id=job_root_run_id(job_id,event['traceparent'],event['accepted_at'])
        project=self._client.read_project(project_name=self._settings.project)
        def get(obj,name):return obj.get(name) if isinstance(obj,dict) else getattr(obj,name,None)
        project_id=get(project,'id')
        if project_id is None:raise StudentFeedbackRemoteConflict('feedback_project_missing')
        root=self._client.read_run(root_id,project_id=project_id)
        metadata=(get(root,'extra')or{}).get('metadata',{})
        expected=TraceRedactor.from_settings(trace_settings).redact_attributes({'job_id':job_id})
        expected_student=TraceRedactor.from_settings(trace_settings).student_pseudonym(owner_user_id)
        if (expected_student is None or metadata.get('student_pseudonym')!=expected_student
            or str(get(root,'id'))!=str(root_id) or get(root,'parent_run_id') is not None
            or str(get(root,'session_id'))!=str(project_id) or metadata.get('job_id')!=expected.get('job_id')):
            raise StudentFeedbackRemoteConflict('feedback_root_binding_conflict')
        if metadata.get('job_state')!='delivered':raise RuntimeError('feedback_root_not_delivered')
        state=event['event_state'];rating=event['rating'];revision=event['revision']
        if state not in ('set','cleared') or type(revision)is not int or revision<1 \
            or (state=='set' and rating not in('like','dislike')) or (state=='cleared'and rating is not None):
            raise StudentFeedbackRemoteConflict('feedback_event_invalid')
        value={'revision':revision,'state':state,'rating':rating,'supersedes':event['supersedes']}
        event_id=UUID(event['id']);key='raven_student_feedback_event'
        try:feedback=self._client.read_feedback(event_id)
        except LangSmithNotFoundError:
            # The same UUID survives every retry; any outcome is read back.
            try:self._client.create_feedback(run_id=root_id,key=key,value=value,feedback_id=event_id,session_id=str(project_id),
                stop_after_attempt=1,extend_trace_retention=False)
            except Exception:pass
            feedback=self._client.read_feedback(event_id)
        remote_value=get(feedback,'value')
        if (type(remote_value)is not dict or type(remote_value.get('revision'))is not int
            or str(get(feedback,'id'))!=str(event_id) or str(get(feedback,'run_id'))!=str(root_id)
            or get(feedback,'key')!=key or get(feedback,'value')!=value or get(feedback,'score') is not None):
            raise StudentFeedbackRemoteConflict('feedback_remote_event_conflict')

    def note_send_error(self, error: BaseException) -> None:
        """The SDK's background send failed; a rate limit pauses exporting (wave 5)."""

        if self._settings.no_retry and _is_rate_limit(error):
            self._paused_until = time.monotonic() + self._settings.rate_limit_pause_seconds

    def export_sync(self, trace: RedactedTrace) -> None:
        if not isinstance(trace, RedactedTrace):
            raise TypeError("the LangSmith exporter accepts only a RedactedTrace")
        if time.monotonic() < self._paused_until:
            # Over the plan's quota: dropped and counted, never retried.
            self.rate_limited += 1
            return
        payloads = build_langsmith_runs(trace, project_name=self._settings.project)
        if self._receipt_directory is not None:
            # Optional local evidence cannot suppress an export or change an answer.
            # Prepared is not persistence proof; the evaluation verifier reads back.
            with suppress(Exception):
                receipt = build_verification_receipt(payloads, mode=trace.mode)
                publish_verification_receipt(self._receipt_directory, receipt)
        for run in payloads:
            self._client.create_run(**run)

    def private_project_fingerprint(self):
        """Bind marker to this endpoint, project and credential without persisting any value."""
        return private_project_fingerprint(self._settings)

    def export_private(self, trace, *, ledger, site, owner, epoch, job_id, kind):
        """Emit synchronously with a durable unresolved marker before the first request."""
        if not isinstance(trace, RedactedTrace):
            raise TypeError('private trace must be redacted')
        if time.monotonic() < self._paused_until:
            self.rate_limited += 1
            return
        if self._private_client is None:
            client = _default_client(self._settings, synchronous=True)
            for key in ('_pyo3_client', 'tracing_queue', 'compressed_traces', '_process_buffered_run_ops', 'otel_exporter'):
                if not hasattr(client, key) or getattr(client, key) is not None:
                    raise RuntimeError('private trace client is not synchronous')
            self._private_client = client
        payloads = build_langsmith_runs(trace, project_name=self._settings.project)
        roots = [item for item in payloads if item.get('parent_run_id') is None]
        if len(roots) != 1:
            raise ValueError('private trace root is invalid')
        project = self.private_project_fingerprint()
        attempt = ledger.begin(site=site, owner=owner, epoch=epoch, project_fingerprint=project,
                               root_id=roots[0]['id'], job_id=job_id, kind=kind)
        for item in payloads:
            self._private_client.create_run(**item)
        ledger.accepted(attempt)

    async def export(self, trace: RedactedTrace) -> None:
        await asyncio.to_thread(self.export_sync, trace)

    def flush_pending(self) -> None:
        """Wait for the SDK queue to drain before releasing a subject barrier."""
        self._client.flush()

    def close(self) -> None:
        flush = getattr(self._client, "flush", None)
        if callable(flush):
            with suppress(Exception):
                flush(timeout=5.0)


def _is_rate_limit(error: BaseException) -> bool:
    status = getattr(getattr(error, "response", None), "status_code", None)
    return status == 429 or type(error).__name__ == "LangSmithRateLimitError"


def _default_client(settings: LangSmithSettings, *, on_error: Callable[[BaseException], None] | None = None,
                    synchronous: bool = False) -> Any:
    # Imported here so a process with tracing disabled never imports the SDK.
    from langsmith import Client  # noqa: PLC0415 - third-party, deliberately lazy

    extra: dict[str, Any] = {}
    if settings.no_retry:
        from urllib3.util.retry import Retry  # noqa: PLC0415 - third-party, with the SDK

        extra["retry_config"] = Retry(total=0, status=0, backoff_factor=0)
    if on_error is not None:
        extra["tracing_error_callback"] = on_error
    return Client(
        api_url=settings.endpoint,
        api_key=settings.api_key,
        auto_batch_tracing=not synchronous,
        **({"tracing_mode": "langsmith"} if synchronous else {}),
        timeout_ms=_CLIENT_TIMEOUT_MS,
        omit_traced_runtime_info=True,
        **extra,
    )


def langsmith_trace_exporter_factory(
    settings: TraceExportSettings, *, environ: Mapping[str, str] | None = None,
) -> LangSmithTraceExporter:
    """The exporter factory both entry points compose (dispatcher and worker)."""

    values = os.environ if environ is None else environ
    return LangSmithTraceExporter(LangSmithSettings.from_environment(settings, environ),
        receipt_directory=values.get("RAG_TRACE_VERIFICATION_RECEIPT_DIR") or None)


__all__ = [
    "AMBIENT_TRACING_VARIABLES",
    "DEFAULT_PROJECT",
    "LangSmithSettings",
    "LangSmithTraceExporter",
    "build_langsmith_runs",
    "langsmith_trace_exporter_factory",
    "refuse_ambient_langchain_tracing",
]
