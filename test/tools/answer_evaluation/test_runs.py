"""Run directories bind to the set by digest, row by row, or are refused without a value in the reason."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from test.tools.answer_evaluation._support import (
    SECRET,
    export,
    load_document,
    mutated,
    set_document,
    write_latency_report,
    write_run,
)
from tools.answer_evaluation.runs import (
    MAX_RUN_FILE_BYTES,
    DuplicateShardRun,
    RunRefused,
    bind_runs,
    load_run,
    load_run_latency,
    load_shards_index,
)


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("reading runs must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)


@pytest.fixture()
def rig(tmp_path: Path):
    loaded = load_document(tmp_path)
    result = export(tmp_path, loaded)
    return tmp_path, loaded, result, load_shards_index(result.index_path)


def _rewrite(path: Path, change) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    change(payload)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_a_clean_binding_returns_one_row_per_question(rig) -> None:
    root, loaded, result, index = rig
    runs = [load_run(write_run(root, loaded, shard, run_number=number))
            for number, shard in enumerate(result.shards, start=1)]
    bound = bind_runs(loaded, index, runs)
    assert set(bound.rows_by_question_id) == {question.id for question in loaded.file.questions}
    assert bound.rows_by_question_id["e1"]["outcome"] == "model"
    assert bound.rows_by_question_id["e1"]["displayed_title_sha256"]
    assert bound.shard_by_run == {f"{1:032x}": "ut-set-s01", f"{2:032x}": "ut-set-s02"}


def test_a_partial_set_of_runs_binds_only_what_ran(rig) -> None:
    root, loaded, result, index = rig
    bound = bind_runs(loaded, index, [load_run(write_run(root, loaded, result.shards[1]))])
    assert set(bound.rows_by_question_id) == set(result.shards[1].question_ids)


def test_a_row_without_title_digests_is_accepted_as_null(rig) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    _rewrite(directory / "quality-report.json",
             lambda payload: [row.pop("displayed_title_sha256") for row in payload["questions"]])
    bound = bind_runs(loaded, index, [load_run(directory)])
    assert all(row["displayed_title_sha256"] is None for row in bound.rows_by_question_id.values())


def test_an_index_of_another_set_is_refused(rig, tmp_path: Path) -> None:
    root, loaded, result, index = rig
    (tmp_path / "other").mkdir()
    other = load_document(tmp_path / "other", mutated(set_document(), ("version",), 2))
    with pytest.raises(RunRefused) as caught:
        bind_runs(other, index, [])
    assert caught.value.reasons == ("shards-index: set_sha256: other_set",)
    # The set id is checked on its own, not only through the digest.
    renamed = index.model_copy(update={"set_id": "ut-other"})
    assert renamed.set_sha256 == loaded.sha256
    with pytest.raises(RunRefused) as caught:
        bind_runs(loaded, renamed, [])
    assert caught.value.reasons == ("shards-index: set_sha256: other_set",)


def test_a_run_of_a_file_that_is_not_an_indexed_shard_is_refused(rig) -> None:
    root, loaded, result, index = rig
    run = load_run(write_run(root, loaded, result.shards[0], sha256="ab" * 32))
    with pytest.raises(RunRefused) as caught:
        bind_runs(loaded, index, [run])
    assert caught.value.reasons == ("run[0]: questions_file.sha256: not_an_indexed_shard",)


@pytest.mark.parametrize(("change", "code"), [
    (lambda rows: rows.pop(), "not_the_shards_questions"),
    (lambda rows: rows.append(dict(rows[0], question_id="e3")), "not_the_shards_questions"),
    (lambda rows: rows.append(dict(rows[0])), "duplicate_question_id"),
])
def test_rows_must_be_exactly_the_shards_questions(rig, change, code) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    _rewrite(directory / "quality-report.json", lambda payload: change(payload["questions"]))
    with pytest.raises(RunRefused) as caught:
        bind_runs(loaded, index, [load_run(directory)])
    assert caught.value.reasons == (f"run[0]: questions: {code}",)


@pytest.mark.parametrize(("field", "value", "code"), [
    ("language", "ar", "language_mismatch"),
    ("kind", "out_of_sources", "kind_mismatch"),
])
def test_a_row_whose_language_or_kind_differs_from_the_set_is_refused(rig, field, value, code) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    _rewrite(directory / "quality-report.json", lambda payload: payload["questions"][0].update({field: value}))
    with pytest.raises(RunRefused) as caught:
        bind_runs(loaded, index, [load_run(directory)])
    assert caught.value.reasons == (f"run[0]: questions.0.{field}: {code}",)


def test_the_same_shard_in_two_runs_is_refused(rig) -> None:
    root, loaded, result, index = rig
    first = load_run(write_run(root, loaded, result.shards[0], run_number=1))
    second = load_run(write_run(root, loaded, result.shards[0], run_number=2))
    with pytest.raises(DuplicateShardRun) as caught:
        bind_runs(loaded, index, [first, second])
    assert caught.value.reasons == ("run[1]: questions_file.sha256: duplicate_shard_run",)


def test_a_symlinked_run_directory_or_report_is_refused(rig) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    link = root / "linked-run"
    os.symlink(directory, link)
    with pytest.raises(RunRefused) as caught:
        load_run(link)
    assert caught.value.reasons == ("run: symlink",)
    other = write_run(root, loaded, result.shards[1], run_number=2)
    (other / "quality-report.json").unlink()
    os.symlink(directory / "quality-report.json", other / "quality-report.json")
    with pytest.raises(RunRefused) as caught:
        load_run(other)
    assert caught.value.reasons == ("quality-report: symlink",)
    with pytest.raises(RunRefused) as caught:
        load_run(root / "absent")
    assert caught.value.reasons == ("run: not_a_directory",)


def test_an_oversized_report_or_duplicate_keys_are_refused(rig) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    (directory / "quality-report.json").write_text(" " * (MAX_RUN_FILE_BYTES + 1), encoding="utf-8")
    with pytest.raises(RunRefused) as caught:
        load_run(directory)
    assert caught.value.reasons == ("quality-report: too_large",)
    (directory / "quality-report.json").write_text('{"schema": "a", "schema": "b"}', encoding="utf-8")
    with pytest.raises(RunRefused) as caught:
        load_run(directory)
    assert caught.value.reasons == ("quality-report: unparseable",)


@pytest.mark.parametrize("name", ["run-manifest.json", "quality-report.json", "shards-index.json"])
def test_a_deeply_nested_report_or_index_is_refused_as_unparseable(rig, name: str) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    depth = 100_000
    target = result.index_path if name == "shards-index.json" else directory / name
    target.write_text("[" * depth + "]" * depth, encoding="utf-8")
    label = name.removesuffix(".json")
    with pytest.raises(RunRefused) as caught:
        load_shards_index(target) if name == "shards-index.json" else load_run(directory)
    assert caught.value.reasons == (f"{label}: unparseable",)


@pytest.mark.parametrize(("name", "change", "reason"), [
    ("run-manifest.json", lambda p: p.update(schema="student-simulation-run/2"), "run-manifest: schema: literal_error"),
    ("quality-report.json", lambda p: p.update(schema="student-simulation-cost/1"),
     "quality-report: schema: literal_error"),
    ("quality-report.json", lambda p: p["questions"][0].update(outcome=7), "quality-report: questions.0.outcome: string_type"),
    ("quality-report.json", lambda p: p["questions"][0].update(cited_labels=[1]),
     "quality-report: questions.0.cited_labels.0: string_type"),
    ("run-manifest.json", lambda p: p["questions_file"].update(sha256=SECRET), "run-manifest: questions_file.sha256: string_pattern_mismatch"),
    ("shards-index.json", lambda p: p.update(schema="answer-evaluation-shards/9"), "shards-index: schema: literal_error"),
    ("shards-index.json", lambda p: p.update(extra=SECRET), "shards-index: <key>: extra_forbidden"),
])
def test_a_wrong_schema_or_type_is_refused_by_path_and_code(rig, name, change, reason) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    target = result.index_path if name == "shards-index.json" else directory / name
    _rewrite(target, change)
    with pytest.raises(RunRefused) as caught:
        load_shards_index(result.index_path)
        load_run(directory)
    assert reason in caught.value.reasons, caught.value.reasons
    assert SECRET not in str(caught.value)


def test_quality_rows_may_grow_without_breaking_the_reader(rig) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    _rewrite(directory / "quality-report.json",
             lambda payload: [row.update(new_metric=1) for row in payload["questions"]])
    assert len(load_run(directory).rows) == len(result.shards[0].question_ids)


def _with_shard_questions(index, position: int, questions: list[str]):
    shards = list(index.shards)
    shards[position] = shards[position].model_copy(update={"questions": questions})
    return index.model_copy(update={"shards": shards})


@pytest.mark.parametrize("change", ["foreign_id", "missing_id", "repeated_id"])
def test_an_index_whose_shards_are_not_exactly_the_sets_questions_is_refused(rig, change) -> None:
    root, loaded, result, index = rig
    first = list(index.shards[0].questions)
    questions = {
        # Same set digest and id, but a question the set does not have: refused before any row is looked up.
        "foreign_id": [*first[:-1], "zz-stray"],
        "missing_id": first[:-1],
        "repeated_id": [*first, index.shards[1].questions[0]],
    }[change]
    tampered = _with_shard_questions(index, 0, questions)
    run = load_run(write_run(root, loaded, result.shards[0]))
    with pytest.raises(RunRefused) as caught:
        bind_runs(loaded, tampered, [run])
    assert caught.value.reasons == ("shards-index: shards: not_this_sets_questions",)


def test_a_run_directory_without_its_manifest_is_refused_as_not_a_regular_file(rig) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    (directory / "run-manifest.json").unlink()
    with pytest.raises(RunRefused) as caught:
        load_run(directory)
    assert caught.value.reasons == ("run-manifest: not_a_regular_file",)
    (directory / "run-manifest.json").mkdir(mode=0o700)
    with pytest.raises(RunRefused) as caught:
        load_run(directory)
    assert caught.value.reasons == ("run-manifest: not_a_regular_file",)


@pytest.mark.parametrize(("options", "exit_code", "refused"), [
    ({"strict_quality": True}, 3, True),
    ({"strict_quality": True}, 4, True),
    # Exit 0 under --strict-quality is unambiguous: no stage and no expectation failed.
    ({"strict_quality": True}, 0, False),
    # Without the flag a non-zero exit is a harness failure: bound, and runs_exit_zero reports it.
    ({"strict_quality": False}, 3, False),
    ({}, 3, False),
])
def test_a_strict_quality_run_that_exited_non_zero_is_refused(rig, options, exit_code, refused) -> None:
    root, loaded, result, index = rig
    run = load_run(write_run(root, loaded, result.shards[0], exit_code=exit_code, options=options))
    assert run.manifest.strict_quality is (options.get("strict_quality") is True)
    if refused:
        with pytest.raises(RunRefused) as caught:
            bind_runs(loaded, index, [run])
        assert caught.value.reasons == ("run[0]: options.strict_quality: strict_quality_run",)
        return
    bound = bind_runs(loaded, index, [run])
    assert set(bound.rows_by_question_id) == set(result.shards[0].question_ids)


def test_a_manifest_option_of_the_wrong_type_is_refused_by_path_and_code(rig) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    _rewrite(directory / "run-manifest.json", lambda payload: payload.update(options={"strict_quality": "yes"}))
    with pytest.raises(RunRefused) as caught:
        load_run(directory)
    assert caught.value.reasons == ("run-manifest: options.strict_quality: bool_type",)


# ---------------------------------------------------------------------------
# The latency report (read by ``compare`` only; M4.10)
# ---------------------------------------------------------------------------


def test_the_latency_report_is_read_row_by_row(rig) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    write_latency_report(directory, loaded, result.shards[0], latency={"e1": {"completion_tokens": 512}})
    rows = {row.question_id: row for row in load_run_latency(directory)}
    assert set(rows) == set(result.shards[0].question_ids)
    assert rows["e1"].completion_tokens == 512
    assert (rows["e2"].rerank, rows["e2"].generation, rows["e2"].send_to_delivered) == (3_000, 6_000, 10_000)
    assert (rows["e2"].rerank_input_candidates, rows["e2"].rerank_pre_window_candidates) == (50, 50)
    # ``score`` reads nothing new: its two reports are unchanged and still bind.
    assert bind_runs(loaded, index, [load_run(directory)]).shard_by_run


def test_a_latency_report_written_before_the_window_fields_still_reads(rig) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    write_latency_report(directory, loaded, result.shards[0])

    def strip(payload) -> None:
        for row in payload["questions"]:
            del row["rerank_input_candidates"], row["rerank_pre_window_candidates"]

    _rewrite(directory / "latency-report.json", strip)
    rows = load_run_latency(directory)
    assert rows and all(row.rerank_input_candidates is None and row.rerank_pre_window_candidates is None
                        for row in rows)


@pytest.mark.parametrize(("change", "reason"), [
    (lambda p: p.update(schema="student-simulation-quality/1"), "latency-report: schema: literal_error"),
    (lambda p: p["questions"][0].update(rerank=-1), "latency-report: questions.0.rerank: greater_than_equal"),
    (lambda p: p["questions"][0].update(completion_tokens="512"),
     "latency-report: questions.0.completion_tokens: int_type"),
    (lambda p: p["questions"][0].update(question_id=SECRET), "latency-report: questions.0.question_id: string_pattern_mismatch"),
])
def test_a_wrong_latency_report_is_refused_by_path_and_code(rig, change, reason) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    write_latency_report(directory, loaded, result.shards[0])
    _rewrite(directory / "latency-report.json", change)
    with pytest.raises(RunRefused) as caught:
        load_run_latency(directory)
    assert reason in caught.value.reasons, caught.value.reasons
    assert SECRET not in str(caught.value)


def test_a_symlinked_oversized_or_duplicate_key_latency_report_is_refused(rig) -> None:
    root, loaded, result, index = rig
    directory = write_run(root, loaded, result.shards[0])
    report = write_latency_report(directory, loaded, result.shards[0])
    other = write_run(root, loaded, result.shards[1], run_number=2)
    os.symlink(report, other / "latency-report.json")
    with pytest.raises(RunRefused) as caught:
        load_run_latency(other)
    assert caught.value.reasons == ("latency-report: symlink",)
    report.write_text(" " * (MAX_RUN_FILE_BYTES + 1), encoding="utf-8")
    with pytest.raises(RunRefused) as caught:
        load_run_latency(directory)
    assert caught.value.reasons == ("latency-report: too_large",)
    report.write_text('{"schema": "a", "schema": "b"}', encoding="utf-8")
    with pytest.raises(RunRefused) as caught:
        load_run_latency(directory)
    assert caught.value.reasons == ("latency-report: unparseable",)
    report.unlink()
    with pytest.raises(RunRefused) as caught:
        load_run_latency(directory)
    assert caught.value.reasons == ("latency-report: not_a_regular_file",)
    with pytest.raises(RunRefused) as caught:
        load_run_latency(root / "absent")
    assert caught.value.reasons == ("run: not_a_directory",)
