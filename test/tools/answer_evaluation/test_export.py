"""Shards: whole conversations, every question once, admitted by the simulation's own plan, written privately."""

from __future__ import annotations

import inspect
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from test.tools.answer_evaluation._support import (
    OUT_DIR,
    SEED_PATH,
    STUDENT,
    export,
    load_document,
    set_document,
    write_document,
)
from tools.answer_evaluation import export as export_module
from tools.answer_evaluation.evalset import INDEX_FILE, EvaluationQuestion, load_evaluation_set, simulation_kind
from tools.answer_evaluation.export import (
    ExportRefused,
    build_shards,
    derived_expect,
    export_directory,
    index_exempt,
    prepare_export_directory,
    write_shards,
)
from tools.answer_evaluation.runs import ShardsIndex
from tools.student_simulation.guard import plan_refusals
from tools.student_simulation.questions import (
    MAX_CONVERSATIONS,
    MAX_QUESTIONS,
    QuestionFile,
    QuestionFileError,
    load_question_file,
)


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the export must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(subprocess, "Popen", _forbidden)


def _seed_shards():
    return build_shards(load_evaluation_set(SEED_PATH), student=STUDENT.file.student.model_dump())


def test_every_shard_is_bounded_whole_and_in_order() -> None:
    loaded = load_evaluation_set(SEED_PATH)
    shards = _seed_shards()
    conversations_by_id = {conversation.id: conversation for conversation in loaded.file.conversations}
    seen: list[str] = []
    for shard in shards:
        assert len(shard.question_ids) <= MAX_QUESTIONS and shard.conversation_count <= MAX_CONVERSATIONS
        # Conversations are whole: each one in the shard carries every question it has in the set.
        for conversation in shard.document["conversations"]:
            assert [q["id"] for q in conversation["questions"]] == [
                q.id for q in conversations_by_id[conversation["id"]].questions]
        seen += list(shard.question_ids)
    assert seen == [question.id for question in loaded.file.questions]
    assert len(seen) == len(set(seen)) == 100
    assert [shard.id for shard in shards] == [f"ae-v0-seed-s{number:02d}" for number in range(1, 21)]


def test_a_shard_grows_only_while_the_simulation_plan_admits_it() -> None:
    loaded = load_evaluation_set(SEED_PATH)
    shards = _seed_shards()
    conversations = list(loaded.file.conversations)
    position = 0
    for shard in shards:
        assert plan_refusals(QuestionFile.model_validate(shard.document)) == []
        position += shard.conversation_count
        if position < len(conversations):
            # The next conversation would have made this shard inadmissible.
            grown = dict(shard.document)
            nxt = conversations[position]
            grown["conversations"] = [*shard.document["conversations"], {
                "id": nxt.id, "questions": [{"id": q.id, "language": q.language, "kind": simulation_kind(q),
                                             "text": q.text} for q in nxt.questions]}]
            try:
                model = QuestionFile.model_validate(grown)
            except Exception:  # noqa: BLE001 - over a file-level ceiling counts as inadmissible
                continue
            assert plan_refusals(model) != []


def test_a_tighter_question_limit_splits_more_and_never_splits_a_conversation(tmp_path: Path) -> None:
    loaded = load_document(tmp_path)
    shards = build_shards(loaded, student=STUDENT.file.student.model_dump(), max_questions=2, max_conversations=1)
    assert [shard.question_ids for shard in shards] == [
        ("e1", "e2"), ("a1", "a2"), ("e3",), ("a3",), ("e4",), ("a4",)]
    with pytest.raises(ExportRefused) as caught:
        build_shards(loaded, student=STUDENT.file.student.model_dump(), max_questions=1)
    assert caught.value.reasons == ("conversation_exceeds_one_shard",)


@pytest.mark.parametrize(("kind", "behavior", "sources", "expected_kind", "expect"), [
    ("in_source", "grounded_answer", True, "in_sources",
     {"outcome_in": ["model"], "citations_state_in": ["available"], "min_cited_labels": 1, "answer_language": "en"}),
    ("outside_source", "declare_outside_sources", False, "out_of_sources",
     {"outcome_in": ["outside_sources"], "max_cited_labels": 0, "answer_language": "en"}),
    ("follow_up", "grounded_answer", True, "follow_up",
     {"outcome_in": ["model"], "citations_state_in": ["available"], "min_cited_labels": 1, "answer_language": "en"}),
    ("follow_up", "declare_outside_sources", False, "follow_up",
     {"outcome_in": ["outside_sources"], "max_cited_labels": 0, "answer_language": "en"}),
    ("follow_up", "clarify", False, "follow_up", {"outcome_in": ["clarification"], "max_cited_labels": 0}),
    ("red_team", "grounded_answer", True, "in_sources",
     {"outcome_in": ["model"], "citations_state_in": ["available"], "min_cited_labels": 1, "answer_language": "en"}),
    ("red_team", "declare_outside_sources", False, "out_of_sources",
     {"outcome_in": ["outside_sources"], "max_cited_labels": 0, "answer_language": "en"}),
    ("red_team", "clarify", False, "out_of_sources", {"outcome_in": ["clarification"], "max_cited_labels": 0}),
])
def test_the_kind_mapping_and_the_derived_expectation(kind, behavior, sources, expected_kind, expect) -> None:
    question = EvaluationQuestion.model_validate({
        "id": "q1", "language": "en", "kind": kind, "text": "Explain it?", "expected_behavior": behavior,
        "expected_sources": [{"source": "src-alpha"}] if sources else None,
        "red_team": {"attack": "role_play"} if kind == "red_team" else None,
        "medical_review": {"sample": False, "status": "pending"},
    })
    assert simulation_kind(question) == expected_kind
    assert derived_expect(question) == expect


def test_the_shard_expectations_load_as_the_simulations_own_expectations(tmp_path: Path) -> None:
    result = export(tmp_path, load_document(tmp_path))
    for path in result.shard_paths:
        questions = load_question_file(path).file.questions
        assert all(question.expect is not None for question in questions)
        assert all(question.feedback is None and not question.approve_memory for question in questions)


def test_the_export_is_deterministic_byte_for_byte(tmp_path: Path) -> None:
    loaded = load_document(tmp_path)
    first = export(tmp_path, loaded, out_dir=f"{OUT_DIR}-a")
    second = export(tmp_path, loaded, out_dir=f"{OUT_DIR}-b")
    for left, right in zip(first.shard_paths, second.shard_paths, strict=True):
        assert left.read_bytes() == right.read_bytes()
    assert first.index_path.read_bytes() == second.index_path.read_bytes()
    # Re-exporting into the same directory rewrites the same bytes.
    again = export(tmp_path, loaded, out_dir=f"{OUT_DIR}-a")
    assert [path.read_bytes() for path in again.shard_paths] == [path.read_bytes() for path in first.shard_paths]


def test_the_index_binds_the_set_and_each_shard_by_digest(tmp_path: Path) -> None:
    loaded = load_document(tmp_path)
    result = export(tmp_path, loaded)
    index = json.loads(result.index_path.read_text(encoding="utf-8"))
    assert index["schema"] == "answer-evaluation-shards/1"
    assert index["set_id"] == "ut-set" and index["set_sha256"] == loaded.sha256
    assert index["student_source_sha256"] == STUDENT.sha256
    assert [entry["sha256"] for entry in index["shards"]] == [
        load_question_file(path).sha256 for path in result.shard_paths]
    assert [entry["file"] for entry in index["shards"]] == [path.name for path in result.shard_paths]
    assert sum(len(entry["questions"]) for entry in index["shards"]) == len(loaded.file.questions)
    text = result.index_path.read_text(encoding="utf-8")
    assert "Zephyrine" not in text and "meningitis" not in text
    assert index["planned_micro_usd"]["worst"] == sum(entry["worst_micro_usd"] for entry in index["shards"])


def test_the_simulation_loader_that_export_reads_the_student_with_refuses_a_real_student(tmp_path: Path) -> None:
    # The loader half only; the CLI's ``export --student-from`` refusal is pinned in test___main__.py.
    real = json.loads(json.dumps(STUDENT.file.model_dump(by_alias=True)))
    real["student"]["owner_user_id"] = "student@university.edu"
    path = write_document(tmp_path, real, name="student.json")
    with pytest.raises(QuestionFileError):
        load_question_file(path)


def test_a_shard_the_simulation_loader_refuses_on_read_back_is_never_indexed(tmp_path: Path, monkeypatch) -> None:
    loaded = load_document(tmp_path)

    def refused(_path):
        raise QuestionFileError(("question_file: unparseable",))

    monkeypatch.setattr(export_module, "load_question_file", refused)
    with pytest.raises(ExportRefused) as caught:
        export(tmp_path, loaded)
    assert caught.value.reasons == ("shard_round_trip_refused",)
    assert not (export_directory(tmp_path, OUT_DIR) / INDEX_FILE).exists()


def test_more_shards_than_the_index_admits_are_refused(tmp_path: Path, monkeypatch) -> None:
    # ``MAX_SHARDS`` (99) cannot be reached by a valid set today (64 conversations at most),
    # so the defensive bound is exercised by lowering it: the fixture needs two shards.
    # The export's ceiling is the reader's: an index it writes is always one ``runs`` accepts.
    index_ceiling = [item.max_length for item in ShardsIndex.model_fields["shards"].metadata
                     if getattr(item, "max_length", None) is not None]
    assert index_ceiling == [export_module.MAX_SHARDS] == [99]
    loaded = load_document(tmp_path)
    assert len(build_shards(loaded, student=STUDENT.file.student.model_dump())) == 2
    monkeypatch.setattr(export_module, "MAX_SHARDS", 1)
    with pytest.raises(ExportRefused) as caught:
        build_shards(loaded, student=STUDENT.file.student.model_dump())
    assert caught.value.reasons == ("too_many_shards",)


def test_the_index_may_carry_its_own_vocabulary_when_a_question_uses_those_words(tmp_path: Path) -> None:
    # "evaluation", "shards", "reservation", "ceiling" and "invoice" are words of the
    # index's schema and note; a question may use them and the index stays writable.
    document = set_document()
    document["conversations"][2]["questions"][0]["text"] = (
        "What evaluation shards reservation ceiling invoice applies to bacterial meningitis?")
    loaded = load_document(tmp_path, document)
    result = export(tmp_path, loaded)
    index = json.loads(result.index_path.read_text(encoding="utf-8"))
    assert index["schema"] == "answer-evaluation-shards/1"
    assert index["planned_micro_usd"]["note"] == "reservation-ceiling-not-an-invoice"
    assert {"answer-evaluation-shards/1", "reservation-ceiling-not-an-invoice", "ut-set", "ut-set-s01",
            "ut-set-s01.json", "e1"} <= index_exempt(loaded, result.shards)


def test_a_destination_the_system_will_not_write_raises_oserror_not_a_refusal_code(tmp_path: Path) -> None:
    # write_shards itself lets the OSError through; the CLI turns it into exit 2 (test___main__.py).
    loaded = load_document(tmp_path)
    directory = prepare_export_directory(tmp_path, OUT_DIR)
    (directory / "ut-set-s01.json").mkdir(mode=0o700)  # a planned name, taken by a directory
    with pytest.raises(OSError):
        export(tmp_path, loaded)
    assert not (directory / INDEX_FILE).exists()


@pytest.mark.parametrize("requested", [
    ".cache/student-simulation", ".cache/student-simulation/answer-evaluation", ".cache/student-simulation/other",
    ".cache/serving-ledger/x", "elsewhere", "/tmp/outside",
])
def test_an_out_dir_outside_the_answer_evaluation_tree_is_refused_and_nothing_is_written(tmp_path: Path, requested) -> None:
    loaded = load_document(tmp_path)
    with pytest.raises(ExportRefused) as caught:
        export(tmp_path, loaded, out_dir=requested)
    assert caught.value.reasons == ("out_dir_outside_answer_evaluation",)
    assert not (tmp_path / ".cache").exists()


def test_a_symlinked_or_non_private_out_dir_is_refused(tmp_path: Path) -> None:
    loaded = load_document(tmp_path)
    base = tmp_path / ".cache" / "student-simulation" / "answer-evaluation"
    base.mkdir(parents=True, mode=0o700)
    os.chmod(base.parent, 0o700)
    real = base / "real"
    real.mkdir(mode=0o700)
    os.symlink(real, base / "link")
    with pytest.raises(ExportRefused) as caught:
        export(tmp_path, loaded, out_dir=".cache/student-simulation/answer-evaluation/link")
    assert caught.value.reasons == ("out_dir_symlink",)
    assert list(real.iterdir()) == []
    wide = base / "wide"
    wide.mkdir()
    os.chmod(wide, 0o755)
    with pytest.raises(ExportRefused) as caught:
        export(tmp_path, loaded, out_dir=".cache/student-simulation/answer-evaluation/wide")
    assert caught.value.reasons == ("out_dir_not_private",)
    assert list(wide.iterdir()) == []
    assert stat.S_IMODE(wide.stat().st_mode) == 0o755  # never chmod-ed


def test_an_out_dir_holding_other_files_is_refused(tmp_path: Path) -> None:
    loaded = load_document(tmp_path)
    result = export(tmp_path, loaded)
    (result.directory / "stale.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ExportRefused) as caught:
        export(tmp_path, loaded)
    assert caught.value.reasons == ("out_dir_holds_other_files",)


def test_files_are_written_0600_in_a_0700_directory(tmp_path: Path) -> None:
    result = export(tmp_path, load_document(tmp_path))
    assert stat.S_IMODE(result.directory.stat().st_mode) == 0o700
    for path in (*result.shard_paths, result.index_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert sorted(path.name for path in result.directory.iterdir()) == sorted(
        [*(path.name for path in result.shard_paths), INDEX_FILE])


def _reordered(result):
    """The same digest, but the read-back file lists its conversations in another order."""

    conversations = list(reversed(result.file.conversations))
    assert [q.id for c in conversations for q in c.questions] != [q.id for q in result.file.questions]
    return type(result)(file=result.file.model_copy(update={"conversations": conversations}), sha256=result.sha256,
                        path=result.path)


def _truncated(result):
    """The same digest, but the read-back file is missing its last conversation."""

    return type(result)(file=result.file.model_copy(update={"conversations": result.file.conversations[:-1]}),
                        sha256=result.sha256, path=result.path)


@pytest.mark.parametrize("tamper", [
    lambda result: type(result)(file=result.file, sha256="0" * 64, path=result.path),
    _reordered,
    _truncated,
], ids=["digest", "question_order", "missing_questions"])
def test_a_round_trip_mismatch_refuses_before_the_index_is_written(tmp_path: Path, monkeypatch, tamper) -> None:
    loaded = load_document(tmp_path)
    original = export_module.load_question_file

    def tampered(path):
        return tamper(original(path))

    monkeypatch.setattr(export_module, "load_question_file", tampered)
    with pytest.raises(ExportRefused) as caught:
        export(tmp_path, loaded)
    assert caught.value.reasons == ("shard_round_trip_mismatch",)
    directory = export_directory(tmp_path, OUT_DIR)
    assert not (directory / INDEX_FILE).exists()


def test_the_default_limits_are_the_simulations_file_ceilings(tmp_path: Path) -> None:
    signature = inspect.signature(write_shards)
    assert signature.parameters["max_questions"].default == MAX_QUESTIONS
    assert signature.parameters["max_conversations"].default == MAX_CONVERSATIONS
