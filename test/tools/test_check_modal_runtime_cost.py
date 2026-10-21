"""Behaviour contract for the Modal runtime-cost watch.

Nothing here reaches Modal.  The ``modal`` CLI is replaced by an in-process fake
runner, ``subprocess.run`` is poisoned so an accidental real invocation fails
loudly, and ``httpx``'s synchronous and asynchronous send seams are poisoned so
no HTTP request can leave this suite either.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from tools.check_modal_runtime_cost import (
    EXIT_CANNOT_LOOK,
    EXIT_OK,
    EXIT_WARN,
    FAILURE_MALFORMED,
    FAILURE_UNAUTHENTICATED,
    FAILURE_UNREACHABLE,
    GENERATION_APP_DESCRIPTION,
    PROTECTED_DESCRIPTIONS,
    RETIRED_APP_DESCRIPTION,
    CommandResult,
    ModalLookupError,
    Report,
    StopRefused,
    build_report,
    collect,
    main,
    parse_app_rows,
    parse_container_rows,
    plan_stop,
)

NOW = datetime(2026, 10, 5, 18, 30, tzinfo=timezone.utc)
STRAY_APP_ID = "ap-ErB0tgF9yJbB2xTBotDnGv"
STRAY_DESCRIPTION = "rag-interactive-debug-20261005"
GENERATION_APP_ID = "ap-QqQqQqQqQqQqQqQqQqQqQq"


@pytest.fixture(autouse=True)
def _no_network_and_no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a real Modal call impossible rather than merely unlikely."""

    def _forbidden_http(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the runtime-cost watch must not issue an HTTP request in tests")

    def _forbidden_subprocess(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the runtime-cost watch must not invoke the real modal CLI in tests")

    monkeypatch.setattr(httpx.Client, "send", _forbidden_http)
    monkeypatch.setattr(httpx.AsyncClient, "send", _forbidden_http)
    monkeypatch.setattr(subprocess, "run", _forbidden_subprocess)


def _stamp(moment: datetime) -> str:
    """Render a timestamp the way ``modal --json`` renders one."""
    return moment.astimezone(timezone(timedelta(hours=3))).isoformat(sep=" ", timespec="seconds")


def _app(
    *,
    app_id: str = STRAY_APP_ID,
    description: str = STRAY_DESCRIPTION,
    state: str = "running",
    tasks: str = "1",
    age_minutes: int = 360,
) -> dict[str, object]:
    return {
        "app_id": app_id,
        "description": description,
        "state": state,
        "tasks": tasks,
        "created_at": _stamp(NOW - timedelta(minutes=age_minutes)),
        "stopped_at": None,
    }


def _container(*, app_id: str = STRAY_APP_ID, app_name: str = STRAY_DESCRIPTION, age_minutes: int = 360) -> dict[str, object]:
    return {
        "container_id": "ta-fakefakefakefake",
        "app_id": app_id,
        "app_name": app_name,
        "start_time": _stamp(NOW - timedelta(minutes=age_minutes)),
    }


def _runner(apps: list[dict[str, object]], containers: list[dict[str, object]], *, calls: list[tuple[str, ...]] | None = None):
    def run(args):
        recorded = tuple(args)
        if calls is not None:
            calls.append(recorded)
        if recorded[:2] == ("app", "list"):
            return CommandResult(0, json.dumps(apps), "")
        if recorded[:2] == ("container", "list"):
            return CommandResult(0, json.dumps(containers), "")
        if recorded[:2] == ("app", "stop"):
            return CommandResult(0, "", "")
        raise AssertionError(f"unexpected modal invocation: {recorded}")

    return run


def _report(apps: list[dict[str, object]], containers: list[dict[str, object]], *, warn_minutes: int = 60) -> Report:
    return build_report(
        parse_app_rows(apps),
        parse_container_rows(containers),
        now=NOW,
        warn_minutes=warn_minutes,
    )


# ---------------------------------------------------------------------------
# acceptance 1: read-only with no arguments, reporting apps, counts and ages
# ---------------------------------------------------------------------------

def test_no_argument_run_is_read_only_and_reports_apps_counts_and_ages(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MODAL_RUNTIME_WARN_MINUTES", raising=False)
    calls: list[tuple[str, ...]] = []
    apps = [_app(), _app(app_id=GENERATION_APP_ID, description=GENERATION_APP_DESCRIPTION, state="deployed", age_minutes=4000)]
    containers = [_container(), _container(app_id=GENERATION_APP_ID, app_name=GENERATION_APP_DESCRIPTION, age_minutes=4000)]

    code = main([], runner=_runner(apps, containers, calls=calls), now=NOW, environment={})

    assert code == EXIT_WARN
    # Only free listings were issued; nothing mutating, nothing with -y.
    assert calls == [("app", "list", "--json"), ("container", "list", "--json")]
    out = capsys.readouterr().out
    assert STRAY_APP_ID in out and STRAY_DESCRIPTION in out
    assert "containers=1" in out
    assert "deployed=360 min" in out and "longest container=360 min" in out
    # The expected app is named as expected rather than flagged as a stray.
    assert "expected_generation_app_is_up" in out
    assert "generation and retrieval are separate production services" in out and "min_containers is set at deploy time and is not visible to this tool" in out
    assert "configured with min_containers=1" not in out  # the stale claim stays gone


def test_json_report_carries_its_own_coverage_limits(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("MODAL_RUNTIME_WARN_MINUTES", raising=False)

    code = main(["--json"], runner=_runner([_app()], [_container()]), now=NOW, environment={})

    payload = json.loads(capsys.readouterr().out)
    assert code == EXIT_WARN
    assert payload["status"] == "warnings_present"
    assert payload["warning_count"] == 1
    assert any("min_containers" in limit for limit in payload["coverage_limits"])
    assert any("no price" in limit for limit in payload["coverage_limits"])


# ---------------------------------------------------------------------------
# acceptance 2: warns above the threshold, silent below it
# ---------------------------------------------------------------------------

def test_warns_above_the_threshold_and_stays_silent_below_it() -> None:
    over = _report([_app(age_minutes=61)], [_container(age_minutes=61)], warn_minutes=60)
    under = _report([_app(age_minutes=59)], [_container(age_minutes=59)], warn_minutes=60)

    assert [item.reason for item in over.warnings] == ["unrecognized_app_over_threshold"]
    assert over.exit_code == EXIT_WARN
    assert over.warnings[0].deployed_age_minutes == 61
    assert over.warnings[0].container_count == 1

    assert under.warnings == ()
    assert under.exit_code == EXIT_OK
    assert [item.reason for item in under.findings] == ["unrecognized_app_within_threshold"]
    assert under.as_dict()["status"] == "no_stray_runtime_found"


def test_threshold_is_read_through_the_canonical_integer_seam(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("MODAL_RUNTIME_WARN_MINUTES", "600")

    quiet = main([], runner=_runner([_app(age_minutes=360)], [_container(age_minutes=360)]), now=NOW, environment={})
    assert quiet == EXIT_OK
    assert "verdict: no stray runtime found" in capsys.readouterr().out

    monkeypatch.setenv("MODAL_RUNTIME_WARN_MINUTES", "60")
    loud = main([], runner=_runner([_app(age_minutes=360)], [_container(age_minutes=360)]), now=NOW, environment={})
    assert loud == EXIT_WARN

    # A malformed threshold refuses rather than silently falling back to a default.
    monkeypatch.setenv("MODAL_RUNTIME_WARN_MINUTES", "not-a-number")
    broken = main([], runner=_runner([_app()], []), now=NOW, environment={})
    assert broken == EXIT_CANNOT_LOOK
    assert "CANNOT CHECK" in capsys.readouterr().err


def test_a_long_running_app_that_is_supposed_to_be_up_is_distinguished_from_a_stray() -> None:
    report = _report(
        [
            _app(app_id=GENERATION_APP_ID, description=GENERATION_APP_DESCRIPTION, state="deployed", age_minutes=20_000),
            _app(age_minutes=400),
        ],
        [],
        warn_minutes=60,
    )
    by_id = {item.app_id: item for item in report.findings}

    assert by_id[GENERATION_APP_ID].severity == "info"
    assert by_id[GENERATION_APP_ID].stoppable is False
    assert by_id[STRAY_APP_ID].severity == "warn"
    assert by_id[STRAY_APP_ID].stoppable is True


def test_a_retired_app_that_is_live_warns_at_any_age_but_is_never_stoppable() -> None:
    report = _report(
        [_app(app_id="ap-MmMmMmMmMmMmMmMmMmMmMm", description=RETIRED_APP_DESCRIPTION, age_minutes=2)],
        [],
        warn_minutes=60,
    )

    assert [item.reason for item in report.warnings] == ["retired_app_is_live"]
    assert report.warnings[0].stoppable is False


def test_stopped_apps_and_unknown_ages_are_handled_without_a_false_all_clear() -> None:
    stopped = _report([_app(state="stopped", tasks="0", age_minutes=9000)], [])
    assert stopped.findings == ()
    assert stopped.exit_code == EXIT_OK

    # A live app whose age cannot be established is reported, not assumed harmless.
    unknown = _report([{"app_id": STRAY_APP_ID, "description": STRAY_DESCRIPTION, "state": "running", "tasks": "?"}], [])
    assert [item.reason for item in unknown.warnings] == ["unrecognized_app_age_unknown"]
    assert unknown.warnings[0].running_tasks is None

    # Containers for an app missing from the listing cannot be classified.
    orphan = _report([], [_container(app_id="ap-OrphanOrphanOrphan1", age_minutes=300)])
    assert [item.reason for item in orphan.warnings] == ["container_without_listed_app"]
    assert orphan.warnings[0].longest_container_minutes == 300


# ---------------------------------------------------------------------------
# acceptance 3: a tool that cannot look never reports an all-clear
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("Token missing. Could not authenticate client.", FAILURE_UNAUTHENTICATED),
        ("ConnectionError: modal.com is unreachable", FAILURE_UNREACHABLE),
    ],
)
def test_missing_credentials_or_unreachable_api_exits_non_zero_with_no_all_clear(
    stderr: str, expected: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MODAL_RUNTIME_WARN_MINUTES", raising=False)

    def failing(_args):
        return CommandResult(1, "", stderr)

    code = main([], runner=failing, now=NOW, environment={})

    captured = capsys.readouterr()
    assert code == EXIT_CANNOT_LOOK
    assert f"CANNOT CHECK: {expected}" in captured.err
    assert "NOT an all-clear" in captured.err
    # The reassuring phrases must be absent from every stream.
    combined = captured.out + captured.err
    for forbidden in ("no stray runtime found", "nothing is running", "No live Modal apps"):
        assert forbidden not in combined


def test_a_missing_cli_or_unparseable_output_is_a_hard_failure_not_an_empty_report(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MODAL_RUNTIME_WARN_MINUTES", raising=False)

    with pytest.raises(ModalLookupError, match=FAILURE_MALFORMED):
        collect(lambda _args: CommandResult(0, "Active Containers in environment: main", ""))
    with pytest.raises(ModalLookupError, match=FAILURE_MALFORMED):
        collect(lambda _args: CommandResult(0, '{"app_id": "ap-x"}', ""))

    def absent(_args):
        raise ModalLookupError("the modal CLI is not available at .venv/bin/modal or on PATH")

    assert main([], runner=absent, now=NOW, environment={}) == EXIT_CANNOT_LOOK
    assert "CANNOT CHECK" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# acceptance 4: nothing destructive without the explicit, single, named flag
# ---------------------------------------------------------------------------

def test_a_plain_run_never_issues_a_stop_even_with_a_stray_app_present() -> None:
    calls: list[tuple[str, ...]] = []

    main([], runner=_runner([_app()], [_container()], calls=calls), now=NOW, environment={"MODAL_RUNTIME_STOP_ENABLED": "true"})

    assert all(call[:2] != ("app", "stop") for call in calls)
    assert calls == [("app", "list", "--json"), ("container", "list", "--json")]


def test_the_stop_flag_refuses_without_the_environment_lock(capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[str, ...]] = []

    code = main(
        ["--stop-app-id", STRAY_APP_ID, "--confirm-description", STRAY_DESCRIPTION],
        runner=_runner([_app()], [_container()], calls=calls),
        now=NOW,
        environment={},
    )

    assert code == EXIT_CANNOT_LOOK
    assert "MODAL_RUNTIME_STOP_ENABLED is not true" in capsys.readouterr().err
    assert all(call[:2] != ("app", "stop") for call in calls)


def test_the_stop_flag_cannot_act_on_more_than_one_named_app(capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[str, ...]] = []
    second = _app(app_id="ap-SecondSecondSecond1", description="rag-other-debug")

    code = main(
        ["--stop-app-id", STRAY_APP_ID, "--stop-app-id", "ap-SecondSecondSecond1", "--confirm-description", STRAY_DESCRIPTION],
        runner=_runner([_app(), second], [_container()], calls=calls),
        now=NOW,
        environment={"MODAL_RUNTIME_STOP_ENABLED": "true"},
    )

    assert code == EXIT_CANNOT_LOOK
    assert "given more than once" in capsys.readouterr().err
    assert all(call[:2] != ("app", "stop") for call in calls)


@pytest.mark.parametrize("wildcard", ["*", "all", "ALL", "ap-*", f"{STRAY_APP_ID},ap-SecondSecondSecond1", STRAY_DESCRIPTION, "", "ap-short"])
def test_the_stop_target_must_be_one_literal_app_id_never_a_wildcard_or_name(wildcard: str) -> None:
    report = _report([_app()], [_container()])

    with pytest.raises(StopRefused, match="one literal Modal app id"):
        plan_stop(report, app_id=wildcard, confirm_description=STRAY_DESCRIPTION, enabled=True)


@pytest.mark.parametrize("description", sorted(PROTECTED_DESCRIPTIONS))
def test_a_protected_app_can_never_be_stopped_by_this_tool(description: str) -> None:
    app_id = "ap-ProtectedProtected1"
    report = _report([_app(app_id=app_id, description=description, state="deployed", age_minutes=50_000)], [])

    with pytest.raises(StopRefused, match="is protected"):
        plan_stop(report, app_id=app_id, confirm_description=description, enabled=True)


def test_the_stop_target_must_be_live_confirmed_and_already_warned_about() -> None:
    report = _report([_app()], [_container()])

    with pytest.raises(StopRefused, match="not a live app in this listing"):
        plan_stop(report, app_id="ap-NotListedNotListed1", confirm_description=STRAY_DESCRIPTION, enabled=True)
    with pytest.raises(StopRefused, match="does not match the live"):
        plan_stop(report, app_id=STRAY_APP_ID, confirm_description="rag-something-else", enabled=True)
    with pytest.raises(StopRefused, match="--confirm-description must repeat"):
        plan_stop(report, app_id=STRAY_APP_ID, confirm_description=None, enabled=True)

    fresh = _report([_app(age_minutes=5)], [_container(age_minutes=5)])
    with pytest.raises(StopRefused, match="not flagged as an unrecognized app over"):
        plan_stop(fresh, app_id=STRAY_APP_ID, confirm_description=STRAY_DESCRIPTION, enabled=True)


def test_every_guard_satisfied_stops_exactly_one_named_app_with_explicit_confirmation() -> None:
    calls: list[tuple[str, ...]] = []

    code = main(
        ["--stop-app-id", STRAY_APP_ID, "--confirm-description", STRAY_DESCRIPTION],
        runner=_runner([_app()], [_container()], calls=calls),
        now=NOW,
        environment={"MODAL_RUNTIME_STOP_ENABLED": "true"},
    )

    assert code == EXIT_OK
    assert calls[-1] == ("app", "stop", STRAY_APP_ID, "-y")
    assert sum(1 for call in calls if call[:2] == ("app", "stop")) == 1


# ---------------------------------------------------------------------------
# acceptance 5: no secret value reaches the output
# ---------------------------------------------------------------------------

SECRETS = (
    "ak-SUPERSECRETTOKENID",
    "as-SUPERSECRETTOKENSECRET",
    "proxy-token-must-not-leak",
    "modal-toml-private-value",
)


@pytest.mark.parametrize("stderr", [
    f"Token missing: token_id={SECRETS[0]} token_secret={SECRETS[1]}",
    f"ConnectionError while using {SECRETS[3]} from ~/.modal.toml",
    f"unexpected failure with MODAL_PROXY_TOKEN={SECRETS[2]}",
])
def test_no_secret_value_appears_in_the_output_on_any_failure_path(
    stderr: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MODAL_RUNTIME_WARN_MINUTES", raising=False)
    monkeypatch.setenv("MODAL_TOKEN_ID", SECRETS[0])
    monkeypatch.setenv("MODAL_TOKEN_SECRET", SECRETS[1])
    monkeypatch.setenv("MODAL_PROXY_TOKEN", SECRETS[2])

    code = main([], runner=lambda _args: CommandResult(1, stderr, stderr), now=NOW, environment={})

    captured = capsys.readouterr()
    assert code == EXIT_CANNOT_LOOK
    combined = captured.out + captured.err
    for secret in SECRETS:
        assert secret not in combined
    assert "CANNOT CHECK" in captured.err


def test_no_secret_value_appears_in_the_report_or_the_stop_path(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MODAL_RUNTIME_WARN_MINUTES", raising=False)
    for index, name in enumerate(("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET", "MODAL_PROXY_TOKEN")):
        monkeypatch.setenv(name, SECRETS[index])

    def noisy(args):
        recorded = tuple(args)
        if recorded[:2] == ("app", "list"):
            return CommandResult(0, json.dumps([_app()]), f"warning using {SECRETS[0]}")
        if recorded[:2] == ("container", "list"):
            return CommandResult(0, json.dumps([_container()]), f"warning using {SECRETS[1]}")
        return CommandResult(0, SECRETS[3], SECRETS[2])

    code = main(
        ["--json", "--stop-app-id", STRAY_APP_ID, "--confirm-description", STRAY_DESCRIPTION],
        runner=noisy,
        now=NOW,
        environment={"MODAL_RUNTIME_STOP_ENABLED": "true"},
    )

    captured = capsys.readouterr()
    assert code == EXIT_OK
    combined = captured.out + captured.err
    for secret in SECRETS:
        assert secret not in combined
    # The permitted identifiers are still present, so the test is not vacuous.
    assert STRAY_APP_ID in combined and STRAY_DESCRIPTION in combined


# Historical listings never substitute for complete container-lifetime evidence.
def _cost_files(tmp_path):
    budget = {
        "schema": "university-modal-budget-v1", "monthly_budget_usd": 2000,
        "gpu_usd_per_second": {"L4": .000222, "L40S": .000542},
        "region_factors": {"us-east": 1.75, "eu": 1.15}, "thresholds": {},
    }
    usage = {
        "schema": "university-modal-usage-v1",
        "window_start": "2026-10-01T00:00:00Z", "window_end": "2026-10-02T00:00:00Z",
        "containers": [{"container_id": "ct-random1", "gpu": "L4", "compute_region": "us-east",
                        "started_at": "2026-09-30T23:50:00Z", "ready_at": "2026-10-01T00:10:00Z",
                        "stopped_at": None}],
        "wakes": [{"wake_id": "random1", "started_at": "2026-10-01T02:00:00Z", "ready_at": "2026-10-01T02:01:00Z"},
                  {"wake_id": "random2", "started_at": "2026-10-01T03:00:00Z", "ready_at": None}],
        "successful_answers": 12, "billing_total_usd": 40,
    }
    budget_path, usage_path = tmp_path / "budget.json", tmp_path / "usage.json"
    budget_path.write_text(json.dumps(budget))
    budget_path.chmod(0o600)
    usage_path.write_text(json.dumps(usage))
    return budget_path, usage_path, budget, usage


def _offline(budget, usage, capsys):
    def no_cli(_args):
        pytest.fail("offline cost evaluation must never call Modal")
    code = main(["--usage-file", str(usage), "--budget-file", str(budget)],
                runner=no_cli, now=NOW, environment={})
    captured = capsys.readouterr()
    return code, captured


def test_lifetimes_price_loading_idle_and_region_without_using_app_age(tmp_path, capsys):
    budget_path, usage_path, _, _ = _cost_files(tmp_path)
    code, captured = _offline(budget_path, usage_path, capsys)
    report = json.loads(captured.out)
    assert code == EXIT_OK
    assert report["gpu_minutes"] == 1440
    assert report["gpu_hours_by_type"] == {"L4": 24}
    assert report["warm_minutes_per_day"] == {"2026-10-01": 1430}
    assert report["wake_count"] == 2 and report["wakes_without_ready"] == 1
    assert report["cold_start_time_to_ready_seconds"] == {"count": 1, "p50": 60, "p95": 60, "p99": 60}
    assert report["gpu_minutes_per_answer"] == 120
    assert report["estimated_window_cost_usd"] == pytest.approx(33.5664)
    assert report["estimated_monthly_cost_usd"] == pytest.approx(1006.992)
    assert report["billing_minus_gpu_estimate_usd"] == pytest.approx(6.4336)
    assert report["alert_levels_percent"] == [50]
    assert "ct-random1" not in captured.out and "random2" not in captured.out


@pytest.mark.parametrize("threshold,limit", [("monthly_budget_usd", 100), ("warm_minutes_per_day", 1400),
    ("wake_count", 1), ("cold_start_p95_seconds", 59), ("gpu_minutes_per_answer", 119)])
def test_configured_thresholds_fail_without_stopping_anything(tmp_path, capsys, threshold, limit):
    budget_path, usage_path, budget, _ = _cost_files(tmp_path)
    if threshold == "monthly_budget_usd":
        budget[threshold] = limit
    else:
        budget["thresholds"][threshold] = limit
    budget_path.write_text(json.dumps(budget))
    code, captured = _offline(budget_path, usage_path, capsys)
    assert code == EXIT_WARN
    assert json.loads(captured.out)["thresholds_exceeded"] == [threshold]


def test_missing_answers_and_readiness_are_unknown_and_thresholds_fail_closed(tmp_path, capsys):
    budget_path, usage_path, budget, usage = _cost_files(tmp_path)
    usage.update(successful_answers=0, wakes=[])
    budget["thresholds"] = {"cold_start_p95_seconds": 100, "gpu_minutes_per_answer": 100}
    budget_path.write_text(json.dumps(budget))
    usage_path.write_text(json.dumps(usage))
    code, captured = _offline(budget_path, usage_path, capsys)
    report = json.loads(captured.out)
    assert code == EXIT_WARN
    assert report["gpu_minutes_per_answer"] is None
    assert report["cold_start_time_to_ready_seconds"]["p95"] is None
    assert report["thresholds_exceeded"] == ["cold_start_p95_seconds", "gpu_minutes_per_answer"]


def test_daily_splitting_multiple_gpus_and_quantiles(tmp_path, capsys):
    budget_path, usage_path, _, usage = _cost_files(tmp_path)
    usage["window_end"] = "2026-10-03T00:00:00Z"
    usage["containers"][0]["stopped_at"] = "2026-10-02T00:10:00Z"
    usage["containers"].append({"container_id": "ct-random2", "gpu": "L40S", "compute_region": "eu",
        "started_at": "2026-10-01T23:50:00Z", "ready_at": "2026-10-01T23:55:00Z", "stopped_at": "2026-10-02T00:10:00Z"})
    usage["wakes"] = [{"wake_id": f"wake-{i}", "started_at": "2026-10-01T01:00:00Z",
                       "ready_at": f"2026-10-01T01:00:{i:02d}Z"} for i in range(1, 21)]
    usage_path.write_text(json.dumps(usage))
    code, captured = _offline(budget_path, usage_path, capsys)
    report = json.loads(captured.out)
    assert code == EXIT_OK
    assert report["warm_minutes_per_day"] == {"2026-10-01": 1435, "2026-10-02": 20}
    assert report["gpu_hours_by_type"] == {"L4": 24 + 1/6, "L40S": 1/3}
    assert report["cold_start_time_to_ready_seconds"] == {"count": 20, "p50": 10, "p95": 19, "p99": 20}


@pytest.mark.parametrize("mutation", ["duplicate", "gpu", "region", "prompt", "negative", "nan", "time", "naive", "future", "wake_duplicate", "unknown_budget"])
def test_invalid_or_sensitive_evidence_refuses_without_echoing_inputs(tmp_path, capsys, mutation):
    budget_path, usage_path, budget, usage = _cost_files(tmp_path)
    if mutation == "duplicate": usage["containers"] *= 2
    elif mutation == "gpu": usage["containers"][0]["gpu"] = "secret-student-content"
    elif mutation == "region": usage["containers"][0]["compute_region"] = "eu-west"
    elif mutation == "prompt": usage["prompt"] = "secret-student-content"
    elif mutation == "negative": usage["successful_answers"] = -1
    elif mutation == "nan": budget["monthly_budget_usd"] = float("nan")
    elif mutation == "time": usage["containers"][0]["ready_at"] = "2026-09-01T00:00:00Z"
    elif mutation == "naive": usage["window_start"] = "2026-10-01T00:00:00"
    elif mutation == "future": usage["window_end"] = "2099-10-01T00:00:00Z"
    elif mutation == "wake_duplicate": usage["wakes"] *= 2
    elif mutation == "unknown_budget": budget["thresholds"] = {"secret-student-content": 1}
    usage_path.write_text(json.dumps(usage))
    budget_path.write_text(json.dumps(budget))
    code, captured = _offline(budget_path, usage_path, capsys)
    assert code == EXIT_CANNOT_LOOK and captured.out == ""
    assert "secret-student-content" not in captured.err


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o400])
def test_owner_budget_requires_exact_0600(tmp_path, capsys, mode):
    budget_path, usage_path, _, _ = _cost_files(tmp_path)
    budget_path.chmod(mode)
    code, captured = _offline(budget_path, usage_path, capsys)
    assert code == EXIT_CANNOT_LOOK and captured.out == ""


def test_budget_symlink_and_repository_file_are_refused(tmp_path, capsys, monkeypatch):
    import tools.check_modal_runtime_cost as cost
    budget_path, usage_path, _, _ = _cost_files(tmp_path)
    link = tmp_path / "budget-link"
    link.symlink_to(budget_path)
    assert _offline(link, usage_path, capsys)[0] == EXIT_CANNOT_LOOK
    monkeypatch.setattr(cost, "PROJECT_ROOT", tmp_path)
    assert _offline(budget_path, usage_path, capsys)[0] == EXIT_CANNOT_LOOK


@pytest.mark.parametrize("description", ["university-assistant-generation-prod", "university-assistant-reranker-prod", "rag-query-path-inference"])
def test_current_and_historical_services_never_become_stop_candidates(description):
    report = _report([_app(description=description, age_minutes=10000)], [])
    assert report.findings[0].stoppable is False
    with pytest.raises(StopRefused):
        plan_stop(report, app_id=STRAY_APP_ID, confirm_description=description, enabled=True)


def test_independent_billing_over_budget_fails_even_when_gpu_projection_passes(tmp_path, capsys):
    budget_path, usage_path, _, usage = _cost_files(tmp_path)
    usage["billing_total_usd"] = 2001
    usage_path.write_text(json.dumps(usage))
    code, captured = _offline(budget_path, usage_path, capsys)
    assert code == EXIT_WARN
    assert json.loads(captured.out)["thresholds_exceeded"] == ["monthly_budget_usd"]


def test_exact_limits_pass_and_empty_window_is_reported_without_inventing_answers(tmp_path, capsys):
    budget_path, usage_path, budget, usage = _cost_files(tmp_path)
    budget["monthly_budget_usd"] = 0
    budget["thresholds"] = {"warm_minutes_per_day": 0, "wake_count": 0}
    usage.update(containers=[], wakes=[], successful_answers=0, billing_total_usd=0)
    budget_path.write_text(json.dumps(budget))
    usage_path.write_text(json.dumps(usage))
    code, captured = _offline(budget_path, usage_path, capsys)
    report = json.loads(captured.out)
    assert code == EXIT_OK
    assert report["gpu_minutes_per_answer"] is None
    assert report["estimated_monthly_cost_usd"] == 0


@pytest.mark.parametrize("arguments", [["--usage-file"], ["--budget-file"], ["--stop-app-id", STRAY_APP_ID]])
def test_offline_requires_both_files_and_refuses_stop_arguments(tmp_path, capsys, arguments):
    budget_path, usage_path, _, _ = _cost_files(tmp_path)
    if arguments == ["--usage-file"]:
        args = [*arguments, str(usage_path)]
    elif arguments == ["--budget-file"]:
        args = [*arguments, str(budget_path)]
    else:
        args = ["--usage-file", str(usage_path), "--budget-file", str(budget_path), *arguments]
    assert main(args, runner=lambda _: pytest.fail("no provider calls"), now=NOW, environment={}) == EXIT_CANNOT_LOOK
    assert capsys.readouterr().out == ""
