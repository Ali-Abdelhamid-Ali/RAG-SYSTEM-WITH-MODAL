from __future__ import annotations

from scr.gpu_modal import config


def test_legacy_gpu_presets_have_explicit_capacity_bounds() -> None:
    assert config.ACTIVE in config.PRESETS
    for preset in config.PRESETS.values():
        assert 0 <= preset["min_containers"] <= preset["max_containers"]
        assert preset["buffer_containers"] <= preset["max_containers"]
