from __future__ import annotations

import pytest

from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.deployment import diagnostic_options, server_options, settings_environment


def test_diagnostic_uses_one_l4_and_declared_query_environment_only() -> None:
    settings = QueryPathSettings()
    options = diagnostic_options(settings)
    environment = settings_environment(settings)

    assert options["gpu"] == "L4"
    assert options["timeout"] == settings.startup_timeout_seconds + settings.request_timeout_seconds
    assert options["min_containers"] == 0
    assert options["max_containers"] == 1
    assert options["buffer_containers"] == 0
    assert environment["RAG_QUERY_MIN_CONTAINERS"] == "1"
    assert environment["RAG_QUERY_MAX_CONTAINERS"] == "1"
    assert environment["RAG_QUERY_BUFFER_CONTAINERS"] == "0"
    assert environment["RAG_QUERY_SGLANG_QUANTIZATION"] == "auto"
    assert all("SECRET" not in key for key in environment)
    assert "RAG_QUERY_REQUESTED_SGLANG_QUANTIZATION_OVERRIDE" not in environment


def test_serving_lifecycle_has_separate_startup_and_request_bounds() -> None:
    settings = QueryPathSettings()
    options = server_options(settings)

    assert options["gpu"] == "L4"
    assert options["min_containers"] == options["max_containers"] == 1
    assert options["buffer_containers"] == 0
    assert options["target_concurrency"] == settings.target_inputs == 32
    assert options["startup_timeout"] == settings.startup_timeout_seconds == 900
    assert options["unauthenticated"] is False



@pytest.mark.parametrize("minimum,maximum,buffer", [(0, 1, 0), (2, 2, 0), (1, 1, 1)])
def test_serving_rejects_unapproved_pool_overrides(minimum, maximum, buffer):
    settings = QueryPathSettings(min_containers=minimum, max_containers=maximum, buffer_containers=buffer)
    with pytest.raises(ValueError, match="approved serving pool"):
        server_options(settings)
    # Diagnostic lifecycle remains its explicit one-off bound, not serving overrides.
    options = diagnostic_options(settings)
    assert (options["min_containers"], options["max_containers"], options["buffer_containers"]) == (0, 1, 0)





def test_the_old_content_verification_setting_is_gone():
    assert "verify_medmo_content" not in QueryPathSettings.model_fields
    assert "medmo_content_manifest_sha256" not in QueryPathSettings.model_fields
