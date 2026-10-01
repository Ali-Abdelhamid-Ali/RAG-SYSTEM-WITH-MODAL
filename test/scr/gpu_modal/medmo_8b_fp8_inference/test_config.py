from __future__ import annotations

import pytest

from scr.gpu_modal.medmo_8b_fp8_inference.config import MedMoServingConfig


def test_medmo_config_keeps_the_model_endpoint_authenticated_and_derives_sglang_flags() -> None:
    config = MedMoServingConfig(min_containers=0, max_containers=1, prefix_caching=False, disable_cuda_graph=True)

    assert config.server_options()["unauthenticated"] is False
    assert config.server_options()["min_containers"] == 0
    assert "--disable-radix-cache" in config.sglang_command()
    assert "--disable-cuda-graph" in config.sglang_command()


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "0"])
def test_medmo_config_rejects_invalid_cpu_environment(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("MEDMO_CPU", value)

    with pytest.raises(ValueError, match="MEDMO_CPU"):
        MedMoServingConfig.from_env()


def test_medmo_config_rejects_capacity_that_exceeds_its_maximum() -> None:
    with pytest.raises(ValueError, match="container minimum"):
        MedMoServingConfig(min_containers=2, max_containers=1)
