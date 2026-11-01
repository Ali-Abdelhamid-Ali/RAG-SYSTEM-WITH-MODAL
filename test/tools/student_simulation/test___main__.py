"""The CLI: an offline plan, and refusals that happen before any I/O."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import httpx
import pytest

from test.tools.student_simulation._support import build_rig, write_question_file
from tools.student_simulation import __main__ as cli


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


def test_plan_runs_offline_and_prints_the_planned_calls(no_default_deps, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAVEN_LIVE_STUDENT_E2E", raising=False)
    code, out = _main(["plan"])
    assert code == 0
    assert "expected: answer=5 auxiliary=1 embedding=5 rerank=5\n" in out
    # The worst case carries one query-embedding retry per conversation, and says so.
    assert "worst: answer=5 auxiliary=6 embedding=6 rerank=5\n" in out
    assert "worst includes embedding +1: one transient query-embedding retry per conversation" in out
    assert "further retries are NOT planned" in out
    assert "modal estimate: 364-690 L4 seconds" in out
    # 480 s wake + 5 x (600 + 360) s + 60 s history + 300 s teardown.
    assert "time: the run needs at most 5640s" in out
    # No cost ledger, envelope or money figure exists any more (owner decision 2026-11-01).
    for removed in ("envelope", "micro-USD", "$", "ledger", "REFUSED"):
        assert removed not in out, removed


def test_plan_never_refuses_a_large_but_valid_question_file(tmp_path: Path, no_default_deps) -> None:
    """There is no money cap or ledger window: a file the loader accepts is planned."""

    twelve = write_question_file(tmp_path / "twelve.json", questions=12, conversations=3)
    code, out = _main(["plan", "--questions", str(twelve)])
    assert code == 0 and "worst: answer=12 auxiliary=15 embedding=15 rerank=12" in out


def test_plan_without_prewake_plans_one_embedding_retry_per_question(no_default_deps, monkeypatch) -> None:
    monkeypatch.delenv("RAVEN_LIVE_STUDENT_E2E", raising=False)
    code, out = _main(["plan", "--no-prewake"])
    assert code == 0
    assert "worst: answer=5 auxiliary=6 embedding=10 rerank=5\n" in out
    assert "worst includes embedding +5: one transient query-embedding retry per question (--no-prewake)" in out


def test_plan_refuses_an_invalid_question_file(tmp_path: Path, no_default_deps) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("schema: nope\n", encoding="utf-8")
    code, out = _main(["plan", "--questions", str(path)])
    assert code == 2 and out.startswith("REFUSED questions_invalid")


def test_run_without_yes_refuses(tmp_path: Path, no_default_deps) -> None:
    rig = build_rig(tmp_path)
    code, out = _main(["run", ], deps=rig.deps)
    assert code == 2 and "needs --yes" in out
    assert rig.docker.calls == [] and rig.modal.calls == [] and rig.check.calls == 0


@pytest.mark.parametrize("command", ["preflight", "run"])
def test_run_without_opt_in_exits_two_and_touches_nothing(tmp_path: Path, command: str, no_default_deps,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAVEN_LIVE_STUDENT_E2E", raising=False)
    argv = [command]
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
    ["run", "--yes", "--question-timeout", "0"],
    ["run", "--yes", "--question-timeout", "901"],
    ["run", "--yes", "--wake-timeout", "601"],
    ["run", "--yes", "--wake-timeout", "ten"],
    ["preflight", "--confirm-allocation", "a"],
    ["run", "--envelope", "/x", "--yes"],
    ["preflight", "--yes"],
])
def test_unknown_subcommand_and_bad_timeouts_are_usage_errors(argv, no_default_deps) -> None:
    code, out = _main(argv)
    assert code == 2 and out.startswith("usage error:")


def test_a_report_dir_outside_cache_is_refused_before_preflight(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    code, out = _main(["run", "--yes",
                       "--report-dir", str(tmp_path / "outside")], deps=rig.deps)
    assert code == 2 and "--report-dir" in out
    assert rig.docker.calls == [] and rig.modal.calls == []
    # Under ``.cache`` but not ours.
    code, out = _main(["run", "--yes",
                       "--report-dir", ".cache/other-tool"], deps=rig.deps)
    assert code == 2 and "--report-dir" in out
    assert rig.docker.calls == [] and rig.modal.calls == []


def test_preflight_and_run_through_the_cli(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    code, out = _main(["preflight", ],
                      deps=rig.deps)
    assert code == 0 and "preflight ok: questions=5" in out
    assert not any(call[:2] == ("app", "stop") for call in rig.modal.calls)
    code, _out = _main(["run", "--yes",
                        "--question-timeout", "120", "--wake-timeout", "60"], deps=rig.deps)
    assert code == 0
    assert [call for call in rig.modal.calls if call[:2] == ("app", "stop")] == [
        ("app", "stop", "rag-query-path-inference", "--yes")
    ]

