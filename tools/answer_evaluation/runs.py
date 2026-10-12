"""Read simulation run directories and bind their rows to the evaluation set.

A run directory is what ``python -m tools.student_simulation run`` wrote:
four text-free reports.  ``score`` reads two of them -- ``run-manifest.json``
(which question file ran, by digest) and ``quality-report.json`` (one row per
question); ``compare`` (M4.10) also reads ``latency-report.json`` through
``load_run_latency`` -- each a regular, non-symlink file of at most ``MAX_RUN_FILE_BYTES``
parsed without duplicate keys.  A quality row is read with only the fields the
evaluator uses (extra fields are ignored, so the simulation's report may grow),
but each of those is type-checked strictly.

Binding refuses rather than guesses: the shards index must be this set's (by
digest), every run must be one of the indexed shards (by the question file's
digest in its manifest), its rows must be exactly that shard's questions with
the set's language and the exported kind, and no shard may be scored from two
runs.  A refusal names the file, a key path and an error code -- never a value.

A run made with ``run --strict-quality`` and a non-zero ``exit_code`` is
refused (``strict_quality_run``): under that flag the harness exits non-zero
when one shard expectation fails, so the exit code no longer separates a harness
failure from an answer the evaluator would score (one negative question of ten
not declared, say).  ``runs_exit_zero`` would then report a broken run that is
not there.  Shards run without ``--strict-quality``; a strict run that exited
0 is unambiguous and is accepted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tools.answer_evaluation.evalset import LoadedEvaluationSet, simulation_kind
from tools.student_simulation.questions import QuestionFileError, parse_strict_document

RUN_MANIFEST = "run-manifest.json"
QUALITY_REPORT = "quality-report.json"
#: Read only by ``compare`` (M4.10, MVP-2.5); ``score`` never opens it.
LATENCY_REPORT = "latency-report.json"
MAX_RUN_FILE_BYTES = 4 * 1024 * 1024
MAX_INDEX_FILE_BYTES = 1024 * 1024

_HEX64 = r"^[0-9a-f]{64}$"
_ID = r"^[a-z0-9][a-z0-9-]{0,63}$"
_LABEL = r"^[A-Za-z0-9_-]{1,32}$"
_SAFE_LOCATION_PART = re.compile(r"\A[A-Za-z0-9_-]{1,40}\Z")


class RunRefused(ValueError):
    """A run, the index or the binding is refused.  ``reasons`` are ``file: path: code`` only."""

    def __init__(self, reasons: tuple[str, ...]) -> None:
        self.reasons = tuple(reasons) or ("runs: refused",)
        super().__init__("runs_refused: " + "; ".join(self.reasons))


class DuplicateShardRun(RunRefused):
    """Two runs ran the same shard; the user chooses which one is scored."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Lenient(BaseModel):
    """Strict types for the fields read; unknown fields ignored so the report may grow."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)


class IndexShard(_Strict):
    id: str = Field(pattern=_ID)
    file: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}\.json$")
    sha256: str = Field(pattern=_HEX64)
    questions: list[str] = Field(min_length=1, max_length=64)
    conversations: int = Field(ge=1, le=64)
    expected_micro_usd: int = Field(ge=0)
    worst_micro_usd: int = Field(ge=0)


class PlannedTotals(_Strict):
    expected: int = Field(ge=0)
    worst: int = Field(ge=0)
    note: Literal["reservation-ceiling-not-an-invoice"]


class ShardsIndex(_Strict):
    schema_id: Literal["answer-evaluation-shards/1"] = Field(alias="schema")
    set_id: str
    set_sha256: str = Field(pattern=_HEX64)
    student_source_sha256: str = Field(pattern=_HEX64)
    planned_micro_usd: PlannedTotals
    shards: list[IndexShard] = Field(min_length=1, max_length=99)


class QuestionsFileRef(_Lenient):
    id: str
    sha256: str = Field(pattern=_HEX64)


class RunOptions(_Lenient):
    #: Absent in a manifest that predates the flag (or a fixture's ``{}``): not strict.
    strict_quality: bool | None = None


class RunManifest(_Lenient):
    schema_id: Literal["student-simulation-run/1"] = Field(alias="schema")
    run_id: str = Field(pattern=r"^[A-Za-z0-9-]{1,64}$")
    git_head: str | None = None
    git_dirty: bool | None = None
    exit_code: int
    questions_file: QuestionsFileRef
    options: RunOptions | None = None

    @property
    def strict_quality(self) -> bool:
        return self.options is not None and self.options.strict_quality is True


class QualityRow(_Lenient):
    question_id: str = Field(pattern=_ID)
    language: str
    kind: str
    job_status: str | None
    outcome: str | None
    finish_reason: str | None
    citations_state: str | None
    displayed_labels: list[str] | None
    cited_labels: list[str] | None
    cited_not_displayed: list[str] | None
    displayed_not_cited: list[str] | None
    answer_language: str | None
    displayed_title_sha256: list[str | None] | None = None


class QualityReport(_Lenient):
    schema_id: Literal["student-simulation-quality/1"] = Field(alias="schema")
    questions: list[QualityRow] = Field(max_length=64)


class LatencyRow(_Lenient):
    """The per-question latency fields ``compare`` reads; everything else in the row is ignored.

    The two reranker window fields were added to the harness by M4.10; a
    report written before them reads as ``None`` (unmeasured), never as 0.
    """

    question_id: str = Field(pattern=_ID)
    rerank: int | None = Field(default=None, ge=0)
    generation: int | None = Field(default=None, ge=0)
    send_to_delivered: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    rerank_input_candidates: int | None = Field(default=None, ge=0)
    rerank_pre_window_candidates: int | None = Field(default=None, ge=0)


class LatencyReport(_Lenient):
    schema_id: Literal["student-simulation-latency/1"] = Field(alias="schema")
    questions: list[LatencyRow] = Field(max_length=64)


@dataclass(frozen=True)
class RunEvidence:
    directory: Path
    manifest: RunManifest
    rows: tuple[QualityRow, ...]

    @property
    def questions_sha256(self) -> str:
        return self.manifest.questions_file.sha256


@dataclass(frozen=True)
class BoundRows:
    """The bound evidence: one row per observed question, and which run scored which shard."""

    rows_by_question_id: dict[str, dict[str, Any]]
    runs: tuple[RunEvidence, ...]
    shard_by_run: dict[str, str] = field(default_factory=dict)


def _known_names(*models: type[BaseModel]) -> frozenset[str]:
    names = {"schema"}
    for model in models:
        names.update(model.model_fields)
    return frozenset(names)


_KNOWN = _known_names(IndexShard, PlannedTotals, ShardsIndex, QuestionsFileRef, RunOptions, RunManifest, QualityRow,
                      QualityReport, LatencyRow, LatencyReport)


def _location(parts: tuple) -> str:
    rendered = []
    for part in parts:
        if isinstance(part, int):
            rendered.append(str(part))
        elif isinstance(part, str) and part in _KNOWN and _SAFE_LOCATION_PART.fullmatch(part):
            rendered.append(part)
        else:
            rendered.append("<key>")
    return ".".join(rendered) or "$"


def _read_document(path: Path, name: str, limit: int) -> object:
    try:
        if path.is_symlink():
            raise RunRefused((f"{name}: symlink",))
        if not path.is_file():
            raise RunRefused((f"{name}: not_a_regular_file",))
        if path.stat().st_size > limit:
            raise RunRefused((f"{name}: too_large",))
        raw = path.read_bytes()
    except OSError:
        raise RunRefused((f"{name}: unreadable",)) from None
    try:
        return parse_strict_document(raw, ".json", max_bytes=limit)
    except QuestionFileError as error:
        raise RunRefused(tuple(reason.replace("question_file:", f"{name}:", 1) for reason in error.reasons)) from None


def _validate(model: type[BaseModel], payload: object, name: str) -> Any:
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        raise RunRefused(tuple(
            f"{name}: {_location(tuple(item.get('loc', ())))}: {item.get('type', 'invalid')}"
            for item in error.errors(include_url=False, include_input=False, include_context=False)
        )) from None


def load_shards_index(path: str | Path) -> ShardsIndex:
    candidate = Path(path)
    return _validate(ShardsIndex, _read_document(candidate, "shards-index", MAX_INDEX_FILE_BYTES), "shards-index")


def load_run(directory: str | Path) -> RunEvidence:
    """Read one run directory's manifest and quality report, or raise ``RunRefused``."""

    candidate = Path(directory)
    if candidate.is_symlink():
        raise RunRefused(("run: symlink",))
    if not candidate.is_dir():
        raise RunRefused(("run: not_a_directory",))
    manifest = _validate(RunManifest, _read_document(candidate / RUN_MANIFEST, "run-manifest", MAX_RUN_FILE_BYTES),
                         "run-manifest")
    quality = _validate(QualityReport, _read_document(candidate / QUALITY_REPORT, "quality-report",
                                                      MAX_RUN_FILE_BYTES), "quality-report")
    return RunEvidence(directory=candidate, manifest=manifest, rows=tuple(quality.questions))


def load_run_latency(directory: str | Path) -> tuple[LatencyRow, ...]:
    """Read one run directory's ``latency-report.json`` rows, or raise ``RunRefused``.

    The same reader as ``load_run``: a regular, non-symlink file of at most
    ``MAX_RUN_FILE_BYTES``, no duplicate keys, refusals by key path and code.
    ``score`` does not call it, so scoring is unchanged by its existence.
    """

    candidate = Path(directory)
    if candidate.is_symlink():
        raise RunRefused(("run: symlink",))
    if not candidate.is_dir():
        raise RunRefused(("run: not_a_directory",))
    report = _validate(LatencyReport, _read_document(candidate / LATENCY_REPORT, "latency-report",
                                                     MAX_RUN_FILE_BYTES), "latency-report")
    return tuple(report.questions)


def bind_runs(loaded_set: LoadedEvaluationSet, index: ShardsIndex, runs: tuple[RunEvidence, ...] | list[RunEvidence]) -> BoundRows:
    """Bind every run to its shard and every row to its set question, or raise ``RunRefused``."""

    if index.set_sha256 != loaded_set.sha256 or index.set_id != loaded_set.file.id:
        raise RunRefused(("shards-index: set_sha256: other_set",))
    questions = {question.id: question for question in loaded_set.file.questions}
    shards_by_sha = {shard.sha256: shard for shard in index.shards}
    indexed_ids = [question_id for shard in index.shards for question_id in shard.questions]
    if len(set(indexed_ids)) != len(indexed_ids) or set(indexed_ids) != set(questions):
        raise RunRefused(("shards-index: shards: not_this_sets_questions",))
    rows: dict[str, dict[str, Any]] = {}
    shard_by_run: dict[str, str] = {}
    seen_shards: set[str] = set()
    for position, run in enumerate(runs):
        name = f"run[{position}]"
        shard = shards_by_sha.get(run.questions_sha256)
        if shard is None:
            raise RunRefused((f"{name}: questions_file.sha256: not_an_indexed_shard",))
        if shard.id in seen_shards:
            raise DuplicateShardRun((f"{name}: questions_file.sha256: duplicate_shard_run",))
        seen_shards.add(shard.id)
        if run.manifest.strict_quality and run.manifest.exit_code != 0:
            # The exit code mixes harness failures with failed expectations: refuse rather than misreport.
            raise RunRefused((f"{name}: options.strict_quality: strict_quality_run",))
        row_ids = [row.question_id for row in run.rows]
        if len(set(row_ids)) != len(row_ids):
            raise RunRefused((f"{name}: questions: duplicate_question_id",))
        if set(row_ids) != set(shard.questions):
            raise RunRefused((f"{name}: questions: not_the_shards_questions",))
        for row_position, row in enumerate(run.rows):
            question = questions[row.question_id]
            if row.language != question.language:
                raise RunRefused((f"{name}: questions.{row_position}.language: language_mismatch",))
            if row.kind != simulation_kind(question):
                raise RunRefused((f"{name}: questions.{row_position}.kind: kind_mismatch",))
            rows[row.question_id] = row.model_dump()
        shard_by_run[run.manifest.run_id] = shard.id
    return BoundRows(rows_by_question_id=rows, runs=tuple(runs), shard_by_run=shard_by_run)
