"""Every preflight gate, in order, refusing before anything can wake Modal or spend.

``subprocess.run`` is poisoned and so are httpx's *network* transports
(``HTTPTransport``/``AsyncHTTPTransport``): the only HTTP that can happen here is
the in-process ``MockTransport`` of the fake API.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from test.tools.student_simulation._support import (
    FakeCheckTool,
    FakeModal,
    FakeStreamServer,
    build_rig,
    preflight_options,
    write_keyring,
)
from tools.student_simulation import guard
from tools.student_simulation.questions import DEFAULT_QUESTION_FILE, load_question_file

SMOKE = load_question_file(DEFAULT_QUESTION_FILE).file


@pytest.fixture(autouse=True)
def _no_network_and_no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("preflight tests must not start a process or reach a real network")

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbidden)


def _refusal(rig, **overrides) -> guard.PreflightRefused:
    with pytest.raises(guard.PreflightRefused) as caught:
        guard.preflight(preflight_options(rig, **overrides), rig.deps)
    return caught.value


def _nothing_happened(rig) -> None:
    assert rig.docker.calls == [] and rig.modal.calls == [] and rig.check.calls == 0
    assert rig.stream.connections == [] and rig.verified == []


@pytest.mark.parametrize("value", [None, "true", "0", " 1", "1 ", "yes", ""])
def test_without_opt_in_preflight_refuses_before_any_side_effect(tmp_path: Path, value: str | None) -> None:
    environ = {} if value is None else {"RAVEN_LIVE_STUDENT_E2E": value}
    rig = build_rig(tmp_path, environ=environ)
    assert _refusal(rig).code == "opt_in_missing"
    _nothing_happened(rig)


def test_a_full_preflight_passes_without_waking_sending_or_stopping(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    result = guard.preflight(preflight_options(rig), rig.deps)
    assert not hasattr(result, "envelope") and not hasattr(result, "ledger")
    assert result.containers["bench"] == "raven-isolated-bench-1" and result.warnings == []
    commands = [argv for argv, _stdin in rig.docker.calls]
    assert not any("raven-isolated-api-raven-isolated-gateway-1" in argv for argv in commands), "preflight woke Modal"
    assert not any(argv[-1] in {"ask", "status"} for argv in commands)
    assert not any(call[:2] == ("app", "stop") for call in rig.modal.calls)
    assert rig.check.calls == 1 and rig.stream.sent == [] and len(rig.stream.connections) == 1
    assert rig.world.asked_stdin == [] and rig.calls.units == {"answer": 0, "auxiliary": 0, "embedding": 0, "rerank": 0}


@pytest.mark.parametrize("case", ["group_readable", "wrong_purposes", "extra_purpose", "symlink", "missing", "garbage"])
def test_a_non_private_or_wrong_purpose_keyring_is_refused(tmp_path: Path, case: str) -> None:
    rig = build_rig(tmp_path)
    target = rig.keyrings / "bridge-outbound.json"
    secret = json.loads(target.read_text(encoding="utf-8"))[0]["secret"]
    if case == "group_readable":
        os.chmod(target, 0o640)
    elif case == "wrong_purposes":
        write_keyring(target, ("jobs",))
    elif case == "extra_purpose":
        write_keyring(target, ("jobs", "chat-metadata", "admin"))
    elif case == "symlink":
        real = rig.keyrings / "real.json"
        target.rename(real)
        os.symlink(real, target)
    elif case == "missing":
        target.unlink()
    elif case == "garbage":
        target.write_text("[{\"secret\": \"" + secret + "\"}]", encoding="utf-8")
    refusal = _refusal(rig)
    assert refusal.code == "keyring_unavailable"
    assert secret not in str(refusal) and secret not in repr(refusal)
    assert rig.docker.calls == []


def test_the_stream_keyring_must_hold_only_the_relay_purpose(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    write_keyring(rig.keyrings / "bridge-stream.json", ("stream-relay", "jobs"))
    assert _refusal(rig).code == "keyring_unavailable"


@pytest.mark.parametrize(("services", "bench", "code"), [
    ({"raven-isolated-api": "api-1\trunning"}, "running", "stack_not_running"),
    ({"raven-isolated-api": "api-1\texited", "rag-chat-native-dispatcher": "d\trunning",
      "raven-isolated-gateway": "g\trunning"}, "running", "stack_not_running"),
    (None, "exited", "stack_not_running"),
])
def test_a_stack_that_is_not_running_is_refused(tmp_path: Path, services, bench, code) -> None:
    rig = build_rig(tmp_path, docker_options={"services": services, "bench_status": bench})
    assert _refusal(rig).code == code
    assert rig.verified == [] and rig.check.calls == 0


def test_an_api_that_is_not_ready_is_refused(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    rig.deps.http_transport = httpx.MockTransport(lambda request: httpx.Response(503, json={"status": "not_ready"}))
    assert _refusal(rig).code == "api_not_ready"


def _proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://10.255.255.1:3128")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


def test_the_readiness_probe_never_goes_through_an_environment_proxy(tmp_path: Path, monkeypatch) -> None:
    """With the real (``None``) transport, ``trust_env`` would route 127.0.0.1 through HTTP_PROXY."""

    _proxy_environment(monkeypatch)
    chosen: list = []

    class _Recording(httpx.Client):
        def get(self, url, **_kwargs):
            chosen.append((self._transport_for_url(httpx.URL(url)), self._transport, self.trust_env))
            return httpx.Response(200)

    # Control: an ordinary client in this environment really would pick the proxy.
    control = httpx.Client()
    assert control._transport_for_url(httpx.URL(f"{guard.API_BASE_URL}/v1/health/chat/ready")) is not control._transport
    control.close()
    monkeypatch.setattr(httpx, "Client", _Recording)
    rig = build_rig(tmp_path)
    rig.deps.http_transport = None
    guard.api_ready(rig.deps)
    assert len(chosen) == 1
    transport, default, trust_env = chosen[0]
    assert transport is default and trust_env is False


def test_a_bench_without_the_fixture_is_refused(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, docker_options={"bench_check": {"student_ok": True, "parent_channel_ok": True,
                                                               "selection_courses": 0}})
    assert _refusal(rig).code == "bench_fixture_missing"
    rig = build_rig(tmp_path / "extra", docker_options={"bench_check": {"student_ok": True, "parent_channel_ok": True,
                                                                         "selection_courses": 1, "text": "x"}})
    assert _refusal(rig).code == "bench_fixture_missing"


def test_an_unavailable_stream_is_refused(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, stream=FakeStreamServer(fail_connect=OSError("closed 1008")))
    assert _refusal(rig).code == "stream_unavailable"
    assert rig.check.calls == 0


@pytest.mark.parametrize(("exit_code", "code"), [(1, "modal_stray_runtime"), (2, "modal_cannot_look"),
                                                 (127, "modal_cannot_look")])
def test_modal_check_exit_one_and_two_both_refuse(tmp_path: Path, exit_code: int, code: str) -> None:
    rig = build_rig(tmp_path, check_exits=(exit_code,))
    refusal = _refusal(rig)
    assert refusal.code == code
    if exit_code == 2:
        assert "not an all-clear" in str(refusal)
    assert rig.modal.calls == [], "the deployment listing is consulted only after the watch is clean"


def test_an_undeployed_live_app_is_refused_and_the_tool_never_deploys(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, modal=FakeModal(deployed=False))
    refusal = _refusal(rig)
    assert refusal.code == "live_app_not_deployed"
    assert "python -m scr.gpu_modal.prepare2 run --yes" in str(refusal)
    sources = {guard.probe_source(module) for module in (guard.bench_probe, guard.gateway_probe)}
    issued = [part for call in rig.modal.calls for part in call] + [
        part for part in rig.docker.argv_strings() if part not in sources
    ]
    for word in ("deploy", "run", "prepare2", "serve", "stop"):
        assert not any(word in part for part in issued), word
    assert rig.modal.calls == [("app", "list", "--json"), ("container", "list", "--json")]


def test_an_api_image_older_than_head_is_a_warning_not_a_refusal(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    rig.deps.git = lambda argv: guard.CommandResult(0, "2026-10-12T12:00:00+03:00\n" if argv[0] == "log" else "")
    result = guard.preflight(preflight_options(rig), rig.deps)
    assert result.warnings == ["api_image_older_than_head"]
    rig.deps.git = lambda argv: guard.CommandResult(128, "")
    assert guard.preflight(preflight_options(rig), rig.deps).warnings == ["api_image_age_unknown"]


def test_planned_paid_calls_counts_one_title_per_conversation_and_a_summary_per_question_at_worst() -> None:
    assert guard.planned_paid_calls(SMOKE) == {
        "answer": {"expected": 5, "worst": 5},
        "auxiliary": {"expected": 1, "worst": 6},
        # One transient query-embedding retry per conversation is planned with the wake ...
        "embedding": {"expected": 5, "worst": 6},
        "rerank": {"expected": 5, "worst": 5},
    }
    # ... and one per question without it (every question may meet a cold app).
    assert guard.planned_paid_calls(SMOKE, prewake=False)["embedding"] == {"expected": 5, "worst": 10}
    two = SMOKE.model_copy(update={"conversations": [
        SMOKE.conversations[0].model_copy(update={"questions": SMOKE.conversations[0].questions[:2]}),
        SMOKE.conversations[0].model_copy(update={"id": "c2", "questions": SMOKE.conversations[0].questions[3:]}),
    ]})
    assert guard.planned_paid_calls(two)["auxiliary"] == {"expected": 2, "worst": 6}
    assert guard.planned_paid_calls(two)["embedding"] == {"expected": 4, "worst": 6}
    assert not hasattr(guard, "minimum_envelope") and not hasattr(guard, "plan_refusals")


def test_the_refusal_vocabulary_is_closed() -> None:
    with pytest.raises(ValueError):
        guard.PreflightRefused("anything_else")
    assert guard.TOOL_REFUSAL_CODES <= guard.REFUSAL_CODES
    assert not any("ledger" in code or "envelope" in code or "budget" in code for code in guard.REFUSAL_CODES)
    assert FakeCheckTool(0)().no_stray


def test_the_default_runners_use_fixed_argv_lists_without_a_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class _Completed:
        def __init__(self, returncode: int, stdout: str) -> None:
            self.returncode, self.stdout = returncode, stdout

    def _record(argv, **kwargs):
        calls.append((list(argv), kwargs))
        if argv[0] == "docker" and argv[1] == "inspect":
            raise subprocess.TimeoutExpired(argv, 1)
        if argv[-1] == "tools/check_modal_runtime_cost.py":
            return _Completed(0, "...\nverdict: no stray runtime found\nlimits: ...")
        return _Completed(0, "out")

    monkeypatch.setattr(subprocess, "run", _record)
    assert guard._docker_runner(["ps", "-a"], None, 5) == guard.CommandResult(0, "out")
    guard._docker_runner(["logs", "--since", "x", "c"], None, 5)
    guard._docker_runner(["exec", "-i", "c", "python", "-c", "src", "ask"], '{"question": "q"}', 5)
    assert guard._docker_runner(["inspect", "x"], None, 5) == guard.CommandResult(124, "")
    verdict = guard._check_tool()
    assert verdict == guard.CheckToolResult(0, True)
    (ps, ps_kwargs), (logs, logs_kwargs), (exec_argv, exec_kwargs), _inspect, (check, check_kwargs) = calls
    assert ps == ["docker", "ps", "-a"] and ps_kwargs["input"] == "" and ps_kwargs["stderr"] == subprocess.PIPE
    assert logs_kwargs["stderr"] == subprocess.STDOUT
    assert exec_kwargs["input"] == '{"question": "q"}' and "q" not in " ".join(exec_argv[:-2])
    assert check[1:] == ["tools/check_modal_runtime_cost.py"] and check_kwargs["cwd"] == guard.REPO_ROOT
    assert all("shell" not in kwargs for _argv, kwargs in calls)
    deps = guard.default_deps()
    assert deps.http_transport is None and deps.install_signal_handlers is True


def test_a_stopped_live_app_is_not_deployed(tmp_path: Path) -> None:
    """A previous teardown's ``modal app stop`` leaves the app listed, stopped: not live."""

    rig = build_rig(tmp_path, modal=FakeModal(app_state="stopped"))
    refusal = _refusal(rig)
    assert refusal.code == "live_app_not_deployed"
    assert not any(call[:2] == ("app", "stop") for call in rig.modal.calls)
