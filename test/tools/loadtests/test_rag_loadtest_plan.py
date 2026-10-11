"""The go/no-go decision ``install()`` acts on, exercised without Locust."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.loadtests import rag_loadtest_guard as guard
from tools.loadtests import rag_loadtest_plan as planning


def _environment(tmp_path: Path, **overrides: str) -> dict[str, str]:
    questions = tmp_path / "questions.json"
    questions.write_text(json.dumps({"questions": [{"prompt": "What does glaucoma damage?"}]}))
    environ = {
        guard.TARGET_ENV: "http://127.0.0.1:8000",
        guard.ACKNOWLEDGE_ENV: guard.ACKNOWLEDGE_PHRASE,
        guard.RUN_TIME_ENV: "600",
        guard.MAX_COST_ENV: "5",
        guard.API_KEY_ENV: "k" * 40,
        planning.QUESTION_FILE_ENV: str(questions),
        "RAG_LOADTEST_THINK_TIME_SECONDS": "60",
        "RAG_LOADTEST_USERS": "2",
        "RAG_LOADTEST_SPAWN_RATE": "1",
    }
    environ.update(overrides)
    return environ


def test_a_complete_steady_plan_is_accepted_and_reports_slo_markers(tmp_path: Path) -> None:
    plan = planning.plan_run("steady", _environment(tmp_path))
    assert plan.ok, plan.refusals
    assert plan.scenario is not None and plan.questions == ("What does glaucoma damage?",)
    assert sum("<DECISION REQUIRED>" in line for line in plan.report) == 3


def test_missing_scenario_decisions_refuse_the_run(tmp_path: Path) -> None:
    environ = _environment(tmp_path)
    del environ["RAG_LOADTEST_THINK_TIME_SECONDS"]
    plan = planning.plan_run("steady", environ)
    assert not plan.ok
    assert any("THINK_TIME" in line for line in plan.report)


def test_a_missing_question_file_refuses_the_run(tmp_path: Path) -> None:
    plan = planning.plan_run("steady", _environment(tmp_path, **{planning.QUESTION_FILE_ENV: str(tmp_path / "nope.json")}))
    assert any("question pool unavailable" in refusal for refusal in plan.refusals)


def test_guard_refusals_flow_through_the_plan(tmp_path: Path) -> None:
    plan = planning.plan_run("steady", _environment(tmp_path, **{guard.TARGET_ENV: "https://x.modal.run"}))
    assert any("looks like a Modal" in refusal for refusal in plan.refusals)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [(600, 600), ("600", 600), ("600s", 600), ("10m", 600), ("1h30m", 5400), ("1h", 3600),
     ("", None), ("abc", None), (0, None), (True, None), (None, None), ("-5", None)],
)
def test_locust_timespans_are_parsed_strictly(value: object, seconds: int | None) -> None:
    assert planning.parse_timespan(value) == seconds


def test_locust_options_must_match_the_declared_target_duration_and_headless(tmp_path: Path) -> None:
    plan = planning.plan_run("steady", _environment(tmp_path))
    assert planning.locust_options_refusals(plan, host="http://127.0.0.1:8000", headless=True, run_time=600) == ()
    assert planning.locust_options_refusals(plan, host="http://127.0.0.1:8000", headless=True, run_time="10m") == ()
    assert planning.locust_options_refusals(plan, host="http://10.0.0.9:8000", headless=True, run_time=600)
    assert planning.locust_options_refusals(plan, host="http://127.0.0.1:8000", headless=False, run_time=600)
    assert planning.locust_options_refusals(plan, host="http://127.0.0.1:8000", headless=True, run_time=None)
    assert planning.locust_options_refusals(plan, host="http://127.0.0.1:8000", headless=True, run_time="20m")
