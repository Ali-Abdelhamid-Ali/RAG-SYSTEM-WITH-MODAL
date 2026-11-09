"""Tracked deploy profiles of the query-path GPU app (plan 2026-11-08, phase 5A)."""

from __future__ import annotations

import pytest

from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.profiles import (
    DEFAULT_PROFILE, PROFILES, ProfileConflict, apply_profile, profile_environment,
)


def test_production_deploys_on_l40s_and_is_a_valid_settings_set():
    environment = profile_environment("production")
    assert environment["RAG_QUERY_MODAL_GPU"] == "L40S" and DEFAULT_PROFILE == "production"
    assert QueryPathSettings.from_env(environment).modal_gpu == "L40S"


def test_every_profile_names_only_real_settings():
    for name in PROFILES:
        assert profile_environment(name)


def test_a_conflicting_environment_value_is_refused_and_an_equal_one_kept():
    with pytest.raises(ProfileConflict):
        apply_profile({"RAG_QUERY_MODAL_GPU": "L4"}, "production")
    merged = apply_profile({"RAG_QUERY_MODAL_GPU": "L40S", "OTHER": "1"}, "production")
    assert merged == {"RAG_QUERY_MODAL_GPU": "L40S", "OTHER": "1"}
    assert apply_profile({}, "production")["RAG_QUERY_MODAL_GPU"] == "L40S"


def test_an_unknown_profile_is_refused():
    with pytest.raises(ValueError):
        profile_environment("staging")


@pytest.mark.parametrize("name", ["capacity-300", "capacity-300-fp8kv"])
def test_the_capacity_profiles_take_three_hundred_questions_on_one_container(name):
    settings = QueryPathSettings.from_env(profile_environment(name))
    assert settings.modal_gpu == "L40S" and settings.max_containers == 1
    assert settings.max_inputs >= 300 and settings.target_inputs >= 300
    # Each question holds one embedding and one rerank queue position at most.
    assert settings.gpu_semaphore + settings.max_queue_depth >= 2 * 300
    assert settings.sglang_cuda_graph_max_batch_size <= settings.sglang_max_running_requests <= settings.max_inputs


def test_production_is_unchanged_until_the_capacity_profile_is_measured():
    assert profile_environment("production") == {"RAG_QUERY_MODAL_GPU": "L40S"}
