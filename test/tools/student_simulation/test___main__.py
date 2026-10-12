"""The CLI: an offline plan, and refusals that happen before any I/O."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import httpx
import pytest

from test.tools.student_simulation._support import ALLOCATION, build_rig, write_question_file
from tools.student_simulation import __main__ as cli
from tools.student_simulation import guard


@pytest.fixture(autouse=True)
def _no_network_and_no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the CLI tests must not start a process or reach a real network")

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbidden)


@pytest.fixture()
def no_default_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden():
        pytest.fail("real dependencies were built although the command must refuse first")

    monkeypatch.setattr(cli, "default_deps", _forbidden)


def _main(argv, **kwargs) -> tuple[int, str]:
    out = io.StringIO()
    return cli.main(argv, stdout=out, **kwargs), out.getvalue()


def test_plan_runs_offline_and_prints_the_minimum_envelope(no_default_deps, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAVEN_LIVE_STUDENT_E2E", raising=False)
    code, out = _main(["plan"])
    assert code == 0
    assert "expected: answer=5 auxiliary=1 embedding=5 rerank=5 cost=$5.40 (5400000 micro-USD)" in out
    # The worst case carries one query-embedding retry per conversation, and says so.
    assert "worst: answer=5 auxiliary=6 embedding=6 rerank=5 cost=$8.75 (8750000 micro-USD)" in out
    assert "worst includes embedding +1: one transient query-embedding retry per conversation" in out
    assert "further retries are NOT planned" in out
    assert "minimum envelope: limits answer=5 auxiliary=6 embedding=6 rerank=5 max_estimated_micro_usd=8750000" in out
    assert "answer=650000 auxiliary=650000 embedding=100000 rerank=200000" in out
    assert "reservation ceiling, not an invoice" in out and "not a bill" in out
    assert "modal estimate: 364-690 L4 seconds" in out
    assert "window: the run needs 6690s of the envelope window" in out and "at most 14400s" in out
    assert "REFUSED" not in out


def test_plan_without_prewake_plans_one_embedding_retry_per_question(no_default_deps, monkeypatch) -> None:
    monkeypatch.delenv("RAVEN_LIVE_STUDENT_E2E", raising=False)
    code, out = _main(["plan", "--no-prewake"])
    assert code == 0
    assert "worst: answer=5 auxiliary=6 embedding=10 rerank=5 cost=$9.15 (9150000 micro-USD)" in out
    assert "worst includes embedding +5: one transient query-embedding retry per question (--no-prewake)" in out


def test_plan_refuses_an_invalid_question_file(tmp_path: Path, no_default_deps) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("schema: nope\n", encoding="utf-8")
    code, out = _main(["plan", "--questions", str(path)])
    assert code == 2 and out.startswith("REFUSED questions_invalid")


def test_run_without_yes_refuses(tmp_path: Path, no_default_deps) -> None:
    rig = build_rig(tmp_path)
    code, out = _main(["run", "--envelope", str(rig.envelope_path), "--confirm-allocation", ALLOCATION], deps=rig.deps)
    assert code == 2 and "needs --yes" in out
    assert rig.docker.calls == [] and rig.modal.calls == [] and rig.check.calls == 0


@pytest.mark.parametrize("command", ["preflight", "run"])
def test_run_without_opt_in_exits_two_and_touches_nothing(tmp_path: Path, command: str, no_default_deps,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAVEN_LIVE_STUDENT_E2E", raising=False)
    argv = [command, "--envelope", "/nonexistent/envelope.json", "--confirm-allocation", "x"]
    if command == "run":
        argv.append("--yes")
    code, out = _main(argv)
    assert code == 2 and "opt_in_missing" in out
    rig = build_rig(tmp_path, environ={"RAVEN_LIVE_STUDENT_E2E": "true"})
    code, out = _main(argv, deps=rig.deps)
    assert code == 2 and "opt_in_missing" in out
    assert rig.docker.calls == [] and rig.modal.calls == [] and rig.check.calls == 0 and rig.verified == []


@pytest.mark.parametrize("argv", [
    ["deploy"],
    [],
    ["plan", "--envelope", "/x"],
    ["run", "--envelope", "/x", "--confirm-allocation", "a", "--yes", "--question-timeout", "0"],
    ["run", "--envelope", "/x", "--confirm-allocation", "a", "--yes", "--question-timeout", "901"],
    ["run", "--envelope", "/x", "--confirm-allocation", "a", "--yes", "--wake-timeout", "601"],
    ["run", "--envelope", "/x", "--confirm-allocation", "a", "--yes", "--wake-timeout", "ten"],
    ["preflight", "--confirm-allocation", "a"],
    ["preflight", "--envelope", "/x", "--confirm-allocation", "a", "--yes"],
])
def test_unknown_subcommand_and_bad_timeouts_are_usage_errors(argv, no_default_deps) -> None:
    code, out = _main(argv)
    assert code == 2 and out.startswith("usage error:")


def test_a_report_dir_outside_cache_is_refused_before_preflight(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    code, out = _main(["run", "--envelope", str(rig.envelope_path), "--confirm-allocation", ALLOCATION, "--yes",
                       "--report-dir", str(tmp_path / "outside")], deps=rig.deps)
    assert code == 2 and "--report-dir" in out
    assert rig.docker.calls == [] and rig.modal.calls == []
    # Under ``.cache`` but not ours: the serving ledger's bind-mounted directory.
    code, out = _main(["run", "--envelope", str(rig.envelope_path), "--confirm-allocation", ALLOCATION, "--yes",
                       "--report-dir", ".cache/serving-ledger"], deps=rig.deps)
    assert code == 2 and "--report-dir" in out
    assert rig.docker.calls == [] and rig.modal.calls == []


def test_preflight_and_run_through_the_cli(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    code, out = _main(["preflight", "--envelope", str(rig.envelope_path), "--confirm-allocation", ALLOCATION],
                      deps=rig.deps)
    assert code == 0 and f"preflight ok: allocation={ALLOCATION} questions=5" in out
    assert not any(call[:2] == ("app", "stop") for call in rig.modal.calls)
    code, _out = _main(["run", "--envelope", str(rig.envelope_path), "--confirm-allocation", ALLOCATION, "--yes",
                        "--question-timeout", "120", "--wake-timeout", "60"], deps=rig.deps)
    assert code == 0
    assert [call for call in rig.modal.calls if call[:2] == ("app", "stop")] == [
        ("app", "stop", "rag-query-path-inference", "--yes")
    ]


def test_plan_refuses_a_worst_case_above_the_ledgers_own_cap(tmp_path: Path, no_default_deps) -> None:
    """``approved_envelope`` refuses a cap above MAX_LEDGER_MICRO_USD: no such envelope can be approved."""

    five = write_question_file(tmp_path / "five.json", questions=5)
    code, out = _main(["plan", "--questions", str(five)])
    assert code == 0 and "worst: answer=5 auxiliary=6 embedding=6 rerank=5 cost=$8.75" in out
    six = write_question_file(tmp_path / "six.json", questions=6)
    code, out = _main(["plan", "--questions", str(six)])
    assert code == 2
    assert "worst: answer=6 auxiliary=7 embedding=7 rerank=6 cost=$10.35 (10350000 micro-USD)" in out
    assert "REFUSED plan_exceeds_ledger_cap: worst case 10350000 micro-USD > MAX_LEDGER_MICRO_USD 10000000" in out
    assert "minimum envelope:" not in out, "never print an envelope the ledger would refuse"
    # Three conversations of five questions fail too: one title and one retry per conversation.
    code, out = _main(["plan", "--questions", str(write_question_file(tmp_path / "c3.json", questions=5,
                                                                         conversations=3))])
    assert code == 2 and "plan_exceeds_ledger_cap" in out


def test_plan_refuses_a_run_that_cannot_fit_the_ledgers_four_hour_window(tmp_path: Path, no_default_deps) -> None:
    twelve = write_question_file(tmp_path / "twelve.json", questions=12)
    code, out = _main(["plan", "--questions", str(twelve)])
    assert code == 2
    # 480 s wake + 12 x 1170 s + 60 s history + 300 s teardown.
    assert "window: the run needs 14880s" in out
    assert "REFUSED plan_exceeds_ledger_window: needs 14880s > MAX_LEDGER_WINDOW_SECONDS 14400s" in out
    # Shorter timeouts fit the window; the money cap still refuses the file.
    code, out = _main(["plan", "--questions", str(twelve), "--question-timeout", "60", "--wake-timeout", "60"])
    assert code == 2 and "plan_exceeds_ledger_window" not in out and "plan_exceeds_ledger_cap" in out


def test_plan_refuses_a_limit_above_a_category_ceiling(no_default_deps, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "PAID_CATEGORY_CEILINGS", {"answer": 200, "auxiliary": 5, "embedding": 5_000,
                                                          "rerank": 2_000})
    code, out = _main(["plan"])
    assert code == 2 and "REFUSED plan_exceeds_category_ceiling: PAID_CATEGORY_CEILINGS exceeded for auxiliary" in out
