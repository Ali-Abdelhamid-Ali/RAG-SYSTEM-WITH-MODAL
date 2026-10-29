"""A full simulated run on fakes: signed routes, stdin-only questions, unconditional teardown.

A separate file (CLAUDE.md §5.5): every API call here goes through an
``httpx.MockTransport`` that verifies the RFC 9421 signature with the real
verifier, so ``httpx.Client.send`` cannot be poisoned.  The real network
transports and ``subprocess.run`` are.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from scr.integrations.raven_metadata_service import _public_job_state
from scr.integrations.raven_persistence import RavenPersistenceAdapter, RavenPersistenceSettings
from test.tools.student_simulation._support import (
    ANSWER_MARKER,
    DISPATCHER_CONTAINER,
    OWNER,
    PARENT,
    SECOND_TITLE_MARKER,
    SMOKE_TEXTS,
    TITLE_MARKER,
    FakeModal,
    FakeStreamServer,
    WorldStream,
    build_rig,
    preflight_options,
)
from tools.check_modal_runtime_cost import CommandResult
from tools.student_simulation import guard
from tools.student_simulation.driver import (
    API_BASE_URL,
    BotReply,
    _record_reply_text,
    OUTSTANDING_SETTLE_SECONDS,
    TERMINAL_JOB_STATES,
    WAKE_POLL_SECONDS,
    RunOptions,
    SignedApi,
    chat_id_for_thread,
    expected_reply_name,
    run_simulation,
)
from tools.student_simulation.questions import question_fragments
from tools.student_simulation.reports import QuestionObservation, title_digest

STOP = ("app", "stop", "rag-query-path-inference", "--yes")


@pytest.fixture(autouse=True)
def _no_network_and_no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the driver tests must not start a process or reach a real network")

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbidden)


def _run(rig, **options) -> int:
    return run_simulation(RunOptions(preflight=preflight_options(rig), **options), rig.deps)


def _report_dir(rig) -> Path:
    # ``.run.lock`` (the exclusive run lock) lives beside the run directories.
    runs = [path for path in (rig.deps.repo_root / ".cache" / "student-simulation").iterdir()
            if not path.name.startswith(".")]
    assert len(runs) == 1
    return runs[0]


def _reports(rig) -> dict[str, dict]:
    return {path.name: json.loads(path.read_text(encoding="utf-8")) for path in _report_dir(rig).iterdir()}


def test_a_full_simulated_run_signs_each_route_with_its_purpose(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    assert rig.verified, "no signed request reached the API"
    threads = {job.thread for job in rig.world.jobs.values()}
    assert len(threads) == 1 and len(rig.world.jobs) == 5
    for method, path, purpose, owner, channel in rig.verified:
        expected = "jobs" if path.startswith("/v1/raven/jobs") else "chat-metadata"
        assert purpose == expected, (method, path)
        assert owner == OWNER and channel in threads
    routes = {(method, path.split("/")[1] + "/" + path.split("/")[2]) for method, path, *_ in rig.verified}
    assert ("POST", "v1/raven") in routes and ("PATCH", "v1/chats") in routes and ("DELETE", "v1/chats") in routes
    paths = [path for _method, path, *_ in rig.verified]
    for suffix in ("/v1/raven/jobs/status", "/v1/raven/jobs/terminal/reply", "/v1/raven/jobs/citations/reply",
                   "/v1/raven/jobs/relevance/reply", "/events", "/feedback", "/memory/facts", "/messages"):
        assert any(path.endswith(suffix) for path in paths), suffix
    stdout = rig.stdout.getvalue()
    assert "verdict PASS exit=0" in stdout and "q1-ar-glaucoma delivered" in stdout
    assert {event["event_type"] for event in rig.world.events} == {"open", "close"}


def test_the_chat_id_is_the_apis_own_derivation() -> None:
    adapter = RavenPersistenceAdapter(settings=RavenPersistenceSettings(site="raven.localhost"))
    for thread in ("dog00d6t6i", "src0000001", "x"):
        assert chat_id_for_thread(thread) == str(adapter.chat_id_for_channel(thread))


def test_the_question_text_reaches_the_bench_only_on_stdin(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    for argv, _stdin in rig.docker.calls:
        for part in argv:
            for text in SMOKE_TEXTS:
                assert text not in part
    asked = [json.loads(stdin)["question"] for stdin in rig.world.asked_stdin]
    assert asked == list(SMOKE_TEXTS)
    ask_calls = [stdin for argv, stdin in rig.docker.calls if argv[-1] == "ask"]
    assert len(ask_calls) == 5 and all(stdin for stdin in ask_calls)
    # Nothing that left the harness for the API or the relay carries the question:
    # not a URL, not a body, not a header.
    fragments = question_fragments(SMOKE_TEXTS)
    assert len(rig.requests) > 20, "the request capture saw nothing"
    for _method, url, headers, body in rig.requests:
        decoded = body.decode("utf-8")
        for text in SMOKE_TEXTS:
            assert text not in url and text not in decoded
            assert all(text not in value for value in headers.values())
        for fragment in fragments:
            assert fragment not in url.lower() and fragment not in decoded.lower(), fragment
    assert rig.stream.sent, "the relay capture saw nothing"
    for message in rig.stream.sent:
        for fragment in fragments:
            assert fragment not in message.lower()


@pytest.mark.parametrize("failure", ["bench_status", "job_status", "feedback", "memory", "stream", "interrupt"])
def test_teardown_stops_the_live_app_by_name_even_when_a_stage_raises(tmp_path: Path, failure: str) -> None:
    rig = build_rig(tmp_path)
    if failure == "stream":
        rig.stream = WorldStream(rig.world, fail=RuntimeError("relay exploded " + ANSWER_MARKER))
        rig.deps.stream_connector = rig.stream.connector
    elif failure == "bench_status":
        rig.world.raise_on = "status"
    elif failure == "interrupt":
        rig.world.raise_on = "interrupt"
    else:
        rig.world.raise_on = failure
    code = _run(rig)
    assert [call for call in rig.modal.calls if call[:2] == ("app", "stop")] == [STOP]
    assert code == 3
    assert rig.check.calls == 2, "the runtime watch must run again after the stop"
    manifest = _reports(rig)["run-manifest.json"]
    assert manifest["teardown"]["confirmed"] is True and manifest["exit_code"] == 3
    assert ANSWER_MARKER not in rig.stdout.getvalue()


def test_containers_that_never_reach_zero_exit_four(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, modal=FakeModal(containers_never_zero=True))
    assert _run(rig) == 4
    assert "verdict TEARDOWN_UNCONFIRMED exit=4" in rig.stdout.getvalue()
    assert _reports(rig)["run-manifest.json"]["teardown"]["zero_containers_at"] is None


def test_a_failed_stop_exits_four_and_prints_the_manual_command(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, modal=FakeModal(stop_exit=1))
    assert _run(rig) == 4
    assert ("modal app stop FAILED; stop it by hand now: .venv/bin/modal app stop rag-query-path-inference --yes"
            in rig.stdout.getvalue())


def test_check_tool_exit_two_is_not_ok_and_exits_four(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, check_exits=(0, 2))
    assert _run(rig) == 4
    output = rig.stdout.getvalue()
    assert "exit 2 is not an all-clear: a container may be billing now" in output
    teardown = _reports(rig)["run-manifest.json"]["teardown"]
    assert teardown["check_tool_exit"] == 2 and teardown["confirmed"] is False


def test_check_tool_exit_one_exits_four(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, check_exits=(0, 1))
    assert _run(rig) == 4


def test_memory_facts_created_by_the_run_are_deleted_in_teardown(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    assert len(rig.world.deleted_facts) == 1 and rig.world.facts == {}
    quality = _reports(rig)["quality-report.json"]
    assert quality["questions"][0]["memory_fact_id"] == rig.world.deleted_facts[0]
    assert quality["questions"][0]["memory_status"] == "listed"
    assert _reports(rig)["run-manifest.json"]["teardown"]["memory_cleanup"] == "ok"


def test_feedback_is_sent_with_the_configured_value_and_reason(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    jobs = list(rig.world.jobs.values())
    assert [payload for _path, payload in rig.world.feedback] == [
        {"feedback": "like", "reason_code": "helpful"}, {"feedback": "dislike", "reason_code": "incomplete"},
    ]
    chat = chat_id_for_thread(jobs[0].thread)
    assert [path for path, _payload in rig.world.feedback] == [
        f"/v1/chats/{chat}/messages/{jobs[0].reply}/feedback", f"/v1/chats/{chat}/messages/{jobs[2].reply}/feedback",
    ]


def test_no_output_contains_question_or_answer_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    captured = capsys.readouterr()
    outputs = [captured.out, captured.err, rig.stdout.getvalue()]
    outputs += [path.read_text(encoding="utf-8") for path in _report_dir(rig).iterdir()]
    assert len(outputs) == 7
    for output in outputs:
        for forbidden in (ANSWER_MARKER, TITLE_MARKER, SECOND_TITLE_MARKER, "MARKER", *SMOKE_TEXTS):
            assert forbidden not in output
        assert not any("؀" <= character <= "ۿ" for character in output)


def test_a_bench_status_with_extra_keys_is_refused_without_printing_them(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"extra_status_key": True})
    assert _run(rig) == 3
    output = rig.stdout.getvalue()
    assert "bench_output_invalid" in output and ANSWER_MARKER not in output
    for path in _report_dir(rig).iterdir():
        assert ANSWER_MARKER not in path.read_text(encoding="utf-8")
    assert [call for call in rig.modal.calls if call[:2] == ("app", "stop")] == [STOP]


def test_per_question_cost_is_the_ledger_delta_after_quiescence(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    receipt = _reports(rig)["cost-receipt.json"]
    first, second = receipt["per_question"][:2]
    # The title lands one ledger read after the first delivery; quiescence waits for it.
    assert first["delta_units_by_category"] == {"answer": 1, "auxiliary": 1, "embedding": 1, "rerank": 1}
    assert first["delta_micro_usd"] == 1_600_000
    assert second["delta_units_by_category"]["auxiliary"] == 0 and second["delta_micro_usd"] == 950_000
    assert receipt["run_total"]["delta_micro_usd"] == 5_400_000 == rig.ledger.committed
    assert receipt["remaining_micro_usd"] == 8_750_000 - 5_400_000
    assert receipt["allocation_id"] == rig.ledger.envelope["allocation_id"]
    assert "q1-ar-glaucoma delivered" in rig.stdout.getvalue() and "cost=$1.60" in rig.stdout.getvalue()


def test_no_prewake_sends_no_gateway_probe_before_the_first_question(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig, prewake=False) == 0
    assert not any("raven-isolated-api-raven-isolated-gateway-1" in argv for argv, _ in rig.docker.calls)
    reports = _reports(rig)
    assert reports["latency-report.json"]["prewake"] is False
    assert reports["latency-report.json"]["cold_start_seconds"] is None
    assert {"name": "wake", "status": "skipped", "code": None} in reports["run-manifest.json"]["stages"]


def test_prewake_polls_the_gateway_until_ready_and_records_the_cold_start(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    gateway_calls = [argv for argv, _ in rig.docker.calls if "raven-isolated-api-raven-isolated-gateway-1" in argv]
    first_ask = next(index for index, (argv, _) in enumerate(rig.docker.calls) if argv[-1] == "ask")
    last_probe = max(index for index, (argv, _) in enumerate(rig.docker.calls)
                     if "raven-isolated-api-raven-isolated-gateway-1" in argv)
    assert len(gateway_calls) == 3 and last_probe < first_ask
    assert _reports(rig)["latency-report.json"]["cold_start_seconds"] == 30.0


def test_an_open_gateway_circuit_fails_the_wake_fast_and_still_tears_down(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    original = rig.deps.docker
    probes: list = []

    def _circuit_open(argv, stdin, timeout):
        if "raven-isolated-api-raven-isolated-gateway-1" in argv:
            probes.append(argv)
            # Exactly the shape ``gateway_probe.reduce_readiness`` prints (``verified`` always present).
            pools = {"chat": {"upstream": "circuit_open", "circuit": "open"}}
            return CommandResult(0, json.dumps({"status_code": 503, "verified": True, "pools": pools}) + "\n")
        return original(argv, stdin, timeout)

    rig.deps.docker = _circuit_open
    assert _run(rig) == 3
    assert rig.world.asked_stdin == [], "no question may be sent after a failed wake"
    assert {"name": "wake", "status": "failed", "code": "gateway_circuit_open"} in _reports(rig)["run-manifest.json"]["stages"]
    assert len(probes) == 1, "an open circuit fails the wake at once, not at the wake timeout"
    assert [call for call in rig.modal.calls if call[:2] == ("app", "stop")] == [STOP]


def test_a_gateway_that_never_becomes_ready_fails_the_wake_at_the_timeout(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, docker_options={"gateway_states": [503]})
    assert _run(rig) == 3
    assert rig.world.asked_stdin == []
    manifest = _reports(rig)["run-manifest.json"]
    assert {"name": "wake", "status": "failed", "code": "wake_timeout"} in manifest["stages"]
    probes = [argv for argv, _ in rig.docker.calls if "raven-isolated-api-raven-isolated-gateway-1" in argv]
    # One probe at t=0 and one every WAKE_POLL_SECONDS until the elapsed time reaches the timeout.
    assert len(probes) == guard.DEFAULT_WAKE_TIMEOUT_SECONDS // WAKE_POLL_SECONDS + 1 == 33
    assert _stops(rig) == [STOP]


def test_expectations_are_report_only_unless_strict_quality(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    quality = _reports(rig)["quality-report.json"]
    # The fake answer cites [S1][S2] although the smoke q5 expects none: report-only by default.
    assert quality["questions"][4]["expectations"]["max_cited_labels"] == "fail"
    strict = build_rig(tmp_path / "strict")
    assert run_simulation(RunOptions(preflight=preflight_options(strict), strict_quality=True), strict.deps) == 3


def test_a_refused_preflight_touches_nothing_and_exits_two(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, environ={})
    assert _run(rig) == 2
    assert rig.docker.calls == [] and rig.modal.calls == [] and rig.check.calls == 0
    assert not (rig.deps.repo_root / ".cache" / "student-simulation").exists()


def test_sigterm_raises_into_the_run_and_still_tears_down(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    rig.deps.install_signal_handlers = True
    rig.world.raise_on = "sigterm"
    before = signal.getsignal(signal.SIGTERM)
    assert _run(rig) == 3
    assert signal.getsignal(signal.SIGTERM) is before, "the previous SIGTERM handler must be restored"
    assert [call for call in rig.modal.calls if call[:2] == ("app", "stop")] == [STOP]
    assert {"name": "scenario", "status": "failed", "code": "interrupted"} in _reports(rig)["run-manifest.json"]["stages"]


# ---------------------------------------------------------------------------
# Teardown: Modal first, every step guarded, signals masked
# ---------------------------------------------------------------------------


def _stops(rig) -> list:
    return [call for call in rig.modal.calls if call[:2] == ("app", "stop")]


def _stage(manifest: dict, name: str) -> list[dict]:
    return [item for item in manifest["stages"] if item["name"] == name]


def _question_codes(rig, index: int) -> list[str | None]:
    row = _reports(rig)["quality-report.json"]["questions"][index]
    return [item["code"] for item in row["stages"] if item["status"] == "failed"]


@pytest.mark.parametrize("failure", ["delete_interrupt", "close_interrupt", "facts_null", "zero_container_sleep"])
def test_a_teardown_step_that_raises_cannot_skip_the_stop_or_the_check(tmp_path: Path, failure: str) -> None:
    """A second Ctrl-C (or a malformed answer) inside the teardown still ends in stop + zero + check."""

    rig = build_rig(tmp_path, modal=FakeModal(containers_linger_polls=1 if failure == "zero_container_sleep" else 0))
    stopped_before_cleanup: list[bool] = []
    original_api = rig.world.api

    def api(method, path, payload, query):
        if method == "DELETE" or (path.endswith("/events") and payload["event_type"] == "close"):
            stopped_before_cleanup.append(rig.modal.stopped and rig.check.calls == 2)
        return original_api(method, path, payload, query)

    rig.world.api = api
    if failure == "facts_null":
        rig.world.memory_listing = "null"
    elif failure == "zero_container_sleep":
        original_sleep = rig.deps.sleep

        def sleep(seconds: float) -> None:
            if rig.modal.stopped:
                raise KeyboardInterrupt
            original_sleep(seconds)

        rig.deps.sleep = sleep
    else:
        rig.world.raise_on = failure
    code = _run(rig)
    assert _stops(rig) == [STOP]
    assert rig.check.calls == 2, "the runtime watch must run again after the stop"
    manifest = _reports(rig)["run-manifest.json"]
    assert manifest["exit_code"] == code
    output = rig.stdout.getvalue()
    if failure == "zero_container_sleep":
        assert code == 4 and manifest["teardown"]["zero_containers_at"] is None
        assert {"name": "zero_containers", "status": "failed", "code": "interrupted"} in manifest["stages"]
        assert "teardown NOT confirmed; check and stop it by hand now: .venv/bin/modal app stop" in output
        assert "verdict TEARDOWN_UNCONFIRMED exit=4" in output
    else:
        assert code == 3 and manifest["teardown"]["confirmed"] is True
        assert stopped_before_cleanup and all(stopped_before_cleanup), "Modal must be stopped and checked first"
    if failure == "delete_interrupt":
        assert manifest["teardown"]["memory_cleanup"] == "failed" and manifest["teardown"]["interrupted"] is True
        assert {"name": "memory_cleanup", "status": "failed", "code": "interrupted"} in manifest["stages"]
        assert manifest["teardown"]["close_events"] == 1, "a failed clean-up must not skip the close events"
    if failure == "close_interrupt":
        assert {"name": "close_events", "status": "failed", "code": "interrupted"} in manifest["stages"]
        assert _stage(manifest, "ledger_final") == [{"name": "ledger_final", "status": "ok", "code": None}]
    if failure == "facts_null":
        assert manifest["teardown"]["memory_cleanup"] == "failed"
        assert _reports(rig)["quality-report.json"]["questions"][0]["memory_status"] == "not_listed"


def test_sigint_and_sigterm_are_ignored_during_the_teardown_and_restored_after(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    rig.deps.install_signal_handlers = True
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    seen: list = []
    original = rig.deps.modal_runner

    def modal_runner(args):
        if tuple(args)[:2] == ("app", "stop"):
            seen.append((signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)))
            # A real second Ctrl-C and SIGTERM arrive while the stop is running.
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGTERM)
        return original(args)

    rig.deps.modal_runner = modal_runner
    assert _run(rig) == 0
    assert seen == [(signal.SIG_IGN, signal.SIG_IGN)]
    assert _stops(rig) == [STOP] and rig.check.calls == 2
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


# ---------------------------------------------------------------------------
# The wake: verified, and only a cold app has a cold start
# ---------------------------------------------------------------------------


def test_an_unverified_200_is_not_a_wake(tmp_path: Path) -> None:
    """The gateway answers 200 ``unverified`` from breaker state when probing is not permitted."""

    rig = build_rig(tmp_path)
    rig.docker.ready_verified = False
    rig.docker.ready_upstream = "unverified"
    assert _run(rig) == 3
    assert rig.world.asked_stdin == [], "no question may be sent on an unverified wake"
    manifest = _reports(rig)["run-manifest.json"]
    assert {"name": "wake", "status": "failed", "code": "wake_unverified"} in manifest["stages"]
    assert _reports(rig)["latency-report.json"]["cold_start_seconds"] is None
    assert _stops(rig) == [STOP]


def test_a_verified_200_with_a_pool_not_ready_is_not_a_wake(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    rig.docker.ready_upstream = "unverified"
    assert _run(rig) == 3
    assert rig.world.asked_stdin == []
    assert {"name": "wake", "status": "failed", "code": "wake_unverified"} in _reports(rig)["run-manifest.json"]["stages"]


@pytest.mark.parametrize("prewake", [True, False])
def test_an_app_already_warm_reports_no_cold_start(tmp_path: Path, prewake: bool) -> None:
    rig = build_rig(tmp_path, modal=FakeModal(warm=True))
    assert _run(rig, prewake=prewake) == 0
    latency = _reports(rig)["latency-report.json"]
    assert latency["warm_at_start"] is True and latency["cold_start_seconds"] is None
    assert _reports(rig)["cost-receipt.json"]["modal_estimate"]["cold_start_seconds"] is None
    slo = {item["metric"]: item for item in latency["slo_informational"]}
    assert slo["cold_start"]["observed_ms"] is None and slo["cold_start"]["met"] is None


def test_a_cold_app_is_recorded_as_cold_at_start(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    latency = _reports(rig)["latency-report.json"]
    assert latency["warm_at_start"] is False and latency["cold_start_seconds"] == 30.0


# ---------------------------------------------------------------------------
# Proxies, the run lock and the envelope window
# ---------------------------------------------------------------------------


def test_a_proxy_in_the_environment_never_carries_signed_requests(tmp_path: Path, monkeypatch) -> None:
    """With the real (``None``) transport, ``trust_env`` would route 127.0.0.1 through HTTP_PROXY."""

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://10.255.255.1:3128")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    url = httpx.URL(f"{API_BASE_URL}/v1/raven/jobs/status")
    control = httpx.Client()
    assert control._transport_for_url(url) is not control._transport, "control: this environment selects the proxy"
    control.close()
    rig = build_rig(tmp_path)
    api = SignedApi(guard.load_keyring(rig.keyrings / "bridge-outbound.json", guard.KEYRINGS["bridge-outbound.json"]),
                    None)
    try:
        assert api._client.trust_env is False
        assert api._client._transport_for_url(url) is api._client._transport
    finally:
        api.close()


def test_a_second_run_is_refused_while_the_lock_is_held(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    base = rig.deps.repo_root / ".cache" / "student-simulation"
    base.mkdir(parents=True, mode=0o700)
    os.chmod(base, 0o700)
    holder = os.open(base / ".run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert _run(rig) == 2
        assert "REFUSED run_in_progress" in rig.stdout.getvalue()
        assert rig.docker.calls == [] and rig.modal.calls == [] and rig.check.calls == 0
    finally:
        os.close(holder)
    # Released by the holder: the run proceeds, and releases the lock itself afterwards.
    assert _run(rig) == 0
    assert oct((base / ".run.lock").stat().st_mode & 0o777) == "0o600"
    again = os.open(base / ".run.lock", os.O_RDWR)
    try:
        fcntl.flock(again, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(again)


def test_no_question_is_sent_that_could_outlive_the_envelope_window(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    original = rig.deps.utcnow

    def utcnow():
        # After the first send, only ten minutes of the three-hour window remain.
        return original() + (timedelta(hours=2, minutes=50) if rig.world.asked_stdin else timedelta(0))

    rig.deps.utcnow = utcnow
    assert _run(rig) == 3
    assert len(rig.world.asked_stdin) == 1
    for index in range(1, 5):
        assert _question_codes(rig, index) == ["window_exhausted"]
    assert _stops(rig) == [STOP]


# ---------------------------------------------------------------------------
# Job outcomes other than "delivered"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("terminal", ["failed", "cancelled", "uncertain"])
def test_a_job_that_is_not_delivered_fails_the_run_and_still_tears_down(tmp_path: Path, terminal: str) -> None:
    rig = build_rig(tmp_path, world_options={"terminal_status": terminal})
    code = run_simulation(RunOptions(preflight=preflight_options(rig, question_timeout=20)), rig.deps)
    assert code == 3
    assert "verdict STAGE_FAILED exit=3" in rig.stdout.getvalue()
    assert _stops(rig) == [STOP] and rig.check.calls == 2
    quality = _reports(rig)["quality-report.json"]["questions"]
    first = quality[0]
    if terminal == "failed":
        # The closed failure notice is this question's reply -- counted, never a PASS.
        assert first["job_status"] == "failed" and _question_codes(rig, 0) == ["job_failed"]
        assert first["reply_message_id"] == rig.world.jobs[next(iter(rig.world.jobs))].reply
        assert rig.world.feedback == [] and rig.world.deleted_facts == [], "no feedback or memory on a notice"
    elif terminal == "cancelled":
        assert first["job_status"] == "cancelled" and _question_codes(rig, 0) == ["job_cancelled"]
        assert first["reply_message_id"] is None
    else:
        assert first["job_status"] == "uncertain" and "job_uncertain" in _question_codes(rig, 0)
    assert len(rig.world.asked_stdin) == 5, "the conversation goes on in the same thread"


@pytest.mark.parametrize("handoff", ["failed", "refused"])
def test_a_failed_handoff_before_the_thread_skips_the_rest_of_the_conversation(tmp_path: Path, handoff: str) -> None:
    rig = build_rig(tmp_path, world_options={"handoff_by_ask": {1: handoff}})
    assert _run(rig) == 3
    # q2 is an in-sources question, not a follow-up: it is skipped because no thread exists.
    assert len(rig.world.asked_stdin) == 1
    assert _question_codes(rig, 0) == ["handoff"]
    for index in range(1, 5):
        assert _question_codes(rig, index) == ["skipped_no_thread"]
    assert _stops(rig) == [STOP]


def test_a_stage_failing_after_the_thread_appeared_does_not_orphan_the_conversation(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"feedback_response": (409, {"detail": "conflict"})})
    assert _run(rig) == 3
    assert "http_409" in _question_codes(rig, 0)
    asks = [json.loads(stdin) for stdin in rig.world.asked_stdin]
    assert len(asks) == 5
    thread = rig.world.jobs[next(iter(rig.world.jobs))].thread
    assert asks[0]["channel_id"] == PARENT and all(ask["channel_id"] == thread for ask in asks[1:])
    assert {job.thread for job in rig.world.jobs.values()} == {thread}


# ---------------------------------------------------------------------------
# Reply attribution
# ---------------------------------------------------------------------------


def test_the_reply_is_matched_by_its_deterministic_name_not_by_age(tmp_path: Path) -> None:
    """A late reply to an earlier question in the same thread is never this question's reply."""

    rig = build_rig(tmp_path, stream=None)
    rig.stream = WorldStream(rig.world, fail=RuntimeError("relay down"))
    rig.deps.stream_connector = rig.stream.connector
    rig.world.stray_replies["src0000001"] = ["late-notice-of-an-earlier-question"]
    assert _run(rig) == 3  # the stream failed; attribution must still be right
    jobs = list(rig.world.jobs.values())
    assert jobs[0].reply == expected_reply_name(jobs[0].thread, jobs[0].source)
    chat = chat_id_for_thread(jobs[0].thread)
    assert [path for path, _payload in rig.world.feedback] == [
        f"/v1/chats/{chat}/messages/{jobs[0].reply}/feedback", f"/v1/chats/{chat}/messages/{jobs[2].reply}/feedback",
    ]
    replies = [row["reply_message_id"] for row in _reports(rig)["quality-report.json"]["questions"]]
    assert replies == [job.reply for job in jobs]


def test_without_a_name_match_there_is_no_reply_rather_than_a_guess(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"random_reply_names": True})
    rig.stream = WorldStream(rig.world, fail=RuntimeError("relay down"))
    rig.deps.stream_connector = rig.stream.connector
    assert _run(rig) == 3
    assert rig.world.feedback == [], "feedback must never land on a guessed reply"
    for index in range(5):
        assert "no_reply" in _question_codes(rig, index)
        assert _reports(rig)["quality-report.json"]["questions"][index]["reply_message_id"] is None


def test_the_streamed_reply_name_is_accepted_when_it_matches(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"random_reply_names": True})
    assert _run(rig) == 0
    replies = [row["reply_message_id"] for row in _reports(rig)["quality-report.json"]["questions"]]
    assert replies == [job.reply for job in rig.world.jobs.values()]


# ---------------------------------------------------------------------------
# Negative branches that must fail the run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("response", [(500, {"detail": "x"}), (200, {"status": "kept"}), "kept_in_listing"])
def test_a_memory_fact_that_was_not_deleted_fails_the_cleanup(tmp_path: Path, response) -> None:
    rig = build_rig(tmp_path)
    if response == "kept_in_listing":
        rig.world.keep_deleted_facts = True
    else:
        rig.world.delete_response = response
    assert _run(rig) == 3
    manifest = _reports(rig)["run-manifest.json"]
    assert manifest["teardown"]["memory_cleanup"] == "failed" and manifest["teardown"]["confirmed"] is True
    assert {"name": "memory_cleanup", "status": "failed", "code": "unexpected_response"} in manifest["stages"]
    assert _stops(rig) == [STOP]


def test_a_feedback_answer_other_than_updated_fails_the_question(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"feedback_response": (200, {"status": "x"})})
    assert _run(rig) == 3
    first = _reports(rig)["quality-report.json"]["questions"][0]
    assert first["feedback_status"] == "failed" and _question_codes(rig, 0) == ["unexpected_response"]


def test_a_memory_fact_missing_from_the_listing_is_not_listed(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"memory_listing": "without_new"})
    assert _run(rig) == 3
    first = _reports(rig)["quality-report.json"]["questions"][0]
    assert first["memory_status"] == "not_listed" and _question_codes(rig, 0) == ["unexpected_response"]


def test_a_history_with_a_message_the_run_did_not_send_is_a_mismatch(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"extra_message_ids": ("ghost-message-1",)})
    assert _run(rig) == 3
    reports = _reports(rig)
    assert reports["quality-report.json"]["conversations"][0]["history_ok"] is False
    assert {"name": "history", "status": "failed", "code": "history_mismatch"} in reports["run-manifest.json"]["stages"]


def test_a_report_that_is_not_text_free_is_refused_and_raises_the_exit(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"citation_label": "S1 x"})
    assert _run(rig) == 3
    output = rig.stdout.getvalue()
    assert "REPORT NOT WRITTEN quality-report.json:" in output
    assert "verdict STAGE_FAILED exit=3" in output
    names = sorted(path.name for path in _report_dir(rig).iterdir())
    assert names == ["cost-receipt.json", "latency-report.json", "run-manifest.json"]
    assert _reports(rig)["run-manifest.json"]["exit_code"] == 3, "the manifest must carry the raised exit"


# ---------------------------------------------------------------------------
# Review round 2: terminal states, outstanding jobs, probes that fail
# ---------------------------------------------------------------------------


def test_the_terminal_job_states_are_exactly_the_public_terminal_states() -> None:
    """``stale`` is ``failed`` + ``stale_source``; a hand-written set missed it once."""

    internal_terminal = [("delivered", None)] + [
        ("failed", kind) for kind in (None, "stale_source", "cancelled", "provider_rejected", "delivery_source_gone")
    ]
    assert {_public_job_state(state, kind) for state, kind in internal_terminal} == TERMINAL_JOB_STATES
    for state in ("pending", "processing", "generating", "answered", "delivering", "uncertain"):
        assert _public_job_state(state, None) not in TERMINAL_JOB_STATES


def test_a_stale_job_is_terminal_and_is_not_polled_until_the_question_timeout(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"terminal_status": "stale"})
    assert _run(rig) == 3
    for index in range(5):
        assert _question_codes(rig, index) == ["job_stale"]
    # Two polls each (``polls_until_delivered``): none after the stale answer, none in the teardown.
    assert [job.polls for job in rig.world.jobs.values()] == [2] * 5
    assert _reports(rig)["cost-receipt.json"]["outstanding_jobs"] == 0


@pytest.mark.parametrize(("polls_until_delivered", "outstanding"), [(13, 0), (500, 5)])
def test_jobs_still_running_are_polled_before_the_final_ledger_snapshot(tmp_path: Path, polls_until_delivered: int,
                                                                         outstanding: int) -> None:
    rig = build_rig(tmp_path, world_options={"polls_until_delivered": polls_until_delivered})
    order: list[str] = []
    original_api, original_docker = rig.world.api, rig.deps.docker

    def api(method, path, payload, query):
        if path == "/v1/raven/jobs/status" and rig.modal.stopped:
            order.append("poll")
        return original_api(method, path, payload, query)

    def docker(argv, stdin, timeout):
        if rig.modal.stopped and argv[-1] == "snapshot":
            order.append("snapshot")
        return original_docker(argv, stdin, timeout)

    rig.world.api, rig.deps.docker = api, docker
    code = run_simulation(RunOptions(preflight=preflight_options(rig, question_timeout=20)), rig.deps)
    assert code == 3
    for index in range(5):
        assert "question_timeout" in _question_codes(rig, index)
    assert order and order[0] == "poll" and "snapshot" in order and "poll" not in order[order.index("snapshot"):]
    reports = _reports(rig)
    receipt = reports["cost-receipt.json"]
    manifest = reports["run-manifest.json"]
    assert receipt["outstanding_jobs"] == manifest["teardown"]["outstanding_jobs"] == outstanding
    assert receipt["provisional"] is (outstanding > 0)
    output = rig.stdout.getvalue()
    if outstanding:
        assert {"name": "outstanding_jobs", "status": "failed", "code": "jobs_outstanding"} in manifest["stages"]
        assert "cost receipt PROVISIONAL" in output
        # Bounded: OUTSTANDING_SETTLE_SECONDS of polling, every STATUS_POLL_SECONDS.
        assert order.count("poll") <= 5 * (OUTSTANDING_SETTLE_SECONDS // 2 + 1)
    else:
        assert {"name": "outstanding_jobs", "status": "ok", "code": None} in manifest["stages"]
        assert "PROVISIONAL" not in output
        # The late deliveries and the title they release are inside the final snapshot.
        assert all(job.delivered for job in rig.world.jobs.values())
        assert receipt["run_total"]["delta_micro_usd"] == rig.ledger.committed == 5_400_000


def _stage_codes(rig, index: int, name: str) -> list:
    row = _reports(rig)["quality-report.json"]["questions"][index]
    return [(item["status"], item["code"]) for item in row["stages"] if item["name"] == name]


def test_every_failed_ledger_snapshot_fails_the_run_and_leaves_the_cost_null(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, docker_options={"snapshot_fail_all": True})
    assert _run(rig) == 3
    for index in range(5):
        assert _stage_codes(rig, index, "ledger_before") == [("failed", "ledger_unavailable")]
        assert _stage_codes(rig, index, "quiescence") == [("failed", "ledger_unavailable")]
    receipt = _reports(rig)["cost-receipt.json"]
    assert [row["delta_micro_usd"] for row in receipt["per_question"]] == [None] * 5
    assert receipt["run_total"]["delta_micro_usd"] is None and receipt["provisional"] is True
    assert {"name": "ledger_final", "status": "failed", "code": "ledger_unavailable"} in (
        _reports(rig)["run-manifest.json"]["stages"])
    assert "verdict STAGE_FAILED exit=3" in rig.stdout.getvalue()


def test_one_failed_snapshot_nulls_only_that_questions_cost(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, docker_options={"snapshot_fail_calls": frozenset({1})})
    assert _run(rig) == 3
    assert _stage_codes(rig, 0, "ledger_before") == [("failed", "ledger_unavailable")]
    assert _stage_codes(rig, 1, "ledger_before") == [("ok", None)]
    deltas = [row["delta_micro_usd"] for row in _reports(rig)["cost-receipt.json"]["per_question"]]
    assert deltas[0] is None and deltas[1:] == [950_000] * 4


def test_a_failed_log_read_fails_the_question_and_leaves_server_stages_null(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, docker_options={"logs_exit": 1})
    assert _run(rig) == 3
    for index in range(5):
        assert _stage_codes(rig, index, "logs") == [("failed", "probe_failed")]
    for row in _reports(rig)["latency-report.json"]["questions"]:
        assert row["rerank"] is None and row["query_embedding"] is None and row["log_malformed_lines"] is None


def test_server_stage_latencies_come_from_this_jobs_dispatcher_log_lines(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    rows = _reports(rig)["latency-report.json"]["questions"]
    assert [row["job_id"] for row in rows] == list(rig.world.jobs)
    for row in rows:
        assert (row["query_embedding"], row["rerank"], row["retrieval"], row["generation"], row["delivery"]) == (
            120, 80, 400, 2100, 30)
        assert (row["prompt_tokens"], row["completion_tokens"], row["log_malformed_lines"]) == (1700, 90, 1)
    logs = [argv for argv, _stdin in rig.docker.calls if argv[:1] == ("logs",)]
    assert len(logs) == 5 and len(rig.docker.ask_times) == 5
    for argv, asked_at in zip(logs, rig.docker.ask_times, strict=True):
        assert argv == ("logs", "--since", (asked_at - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        DISPATCHER_CONTAINER)


@pytest.mark.parametrize(("case", "codes"), [
    ("stream_exhausted", "stream_exhausted"),
    ("no_job", ["no_job_id"]),
    ("no_thread", ["no_thread"]),
    ("open_response", ["unexpected_response"]),
])
def test_negative_driver_branches_fail_with_their_own_code(tmp_path: Path, case: str, codes) -> None:
    world_options = {"no_job": {"visible": "no_job"}, "no_thread": {"visible": "no_thread"},
                     "open_response": {"open_response": {"status": "x"}}}.get(case, {})
    rig = build_rig(tmp_path, world_options=world_options)
    if case == "stream_exhausted":
        # Every relay connection closes at once and never shows a terminal frame.
        rig.stream = FakeStreamServer()
        rig.deps.stream_connector = rig.stream.connector
    assert _run(rig) == 3
    if case == "stream_exhausted":
        for index in range(5):
            assert _stage_codes(rig, index, "stream") == [("failed", "stream_exhausted")]
        # The preflight handshake, then per question one connection plus MAX_RECONNECTS (30).
        assert len(rig.stream.connections) == 1 + 5 * 31
    else:
        assert _question_codes(rig, 0) == codes
    if case in {"no_job", "no_thread"}:
        for index in range(1, 5):
            assert _question_codes(rig, index) == ["skipped_no_thread"]
    if case == "open_response":
        assert len(rig.world.asked_stdin) == 5, "the thread exists, so the conversation goes on"
    assert _stops(rig) == [STOP]


def test_a_title_that_is_not_generated_is_reported_as_such(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, world_options={"title_source": "fallback"})
    _run(rig)
    quality = _reports(rig)["quality-report.json"]
    assert quality["conversations"][0]["title_generated"] is False and quality["totals"]["title_generated"] is False


def test_a_verified_200_without_any_pool_is_not_a_wake(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    rig.docker.ready_pools_empty = True
    assert _run(rig) == 3
    assert rig.world.asked_stdin == []
    assert {"name": "wake", "status": "failed", "code": "wake_unverified"} in _reports(rig)["run-manifest.json"]["stages"]


def test_an_app_still_listed_live_after_the_stop_is_not_zero_containers(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, modal=FakeModal(stays_live_after_stop=True))
    assert _run(rig) == 4
    manifest = _reports(rig)["run-manifest.json"]
    assert {"name": "zero_containers", "status": "failed", "code": "containers_remain"} in manifest["stages"]
    assert manifest["teardown"]["zero_containers_at"] is None


@pytest.mark.parametrize("requested", [".cache/serving-ledger", ".cache/deleted-archive-20261005", None])
def test_a_report_directory_that_is_not_ours_or_not_private_refuses_the_run(tmp_path: Path, requested) -> None:
    rig = build_rig(tmp_path)
    target = rig.deps.repo_root / (requested or ".cache/student-simulation")
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o755)
    assert _run(rig, report_dir=requested) == 2
    assert "REFUSED" in rig.stdout.getvalue()
    assert rig.docker.calls == [] and rig.modal.calls == [] and rig.check.calls == 0
    assert oct(target.stat().st_mode & 0o777) == "0o755", "an existing directory must never be chmod-ed"
    assert not (target / ".run.lock").exists()


def test_displayed_titles_are_kept_as_digests_in_the_label_order_and_never_as_text(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    assert _run(rig) == 0
    quality = _reports(rig)["quality-report.json"]
    expected = [title_digest(TITLE_MARKER), title_digest(SECOND_TITLE_MARKER)]
    for row in quality["questions"]:
        # The fake lists S1 (or the configured label) first and S3 second.
        assert row["displayed_title_sha256"] == expected
        assert len(row["displayed_title_sha256"]) == len(row["displayed_labels"])
    for path in _report_dir(rig).iterdir():
        text = path.read_text(encoding="utf-8")
        assert TITLE_MARKER not in text and SECOND_TITLE_MARKER not in text


def test_title_digests_follow_the_reported_labels_when_the_api_order_differs(tmp_path: Path) -> None:
    # The API lists S5, S3 and an untitled S2; the report sorts the labels to S2, S3, S5,
    # and each digest must stay with its own label (null for the item without a title).
    rig = build_rig(tmp_path, world_options={"citation_label": "S5", "untitled_citation_label": "S2"})
    _run(rig)
    quality = _reports(rig)["quality-report.json"]
    assert quality["questions"]
    for row in quality["questions"]:
        assert row["displayed_labels"] == ["S2", "S3", "S5"]
        assert row["displayed_title_sha256"] == [None, title_digest(SECOND_TITLE_MARKER), title_digest(TITLE_MARKER)]
    for path in _report_dir(rig).iterdir():
        text = path.read_text(encoding="utf-8")
        assert TITLE_MARKER not in text and SECOND_TITLE_MARKER not in text


def _digest_reply(**updates):
    fields = {"name": "reply-1", "creation_utc": None, "chars": 10, "arabic_letters": 0,
              "latin_letters": 5, "cite_markers_total": 0, "cite_labels": [],
              "reply_text_contract": "raven-bridge-reply-text/1", "reply_text_complete": True,
              "reply_text_sha256": "a" * 64, "reply_text_utf8_bytes": 12}
    fields.update(updates)
    return BotReply.model_validate(fields)


def test_reply_text_evidence_follows_only_the_selected_reply() -> None:
    observation = QuestionObservation(question_id="q1", conversation_id="c1", language="ar", kind="in_sources",
                                      reply_message_id="reply-1")
    _record_reply_text(observation, _digest_reply())
    assert observation.reply_text_complete and observation.reply_text_sha256 == "a" * 64
    assert observation.reply_text_utf8_bytes == 12 and observation.reply_message_id == "reply-1"
    _record_reply_text(observation, _digest_reply(name="reply-other"))
    assert not observation.reply_text_complete and observation.reply_text_contract is None
    assert observation.reply_text_sha256 is None and observation.reply_text_utf8_bytes is None


@pytest.mark.parametrize("updates", [{"reply_text_contract": "unknown/2"}, {"reply_text_complete": False},
                                      {"reply_text_sha256": None}, {"reply_text_utf8_bytes": None}])
def test_reply_text_missing_or_unsupported_evidence_does_not_fail_simulation(updates) -> None:
    observation = QuestionObservation(question_id="q1", conversation_id="c1", language="en", kind="in_sources",
                                      reply_message_id="reply-1")
    _record_reply_text(observation, _digest_reply(**updates))
    assert observation.reply_text_complete is False and observation.reply_text_sha256 is None
    assert observation.failed_stages == []


def test_reply_text_old_probe_has_unverified_defaults() -> None:
    reply = BotReply.model_validate({"name": "reply-1", "creation_utc": None, "chars": 0, "arabic_letters": 0,
                                    "latin_letters": 0, "cite_markers_total": 0, "cite_labels": []})
    observation = QuestionObservation(question_id="q1", conversation_id="c1", language="en", kind="in_sources",
                                      reply_message_id="reply-1")
    _record_reply_text(observation, reply)
    assert not observation.reply_text_complete and observation.reply_text_utf8_bytes is None


def test_reply_text_digest_reaches_the_quality_report_in_a_mocked_run(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    original = rig.world.bench

    def bench(command, stdin):
        result = original(command, stdin)
        for reply in result.get("bot_replies", []):
            reply.update(reply_text_contract="raven-bridge-reply-text/1", reply_text_complete=True,
                         reply_text_sha256="a" * 64, reply_text_utf8_bytes=12)
        return result

    rig.world.bench = bench
    assert _run(rig) == 0
    rows = _reports(rig)["quality-report.json"]["questions"]
    assert len(rows) == 5 and all(row["reply_text_complete"] for row in rows)
    assert all(row["reply_text_sha256"] == "a" * 64 and row["reply_text_utf8_bytes"] == 12 for row in rows)
    assert {row["reply_message_id"] for row in rows} == {job.reply for job in rig.world.jobs.values()}
