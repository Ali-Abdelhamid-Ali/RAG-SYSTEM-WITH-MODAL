"""Two evaluation arms, one changed value, a deterministic recommendation (M4.10, MVP-2.5).

Run directories are written with the simulation harness's own report code
(``_support.write_run`` and ``write_latency_report``), so the comparison reads
exactly what a real run would leave behind.  Nothing here starts a process,
opens a socket or reads the real repository's ``.cache``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from test.tools.answer_evaluation._support import (
    DEFAULT_LATENCY,
    SECRET,
    export,
    load_document,
    write_latency_report,
    write_run,
)
from tools.answer_evaluation import compare
from tools.answer_evaluation.compare import (
    ARM_SCHEMA,
    COMPARISON_SCHEMA,
    KNOB_ENVIRONMENT,
    KNOBS,
    ArmConfig,
    ArmInput,
    ComparisonRefused,
    Thresholds,
    build_comparison,
    changed_knob,
    comparison_exempt,
    exit_code_for,
    knob_evidence,
    load_arm_config,
    paired_changes,
    question_good,
    recommend,
)
from tools.answer_evaluation.evalset import set_fragments
from tools.answer_evaluation.metrics import evaluate
from tools.answer_evaluation.runs import LatencyRow, load_run, load_run_latency, load_shards_index
from tools.student_simulation.reports import ReportNotTextFree, assert_text_free

ARMS_DIR = Path(compare.__file__).resolve().parent / "arms"
HEAD = "0123456789abcdef0123456789abcdef01234567"
OTHER_HEAD = "fedcba9876543210fedcba9876543210fedcba98"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("compare must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(subprocess, "Popen", _forbidden)


def _config(label: str = "baseline-512-50", max_new_tokens: int = 512, rerank_candidates: int = 50) -> ArmConfig:
    return ArmConfig.model_validate({"schema": ARM_SCHEMA, "label": label, "max_new_tokens": max_new_tokens,
                                     "rerank_candidates": rerank_candidates})


class Rig:
    """One exported set and a counter for unique run numbers."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.loaded = load_document(root)
        self.result = export(root, self.loaded)
        self.index = load_shards_index(self.result.index_path)
        self.next_run = 1

    def arm(self, config: ArmConfig, *, overrides: dict[str, dict[str, Any]] | None = None,
            latency: dict[str, dict[str, Any]] | None = None, default: dict[str, Any] | None = None,
            drop: tuple[str, ...] = (), git_head: str | None = HEAD, git_dirty: bool = False,
            exit_code: int = 0) -> tuple[ArmInput, list[Path]]:
        directories = []
        for shard in self.result.shards:
            directory = write_run(self.root, self.loaded, shard, run_number=self.next_run, overrides=overrides,
                                  drop=drop, git_head=git_head, git_dirty=git_dirty, exit_code=exit_code)
            self.next_run += 1
            write_latency_report(directory, self.loaded, shard, default=default, latency=latency, drop=drop)
            directories.append(directory)
        return ArmInput(config=config, runs=tuple(load_run(item) for item in directories),
                        latency=tuple(load_run_latency(item) for item in directories)), directories

    def compare(self, baseline: ArmInput, candidate: ArmInput, **thresholds: Any) -> dict[str, Any]:
        return build_comparison(loaded_set=self.loaded, index=self.index, baseline=baseline, candidate=candidate,
                                thresholds=Thresholds(**thresholds))


@pytest.fixture()
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def _refused(callable_, *args, **kwargs) -> tuple[str, ...]:
    with pytest.raises(ComparisonRefused) as caught:
        callable_(*args, **kwargs)
    assert SECRET not in str(caught.value) and SECRET.lower() not in str(caught.value).lower()
    return caught.value.reasons


def _window(scored: int, retrieved: int = 50, **extra: Any) -> dict[str, Any]:
    return {**DEFAULT_LATENCY, "scored": scored, "retrieved": retrieved, **extra}


def _cap(tokens: int, **extra: Any) -> dict[str, Any]:
    return {**DEFAULT_LATENCY, "completion_tokens": tokens, **extra}


# ---------------------------------------------------------------------------
# The arm file
# ---------------------------------------------------------------------------


def test_the_arm_bounds_are_the_code_bounds() -> None:
    """The literals mirror ``scr``; imported here only, so the scoring closure stays free of ``scr``."""
    from scr.gpu_modal.query_path_inference.config import QueryPathSettings
    from scr.prompt_budget import MAX_ANSWER_TOKENS_CEILING, MIN_ANSWER_TOKENS
    from scr.stores.library.retrieval_context import MAX_RERANK_CANDIDATES, MIN_CONFIGURED_RERANK_CANDIDATES

    assert (compare.MIN_ANSWER_TOKENS, compare.MAX_ANSWER_TOKENS_CEILING) == (
        MIN_ANSWER_TOKENS, MAX_ANSWER_TOKENS_CEILING)
    assert (compare.MIN_RERANK_CANDIDATES, compare.MAX_RERANK_CANDIDATES) == (
        MIN_CONFIGURED_RERANK_CANDIDATES, MAX_RERANK_CANDIDATES)
    assert compare.GPU_SERVED_MAX_NEW_TOKENS == QueryPathSettings.model_fields["max_new_tokens"].default
    assert set(KNOBS) == set(KNOB_ENVIRONMENT)
    assert KNOB_ENVIRONMENT == {"max_new_tokens": "RAVEN_ISOLATED_MAX_NEW_TOKENS",
                                "rerank_candidates": "RAVEN_ISOLATED_RERANK_CANDIDATES"}


def test_the_compose_file_maps_each_knob_environment_name() -> None:
    compose = (Path(compare.__file__).resolve().parents[2] / "infrastructure" / "raven_isolated"
               / "api.compose.yml").read_text(encoding="utf-8")
    assert "RAVEN_CHAT_MAX_NEW_TOKENS: ${RAVEN_ISOLATED_MAX_NEW_TOKENS:-512}" in compose
    assert "RAVEN_LIBRARY_RERANK_CANDIDATES: ${RAVEN_ISOLATED_RERANK_CANDIDATES:-50}" in compose


def test_the_baseline_arm_file_is_the_code_defaults() -> None:
    from scr.integrations.raven_chat_service import RavenChatServiceSettings
    from scr.stores.library.retrieval_context import DEFAULT_RERANK_CANDIDATES

    assert sorted(path.name for path in ARMS_DIR.iterdir()) == ["baseline-512-50.json"]
    baseline = load_arm_config(ARMS_DIR / "baseline-512-50.json")
    assert baseline.label == "baseline-512-50"
    assert baseline.max_new_tokens == RavenChatServiceSettings.max_new_tokens == 512
    assert baseline.rerank_candidates == DEFAULT_RERANK_CANDIDATES == 50


@pytest.mark.parametrize(("change", "reason"), [
    ({"max_new_tokens": 63}, "arm-config: max_new_tokens: greater_than_equal"),
    ({"max_new_tokens": 2049}, "arm-config: max_new_tokens: less_than_equal"),
    ({"rerank_candidates": 9}, "arm-config: rerank_candidates: greater_than_equal"),
    ({"rerank_candidates": 51}, "arm-config: rerank_candidates: less_than_equal"),
    ({"rerank_candidates": True}, "arm-config: rerank_candidates: int_type"),
    ({"max_new_tokens": "512"}, "arm-config: max_new_tokens: int_type"),
    ({"max_new_tokens": 512.0}, "arm-config: max_new_tokens: int_type"),
    ({"label": "Baseline"}, "arm-config: label: string_pattern_mismatch"),
    ({"label": "x" * 33}, "arm-config: label: string_pattern_mismatch"),
    ({"schema": "answer-evaluation-arm/2"}, "arm-config: schema: literal_error"),
    ({"note": SECRET}, "arm-config: <key>: extra_forbidden"),
])
def test_every_arm_rule_refuses_by_path_and_code(tmp_path: Path, change, reason) -> None:
    document = {"schema": ARM_SCHEMA, "label": "arm-a", "max_new_tokens": 512, "rerank_candidates": 50, **change}
    path = tmp_path / "arm.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert reason in _refused(load_arm_config, path)


def test_an_arm_file_may_be_yaml_and_is_read_strictly(tmp_path: Path) -> None:
    path = tmp_path / "arm.yaml"
    path.write_text(f"schema: {ARM_SCHEMA}\nlabel: cap-384\nmax_new_tokens: 384\nrerank_candidates: 50\n",
                    encoding="utf-8")
    assert load_arm_config(path).max_new_tokens == 384
    path.write_text(f"schema: {ARM_SCHEMA}\nlabel: a\nlabel: b\nmax_new_tokens: 384\nrerank_candidates: 50\n",
                    encoding="utf-8")
    assert _refused(load_arm_config, path, name="candidate-config") == ("candidate-config: unparseable",)
    big = tmp_path / "big.json"
    big.write_text(" " * (compare.MAX_ARM_FILE_BYTES + 1), encoding="utf-8")
    assert _refused(load_arm_config, big) == ("arm-config: too_large",)
    link = tmp_path / "link.json"
    os.symlink(ARMS_DIR / "baseline-512-50.json", link)
    assert _refused(load_arm_config, link) == ("arm-config: symlink",)
    assert _refused(load_arm_config, tmp_path / "absent.json") == ("arm-config: not_a_regular_file",)


@pytest.mark.parametrize(("candidate", "expected"), [
    (_config("cap-384", 384, 50), "max_new_tokens"),
    (_config("rerank-30", 512, 30), "rerank_candidates"),
])
def test_changed_knob_names_the_one_value_that_differs(candidate, expected) -> None:
    assert changed_knob(_config(), candidate) == expected


def test_identical_or_confounded_arms_are_refused() -> None:
    assert _refused(changed_knob, _config(), _config("other-label")) == ("arms: arms_identical",)
    assert _refused(changed_knob, _config(), _config("both", 384, 30)) == ("arms: arms_confounded",)


# ---------------------------------------------------------------------------
# Evidence from the logs
# ---------------------------------------------------------------------------


def _row(question_id: str, *, delivered: bool = True, finish_reason: str = "stop") -> dict[str, Any]:
    return {"job_status": "delivered" if delivered else "failed", "finish_reason": finish_reason,
            "question_id": question_id}


def _latency(question_id: str, **fields: Any) -> LatencyRow:
    return LatencyRow.model_validate({"question_id": question_id, **fields})


@pytest.mark.parametrize(("rows", "latency", "contradicted", "proven"), [
    # More tokens than the cap: the cap was not in force.
    ({"q": _row("q")}, {"q": _latency("q", completion_tokens=257)}, True, None),
    # Stopped at length with a count other than the cap.
    ({"q": _row("q", finish_reason="length")}, {"q": _latency("q", completion_tokens=200)}, True, None),
    # Stopped at length with exactly the cap: proven.
    ({"q": _row("q", finish_reason="length")}, {"q": _latency("q", completion_tokens=256)}, False, True),
    # Fits, proves nothing.
    ({"q": _row("q")}, {"q": _latency("q", completion_tokens=100)}, False, None),
    # An undelivered row is not evidence.
    ({"q": _row("q", delivered=False)}, {"q": _latency("q", completion_tokens=999)}, False, None),
    # Unmeasured.
    ({"q": _row("q", finish_reason="length")}, {"q": _latency("q")}, False, None),
])
def test_cap_evidence(rows, latency, contradicted, proven) -> None:
    found = knob_evidence("max_new_tokens", _config("cap-256", 256), rows, latency)
    assert (found["contradicted"], found["proven"]) == (contradicted, proven)


@pytest.mark.parametrize(("fields", "contradicted", "proven"), [
    ({"rerank_input_candidates": 31}, True, None),
    ({"rerank_input_candidates": 20, "rerank_pre_window_candidates": 50}, True, None),
    ({"rerank_input_candidates": 30, "rerank_pre_window_candidates": 12}, True, None),
    ({"rerank_input_candidates": 30, "rerank_pre_window_candidates": 50}, False, True),
    ({"rerank_input_candidates": 12, "rerank_pre_window_candidates": 12}, False, None),
    ({"rerank_input_candidates": 30}, False, None),
    ({}, False, None),
])
def test_window_evidence(fields, contradicted, proven) -> None:
    found = knob_evidence("rerank_candidates", _config("rerank-30", 512, 30), {"q": _row("q")},
                          {"q": _latency("q", **fields)})
    assert (found["contradicted"], found["proven"]) == (contradicted, proven)
    assert found["measured_rows"] == (1 if "rerank_input_candidates" in fields else 0)


def test_a_contradicted_declaration_refuses_the_comparison(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    # Declares 30 but the logs show 50 scored: the private runtime file was not applied.
    candidate, _ = rig.arm(_config("rerank-30", 512, 30))
    assert _refused(rig.compare, baseline, candidate) == ("arm[candidate]: arm_config_contradicted",)


def test_the_window_evidence_proves_the_value_from_the_logs(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30, rerank_ms=2_000))
    report = rig.compare(baseline, candidate)
    assert report["knob"] == "rerank_candidates" and report["exercised"] is True
    assert report["arms"]["candidate"]["knob_evidence"] == {"contradicted": False, "proven": True,
                                                            "measured_rows": 8}
    # 50 retrieved, 50 scored: consistent, but nothing proves the window was 50 rather than larger.
    assert report["arms"]["baseline"]["knob_evidence"]["proven"] is None


# ---------------------------------------------------------------------------
# Paired changes
# ---------------------------------------------------------------------------


def test_question_good_needs_every_measured_signal() -> None:
    good = {"delivered": True, "behavior_match": True, "uncited_undeclared": False, "outcome": "model",
            "citation_valid": True, "finish_length": False, "source_hit": None}
    assert question_good(good)
    for key, value in [("delivered", False), ("behavior_match", False), ("uncited_undeclared", True),
                       ("citation_valid", False), ("finish_length", True), ("source_hit", False)]:
        assert not question_good({**good, key: value}), key
    assert question_good({**good, "outcome": "outside_sources", "citation_valid": None})
    assert not question_good(None)


def test_paired_changes_count_each_bucket(rig: Rig) -> None:
    file = rig.loaded.file
    baseline = evaluate(file, _perfect(rig, finish={"a1"}))["questions"]
    candidate = evaluate(file, _perfect(rig, finish={"e1", "e2"}))["questions"]
    paired = paired_changes(file, baseline, candidate)
    assert paired["buckets"]["all"] == {"regressions": 2, "improvements": 1, "net": 1}
    assert paired["buckets"]["en"] == {"regressions": 2, "improvements": 0, "net": 2}
    assert paired["buckets"]["ar"] == {"regressions": 0, "improvements": 1, "net": -1}
    changes = {row["question_id"]: row["change"] for row in paired["questions"]}
    assert changes["e1"] == changes["e2"] == "regressed" and changes["a1"] == "improved"
    assert changes["e3"] == "same"


def _perfect(rig: Rig, *, finish: set[str]) -> dict[str, dict[str, Any]]:
    from test.tools.answer_evaluation._support import perfect_row

    return {q.id: perfect_row(q, **({"finish_reason": "length"} if q.id in finish else {}))
            for q in rig.loaded.file.questions}


# ---------------------------------------------------------------------------
# The decision table, row by row (end to end through build_comparison)
# ---------------------------------------------------------------------------


def _uncited(question_ids: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    # A grounded answer that cites nothing and does not declare it: answer gate 1 fails.
    return {question_id: {"cited_labels": [], "cite_markers_total": 0} for question_id in question_ids}


def _decision(report: dict[str, Any]) -> tuple[int, bool, str, list[str], int]:
    recommendation = report["recommendation"]
    return (recommendation["decision_row"], recommendation["fallback"], recommendation["choice"],
            recommendation["reason_codes"], exit_code_for(recommendation))


def test_row_1_an_incomplete_arm_is_insufficient_evidence(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30),
                           overrides={"e2": {"job_status": "failed"}})
    report = rig.compare(baseline, candidate)
    assert report["arms"]["candidate"]["verdict"] == "incomplete"
    assert _decision(report) == (1, False, "none", ["insufficient_evidence"], 3)


def test_row_2_both_arms_failing_a_gate_is_exit_one(rig: Rig) -> None:
    baseline, _ = rig.arm(_config(), overrides=_uncited(("e1",)))
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30), overrides=_uncited(("e1",)))
    assert _decision(rig.compare(baseline, candidate)) == (2, False, "none", ["both_arms_failed_gates"], 1)


def test_row_3_a_failing_candidate_keeps_the_baseline(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30), overrides=_uncited(("e1",)))
    assert _decision(rig.compare(baseline, candidate)) == (3, False, "baseline", ["candidate_failed_gates"], 0)


def test_row_4_a_failing_baseline_picks_the_candidate(rig: Rig) -> None:
    baseline, _ = rig.arm(_config(), overrides=_uncited(("e1",)))
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30))
    report = rig.compare(baseline, candidate)
    assert _decision(report) == (4, False, "candidate", ["baseline_failed_gates"], 0)
    assert report["recommendation"]["environment_variable"] == "RAVEN_ISOLATED_RERANK_CANDIDATES"
    assert report["recommendation"]["value"] == 30


def test_row_5_a_window_that_never_bit_is_not_exercised(rig: Rig) -> None:
    baseline, _ = rig.arm(_config(), default=_window(20, 20))
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(20, 20))
    assert _decision(rig.compare(baseline, candidate)) == (5, False, "none", ["knob_not_exercised"], 3)


def test_row_5_a_cap_that_never_bit_is_not_exercised(rig: Rig) -> None:
    baseline, _ = rig.arm(_config(), default=_cap(200))
    candidate, _ = rig.arm(_config("cap-256", 256), default=_cap(200))
    assert _decision(rig.compare(baseline, candidate)) == (5, False, "none", ["knob_not_exercised"], 3)


@pytest.mark.parametrize(("regressed", "row"), [(("e1", "e2", "a1"), 6), (("e1", "a1"), 8)])
def test_row_6_more_net_regressions_than_allowed_keeps_the_baseline(rig: Rig, regressed, row) -> None:
    """Exactly ``max_net_regressions`` (2) is non-inferior; one more is a regression."""
    finish = {question_id: {"finish_reason": "length"} for question_id in regressed}
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30, rerank_ms=2_000), overrides=finish)
    report = rig.compare(baseline, candidate)
    assert report["paired"]["all"]["net"] == len(regressed)
    if row == 6:
        assert _decision(report) == (6, False, "baseline", ["quality_regressed"], 0)
    else:
        assert _decision(report)[0] == 8


def test_row_6_one_language_alone_can_regress(rig: Rig) -> None:
    """Net 1 overall, but 3 English regressions: the per-language margin catches it."""
    baseline, _ = rig.arm(_config(), overrides={"a1": {"finish_reason": "length"},
                                                 "a2": {"finish_reason": "length"}})
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30, rerank_ms=2_000),
                           overrides={q: {"finish_reason": "length"} for q in ("e1", "e2", "e4")})
    report = rig.compare(baseline, candidate)
    assert report["paired"]["all"]["net"] == 1 and report["paired"]["en"]["net"] == 3
    assert _decision(report) == (6, False, "baseline", ["quality_regressed"], 0)


def test_row_7_an_unmeasured_latency_cannot_decide(rig: Rig) -> None:
    baseline, _ = rig.arm(_config(), latency={"e1": {"rerank_ms": None}, "a1": {"rerank_ms": None}})
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30, rerank_ms=2_000))
    assert _decision(rig.compare(baseline, candidate)) == (7, False, "none", ["latency_unmeasured"], 3)


@pytest.mark.parametrize(("candidate_ms", "expected"), [
    (2_700, (8, False, "candidate", ["latency_reduced_quality_noninferior"], 0)),  # exactly a 10% gain
    (2_701, (8, True, "baseline", ["no_measured_benefit"], 0)),
])
def test_row_8_a_narrower_window_needs_a_measured_gain(rig: Rig, candidate_ms, expected) -> None:
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30, rerank_ms=candidate_ms))
    report = rig.compare(baseline, candidate)
    assert _decision(report) == expected
    if expected[2] == "candidate":
        assert report["recommendation"] | {} == {
            "decision_row": 8, "fallback": False, "choice": "candidate",
            "reason_codes": ["latency_reduced_quality_noninferior"],
            "environment_variable": "RAVEN_ISOLATED_RERANK_CANDIDATES", "value": 30,
            "applies": "manual-reviewed-change", "gpu_validation": "required", "requires_gpu_redeploy": False,
        }
    else:
        assert report["recommendation"]["environment_variable"] is None
        assert report["recommendation"]["value"] is None
        assert report["recommendation"]["gpu_validation"] == "required"


@pytest.mark.parametrize(("improved", "delivered_ms", "expected"), [
    (("e1", "e2", "a1"), 30_000, (9, False, "candidate", ["quality_improved_within_slo"], 0)),
    (("e1", "e2", "a1"), 30_001, (9, True, "baseline", ["slo_exceeded"], 0)),
    (("e1", "e2"), 10_000, (9, True, "baseline", ["no_quality_gain"], 0)),
])
def test_row_9_a_wider_window_needs_quality_inside_the_slo(rig: Rig, improved, delivered_ms, expected) -> None:
    baseline, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30),
                          overrides={q: {"finish_reason": "length"} for q in improved})
    candidate, _ = rig.arm(_config("rerank-50", 512, 50), default=_window(50, delivered_ms=delivered_ms))
    assert _decision(rig.compare(baseline, candidate)) == expected


@pytest.mark.parametrize(("generation_ms", "truncated", "expected"), [
    (5_400, (), (10, False, "candidate", ["latency_reduced_truncation_acceptable"], 0)),
    (5_401, (), (10, True, "baseline", ["no_measured_benefit"], 0)),
    (5_400, ("e1",), (10, True, "baseline", ["truncation_exceeded"], 0)),
])
def test_row_10_a_lower_cap_needs_a_gain_and_little_truncation(rig: Rig, generation_ms, truncated,
                                                                expected) -> None:
    baseline, _ = rig.arm(_config(), default=_cap(300))
    candidate, _ = rig.arm(
        _config("cap-256", 256), default=_cap(200, generation_ms=generation_ms),
        overrides={q: {"finish_reason": "length"} for q in truncated},
        latency={q: {"completion_tokens": 256} for q in truncated},
    )
    # One truncation of 8 is 12.5%: far above 2%.  The quality margin still holds (net 1).
    assert _decision(rig.compare(baseline, candidate)) == expected


@pytest.mark.parametrize(("baseline_truncated", "candidate_truncated", "delivered_ms", "expected"), [
    (("e1",), (), 30_000, (11, False, "candidate", ["truncation_reduced_within_slo"], 0)),
    (("e1",), (), 30_001, (11, True, "baseline", ["slo_exceeded"], 0)),
    ((), (), 10_000, (11, True, "baseline", ["baseline_truncation_acceptable"], 0)),
    (("e1",), ("e2",), 10_000, (11, True, "baseline", ["no_measured_benefit"], 0)),
])
def test_row_11_a_higher_cap_needs_less_truncation_inside_the_slo(rig: Rig, baseline_truncated,
                                                                   candidate_truncated, delivered_ms,
                                                                   expected) -> None:
    baseline, _ = rig.arm(_config("cap-256", 256), default=_cap(250),
                          overrides={q: {"finish_reason": "length"} for q in baseline_truncated},
                          latency={q: {"completion_tokens": 256} for q in baseline_truncated})
    candidate, _ = rig.arm(_config(), default=_cap(300, delivered_ms=delivered_ms),
                           overrides={q: {"finish_reason": "length"} for q in candidate_truncated},
                           latency={q: {"completion_tokens": 512} for q in candidate_truncated})
    report = rig.compare(baseline, candidate)
    assert _decision(report) == expected
    assert report["recommendation"]["requires_gpu_redeploy"] is False


def test_a_cap_above_the_gpu_maximum_requires_a_redeploy(rig: Rig) -> None:
    baseline, _ = rig.arm(_config(), default=_cap(300), overrides={"e1": {"finish_reason": "length"}},
                          latency={"e1": {"completion_tokens": 512}})
    candidate, _ = rig.arm(_config("cap-1024", 1024), default=_cap(300))
    report = rig.compare(baseline, candidate)
    assert _decision(report) == (11, False, "candidate", ["truncation_reduced_within_slo"], 0)
    assert report["recommendation"]["requires_gpu_redeploy"] is True
    assert report["recommendation"]["environment_variable"] == "RAVEN_ISOLATED_MAX_NEW_TOKENS"
    assert report["recommendation"]["value"] == 1024


# ---------------------------------------------------------------------------
# The decision table's exact thresholds (recommend directly)
# ---------------------------------------------------------------------------


def _summary(value: int, *, verdict: str = "pass", truncated: int = 0, delivered: int = 100,
             latency: dict[str, list[int | None]] | None = None) -> dict[str, Any]:
    base = {name: [1_000] * delivered for name in ("rerank", "generation", "send_to_delivered",
                                                    "completion_tokens")}
    base.update(latency or {})
    return {"value": value, "verdict": verdict,
            "metrics": {"all": {"finish_reason_length": {"numerator": truncated, "denominator": delivered}}},
            "latency": base}


def _paired(net_all: int = 0, net_ar: int = 0, net_en: int = 0) -> dict[str, Any]:
    def bucket(net: int) -> dict[str, int]:
        return {"regressions": max(net, 0), "improvements": max(-net, 0), "net": net}

    return {"buckets": {"all": bucket(net_all), "ar": bucket(net_ar), "en": bucket(net_en)}}


def test_exactly_two_percent_truncation_passes_and_more_does_not() -> None:
    baseline = _summary(512, latency={"generation": [1_000] * 100})
    for truncated, choice in ((2, "candidate"), (3, "baseline")):
        candidate = _summary(256, truncated=truncated, latency={"generation": [900] * 100})
        decision = recommend(knob="max_new_tokens", baseline=baseline, candidate=candidate, paired=_paired(),
                             exercised=True, thresholds=Thresholds())
        assert decision["choice"] == choice, truncated


@pytest.mark.parametrize(("baseline_truncated", "choice", "reason"), [
    (2, "baseline", "baseline_truncation_acceptable"),  # exactly 2% is acceptable
    (3, "candidate", "truncation_reduced_within_slo"),
])
def test_a_higher_cap_needs_baseline_truncation_above_two_percent(baseline_truncated, choice, reason) -> None:
    decision = recommend(knob="max_new_tokens", baseline=_summary(256, truncated=baseline_truncated),
                         candidate=_summary(512, truncated=0), paired=_paired(), exercised=True,
                         thresholds=Thresholds())
    assert (decision["choice"], decision["reason_codes"]) == (choice, [reason])


def test_exactly_eighty_percent_measured_is_enough() -> None:
    baseline = _summary(50, delivered=10)
    for measured, row in ((8, 8), (7, 7)):
        rerank = [900] * measured + [None] * (10 - measured)
        candidate = _summary(30, delivered=10, latency={"rerank": rerank})
        decision = recommend(knob="rerank_candidates", baseline=baseline, candidate=candidate, paired=_paired(),
                             exercised=True, thresholds=Thresholds())
        assert decision["decision_row"] == row, measured


def test_a_zero_baseline_latency_proves_no_gain() -> None:
    decision = recommend(knob="rerank_candidates", baseline=_summary(50, latency={"rerank": [0] * 100}),
                         candidate=_summary(30, latency={"rerank": [0] * 100}), paired=_paired(), exercised=True,
                         thresholds=Thresholds())
    assert (decision["choice"], decision["reason_codes"]) == ("baseline", ["no_measured_benefit"])


@pytest.mark.parametrize(("net", "row"), [(2, 8), (3, 6)])
def test_exactly_the_regression_margin_is_non_inferior(net, row) -> None:
    decision = recommend(knob="rerank_candidates", baseline=_summary(50),
                         candidate=_summary(30, latency={"rerank": [900] * 100}), paired=_paired(net, 0, net),
                         exercised=True, thresholds=Thresholds())
    assert decision["decision_row"] == row


def test_the_decision_reads_only_the_table_inputs() -> None:
    """Changing a metric the table does not name changes nothing."""
    baseline = _summary(50)
    candidate = _summary(30, latency={"rerank": [900] * 100, "generation": [99_999] * 100,
                                      "completion_tokens": [1] * 100})
    first = recommend(knob="rerank_candidates", baseline=baseline, candidate=candidate, paired=_paired(),
                      exercised=True, thresholds=Thresholds())
    candidate["metrics"]["all"]["finish_reason_length"] = {"numerator": 100, "denominator": 100}
    second = recommend(knob="rerank_candidates", baseline=baseline, candidate=candidate, paired=_paired(),
                       exercised=True, thresholds=Thresholds())
    assert first == second


@pytest.mark.parametrize("change", [
    {"max_net_regressions": 21}, {"max_net_regressions": -1}, {"min_net_improvements": 0},
    {"min_latency_gain": 0}, {"min_latency_gain": 1}, {"max_truncation_rate": 1}, {"max_truncation_rate": -0.1},
    {"max_net_regressions": True},
])
def test_thresholds_are_bounded(change) -> None:
    with pytest.raises(ValueError):
        Thresholds(**change)


# ---------------------------------------------------------------------------
# Refusals and identity
# ---------------------------------------------------------------------------


def test_the_same_run_in_both_arms_is_refused(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    candidate = ArmInput(config=_config("rerank-30", 512, 30), runs=baseline.runs, latency=baseline.latency)
    assert _refused(rig.compare, baseline, candidate) == ("arms: same_run_in_both_arms",)


@pytest.mark.parametrize(("head", "reason"), [
    (OTHER_HEAD, "arms: arm_code_differs"),
    (None, "arms: arm_code_unknown"),
    ("0123456", "arms: arm_code_unknown"),
])
def test_runs_from_different_or_unknown_code_are_refused(rig: Rig, head, reason) -> None:
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30), git_head=head)
    assert _refused(rig.compare, baseline, candidate) == (reason,)


def test_a_dirty_tree_makes_the_comparison_provisional(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30), git_dirty=True)
    report = rig.compare(baseline, candidate)
    assert report["provisional"] is True
    assert {run["git_dirty"] for run in report["arms"]["candidate"]["runs"]} == {True}


def test_a_latency_report_of_other_questions_is_refused(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    candidate, directories = rig.arm(_config("rerank-30", 512, 30), default=_window(30))
    write_latency_report(directories[0], rig.loaded, rig.result.shards[0], default=_window(30), drop=("e1",))
    reloaded = ArmInput(config=candidate.config, runs=candidate.runs,
                        latency=tuple(load_run_latency(item) for item in directories))
    assert _refused(rig.compare, baseline, reloaded) == (
        "arm[candidate] run[0]: latency-report: questions: latency_not_the_runs_questions",)


def test_a_binding_refusal_names_its_arm(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30))
    doubled = ArmInput(config=candidate.config, runs=candidate.runs + candidate.runs[:1],
                       latency=candidate.latency + candidate.latency[:1])
    assert _refused(rig.compare, baseline, doubled) == (
        "arm[candidate] run[2]: questions_file.sha256: duplicate_shard_run",)


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------


def test_the_document_shape_and_that_it_is_text_free(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config("rerank-30", 512, 30), default=_window(30, rerank_ms=2_000))
    report = rig.compare(baseline, candidate)
    assert report["schema"] == COMPARISON_SCHEMA
    assert set(report) == {"schema", "set", "provisional", "knob", "thresholds", "arms", "exercised", "paired",
                           "questions", "recommendation"}
    assert report["thresholds"] == {"max_net_regressions": 2, "min_net_improvements": 3, "min_latency_gain": 0.10,
                                    "max_truncation_rate": 0.02, "slo_delivered_p95_ms": 30_000}
    arm = report["arms"]["candidate"]
    assert set(arm) == {"label", "max_new_tokens", "rerank_candidates", "runs", "verdict", "gates", "metrics",
                        "latency", "knob_evidence"}
    assert set(arm["latency"]) == {"rerank", "generation", "send_to_delivered", "completion_tokens"}
    assert arm["latency"]["rerank"] == {"n": 8, "p50": 2_000, "p95": 2_000, "max": 2_000}
    assert set(arm["runs"][0]) == {"run_id", "shard_id", "git_head", "git_dirty", "exit_code"}
    assert report["provisional"] is True  # a seed set
    assert set(report["paired"]) == {"all", "ar", "en"}
    exempt = comparison_exempt(rig.loaded.file, shard_ids=[shard.id for shard in rig.index.shards])
    assert_text_free(report, fragments=set_fragments(rig.loaded.file), exempt=exempt)
    assert SECRET.lower() not in json.dumps(report).lower()


def test_a_label_carrying_a_question_word_is_not_exempt(rig: Rig) -> None:
    baseline, _ = rig.arm(_config())
    candidate, _ = rig.arm(_config(f"{SECRET.lower()}-30", 512, 30), default=_window(30, rerank_ms=2_000))
    report = rig.compare(baseline, candidate)
    exempt = comparison_exempt(rig.loaded.file, shard_ids=[shard.id for shard in rig.index.shards])
    with pytest.raises(ReportNotTextFree):
        assert_text_free(report, fragments=set_fragments(rig.loaded.file), exempt=exempt)
