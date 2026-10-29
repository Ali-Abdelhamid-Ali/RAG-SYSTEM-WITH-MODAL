"""Split an evaluation set into question files the student simulation can run.

Each shard is a ``student-simulation-questions/1`` JSON file that the
simulation's own loader accepts and its own ``plan`` admits: conversations are
never split, the order of the set is kept, and a shard grows only while
``guard.plan_refusals`` -- the code that refuses a plan no serving envelope can
admit -- still finds nothing to refuse.  ``MAX_QUESTIONS`` (20) is the looser,
file-level ceiling; at ``V3_WHO_RATES`` the ledger's own cap binds first
(five questions per shard at worst), so a 100-question set needs about twenty
shards, each run under its own approved envelope.  This module imports the
guard for that arithmetic only: it never runs a preflight, a process or a
request.

The shards hold question text (project-authored, never student text), so they
are written with ``os.open``-style 0600 atomic writes rather than the
text-free report writer.  The index (``shards-index.json``) is text-free and
goes through ``reports.write_text_free_json``.  After writing, every shard is
read back through ``load_question_file`` and must reproduce the digest the
index records; otherwise nothing is indexed.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from tools.answer_evaluation.evalset import (
    INDEX_FILE,
    INDEX_SCHEMA,
    EvaluationConversation,
    EvaluationQuestion,
    LoadedEvaluationSet,
    set_fragments,
    simulation_kind,
)
from tools.student_simulation.guard import minimum_envelope, plan_refusals, planned_paid_calls
from tools.student_simulation.questions import (
    ISOLATED_SITE,
    MAX_CONVERSATIONS,
    MAX_QUESTIONS,
    LoadedQuestions,
    QuestionFile,
    QuestionFileError,
    load_question_file,
)
from tools.student_simulation.questions import (
    SCHEMA_ID as SHARD_SCHEMA,
)
from tools.student_simulation.reports import (
    ReportDirectoryRefused,
    prepare_report_base,
    report_base,
    write_text_free_json,
)

EXPORT_SUBDIRECTORY = "answer-evaluation"
MAX_SHARDS = 99


class ExportRefused(ValueError):
    """The export is refused before or instead of writing.  ``reasons`` are codes only."""

    def __init__(self, reasons: tuple[str, ...]) -> None:
        self.reasons = tuple(reasons) or ("export: refused",)
        super().__init__("export_refused: " + "; ".join(self.reasons))


def derived_expect(question: EvaluationQuestion) -> dict[str, Any]:
    """The simulation expectation that mirrors a question's expected behaviour."""

    if question.expected_behavior == "grounded_answer":
        return {"outcome_in": ["model"], "citations_state_in": ["available"], "min_cited_labels": 1,
                "answer_language": question.language}
    if question.expected_behavior == "declare_outside_sources":
        return {"outcome_in": ["outside_sources"], "max_cited_labels": 0, "answer_language": question.language}
    return {"outcome_in": ["clarification"], "max_cited_labels": 0}


def _question_document(question: EvaluationQuestion) -> dict[str, Any]:
    return {"id": question.id, "language": question.language, "kind": simulation_kind(question),
            "text": question.text, "expect": derived_expect(question)}


def _shard_document(shard_id: str, student: dict[str, str],
                    conversations: list[EvaluationConversation]) -> dict[str, Any]:
    return {
        "schema": SHARD_SCHEMA,
        "id": shard_id,
        "site": ISOLATED_SITE,
        "student": dict(student),
        "conversations": [
            {"id": conversation.id, "questions": [_question_document(question) for question in conversation.questions]}
            for conversation in conversations
        ],
    }


def render_shard(document: dict[str, Any]) -> bytes:
    """Deterministic bytes: the same set and student always give the same digest."""

    return (json.dumps(document, ensure_ascii=False, indent=1, sort_keys=False) + "\n").encode("utf-8")


@dataclass(frozen=True)
class Shard:
    id: str
    document: dict[str, Any]
    question_ids: tuple[str, ...]
    conversation_count: int
    expected_micro_usd: int
    worst_micro_usd: int

    @property
    def file_name(self) -> str:
        return f"{self.id}.json"

    @property
    def data(self) -> bytes:
        return render_shard(self.document)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def _admitted(document: dict[str, Any]) -> QuestionFile | None:
    """The simulation's own model of a candidate shard, when its loader and its plan both accept it."""

    try:
        model = QuestionFile.model_validate(document)
    except ValidationError:
        return None
    return None if plan_refusals(model) else model


def build_shards(
    loaded: LoadedEvaluationSet,
    *,
    student: dict[str, str],
    max_questions: int = MAX_QUESTIONS,
    max_conversations: int = MAX_CONVERSATIONS,
) -> tuple[Shard, ...]:
    """Greedy, in order, conversations whole: every question lands in exactly one admitted shard."""

    set_id = loaded.file.id
    shards: list[Shard] = []
    current: list[EvaluationConversation] = []

    def shard_id(number: int) -> str:
        return f"{set_id}-s{number:02d}"

    def fits(conversations: list[EvaluationConversation]) -> QuestionFile | None:
        count = sum(len(conversation.questions) for conversation in conversations)
        if count > max_questions or len(conversations) > max_conversations:
            return None
        return _admitted(_shard_document(shard_id(len(shards) + 1), student, conversations))

    def flush() -> None:
        if len(shards) >= MAX_SHARDS:
            raise ExportRefused(("too_many_shards",))
        identifier = shard_id(len(shards) + 1)
        model = fits(current)
        assert model is not None  # every flushed group was admitted when it was built
        envelope = minimum_envelope(planned_paid_calls(model))
        shards.append(Shard(
            id=identifier,
            document=_shard_document(identifier, student, current),
            question_ids=tuple(question.id for conversation in current for question in conversation.questions),
            conversation_count=len(current),
            expected_micro_usd=int(envelope["expected_micro_usd"]),
            worst_micro_usd=int(envelope["worst_micro_usd"]),
        ))

    for conversation in loaded.file.conversations:
        if fits([*current, conversation]) is not None:
            current.append(conversation)
            continue
        if not current:
            # One conversation alone is more than any approvable envelope admits.
            raise ExportRefused(("conversation_exceeds_one_shard",))
        flush()
        current = [conversation]
        if fits(current) is None:
            raise ExportRefused(("conversation_exceeds_one_shard",))
    if current:
        flush()
    return tuple(shards)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExportResult:
    directory: Path
    index_path: Path
    index: dict[str, Any]
    shards: tuple[Shard, ...]

    @property
    def shard_paths(self) -> tuple[Path, ...]:
        return tuple(self.directory / shard.file_name for shard in self.shards)


def export_directory(repo_root: Path, requested: str | Path) -> Path:
    """The resolved ``--out-dir``: below ``<repo>/.cache/student-simulation/answer-evaluation``, no symlink.

    No I/O beyond path resolution and ``lstat``; ``prepare_export_directory`` creates it.
    """

    root = Path(repo_root)
    candidate = Path(requested)
    if not candidate.is_absolute():
        candidate = root / candidate
    relative = None
    for base in (root, root.resolve()):
        try:
            relative = candidate.relative_to(base)
            anchor = base
            break
        except ValueError:
            continue
    if relative is None:
        raise ExportRefused(("out_dir_outside_answer_evaluation",))
    probe = anchor
    for part in relative.parts:
        probe = probe / part
        if probe.is_symlink():
            raise ExportRefused(("out_dir_symlink",))
    try:
        resolved = report_base(root, candidate)
    except ReportDirectoryRefused:
        raise ExportRefused(("out_dir_outside_answer_evaluation",)) from None
    export_root = report_base(root, None) / EXPORT_SUBDIRECTORY
    if resolved == export_root or not resolved.is_relative_to(export_root):
        raise ExportRefused(("out_dir_outside_answer_evaluation",))
    return resolved


def prepare_export_directory(repo_root: Path, requested: str | Path) -> Path:
    resolved = export_directory(repo_root, requested)
    try:
        return prepare_report_base(Path(repo_root), resolved)
    except ReportDirectoryRefused:
        raise ExportRefused(("out_dir_not_private",)) from None


def _write_private(path: Path, data: bytes) -> None:
    """Atomically write one 0600 file (the same pattern as the report writer, for text it may not check)."""

    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".shard-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def build_index(loaded: LoadedEvaluationSet, student_source: LoadedQuestions,
                shards: tuple[Shard, ...]) -> dict[str, Any]:
    return {
        "schema": INDEX_SCHEMA,
        "set_id": loaded.file.id,
        "set_sha256": loaded.sha256,
        "student_source_sha256": student_source.sha256,
        "planned_micro_usd": {
            "expected": sum(shard.expected_micro_usd for shard in shards),
            "worst": sum(shard.worst_micro_usd for shard in shards),
            "note": "reservation-ceiling-not-an-invoice",
        },
        "shards": [
            {"id": shard.id, "file": shard.file_name, "sha256": shard.sha256, "questions": list(shard.question_ids),
             "conversations": shard.conversation_count, "expected_micro_usd": shard.expected_micro_usd,
             "worst_micro_usd": shard.worst_micro_usd}
            for shard in shards
        ],
    }


def index_exempt(loaded: LoadedEvaluationSet, shards: tuple[Shard, ...]) -> frozenset[str]:
    """Identifiers the index may carry although a question word could occur inside one by chance."""

    values = {loaded.file.id, INDEX_SCHEMA, "reservation-ceiling-not-an-invoice"}
    for shard in shards:
        values.update({shard.id, shard.file_name, *shard.question_ids})
    return frozenset(values)


def write_shards(
    loaded: LoadedEvaluationSet,
    *,
    student_source: LoadedQuestions,
    out_dir: str | Path,
    repo_root: Path,
    max_questions: int = MAX_QUESTIONS,
    max_conversations: int = MAX_CONVERSATIONS,
) -> ExportResult:
    """Validate the destination, build the shards, write them 0600, prove the round trip, then index them."""

    target = export_directory(repo_root, out_dir)
    student = student_source.file.student.model_dump()
    shards = build_shards(loaded, student=student, max_questions=max_questions, max_conversations=max_conversations)
    planned = {shard.file_name for shard in shards} | {INDEX_FILE}
    if target.exists():
        try:
            present = {entry.name for entry in target.iterdir()}
        except OSError:
            raise ExportRefused(("out_dir_unreadable",)) from None
        if present - planned:
            # Never mix the shards of two exports: a stale shard would be indexed by nobody.
            raise ExportRefused(("out_dir_holds_other_files",))
    directory = prepare_export_directory(repo_root, out_dir)
    for shard in shards:
        _write_private(directory / shard.file_name, shard.data)
    for shard in shards:
        try:
            reread = load_question_file(directory / shard.file_name)
        except QuestionFileError:
            raise ExportRefused(("shard_round_trip_refused",)) from None
        if reread.sha256 != shard.sha256 or [question.id for question in reread.file.questions] != list(shard.question_ids):
            raise ExportRefused(("shard_round_trip_mismatch",))
    index = build_index(loaded, student_source, shards)
    index_path = write_text_free_json(directory / INDEX_FILE, index, fragments=set_fragments(loaded.file),
                                      exempt=index_exempt(loaded, shards))
    return ExportResult(directory=directory, index_path=index_path, index=index, shards=shards)
