"""Plan 2026-11-24, Part 6: the experiment app can never become production or hold a warm GPU."""

from __future__ import annotations

import pytest

from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from tools.dev import gpu_experiment as tool


def test_the_environment_forces_the_experiment_name_and_bounds() -> None:
    shell = {"MODAL_PROFILE": "acct", "RAG_QUERY_MIN_CONTAINERS": "3", "RAG_QUERY_MODAL_APP_NAME": "rag-query-path-inference",
             "UNRELATED": "kept"}
    environment = tool.experiment_environment(shell, "burst-3500", {})
    settings = QueryPathSettings.from_env(environment)
    assert settings.modal_app_name == "rag-query-path-inference-exp"
    assert (settings.min_containers, settings.max_containers, settings.buffer_containers) == (0, 1, 0)
    assert settings.allow_scale_to_zero and settings.scaledown_window_seconds == 300
    assert environment["UNRELATED"] == "kept" and environment["MODAL_PROFILE"] == "acct"


def test_overrides_reach_the_settings() -> None:
    overrides = tool.parse_overrides(["sglang_enable_cache_report=true", "sglang_max_running_requests=192"])
    settings = QueryPathSettings.from_env(tool.experiment_environment({}, "burst-3500", overrides))
    assert settings.sglang_enable_cache_report is True
    assert settings.sglang_max_running_requests == 192


@pytest.mark.parametrize("pair", ["max_containers=4", "modal_app_name=rag-query-path-inference", "min_containers=1"])
def test_a_forced_field_cannot_be_overridden(pair: str) -> None:
    with pytest.raises(tool.ExperimentError, match="fixed"):
        tool.parse_overrides([pair])


@pytest.mark.parametrize("pair", ["no_such_setting=1", "missing-equals", "=1"])
def test_malformed_or_unknown_overrides_are_refused(pair: str) -> None:
    with pytest.raises(tool.ExperimentError):
        tool.parse_overrides([pair])


def test_deploy_names_the_experiment_app() -> None:
    command = tool.deploy_command()
    assert command[-2:] == ["--name", "rag-query-path-inference-exp"]
    assert "scr.gpu_modal.query_path_inference.deployment" in command
    assert tool.stop_command()[-1] == "rag-query-path-inference-exp"


def test_plan_contacts_nothing_and_deploy_needs_account_and_yes(monkeypatch, capsys) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("must not run")

    monkeypatch.setattr(tool.subprocess, "run", forbidden)
    assert tool.main(["plan", "--profile", "burst-3500"], environ={}) == 0
    assert "rag-query-path-inference-exp" in capsys.readouterr().out
    assert tool.main(["deploy", "--profile", "burst-3500", "--yes"], environ={}) == 2  # no MODAL_PROFILE
    assert tool.main(["deploy", "--profile", "burst-3500"], environ={"MODAL_PROFILE": "acct"}) == 2  # no --yes
    assert tool.main(["stop"], environ={"MODAL_PROFILE": "acct"}) == 2
