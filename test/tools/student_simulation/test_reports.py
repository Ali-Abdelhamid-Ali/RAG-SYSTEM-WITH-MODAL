"""Report arithmetic and the text-free writer every report goes through."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scr.gpu_modal import prepare2
from tools.student_simulation.questions import DEFAULT_QUESTION_FILE, load_question_file, question_fragments
from tools.student_simulation.reports import (
    LOG_ENUM_FIELDS,
    LOG_INTEGER_FIELDS,
    QuestionObservation,
    ReportDirectoryRefused,
    ReportNotTextFree,
    answer_language,
    build_cost_receipt,
    build_latency_report,
    build_quality_report,
    build_run_manifest,
    modal_estimate,
    parse_stage_metrics,
    percentile_nearest_rank,
    prepare_report_base,
    question_latency,
    question_quality,
    report_base,
    resolve_report_directory,
    stage_latencies,
    summarize,
    title_digest,
    write_text_free_json,
)

QUESTIONS = load_question_file(DEFAULT_QUESTION_FILE).file
FRAGMENTS = question_fragments(question.text for question in QUESTIONS.questions)
JOB = "3f2b8a52-55b9-4e2a-9d5c-8d6f0f6b8e11"
OTHER_JOB = "0a7f39d4-b31c-4df9-9d55-9a9b0d7f6c22"
T0 = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("report arithmetic must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)


def _observation(**overrides) -> QuestionObservation:
    values = dict(question_id="q2-en-myopia", conversation_id="c1", language="en", kind="in_sources",
                  expect=QUESTIONS.questions[1].expect, job_id=JOB, reply_message_id="0d9a8e3c-1111-4b1c-9d5c-8d6f0f6b8e12",
                  job_status="delivered", outcome="model", finish_reason="stop", fallback_status="none",
                  citations_state="available", displayed_labels=["S1", "S3"], cited_labels=[1, 2], cite_markers_total=3,
                  answer_chars=100, arabic_letters=0, latin_letters=80, t_send=10.0, t_job_visible=10.4,
                  t_delivered_poll=19.0, stream_first_started=12.0, stream_first_delta=12.5,
                  stream_generation_finished=17.0, stream_committed=18.0)
    values.update(overrides)
    return QuestionObservation(**values)


def test_percentiles_use_nearest_rank_and_ignore_nulls() -> None:
    values = [10, None, 1, 9, 2, 8, 3, 7, 4, 6, 5, None]
    assert percentile_nearest_rank(values, 50) == 5
    assert percentile_nearest_rank(values, 95) == 10
    assert percentile_nearest_rank([7], 95) == 7
    assert percentile_nearest_rank([None, None], 50) is None
    assert summarize(values) == {"n": 10, "p50": 5, "p95": 10, "max": 10}
    assert summarize([]) == {"n": 0, "p50": None, "p95": None, "max": None}


def test_cited_vs_displayed_label_sets() -> None:
    row = question_quality(_observation())
    assert row["displayed_labels"] == ["S1", "S3"] and row["cited_labels"] == ["S1", "S2"]
    assert row["cited_not_displayed"] == ["S2"] and row["displayed_not_cited"] == ["S3"]
    unknown = question_quality(_observation(cited_labels=None))
    assert unknown["cited_not_displayed"] is None and unknown["displayed_not_cited"] is None


@pytest.mark.parametrize(("arabic", "latin", "expected"), [
    (60, 40, "ar"), (59, 41, "mixed"), (40, 60, "en"), (41, 59, "mixed"), (0, 0, None), (None, 3, None), (1, 0, "ar"),
])
def test_answer_language_thresholds(arabic, latin, expected) -> None:
    assert answer_language(arabic, latin) == expected


def test_modal_estimate_uses_the_prepare2_rate_and_window() -> None:
    estimate = modal_estimate(
        wake_requested_at=T0, first_send_at=T0 + timedelta(seconds=300),
        container_started_at=T0 + timedelta(seconds=250), zero_containers_at=T0 + timedelta(seconds=600),
        cold_start_seconds=289.0, prewake=True,
    )
    assert estimate["l4_usd_per_second"] == prepare2.L4_USD_PER_SECOND
    assert estimate["gpu_seconds_upper"] == 600 and estimate["gpu_seconds_lower"] == 350
    assert estimate["usd_upper"] == round(600 * prepare2.L4_USD_PER_SECOND, 6)
    assert estimate["if_not_stopped_tail_usd"] == round(
        prepare2.LIVE_SCALEDOWN_WINDOW_SECONDS * prepare2.L4_USD_PER_SECOND, 6
    )
    cold = modal_estimate(
        wake_requested_at=None, first_send_at=T0 + timedelta(seconds=300), container_started_at=None,
        zero_containers_at=T0 + timedelta(seconds=600), cold_start_seconds=None, prewake=False,
    )
    assert cold["gpu_seconds_upper"] == 300 and cold["gpu_seconds_lower"] is None and cold["usd_lower"] is None


def test_log_parser_keeps_only_allowlisted_integer_fields_for_this_job() -> None:
    lines = [
        "INFO rag.metrics rag_metric " + json.dumps({
            "event": "stage_end", "stage": "rerank", "job_id": JOB, "duration_ms": 80, "kind": "answer",
            "question": "What is nearsightedness", "error_code": "x", "model": "medmo", "selected": 3,
        }),
        "rag_metric " + json.dumps({"event": "stage_end", "stage": "rerank", "job_id": OTHER_JOB, "duration_ms": 1}),
        "rag_metric " + json.dumps({"event": "stage_end", "stage": "secret_stage", "job_id": JOB, "duration_ms": 5}),
        "rag_metric " + json.dumps({"event": "stage_begin", "stage": "rerank", "job_id": JOB}),
        "rag_metric " + json.dumps({"event": "medmo_generation", "job_id": JOB, "kind": "answer",
                                    "prompt_tokens": 1700, "completion_tokens": "90", "finish_reason": "a b"}),
        "rag_metric {broken",
        "rag_metric [1, 2]",
        "an unrelated line that mentions nearsightedness",
    ]
    metrics = parse_stage_metrics(lines, JOB)
    assert metrics.malformed_lines == 2
    # M4.10: the rerank ``stage_begin`` is kept (its pre-window count proves
    # the reranker window); it has no allowlisted field here beyond its stage.
    assert metrics.records == (
        {"event": "stage_end", "stage": "rerank", "duration_ms": 80, "kind": "answer", "selected": 3},
        {"event": "stage_begin", "stage": "rerank"},
        {"event": "medmo_generation", "kind": "answer", "prompt_tokens": 1700},
    )
    allowed = {"event", "stage"} | LOG_INTEGER_FIELDS | set(LOG_ENUM_FIELDS)
    assert all(set(record) <= allowed for record in metrics.records)
    latencies = stage_latencies(metrics)
    assert latencies["rerank"] == 80 and latencies["prompt_tokens"] == 1700
    assert latencies["completion_tokens"] is None and latencies["query_embedding"] is None
    assert latencies["rerank_input_candidates"] is None and latencies["rerank_pre_window_candidates"] is None


def test_stage_latencies_report_the_rerank_window_evidence_without_moving_any_timing() -> None:
    """M4.10 (D8): the scored count and the pre-window count, from the logs alone."""
    lines = [
        "rag_metric " + json.dumps({"event": "stage_begin", "stage": "rerank", "job_id": JOB,
                                    "input_candidates": 30, "retrieved_candidates": 50, "duration_ms": 999_999}),
        "rag_metric " + json.dumps({"event": "stage_end", "stage": "rerank", "job_id": JOB, "duration_ms": 3300,
                                    "input_candidates": 30, "retrieved_candidates": 5}),
        "rag_metric " + json.dumps({"event": "stage_begin", "stage": "job_generation", "job_id": JOB,
                                    "kind": "answer", "duration_ms": 1}),
        "rag_metric " + json.dumps({"event": "stage_end", "stage": "job_generation", "job_id": JOB,
                                    "kind": "answer", "duration_ms": 4200}),
    ]
    latencies = stage_latencies(parse_stage_metrics(lines, JOB))
    assert latencies["rerank_input_candidates"] == 30
    assert latencies["rerank_pre_window_candidates"] == 50
    # A begin record never stands in for a duration.
    assert latencies["rerank"] == 3300 and latencies["generation"] == 4200
    assert stage_latencies(None)["rerank_pre_window_candidates"] is None
    row = question_latency(_observation(log_metrics=parse_stage_metrics(lines, JOB)))
    assert (row["rerank_input_candidates"], row["rerank_pre_window_candidates"]) == (30, 50)


def test_the_latency_aggregate_keys_are_unchanged_by_the_window_evidence() -> None:
    latency = build_latency_report([_observation()], cold_start_seconds=None, prewake=True, warm_at_start=True)
    assert set(latency["aggregate"]) == {
        "send_to_job_visible", "ttft_stream", "send_to_generation_finished", "send_to_delivered",
        "stream_generation", "query_embedding", "qdrant_query", "rerank", "retrieval", "model_first_content",
        "generation", "delivery", "prompt_tokens", "completion_tokens",
    }
    assert {"rerank_input_candidates", "rerank_pre_window_candidates"} <= set(latency["questions"][0])


def _report(tmp_path: Path) -> dict:
    observation = _observation(reranker_relevance={"S1": 0.9})
    return build_quality_report([observation], conversations=[{"conversation_id": "c1", "history_ok": True,
                                                               "title_generated": True}])


def _string_leaves(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _string_leaves(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _string_leaves(item, path + (index,))
    elif isinstance(value, str):
        yield path


def _set(document, path, value):
    target = document
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value


@pytest.mark.parametrize("bad", ["two words", "ضعف البصر", "nearsightedness", "x-Pneumonia-y", "a;b", "x" * 201])
def test_text_free_writer_refuses_spaces_arabic_and_question_substrings(tmp_path: Path, bad: str) -> None:
    document = _report(tmp_path)
    target = tmp_path / "out" / "quality-report.json"
    write_text_free_json(target, document, fragments=FRAGMENTS)
    leaves = list(_string_leaves(document))
    assert len(leaves) > 10
    for leaf in leaves:
        mutated = json.loads(json.dumps(document))
        _set(mutated, leaf, bad)
        destination = tmp_path / "out" / f"mutant-{abs(hash(leaf))}.json"
        with pytest.raises(ReportNotTextFree) as caught:
            write_text_free_json(destination, mutated, fragments=FRAGMENTS)
        assert bad not in str(caught.value)
        assert not destination.exists()
    assert sorted(path.name for path in (tmp_path / "out").iterdir()) == ["quality-report.json"]


def test_the_writer_refuses_a_question_text_anywhere_including_keys(tmp_path: Path) -> None:
    for question in QUESTIONS.questions:
        for payload in ({"value": question.text}, {question.text: 1}, {"list": [question.text]}):
            with pytest.raises(ReportNotTextFree):
                write_text_free_json(tmp_path / "x.json", payload, fragments=FRAGMENTS)
    with pytest.raises(ReportNotTextFree):
        write_text_free_json(tmp_path / "x.json", {"value": float("nan")}, fragments=FRAGMENTS)
    with pytest.raises(ReportNotTextFree):
        write_text_free_json(tmp_path / "x.json", {"value": object()}, fragments=FRAGMENTS)
    # A closed-vocabulary value stays writable even when a question uses the word.
    write_text_free_json(tmp_path / "x.json", {"outcome": "model"}, fragments=frozenset({"model"}))
    assert json.loads((tmp_path / "x.json").read_text(encoding="utf-8")) == {"outcome": "model"}
    with pytest.raises(ReportNotTextFree):
        write_text_free_json(tmp_path / "y.json", {"outcome": "a-model-b"}, fragments=frozenset({"model"}))


def test_reports_are_written_0600_in_a_0700_directory_atomically(tmp_path: Path) -> None:
    directory = resolve_report_directory(tmp_path, None, started_at=T0, run_id="ab" * 16)
    assert directory.parent == (tmp_path / ".cache" / "student-simulation").resolve()
    assert directory.name == "20261012T090000Z-abababababab"
    target = write_text_free_json(directory / "a.json", {"n": 1}, fragments=FRAGMENTS)
    write_text_free_json(directory / "a.json", {"n": 2}, fragments=FRAGMENTS)
    assert json.loads(target.read_text(encoding="utf-8")) == {"n": 2}
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(directory.parent.stat().st_mode) == 0o700
    assert [path.name for path in directory.iterdir()] == ["a.json"]


@pytest.mark.parametrize("requested", [
    "/tmp/student-simulation", "../outside", ".cache", ".cache/../docs", ".cache/runs",
    # Directories under ``.cache`` this harness does not own: the serving ledger's
    # bind mount and the SHA256SUMS-governed archive.
    ".cache/serving-ledger", ".cache/serving-ledger/serving-20261011", ".cache/deleted-archive-20261005",
    ".cache/student-simulation/../serving-ledger",
])
def test_report_dir_outside_the_simulation_directory_is_refused(tmp_path: Path, requested: str) -> None:
    (tmp_path / ".cache").mkdir()
    with pytest.raises(ReportDirectoryRefused):
        report_base(tmp_path, requested)
    root = (tmp_path / ".cache" / "student-simulation").resolve()
    assert report_base(tmp_path, None) == root
    assert report_base(tmp_path, ".cache/student-simulation") == root
    assert report_base(tmp_path, ".cache/student-simulation/runs") == root / "runs"
    assert report_base(tmp_path, str(root / "runs")) == root / "runs"
    root.mkdir(mode=0o700)
    os.symlink(tmp_path / ".cache", root / "escape")
    with pytest.raises(ReportDirectoryRefused):
        report_base(tmp_path, ".cache/student-simulation/escape/serving-ledger")


def test_an_existing_report_directory_is_never_chmod_ed_and_must_already_be_private(tmp_path: Path) -> None:
    ledger = tmp_path / ".cache" / "serving-ledger"
    ledger.mkdir(parents=True, mode=0o755)
    os.chmod(ledger, 0o755)
    with pytest.raises(ReportDirectoryRefused):
        prepare_report_base(tmp_path, ".cache/serving-ledger")
    assert stat.S_IMODE(ledger.stat().st_mode) == 0o755 and list(ledger.iterdir()) == []
    root = tmp_path / ".cache" / "student-simulation"
    root.mkdir(mode=0o755)
    os.chmod(root, 0o755)
    for requested in (None, ".cache/student-simulation/runs"):
        with pytest.raises(ReportDirectoryRefused):
            prepare_report_base(tmp_path, requested)
        with pytest.raises(ReportDirectoryRefused):
            resolve_report_directory(tmp_path, requested, started_at=T0, run_id="ab" * 16)
    assert stat.S_IMODE(root.stat().st_mode) == 0o755, "an existing directory must not be chmod-ed"
    assert list(root.iterdir()) == []
    os.chmod(root, 0o700)
    base = prepare_report_base(tmp_path, ".cache/student-simulation/runs/nested")
    assert base == root.resolve() / "runs" / "nested"
    for directory in (root / "runs", root / "runs" / "nested"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    (root / "afile").write_text("x", encoding="utf-8")
    with pytest.raises(ReportDirectoryRefused):
        prepare_report_base(tmp_path, ".cache/student-simulation/afile")


def test_opaque_hex_identifiers_are_exempt_from_the_question_word_rule_only(tmp_path: Path) -> None:
    """ "dead space" is a likely respiratory question; a digest may contain "dead" by chance."""

    fragments = question_fragments(["What is the physiological dead space of the lung?"])
    assert "dead" in fragments
    digest = "dead" + "0" * 60
    uuid = "deadbeef-0000-4000-8000-000000000000"
    document = {"envelope_digest": digest, "questions_sha256": "0" * 28 + "dead" + "0" * 32, "run_id": "dead" + "0" * 28,
                "git_head": "dead" + "0" * 36, "job_id": uuid}
    write_text_free_json(tmp_path / "ok.json", document, fragments=fragments)
    assert json.loads((tmp_path / "ok.json").read_text(encoding="utf-8")) == document
    # Anything that is not exactly an opaque id is still checked: wrong length,
    # upper case, a non-hex letter, extra text around a UUID.
    for bad in ("dead" + "0" * 59, "DEAD" + "0" * 60, "dead" + "0" * 59 + "g", "x-" + uuid, uuid + "-dead",
                "dead-space"):
        with pytest.raises(ReportNotTextFree):
            write_text_free_json(tmp_path / "bad.json", {"value": bad}, fragments=fragments)
    with pytest.raises(ReportNotTextFree):
        write_text_free_json(tmp_path / "bad.json", {"value": "dead space"}, fragments=frozenset())
    assert not (tmp_path / "bad.json").exists()


def test_a_missing_source_is_null_not_zero() -> None:
    bare = QuestionObservation(question_id="q1", conversation_id="c1", language="ar", kind="in_sources")
    latency = question_latency(bare)
    for key, value in latency.items():
        if key not in {"question_id", "job_id"}:
            assert value is None, key
    quality = question_quality(bare)
    assert quality["answer_language"] is None and quality["language_matches_question"] is None
    receipt = build_cost_receipt(
        envelope={"allocation_id": "a", "max_estimated_micro_usd": 10}, envelope_digest="d", before=None,
        after=None, observations=[bare], planned={"answer": {"expected": 1, "worst": 1}}, modal={},
    )
    assert receipt["run_total"] == {"delta_units_by_category": None, "delta_micro_usd": None}
    assert receipt["remaining_micro_usd"] is None and receipt["per_question"][0]["delta_micro_usd"] is None


def test_cost_receipt_deltas_and_remaining_cap() -> None:
    envelope = {"allocation_id": "alloc-1", "max_estimated_micro_usd": 8_650_000, "starts_at": "s", "expires_at": "e",
                "limits": {"answer": 5}, "estimated_micro_usd_per_call": {"answer": 650_000}}
    before = {"committed_micro_usd": 0, "units_by_category": {"answer": 0, "auxiliary": 0}, "reserved_rows": 0,
              "settled_rows": 0}
    after = {"committed_micro_usd": 1_300_000, "units_by_category": {"answer": 1, "auxiliary": 1},
             "reserved_rows": 0, "settled_rows": 2}
    receipt = build_cost_receipt(
        envelope=envelope, envelope_digest="ab" * 32, before=before, after=after,
        observations=[_observation(ledger_before=before, ledger_after=after)],
        planned={"answer": {"expected": 1, "worst": 1}, "auxiliary": {"expected": 1, "worst": 2}}, modal={"x": 1},
    )
    assert receipt["run_total"]["delta_micro_usd"] == 1_300_000
    assert receipt["actual"] == {"answer": 1, "auxiliary": 1}
    assert receipt["remaining_micro_usd"] == 7_350_000
    assert receipt["planned"] == {"expected": {"answer": 1, "auxiliary": 1}, "worst": {"answer": 1, "auxiliary": 2}}
    assert receipt["note"] == "reservation-ceiling-not-an-invoice"


def test_quality_totals_and_latency_slo_are_informational() -> None:
    observations = [_observation(), _observation(question_id="q5", finish_reason="length", cited_labels=[],
                                                 expect=QUESTIONS.questions[4].expect)]
    quality = build_quality_report(observations, conversations=[{"history_ok": True, "title_generated": False}])
    totals = quality["totals"]
    assert totals["outcomes"] == {"model": 2} and totals["finish_reason_length"] == 1
    assert totals["answers_with_cite_marker"] == 1 and totals["share_with_cite_marker"] == 0.5
    assert totals["answers_displaying_uncited_sources"] == 2
    assert totals["history_ok"] is True and totals["title_generated"] is False
    assert quality["questions"][1]["expectations"]["max_cited_labels"] == "pass"
    latency = build_latency_report(observations, cold_start_seconds=289.4, prewake=True, warm_at_start=False)
    row = latency["questions"][0]
    assert row["ttft_stream"] == 2500 and row["send_to_delivered"] == 8000 and row["stream_generation"] == 5000
    assert latency["aggregate"]["ttft_stream"] == {"n": 2, "p50": 2500, "p95": 2500, "max": 2500}
    slo = {item["metric"]: item for item in latency["slo_informational"]}
    assert slo["ttft_stream_p95"]["met"] is True and slo["cold_start"]["observed_ms"] == 289_400
    manifest = build_run_manifest(
        run_id="r", started_at=T0, finished_at=T0, git_head=None, git_dirty=None, questions_path="q.yaml",
        questions_id="id", questions_sha256="0" * 64, tool_sources_sha256={}, stages=[], warnings=[], exit_code=0,
        teardown={}, options={},
    )
    assert manifest["started_at_utc"] == "2026-10-12T09:00:00Z"


@pytest.mark.parametrize("prewake", [True, False])
@pytest.mark.parametrize("warm_at_start", [True, None])
def test_a_warm_or_unknown_start_reports_no_cold_start(prewake: bool, warm_at_start) -> None:
    """A run that found the app warm (or could not look) never claims a measured cold start."""

    latency = build_latency_report([_observation()], cold_start_seconds=2.5, prewake=prewake,
                                   warm_at_start=warm_at_start)
    assert latency["cold_start_seconds"] is None and latency["warm_at_start"] is warm_at_start
    slo = {item["metric"]: item for item in latency["slo_informational"]}
    assert slo["cold_start"]["observed_ms"] is None and slo["cold_start"]["met"] is None


def test_a_cold_start_without_prewake_is_the_first_delivery() -> None:
    latency = build_latency_report([_observation()], cold_start_seconds=None, prewake=False, warm_at_start=False)
    slo = {item["metric"]: item for item in latency["slo_informational"]}
    assert slo["cold_start"]["observed_ms"] == latency["questions"][0]["send_to_delivered"] == 8000


def test_a_title_or_summary_stage_end_for_the_same_job_does_not_change_answer_latency() -> None:
    answer_line = "rag_metric " + json.dumps({"event": "stage_end", "stage": "rerank", "job_id": JOB,
                                              "duration_ms": 80, "kind": "answer"})
    for kind in ("title", "summary"):
        other = "rag_metric " + json.dumps({"event": "stage_end", "stage": "rerank", "job_id": JOB,
                                            "duration_ms": 9_999, "kind": kind})
        assert stage_latencies(parse_stage_metrics([other, answer_line], JOB))["rerank"] == 80
        assert stage_latencies(parse_stage_metrics([other], JOB))["rerank"] is None


def test_the_cost_receipt_is_provisional_unless_every_job_settled_before_the_final_snapshot() -> None:
    envelope = {"allocation_id": "alloc-1", "max_estimated_micro_usd": 8_750_000}
    after = {"committed_micro_usd": 950_000, "units_by_category": {"answer": 1}}
    common = dict(envelope=envelope, envelope_digest="ab" * 32, before={"committed_micro_usd": 0}, observations=[],
                  planned={}, modal={})
    final = build_cost_receipt(after=after, outstanding_jobs=0, **common)
    assert (final["outstanding_jobs"], final["provisional"]) == (0, False)
    running = build_cost_receipt(after=after, outstanding_jobs=2, **common)
    assert (running["outstanding_jobs"], running["provisional"]) == (2, True)
    assert build_cost_receipt(after=after, outstanding_jobs=None, **common)["provisional"] is True
    assert build_cost_receipt(after=None, outstanding_jobs=0, **common)["provisional"] is True


def _failed(observation: QuestionObservation, code: str = "question_timeout") -> QuestionObservation:
    observation.stage("question", "failed", code)
    return observation


def test_the_error_rate_slo_counts_every_question_not_delivered_cleanly() -> None:
    clean = [_observation(question_id=f"q{index}") for index in range(3)]
    latency = build_latency_report(clean, cold_start_seconds=None, prewake=True, warm_at_start=True)
    slo = {item["metric"]: item for item in latency["slo_informational"]}
    assert slo["error_rate"] == {"metric": "error_rate", "threshold_ratio_below": 0.01, "observed_ratio": 0.0,
                                 "met": True}
    assert latency["errors"] == {"questions": 3, "failed": 0}
    mixed = clean + [_observation(question_id="q3", job_status="failed"), _failed(_observation(question_id="q4")),
                     QuestionObservation(question_id="q5", conversation_id="c1", language="en", kind="in_sources")]
    slo = {item["metric"]: item for item in build_latency_report(
        mixed, cold_start_seconds=None, prewake=True, warm_at_start=True)["slo_informational"]}
    assert slo["error_rate"]["observed_ratio"] == 0.5 and slo["error_rate"]["met"] is False
    empty = {item["metric"]: item for item in build_latency_report(
        [], cold_start_seconds=None, prewake=True, warm_at_start=True)["slo_informational"]}
    assert empty["error_rate"]["observed_ratio"] is None and empty["error_rate"]["met"] is None
    assert [item["metric"] for item in latency["slo_informational"]] == [
        "ttft_stream_p95", "send_to_delivered_p95", "error_rate", "cold_start"]


@pytest.mark.parametrize(("prewake", "warm_at_start", "excluded"), [
    (False, False, True), (False, None, True), (False, True, False), (True, False, False), (True, None, False),
])
def test_the_cold_first_question_without_prewake_is_kept_out_of_the_warm_slos(prewake, warm_at_start, excluded) -> None:
    cold = _observation(question_id="q1", stream_first_delta=10.0 + 300.0, stream_committed=10.0 + 310.0)
    warm = [_observation(question_id=f"q{index}") for index in range(2, 6)]
    latency = build_latency_report([cold, *warm], cold_start_seconds=None, prewake=prewake,
                                   warm_at_start=warm_at_start)
    slo = {item["metric"]: item for item in latency["slo_informational"]}
    assert latency["slo_cold_first_question_excluded"] is excluded
    # The aggregate always keeps every question; only the warm SLOs drop the cold one.
    assert latency["aggregate"]["ttft_stream"]["max"] == 300_000
    if excluded:
        assert slo["ttft_stream_p95"]["observed_ms"] == 2500 and slo["ttft_stream_p95"]["met"] is True
        assert slo["send_to_delivered_p95"]["observed_ms"] == 8000
    else:
        assert slo["ttft_stream_p95"]["observed_ms"] == 300_000 and slo["ttft_stream_p95"]["met"] is False


def test_outside_sources_is_counted_by_name_not_as_unknown(tmp_path: Path) -> None:
    observations = [
        _observation(),
        _observation(question_id="q5-en-out-of-sources", outcome="outside_sources", cited_labels=[],
                     displayed_labels=[], expect=QUESTIONS.questions[4].expect),
        _observation(question_id="q4", outcome="refused"),
    ]
    quality = build_quality_report(observations, conversations=[{"history_ok": True, "title_generated": True}])
    assert quality["totals"]["outcomes"] == {"model": 1, "outside_sources": 1, "unknown": 1}
    assert quality["questions"][1]["expectations"]["outcome_in"] == "pass"
    # The value is harness vocabulary, so the text-free writer accepts it.
    write_text_free_json(tmp_path / "quality.json", quality, fragments=FRAGMENTS)



def test_title_digest_normalizes_whitespace_case_and_nfc() -> None:
    expected = hashlib.sha256("nei glaucoma semantic development fixture".encode("utf-8")).hexdigest()
    assert title_digest("NEI glaucoma semantic development fixture") == expected
    assert title_digest("  NEI\tglaucoma\n semantic   development FIXTURE ") == expected
    # NFC: a decomposed "e" + combining acute equals the precomposed letter.
    assert title_digest("Cafe\u0301 report") == title_digest("Caf\u00e9 report")
    assert title_digest("Caf\u00e9 report") != title_digest("Cafe report")
    assert title_digest("world-vision-report-accessible") != title_digest("world-vision-report")
    assert len(expected) == 64 and set(expected) <= set("0123456789abcdef")


def test_quality_rows_carry_title_digests_not_titles(tmp_path: Path) -> None:
    titles = ["Facts About Glaucoma handout", "World report on vision accessible"]
    digests = [title_digest(title) for title in titles]
    row = question_quality(_observation(displayed_title_sha256=digests))
    assert row["displayed_title_sha256"] == digests
    assert question_quality(_observation())["displayed_title_sha256"] is None
    # Each digest stays with its label when the report sorts and de-duplicates the labels.
    swapped = question_quality(_observation(displayed_labels=["S3", "S1", "S3"],
                                            displayed_title_sha256=[digests[1], None, digests[0]]))
    assert swapped["displayed_labels"] == ["S1", "S3"]
    assert swapped["displayed_title_sha256"] == [None, digests[1]]
    # Unpaired lists are unmeasured, never re-aligned by guess.
    assert question_quality(_observation(displayed_title_sha256=digests[:1]))["displayed_title_sha256"] is None
    quality = build_quality_report([_observation(displayed_title_sha256=digests)], conversations=[])
    title_fragments = question_fragments(titles) | FRAGMENTS
    path = write_text_free_json(tmp_path / "quality.json", quality, fragments=title_fragments)
    written = path.read_text(encoding="utf-8")
    for word in ("glaucoma", "Glaucoma", "handout", "report", "vision", "accessible"):
        assert word not in written
    assert all(digest in written for digest in digests)
