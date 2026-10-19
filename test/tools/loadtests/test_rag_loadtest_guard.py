"""The load-test pre-flight refuses every unsafe run, and says why.

Pure: no Locust, no network.  Each safeguard is shown to refuse on its own by
mutating exactly one variable of an otherwise accepted environment.
"""

from __future__ import annotations

import pytest

from tools.loadtests import rag_loadtest_guard as guard

KEY = "k" * 40


def _accepted(**overrides: str) -> dict[str, str]:
    environ = {
        guard.TARGET_ENV: "http://127.0.0.1:8000",
        guard.ACKNOWLEDGE_ENV: guard.ACKNOWLEDGE_PHRASE,
        guard.RUN_TIME_ENV: "600",
        guard.MAX_COST_ENV: "5",
        guard.API_KEY_ENV: KEY,
    }
    environ.update(overrides)
    return {name: value for name, value in environ.items() if value is not None}


def test_a_complete_local_environment_is_accepted_and_prints_a_cost_estimate() -> None:
    result = guard.preflight(_accepted(), scenario="steady")
    assert result.ok, result.refusals
    assert result.estimate is not None
    assert any("Estimated GPU cost" in line for line in result.report)
    assert any("NOT a bill" in line for line in result.report)
    assert guard.NOT_EXECUTED_LABEL in result.report[0]


@pytest.mark.parametrize(
    ("name", "value", "fragment"),
    [
        (guard.TARGET_ENV, "", "is required"),
        (guard.TARGET_ENV, "127.0.0.1:8000", "http(s)"),
        (guard.TARGET_ENV, "http://user:pw@127.0.0.1:8000", "credentials"),
        (guard.TARGET_ENV, "http://127.0.0.1:8000/v1", "without a path"),
        (guard.TARGET_ENV, "http://127.0.0.1:8000/?x=1", "query"),
        (guard.ACKNOWLEDGE_ENV, "", guard.ACKNOWLEDGE_PHRASE),
        (guard.ACKNOWLEDGE_ENV, "yes", guard.ACKNOWLEDGE_PHRASE),
        (guard.ACKNOWLEDGE_ENV, "true", guard.ACKNOWLEDGE_PHRASE),
        (guard.RUN_TIME_ENV, "", "is required"),
        (guard.RUN_TIME_ENV, "0", "must be positive"),
        (guard.RUN_TIME_ENV, "ten minutes", "whole number"),
        (guard.MAX_COST_ENV, "", "is required"),
        (guard.MAX_COST_ENV, "-1", "positive"),
        (guard.MAX_COST_ENV, "nan", "positive finite"),
        (guard.API_KEY_ENV, "", "is required"),
    ],
)
def test_each_safeguard_refuses_on_its_own(name: str, value: str, fragment: str) -> None:
    result = guard.preflight(_accepted(**{name: value}), scenario="steady")
    assert not result.ok
    assert any(fragment in refusal for refusal in result.refusals), result.refusals


@pytest.mark.parametrize(
    "host",
    ["rag-query-path-inference.modal.run", "someone--app.modal.run", "MODAL.RUN", "gpu.modal.com", "my-modal-gw.internal"],
)
def test_a_modal_looking_target_is_refused_without_the_second_confirmation(host: str) -> None:
    result = guard.preflight(_accepted(**{guard.TARGET_ENV: f"https://{host}"}), scenario="steady")
    assert not result.ok
    assert any("looks like a Modal" in refusal for refusal in result.refusals)


def test_the_second_confirmation_must_echo_the_exact_host_not_a_boolean() -> None:
    host = "rag-query-path-inference.modal.run"
    for confirmation in ("true", "1", "yes", "other.modal.run", ""):
        result = guard.preflight(
            _accepted(**{guard.TARGET_ENV: f"https://{host}", guard.MODAL_CONFIRM_ENV: confirmation}),
            scenario="steady",
        )
        assert any("looks like a Modal" in refusal for refusal in result.refusals), confirmation
    confirmed = guard.preflight(
        _accepted(**{guard.TARGET_ENV: f"https://{host}", guard.MODAL_CONFIRM_ENV: host}), scenario="steady"
    )
    assert confirmed.ok, confirmed.refusals


def test_the_acknowledgement_is_required_even_for_a_loopback_target() -> None:
    environ = _accepted()
    del environ[guard.ACKNOWLEDGE_ENV]
    result = guard.preflight(environ, scenario="steady")
    assert result.target is not None and result.target.is_loopback
    assert not result.ok


def test_a_university_asset_is_refused_even_when_everything_else_is_confirmed() -> None:
    (host,) = guard.FORBIDDEN_HOSTS
    result = guard.preflight(
        _accepted(**{guard.TARGET_ENV: f"http://{host}:8000", guard.MODAL_CONFIRM_ENV: host}), scenario="steady"
    )
    assert any("university asset" in refusal for refusal in result.refusals)


def test_every_refusal_is_reported_not_only_the_first() -> None:
    result = guard.preflight({}, scenario="steady")
    assert len(result.refusals) >= 4


def test_an_estimate_above_the_declared_ceiling_refuses() -> None:
    estimate = guard.estimate_cost(3600)
    below = f"{estimate.usd_high / 2:.4f}"
    result = guard.preflight(_accepted(**{guard.RUN_TIME_ENV: "3600", guard.MAX_COST_ENV: below}), scenario="steady")
    assert any("exceeds" in refusal for refusal in result.refusals)


def test_the_cost_estimate_is_wall_clock_gpu_time_at_the_published_rate() -> None:
    estimate = guard.estimate_cost(600)
    assert estimate.gpu_seconds_low == 600 + guard.DEFAULT_SCALEDOWN_WINDOW_SECONDS
    assert estimate.gpu_seconds_high == estimate.gpu_seconds_low + max(guard.COLD_START_OBSERVATIONS_SECONDS)
    assert estimate.usd_low == pytest.approx(1200 * 0.000222)
    two = guard.estimate_cost(600, containers=2)
    assert two.usd_high == pytest.approx(2 * estimate.usd_high)
    assert any("CPU" in item for item in estimate.exclusions)
    with pytest.raises(ValueError):
        guard.estimate_cost(0)


def test_the_api_key_value_never_appears_in_the_report() -> None:
    result = guard.preflight(_accepted(), scenario="steady")
    assert all(KEY not in line for line in result.report + result.refusals)


def test_locust_host_must_equal_the_declared_target() -> None:
    target, _ = guard.parse_target("http://127.0.0.1:8000")
    assert target is not None
    assert guard.host_matches(target, "http://127.0.0.1:8000/") is None
    assert guard.host_matches(target, "http://127.0.0.1:8001") is not None
    assert guard.host_matches(target, "https://127.0.0.1:8000") is not None
    assert guard.host_matches(target, None) is not None


def test_locust_run_time_must_equal_the_declared_duration() -> None:
    assert guard.run_time_matches(600, 600) is None
    assert guard.run_time_matches(600, 601) is not None
    assert guard.run_time_matches(600, None) is not None
    assert guard.run_time_matches(600, "600") is not None  # parsed by the caller first
