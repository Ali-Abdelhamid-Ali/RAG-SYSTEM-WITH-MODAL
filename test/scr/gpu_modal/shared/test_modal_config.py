from __future__ import annotations

import pytest

from scr.gpu_modal.shared.modal_config import HttpServiceConfig


def test_http_service_config_keeps_modal_endpoint_authenticated() -> None:
    config = HttpServiceConfig(min_containers=0, max_containers=1)

    assert config.server_options()["unauthenticated"] is False
    assert config.environment("TEST")["TEST_MIN_CONTAINERS"] == "0"


@pytest.mark.parametrize("cpu", [float("nan"), float("inf"), 0.0])
def test_http_service_config_rejects_non_finite_or_nonpositive_cpu(cpu: float) -> None:
    with pytest.raises(ValueError, match="CPU"):
        HttpServiceConfig(cpu=cpu)
