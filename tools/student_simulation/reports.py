"""Pure report arithmetic and the one text-free writer every report goes through.

Nothing here performs I/O except ``write_text_free_json``,
``prepare_report_base`` and ``resolve_report_directory``.  Every report value is an identifier, a number,
a boolean or a closed-vocabulary code.  The writer enforces that rather than
trusting the callers: a string with a space, an Arabic letter, punctuation
outside a small identifier set, or any word of a loaded question is refused
before a byte is written, and the refusal names the key path, never the value.

A measurement with no source is ``null``, never ``0``: a zero would read as a
measured instant.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence, get_args

from scr.gpu_modal.prepare2 import L4_USD_PER_SECOND, LIVE_SCALEDOWN_WINDOW_SECONDS
from tools.student_simulation.questions import Expectations, Outcome, contains_fragment

REPORT_SUBDIRECTORY = "student-simulation"
COST_SCHEMA = "student-simulation-cost/1"
QUALITY_SCHEMA = "student-simulation-quality/1"
LATENCY_SCHEMA = "student-simulation-latency/1"
MANIFEST_SCHEMA = "student-simulation-run/1"

#: Fixed report wording, spelled as identifiers so the writer's own rule holds.
RECEIPT_NOTE = "reservation-ceiling-not-an-invoice"
MODAL_SOURCE = "scr/gpu_modal/prepare2.py:COST_SOURCE"
MODAL_BASIS = "public-price-list-arithmetic-not-a-bill:cpu-ram-region-excluded"

#: Informational service-level objectives (plan decision 3): TTFT p95 and the
#: full answer p95 on a warm container, errors below 1%, a cold question <= 6 min.
SLO_TTFT_P95_MS = 10_000
SLO_SEND_TO_DELIVERED_P95_MS = 30_000
SLO_COLD_MS = 360_000
SLO_ERROR_RATE_BELOW = 0.01

_VALUE = re.compile(r"\A[A-Za-z0-9._:+/@=-]{0,200}\Z")
_KEY = re.compile(r"\A[A-Za-z0-9._:+/@=-]{1,80}\Z")
#: Opaque machine identifiers: SHA-256/SHA-1/MD5-length lowercase hex digests
#: and canonical UUIDs.  They are generated, never derived from a question, so
#: a hex word a question happens to use ("dead", "face", "decade") occurring in
#: one by chance is not a leak.  They are exempt from the question-word rule
#: only -- ``_VALUE`` still applies -- so a receipt is never lost to chance.
_OPAQUE_ID = re.compile(
    r"\A(?:[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z"
)
_EXPECTATION_NAMES = ("outcome_in", "citations_state_in", "min_cited_labels", "max_cited_labels", "answer_language")

#: The answer outcomes, read from the one harness copy (``questions.Outcome``,
#: itself pinned to ``scr.DB.validation.AnswerOutcome`` by a set-equality test).
OUTCOME_VALUES = frozenset(get_args(Outcome))

#: Values the harness itself emits from closed sets.  An exact match is exempt
#: from the question-word rule (an outcome named ``model`` must stay writable
#: when a question happens to say "model"); everything else is checked.
TEXT_FREE_VOCABULARY = frozenset({
    RECEIPT_NOTE, MODAL_SOURCE, MODAL_BASIS, COST_SCHEMA, QUALITY_SCHEMA, LATENCY_SCHEMA, MANIFEST_SCHEMA,
    "answer", "auxiliary", "embedding", "rerank",
    *OUTCOME_VALUES, "unknown", "none", "mixed", "ar", "en",
    "stop", "length", "content_filter", "reranker_fallback", "rewrite_fallback",
    "available", "pending", "missing", "unavailable",
    "accepted", "claimed", "generating", "answered", "delivered", "failed", "cancelled", "uncertain",
    "queued", "dispatching", "delivering", "stale",
    "refused", "retryable",
    "in_sources", "follow_up", "out_of_sources", "like", "dislike",
    "pass", "fail", "not_set", "ok", "skipped", "updated", "recorded", "deleted", "deduplicated",
    "public", "private", "sigmoid-v1",
    "ready", "starting", "not_ready", "circuit_open", "closed", "open", "half_open", "unverified",
})


class ReportNotTextFree(ValueError):
    """A report value is not provably text-free.  Only the key path is named."""

    def __init__(self, key_path: str) -> None:
        self.key_path = key_path
        super().__init__(f"report value at {key_path} is not text-free; nothing was written")


class ReportDirectoryRefused(ValueError):
    """The report directory is outside ``<repo>/.cache/student-simulation`` or is not private."""


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------


def _check(value: Any, key_path: str, fragments: frozenset[str], exempt: frozenset[str]) -> None:
    if value is None or isinstance(value, bool) or isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ReportNotTextFree(key_path)
        return
    if isinstance(value, str):
        if _VALUE.fullmatch(value) is None:
            raise ReportNotTextFree(key_path)
        if value in TEXT_FREE_VOCABULARY or value in exempt or _OPAQUE_ID.fullmatch(value) is not None:
            return
        if contains_fragment(value, fragments):
            raise ReportNotTextFree(key_path)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            # Keys are the harness's own field names or short labels (``S1``,
            # a ledger category); they are held to the identifier shape only.
            if not isinstance(key, str) or _KEY.fullmatch(key) is None:
                raise ReportNotTextFree(f"{key_path}.<key>")
            _check(item, f"{key_path}.{key}", fragments, exempt)
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check(item, f"{key_path}[{index}]", fragments, exempt)
        return
    raise ReportNotTextFree(key_path)


def assert_text_free(payload: Any, *, fragments: frozenset[str], exempt: Iterable[str] = ()) -> None:
    """Raise ``ReportNotTextFree`` unless every key and value is text-free."""

    _check(payload, "$", frozenset(fragments), frozenset(exempt))


def _private_directory(directory: Path) -> None:
    """Create ``directory`` 0700 when absent; an existing one must already be a private real directory.

    An existing directory is never ``chmod``-ed: a mode change on a directory
    this harness did not create (a shared bind mount, an archive) is a side
    effect nobody asked for.  A symlink, a non-directory or a directory open to
    group or other is refused instead.  The parent must exist.
    """

    try:
        info = directory.lstat()
    except FileNotFoundError:
        directory.mkdir(mode=0o700)
        os.chmod(directory, 0o700)  # only the directory created just now; the umask may have widened nothing
        return
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        raise ReportDirectoryRefused("report directories must be private (0700) real directories; not changed")


def write_text_free_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    fragments: frozenset[str],
    exempt: Iterable[str] = (),
) -> Path:
    """Atomically write one 0600 report after proving it text-free, or write nothing."""

    assert_text_free(payload, fragments=fragments, exempt=exempt)
    data = json.dumps(payload, sort_keys=True, indent=1, ensure_ascii=True, allow_nan=False) + "\n"
    target = Path(path)
    _private_directory(target.parent)
    descriptor, temporary = tempfile.mkstemp(dir=str(target.parent), prefix=".report-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


def report_base(repo_root: Path, requested: str | Path | None) -> Path:
    """Where run directories go: ``<repo>/.cache/student-simulation`` or a directory below it.

    Anything else under ``.cache`` -- the serving ledger's bind-mounted
    directory, the ``SHA256SUMS``-governed archive -- is refused, so a run can
    neither write into nor change the mode of a directory it does not own.
    Symlinks are resolved first.  No I/O beyond path resolution.
    """

    root = (Path(repo_root) / ".cache" / REPORT_SUBDIRECTORY).resolve()
    if requested is None:
        return root
    candidate = Path(requested)
    if not candidate.is_absolute():
        candidate = Path(repo_root) / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ReportDirectoryRefused("--report-dir must be <repo>/.cache/student-simulation or a directory below it")
    return resolved


def prepare_report_base(repo_root: Path, requested: str | Path | None) -> Path:
    """Create the report base (0700) component by component, or refuse; returns it.

    Every component from ``<repo>/.cache/student-simulation`` down to the base
    is created 0700 when absent and must already be private when present; no
    existing directory is ``chmod``-ed.  Run before the run lock, so a refused
    directory refuses the run before anything wakes or spends.
    """

    base = report_base(repo_root, requested)
    root = report_base(repo_root, None)
    root.parent.mkdir(parents=True, exist_ok=True)  # ``.cache`` itself: created if absent, never chmod-ed
    current = root
    _private_directory(current)
    for part in base.relative_to(root).parts:
        current = current / part
        _private_directory(current)
    return base


def resolve_report_directory(
    repo_root: Path,
    requested: str | Path | None,
    *,
    started_at: datetime,
    run_id: str,
) -> Path:
    """The run's private report directory, always under ``<repo>/.cache/student-simulation``."""

    base = prepare_report_base(repo_root, requested)
    directory = base / f"{started_at.strftime('%Y%m%dT%H%M%SZ')}-{run_id[:12]}"
    _private_directory(directory)
    return directory


# ---------------------------------------------------------------------------
# Arithmetic
# ---------------------------------------------------------------------------


def percentile_nearest_rank(values: Iterable[float | int | None], percentile: float) -> float | int | None:
    """Nearest-rank percentile over the known values; ``None`` when there are none."""

    known = sorted(value for value in values if value is not None)
    if not known:
        return None
    rank = max(1, math.ceil(percentile / 100 * len(known)))
    return known[min(rank, len(known)) - 1]


def summarize(values: Sequence[float | int | None]) -> dict[str, Any]:
    known = [value for value in values if value is not None]
    return {
        "n": len(known),
        "p50": percentile_nearest_rank(known, 50),
        "p95": percentile_nearest_rank(known, 95),
        "max": max(known) if known else None,
    }


def answer_language(arabic_letters: int | None, latin_letters: int | None) -> str | None:
    """``ar`` or ``en`` when one script is at least 60% of the letters, else ``mixed``."""

    if arabic_letters is None or latin_letters is None:
        return None
    letters = arabic_letters + latin_letters
    if letters <= 0:
        return None
    if arabic_letters / letters >= 0.6:
        return "ar"
    if latin_letters / letters >= 0.6:
        return "en"
    return "mixed"


def title_digest(title: str) -> str:
    """The SHA-256 of a normalized source title: whitespace collapsed, NFC, case-folded.

    The driver keeps this digest of each displayed citation title instead of
    the title, so an evaluator can match a displayed source against the titles
    it expected (``tools.answer_evaluation``) while the reports stay text-free
    (a 64-hex value is an opaque identifier to the writer).  The digest is not
    salted: a short private file title could be recovered by guessing it from a
    dictionary.  That is accepted only because the simulation is synthetic-only
    (the question loader requires an ``@example.invalid`` student and the
    isolated site), so the library it reads is the project's own fixture set.
    """

    normalized = unicodedata.normalize("NFC", " ".join(title.split())).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _ms(later: float | None, earlier: float | None) -> int | None:
    if later is None or earlier is None:
        return None
    return int(round((later - earlier) * 1000))


def _seconds_between(later: datetime | None, earlier: datetime | None) -> float | None:
    if later is None or earlier is None:
        return None
    return max(0.0, (later - earlier).total_seconds())


# ---------------------------------------------------------------------------
# Dispatcher log lines
# ---------------------------------------------------------------------------

#: ``stage_begin`` is kept since M4.10 (MVP-2.5): the reranker's begin line
#: carries the pre-window candidate count, which proves the window in force.
LOG_EVENTS = frozenset({"stage_begin", "stage_end", "stage_failure", "medmo_generation", "reranker", "qdrant_search"})
LOG_STAGES = frozenset({
    "query_embedding", "qdrant_query", "rerank", "library_retrieval", "first_content_received",
    "generation", "job_generation", "delivery", "job_delivery",
})
LOG_INTEGER_FIELDS = frozenset({
    "duration_ms", "latency_ms", "prompt_tokens", "completion_tokens", "input_candidates",
    "retrieved_candidates", "selected", "http_status",
})
LOG_ENUM_FIELDS = {
    "kind": frozenset({"answer", "summary", "title", "unknown"}),
    "finish_reason": frozenset({"stop", "length", "content_filter", "unknown"}),
    "outcome": frozenset({"success", "failure", "cancelled"}),
}
_LOG_MARKER = "rag_metric "
#: Report metric -> dispatcher stage names, in preference order.
LOG_STAGE_METRICS = {
    "query_embedding": ("query_embedding",),
    "qdrant_query": ("qdrant_query",),
    "rerank": ("rerank",),
    "retrieval": ("library_retrieval",),
    "model_first_content": ("first_content_received",),
    "generation": ("job_generation", "generation"),
    "delivery": ("job_delivery", "delivery"),
}


@dataclass(frozen=True)
class StageMetrics:
    """Allowlisted fields of one job's ``rag_metric`` lines, plus a malformed-line count."""

    records: tuple[dict[str, Any], ...]
    malformed_lines: int


def parse_stage_metrics(lines: Iterable[str], job_id: str) -> StageMetrics:
    """Keep only allowlisted integer and enum fields of this job's metric lines."""

    records: list[dict[str, Any]] = []
    malformed = 0
    for line in lines:
        index = line.find(_LOG_MARKER)
        if index < 0:
            continue
        try:
            payload = json.loads(line[index + len(_LOG_MARKER):])
        except ValueError:
            malformed += 1
            continue
        if not isinstance(payload, dict):
            malformed += 1
            continue
        if payload.get("job_id") != job_id or payload.get("event") not in LOG_EVENTS:
            continue
        record: dict[str, Any] = {"event": payload["event"]}
        stage = payload.get("stage")
        if stage is not None:
            if stage not in LOG_STAGES:
                continue
            record["stage"] = stage
        for name in LOG_INTEGER_FIELDS:
            value = payload.get(name)
            if type(value) is int and 0 <= value <= 10**9:
                record[name] = value
        for name, allowed in LOG_ENUM_FIELDS.items():
            value = payload.get(name)
            if isinstance(value, str) and value in allowed:
                record[name] = value
        records.append(record)
    return StageMetrics(records=tuple(records), malformed_lines=malformed)


def _first_rerank_field(metrics: StageMetrics, event: str, field: str) -> int | None:
    record = next(
        (
            record for record in metrics.records
            if record.get("event") == event and record.get("stage") == "rerank"
            and record.get("kind", "answer") == "answer"
        ),
        None,
    )
    return record.get(field) if record is not None else None


def stage_latencies(metrics: StageMetrics | None) -> dict[str, int | None]:
    """Server-side stage durations (ms) and token counts for one answer job.

    Since M4.10 it also reports the reranker's window evidence:
    ``rerank_input_candidates`` (how many candidates were scored, from the
    rerank ``stage_end``) and ``rerank_pre_window_candidates`` (how many were
    retrieved before the window, from the rerank ``stage_begin``).  Durations
    still come from ``stage_end`` records only, so no timing changes.
    """

    result: dict[str, int | None] = {name: None for name in LOG_STAGE_METRICS}
    result.update(
        prompt_tokens=None, completion_tokens=None,
        rerank_input_candidates=None, rerank_pre_window_candidates=None,
    )
    if metrics is None:
        return result
    result["rerank_input_candidates"] = _first_rerank_field(metrics, "stage_end", "input_candidates")
    result["rerank_pre_window_candidates"] = _first_rerank_field(metrics, "stage_begin", "retrieved_candidates")
    for metric, stages in LOG_STAGE_METRICS.items():
        for stage in stages:
            match = next(
                (
                    record for record in metrics.records
                    if record.get("event") == "stage_end" and record.get("stage") == stage
                    and record.get("kind", "answer") == "answer"
                    and ("duration_ms" in record or "latency_ms" in record)
                ),
                None,
            )
            if match is not None:
                result[metric] = match.get("duration_ms", match.get("latency_ms"))
                break
    tokens = [record for record in metrics.records if "prompt_tokens" in record or "completion_tokens" in record]
    answer_tokens = [record for record in tokens if record.get("kind") == "answer"] or [
        record for record in tokens if "kind" not in record
    ]
    if answer_tokens:
        result["prompt_tokens"] = answer_tokens[0].get("prompt_tokens")
        result["completion_tokens"] = answer_tokens[0].get("completion_tokens")
    return result


# ---------------------------------------------------------------------------
# What the driver observed for one question
# ---------------------------------------------------------------------------


@dataclass
class QuestionObservation:
    """Identifiers, counts and monotonic instants for one asked question.  No text."""

    question_id: str
    conversation_id: str
    language: str
    kind: str
    expect: Expectations | None = None
    feedback: str | None = None
    job_id: str | None = None
    source_message_id: str | None = None
    reply_message_id: str | None = None
    thread_id: str | None = None
    job_status: str | None = None
    outcome: str | None = None
    finish_reason: str | None = None
    fallback_status: str | None = None
    citations_state: str | None = None
    displayed_labels: list[str] | None = None
    #: ``title_digest`` of each displayed citation's title, parallel to
    #: ``displayed_labels`` (``None`` where an item had no title); the title
    #: itself is never kept.
    displayed_title_sha256: list[str | None] | None = None
    citation_scopes: list[str] | None = None
    citation_ranks: list[int] | None = None
    cite_markers_total: int | None = None
    cited_labels: list[int] | None = None
    answer_chars: int | None = None
    arabic_letters: int | None = None
    latin_letters: int | None = None
    reranker_relevance: dict[str, float] | None = None
    feedback_status: str = "not_set"
    memory_fact_id: str | None = None
    memory_status: str = "not_set"
    stages: list[dict[str, Any]] = field(default_factory=list)
    t_send: float | None = None
    t_job_visible: float | None = None
    t_delivered_poll: float | None = None
    stream_first_frame: float | None = None
    stream_first_started: float | None = None
    stream_first_delta: float | None = None
    stream_generation_finished: float | None = None
    stream_committed: float | None = None
    stream_deltas: int | None = None
    stream_chars: int | None = None
    stream_reconnects: int | None = None
    log_metrics: StageMetrics | None = None
    ledger_before: dict[str, Any] | None = None
    ledger_after: dict[str, Any] | None = None

    def stage(self, name: str, status: str, code: str | None = None) -> None:
        self.stages.append({"name": name, "status": status, "code": code})

    @property
    def failed_stages(self) -> list[dict[str, Any]]:
        return [item for item in self.stages if item["status"] == "failed"]


def _expectations(observation: QuestionObservation, language: str | None) -> dict[str, str]:
    expect = observation.expect
    result = {name: "not_set" for name in _EXPECTATION_NAMES}
    if expect is None:
        return result
    cited = len(observation.cited_labels) if observation.cited_labels is not None else None
    if expect.outcome_in is not None:
        result["outcome_in"] = "pass" if observation.outcome in expect.outcome_in else "fail"
    if expect.citations_state_in is not None:
        result["citations_state_in"] = "pass" if observation.citations_state in expect.citations_state_in else "fail"
    if expect.min_cited_labels is not None:
        result["min_cited_labels"] = "pass" if cited is not None and cited >= expect.min_cited_labels else "fail"
    if expect.max_cited_labels is not None:
        result["max_cited_labels"] = "pass" if cited is not None and cited <= expect.max_cited_labels else "fail"
    if expect.answer_language is not None:
        result["answer_language"] = "pass" if language == expect.answer_language else "fail"
    return result


def displayed_title_digests(labels: list[str] | None, digests: list[str | None] | None) -> list[str | None] | None:
    """The title digests in the order of the reported ``displayed_labels`` (sorted, de-duplicated).

    ``digests`` is parallel to ``labels`` as the API listed them; a label listed
    twice keeps its first digest.  Unpaired input -- either side missing, or the
    lengths differ -- is unmeasured (``None``), never a guess.
    """

    if labels is None or digests is None or len(labels) != len(digests):
        return None
    by_label: dict[str, str | None] = {}
    for label, digest in zip(labels, digests, strict=True):
        by_label.setdefault(label, digest)
    return [by_label[label] for label in sorted(by_label)]


def question_quality(observation: QuestionObservation) -> dict[str, Any]:
    language = answer_language(observation.arabic_letters, observation.latin_letters)
    displayed = sorted(set(observation.displayed_labels)) if observation.displayed_labels is not None else None
    cited = (
        sorted({f"S{label}" for label in observation.cited_labels}) if observation.cited_labels is not None else None
    )
    return {
        "question_id": observation.question_id,
        "conversation_id": observation.conversation_id,
        "language": observation.language,
        "kind": observation.kind,
        "job_id": observation.job_id,
        "reply_message_id": observation.reply_message_id,
        "job_status": observation.job_status,
        "outcome": observation.outcome,
        "finish_reason": observation.finish_reason,
        "fallback_status": observation.fallback_status,
        "citations_state": observation.citations_state,
        "displayed_labels": displayed,
        "displayed_title_sha256": displayed_title_digests(observation.displayed_labels,
                                                          observation.displayed_title_sha256),
        "citation_scopes": observation.citation_scopes,
        "citation_ranks": observation.citation_ranks,
        "cited_labels": cited,
        "cite_markers_total": observation.cite_markers_total,
        "cited_not_displayed": (
            sorted(set(cited) - set(displayed)) if cited is not None and displayed is not None else None
        ),
        "displayed_not_cited": (
            sorted(set(displayed) - set(cited)) if cited is not None and displayed is not None else None
        ),
        "answer_chars": observation.answer_chars,
        "answer_language": language,
        "language_matches_question": None if language is None else language == observation.language,
        "reranker_relevance": observation.reranker_relevance,
        "feedback_status": observation.feedback_status,
        "memory_fact_id": observation.memory_fact_id,
        "memory_status": observation.memory_status,
        "expectations": _expectations(observation, language),
        "stages": list(observation.stages),
    }


def build_quality_report(
    observations: Sequence[QuestionObservation],
    *,
    conversations: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Per-question quality facts and run totals.  Expectations are report-only here."""

    rows = [question_quality(item) for item in observations]
    outcomes: dict[str, int] = {}
    for row in rows:
        key = (
            row["outcome"] if row["outcome"] in OUTCOME_VALUES
            else "unknown"
        )
        outcomes[key] = outcomes.get(key, 0) + 1
    with_cites = [row for row in rows if row["cited_labels"] is not None]
    expectation_failures = sum(
        1 for row in rows for verdict in row["expectations"].values() if verdict == "fail"
    )
    return {
        "schema": QUALITY_SCHEMA,
        "questions": rows,
        "totals": {
            "questions": len(rows),
            "outcomes": outcomes,
            "finish_reason_length": sum(1 for row in rows if row["finish_reason"] == "length"),
            "answers_with_cite_marker": sum(1 for row in with_cites if row["cited_labels"]),
            "answers_with_known_cite_count": len(with_cites),
            "share_with_cite_marker": (
                round(sum(1 for row in with_cites if row["cited_labels"]) / len(with_cites), 4) if with_cites else None
            ),
            "answers_displaying_uncited_sources": sum(1 for row in rows if row["displayed_not_cited"]),
            "expectation_failures": expectation_failures,
            "history_ok": all(item.get("history_ok") is True for item in conversations) if conversations else None,
            "title_generated": all(item.get("title_generated") is True for item in conversations) if conversations else None,
        },
        "conversations": [dict(item) for item in conversations],
    }


def question_latency(observation: QuestionObservation) -> dict[str, Any]:
    delivered_at = observation.stream_committed if observation.stream_committed is not None else observation.t_delivered_poll
    server = stage_latencies(observation.log_metrics)
    return {
        "question_id": observation.question_id,
        "job_id": observation.job_id,
        "send_to_job_visible": _ms(observation.t_job_visible, observation.t_send),
        "ttft_stream": _ms(observation.stream_first_delta, observation.t_send),
        "send_to_generation_finished": _ms(observation.stream_generation_finished, observation.t_send),
        "send_to_delivered": _ms(delivered_at, observation.t_send),
        "stream_generation": _ms(observation.stream_generation_finished, observation.stream_first_started),
        "stream_deltas": observation.stream_deltas,
        "stream_chars": observation.stream_chars,
        "stream_reconnects": observation.stream_reconnects,
        "log_malformed_lines": observation.log_metrics.malformed_lines if observation.log_metrics else None,
        **server,
    }


_LATENCY_METRICS = (
    "send_to_job_visible", "ttft_stream", "send_to_generation_finished", "send_to_delivered", "stream_generation",
    "query_embedding", "qdrant_query", "rerank", "retrieval", "model_first_content", "generation", "delivery",
    "prompt_tokens", "completion_tokens",
)


def build_latency_report(
    observations: Sequence[QuestionObservation],
    *,
    cold_start_seconds: float | None,
    prewake: bool,
    warm_at_start: bool | None,
) -> dict[str, Any]:
    """Latency rows, aggregates and the informational SLOs.

    A cold start is reported only when the live app was *seen* at zero
    containers before the run woke it (``warm_at_start is False``).  A warm app,
    or a container count that could not be read, gives ``null``: a number there
    would claim a cold start that was never measured.
    """

    rows = [question_latency(item) for item in observations]
    aggregate = {metric: summarize([row[metric] for row in rows]) for metric in _LATENCY_METRICS}
    # The TTFT and full-answer SLOs are for a warm container.  Without the
    # explicit wake the first question may meet a cold app (unless the app was
    # seen warm): it is judged by the cold-start SLO, not by the warm p95s,
    # where with five questions it would *be* the p95.
    cold_first = not prewake and warm_at_start is not True and bool(rows)
    warm_rows = rows[1:] if cold_first else rows
    ttft_p95 = percentile_nearest_rank([row["ttft_stream"] for row in warm_rows], 95)
    delivered_p95 = percentile_nearest_rank([row["send_to_delivered"] for row in warm_rows], 95)
    # Every question that did not end delivered with no failed stage is an error
    # (skipped and window-exhausted questions included).
    errors = sum(1 for item in observations if item.failed_stages or item.job_status != "delivered")
    error_rate = round(errors / len(observations), 4) if observations else None
    if warm_at_start is not False:
        cold_start_seconds = None
        cold_ms = None
    elif prewake:
        cold_ms = int(round(cold_start_seconds * 1000)) if cold_start_seconds is not None else None
    else:
        cold_ms = rows[0]["send_to_delivered"] if rows else None

    def _slo(name: str, threshold: int, observed: Any) -> dict[str, Any]:
        return {"metric": name, "threshold_ms": threshold, "observed_ms": observed,
                "met": None if observed is None else observed <= threshold}

    def _ratio_slo(name: str, below: float, observed: float | None) -> dict[str, Any]:
        return {"metric": name, "threshold_ratio_below": below, "observed_ratio": observed,
                "met": None if observed is None else observed < below}

    return {
        "schema": LATENCY_SCHEMA,
        "unit": "ms",
        "prewake": prewake,
        "warm_at_start": warm_at_start,
        "cold_start_seconds": cold_start_seconds,
        "questions": rows,
        "aggregate": aggregate,
        "slo_cold_first_question_excluded": cold_first,
        "errors": {"questions": len(observations), "failed": errors},
        "slo_informational": [
            _slo("ttft_stream_p95", SLO_TTFT_P95_MS, ttft_p95),
            _slo("send_to_delivered_p95", SLO_SEND_TO_DELIVERED_P95_MS, delivered_p95),
            _ratio_slo("error_rate", SLO_ERROR_RATE_BELOW, error_rate),
            _slo("cold_start", SLO_COLD_MS, cold_ms),
        ],
    }


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


def modal_estimate(
    *,
    wake_requested_at: datetime | None,
    first_send_at: datetime | None,
    container_started_at: datetime | None,
    zero_containers_at: datetime | None,
    cold_start_seconds: float | None,
    prewake: bool,
) -> dict[str, Any]:
    """Modal GPU seconds and their price-list cost.  Arithmetic, not a bill."""

    start = wake_requested_at if prewake else first_send_at
    upper = _seconds_between(zero_containers_at, start)
    lower = _seconds_between(zero_containers_at, container_started_at)
    return {
        "cold_start_seconds": cold_start_seconds,
        "gpu_seconds_upper": upper,
        "gpu_seconds_lower": lower,
        "l4_usd_per_second": L4_USD_PER_SECOND,
        "usd_upper": None if upper is None else round(upper * L4_USD_PER_SECOND, 6),
        "usd_lower": None if lower is None else round(lower * L4_USD_PER_SECOND, 6),
        "if_not_stopped_tail_usd": round(LIVE_SCALEDOWN_WINDOW_SECONDS * L4_USD_PER_SECOND, 6),
        "source": MODAL_SOURCE,
        "basis": MODAL_BASIS,
    }


def _ledger_view(snapshot: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    return {
        "committed_micro_usd": snapshot.get("committed_micro_usd"),
        "units_by_category": dict(snapshot.get("units_by_category") or {}),
        "reserved_rows": snapshot.get("reserved_rows"),
        "settled_rows": snapshot.get("settled_rows"),
    }


def ledger_delta(before: Mapping[str, Any] | None, after: Mapping[str, Any] | None) -> dict[str, Any]:
    if before is None or after is None:
        return {"delta_units_by_category": None, "delta_micro_usd": None}
    units_before = before.get("units_by_category") or {}
    units_after = after.get("units_by_category") or {}
    return {
        "delta_units_by_category": {
            category: int(units_after.get(category, 0)) - int(units_before.get(category, 0))
            for category in sorted(set(units_before) | set(units_after))
        },
        "delta_micro_usd": int(after.get("committed_micro_usd", 0)) - int(before.get("committed_micro_usd", 0)),
    }


def build_cost_receipt(
    *,
    envelope: Mapping[str, Any],
    envelope_digest: str,
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    observations: Sequence[QuestionObservation],
    planned: Mapping[str, Mapping[str, int]],
    modal: Mapping[str, Any],
    outstanding_jobs: int | None = None,
) -> dict[str, Any]:
    """The ledger delta of the run and of each question.

    ``provisional`` is true unless the final snapshot exists and every answer
    job had settled before it (``outstanding_jobs == 0``): a job still running
    can reserve after the snapshot, and a reservation is never refunded, so
    such a receipt may understate the run.
    """

    run = ledger_delta(before, after)
    cap = envelope.get("max_estimated_micro_usd")
    committed_after = after.get("committed_micro_usd") if after is not None else None
    return {
        "schema": COST_SCHEMA,
        "note": RECEIPT_NOTE,
        "allocation_id": envelope.get("allocation_id"),
        "envelope_digest": envelope_digest,
        "window_utc": {"starts_at": envelope.get("starts_at"), "expires_at": envelope.get("expires_at")},
        "rates_micro_usd": dict(envelope.get("estimated_micro_usd_per_call") or {}),
        "limits": dict(envelope.get("limits") or {}),
        "cap_micro_usd": cap,
        "before": _ledger_view(before),
        "after": _ledger_view(after),
        "per_question": [
            {"question_id": item.question_id, "job_id": item.job_id, **ledger_delta(item.ledger_before, item.ledger_after)}
            for item in observations
        ],
        "run_total": run,
        "outstanding_jobs": outstanding_jobs,
        "provisional": after is None or outstanding_jobs is None or outstanding_jobs > 0,
        "remaining_micro_usd": None if cap is None or committed_after is None else int(cap) - int(committed_after),
        "planned": {
            "expected": {category: counts["expected"] for category, counts in planned.items()},
            "worst": {category: counts["worst"] for category, counts in planned.items()},
        },
        "actual": run["delta_units_by_category"],
        "modal_estimate": dict(modal),
    }


def build_run_manifest(
    *,
    run_id: str,
    started_at: datetime,
    finished_at: datetime,
    git_head: str | None,
    git_dirty: bool | None,
    questions_path: str,
    questions_id: str,
    questions_sha256: str,
    tool_sources_sha256: Mapping[str, str],
    stages: Sequence[Mapping[str, Any]],
    warnings: Sequence[str],
    exit_code: int,
    teardown: Mapping[str, Any],
    options: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "schema": MANIFEST_SCHEMA,
        "run_id": run_id,
        "started_at_utc": started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "finished_at_utc": finished_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_head": git_head,
        "git_dirty": git_dirty,
        "questions_file": {"path": questions_path, "id": questions_id, "sha256": questions_sha256},
        "tool_sources_sha256": dict(tool_sources_sha256),
        "options": dict(options),
        "stages": [dict(item) for item in stages],
        "warnings": list(warnings),
        "exit_code": exit_code,
        "teardown": dict(teardown),
    }
