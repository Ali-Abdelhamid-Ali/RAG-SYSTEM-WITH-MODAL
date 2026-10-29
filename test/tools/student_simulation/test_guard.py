"""Every preflight gate, in order, refusing before anything can wake Modal or spend.

``subprocess.run`` is poisoned and so are httpx's *network* transports
(``HTTPTransport``/``AsyncHTTPTransport``): the only HTTP that can happen here is
the in-process ``MockTransport`` of the fake API.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from scr.model_cost_ledger import PaidCallRefused, approved_envelope
from test.tools.student_simulation._support import (
    ALLOCATION,
    BASE_TIME,
    FakeCheckTool,
    FakeModal,
    FakeStreamServer,
    build_rig,
    envelope_document,
    preflight_options,
    write_envelope,
    write_keyring,
    write_question_file,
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
    assert result.envelope["allocation_id"] == ALLOCATION and result.digest == rig.ledger.digest
    assert result.containers["bench"] == "raven-isolated-bench-1" and result.warnings == []
    commands = [argv for argv, _stdin in rig.docker.calls]
    assert not any("raven-isolated-api-raven-isolated-gateway-1" in argv for argv in commands), "preflight woke Modal"
    assert not any(argv[-1] in {"ask", "status"} for argv in commands)
    assert not any(call[:2] == ("app", "stop") for call in rig.modal.calls)
    assert rig.check.calls == 1 and rig.stream.sent == [] and len(rig.stream.connections) == 1
    assert rig.world.asked_stdin == [] and rig.ledger.units == {"answer": 0, "auxiliary": 0, "embedding": 0, "rerank": 0}


def test_an_envelope_outside_the_serving_ledger_directory_is_refused(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    outside = tmp_path / "elsewhere" / "envelope.json"
    outside.parent.mkdir()
    outside.write_bytes(rig.envelope_path.read_bytes())
    os.chmod(outside, 0o600)
    link = rig.envelope_path.parent / "link.json"
    os.symlink(rig.envelope_path, link)
    escape = rig.envelope_path.parent / "escape.json"
    os.symlink(outside, escape)
    for candidate in (str(outside), "relative/envelope.json", str(link), str(escape), None,
                      str(rig.deps.repo_root / ".cache" / "serving-ledger")):
        assert _refusal(rig, envelope_path=candidate).code == "envelope_path_refused", candidate
    assert rig.docker.calls == [] and rig.modal.calls == []


@pytest.mark.parametrize("case", ["approval", "scope", "expired", "not_started", "mode_0644", "cap_above_declared"])
def test_each_envelope_refusal_is_reported_with_its_ledger_code(tmp_path: Path, case: str) -> None:
    rig = build_rig(tmp_path)
    document = envelope_document()
    mode = 0o600
    if case == "approval":
        document["approval"] = "not-approved"
    elif case == "scope":
        document["scope"] = "who-raven-four-questions-20261004"
    elif case == "expired":
        document.update(starts_at=(BASE_TIME - timedelta(hours=3)).isoformat(),
                        expires_at=(BASE_TIME - timedelta(minutes=1)).isoformat())
    elif case == "not_started":
        document["starts_at"] = (BASE_TIME + timedelta(minutes=10)).isoformat()
    elif case == "mode_0644":
        mode = 0o644
    elif case == "cap_above_declared":
        document["max_estimated_micro_usd"] = 8_750_001
    path = write_envelope(rig.deps.repo_root, document, mode=mode)
    with pytest.raises(PaidCallRefused) as oracle:
        approved_envelope(path, now=rig.clock.utcnow())
    refusal = _refusal(rig, envelope_path=str(path))
    assert refusal.code == oracle.value.code
    assert refusal.code in {"ledger_envelope_invalid", "ledger_expired", "ledger_inactive"}
    assert rig.docker.calls == []


def test_preflight_never_creates_a_lock_or_state_file_on_the_host(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    guard.preflight(preflight_options(rig), rig.deps)
    assert sorted(path.name for path in rig.envelope_path.parent.iterdir()) == ["envelope.json"]


@pytest.mark.parametrize("confirmation", [None, "", ALLOCATION + " ", ALLOCATION.upper(), ALLOCATION[:-1], "other"])
def test_the_allocation_must_be_confirmed_exactly(tmp_path: Path, confirmation: str | None) -> None:
    rig = build_rig(tmp_path)
    assert _refusal(rig, confirm_allocation=confirmation).code == "allocation_not_confirmed"
    assert rig.docker.calls == []


def test_a_window_shorter_than_the_planned_run_is_refused(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, envelope=envelope_document(expires=timedelta(minutes=100)))
    # Each question costs its timeout PLUS every bounded call outside the
    # status loop: ledger snapshot, one overrunning poll, seven HTTP calls,
    # the final bench status, quiescence and its last snapshot, the log read.
    assert guard.PER_QUESTION_OVERHEAD_SECONDS == 60 + 30 + 7 * 30 + 60 + 90 + 60 + 60 == 570
    assert guard.question_budget_seconds(600) == 1170
    # 480 s wake + 5 x 1170 s questions + 1 x 60 s history + 300 s teardown = 6690 s > 6000 s left.
    refusal = _refusal(rig)
    assert refusal.code == "envelope_window_too_short" and "needs 6690s" in str(refusal)
    # The bare timeouts alone (480 + 5 x 600 + 300 = 3780 s) would have let this window pass.
    assert 480 + 5 * 600 + 300 < 6000
    # Shorter timeouts fit the same window (300 + 5 x 970 + 60 + 300 = 5510 s), and preflight then passes.
    guard.preflight(preflight_options(rig, question_timeout=400, wake_timeout=300), rig.deps)


def test_insufficient_budget_is_refused_and_worst_case_only_warns(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    rig.ledger.spend("answer")  # 4 answers left for 5 questions
    assert _refusal(rig).code == "budget_insufficient"
    assert not any(argv[-1] == "check" for argv, _stdin in rig.docker.calls), "bench reached after a budget refusal"

    rig = build_rig(tmp_path / "second")
    rig.ledger.spend("auxiliary", 2)  # expected still fits; the worst case (6 auxiliary) does not
    result = guard.preflight(preflight_options(rig), rig.deps)
    assert result.warnings == ["worst_case_exceeds_remaining_budget"]

    envelope = envelope_document(cap=5_399_999, limits={"answer": 5, "auxiliary": 6, "embedding": 5, "rerank": 5})
    planned = guard.planned_paid_calls(SMOKE)
    with pytest.raises(guard.PreflightRefused) as caught:
        guard.check_budget(envelope, {"units_by_category": {}, "committed_micro_usd": 0}, planned)
    assert caught.value.code == "budget_insufficient"
    assert guard.check_budget(envelope_document(), {"units_by_category": {}, "committed_micro_usd": 0}, planned) == []


@pytest.mark.parametrize("role", ["api", "dispatcher"])
def test_a_stack_spending_another_envelope_is_refused(tmp_path: Path, role: str) -> None:
    rig = build_rig(tmp_path)
    setattr(rig.ledger, f"{role}_digest", "0" * 64)
    refusal = _refusal(rig)
    assert refusal.code == "stack_ledger_mismatch" and role in str(refusal)
    rig = build_rig(tmp_path / "unconfigured")
    rig.ledger.refuse_code = "ledger_not_configured"
    refusal = _refusal(rig)
    assert refusal.code == "stack_ledger_mismatch" and "ledger_not_configured" in str(refusal)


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
    sources = {guard.probe_source(module) for module in (guard.bench_probe, guard.ledger_probe, guard.gateway_probe)}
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
    envelope = guard.minimum_envelope(guard.planned_paid_calls(SMOKE))
    assert envelope["limits"] == {"answer": 5, "auxiliary": 6, "embedding": 6, "rerank": 5}
    assert (envelope["expected_micro_usd"], envelope["max_estimated_micro_usd"]) == (5_400_000, 8_750_000)


def test_the_refusal_vocabulary_is_closed() -> None:
    with pytest.raises(ValueError):
        guard.PreflightRefused("anything_else")
    assert guard.TOOL_REFUSAL_CODES <= guard.REFUSAL_CODES
    assert {"ledger_expired", "ledger_inactive", "ledger_envelope_invalid"} <= guard.REFUSAL_CODES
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


def test_preflight_refuses_a_file_no_envelope_can_admit_before_any_side_effect(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    six = write_question_file(tmp_path / "six.json", questions=6)
    refusal = _refusal(rig, questions_path=six)
    assert refusal.code == "plan_exceeds_ledger_cap"
    _nothing_happened(rig)


def test_the_window_gate_at_default_timeouts_admits_every_plan_the_money_cap_admits() -> None:
    """The money cap binds first (5 questions, one conversation); the 4 h window binds at 12."""

    four_hours = {"expires_at": (BASE_TIME + timedelta(seconds=guard.MAX_LEDGER_WINDOW_SECONDS)).isoformat()}
    defaults = {"question_timeout": guard.DEFAULT_QUESTION_TIMEOUT_SECONDS,
                "wake_timeout": guard.DEFAULT_WAKE_TIMEOUT_SECONDS}
    assert guard.plan_refusals(SMOKE) == []
    guard.check_window(four_hours, now=BASE_TIME, questions=SMOKE.question_count,
                       conversations=len(SMOKE.conversations), **defaults)
    guard.check_window(four_hours, now=BASE_TIME, questions=11, conversations=1, **defaults)
    assert guard.run_seconds_needed(questions=11, conversations=1, **defaults) == 13_710
    with pytest.raises(guard.PreflightRefused) as caught:
        guard.check_window(four_hours, now=BASE_TIME, questions=12, conversations=1, **defaults)
    assert caught.value.code == "envelope_window_too_short"


def test_a_stopped_live_app_is_not_deployed(tmp_path: Path) -> None:
    """A previous teardown's ``modal app stop`` leaves the app listed, stopped: not live."""

    rig = build_rig(tmp_path, modal=FakeModal(app_state="stopped"))
    refusal = _refusal(rig)
    assert refusal.code == "live_app_not_deployed"
    assert not any(call[:2] == ("app", "stop") for call in rig.modal.calls)
