"""Backlog-driven GPU scale-out: the arithmetic and the hint cadence."""
from __future__ import annotations

import pytest

from scr.integrations.gpu_scale import BacklogScaleController, GpuScaleSettings, desired_containers


def test_the_owner_burst_needs_three_containers_at_the_measured_rate() -> None:
    settings = GpuScaleSettings(enabled=True)
    assert settings.drain_seconds == 240
    assert desired_containers(3500, settings) == 3  # 3500 / (5 x 240) = 2.9
    assert desired_containers(300, settings) == 0  # one container is Modal's normal wake
    assert desired_containers(0, settings) == 0
    assert desired_containers(100_000, settings) == 4  # the ceiling


@pytest.mark.parametrize("field,value", [
    ("max_containers", 0), ("max_containers", 11), ("questions_per_container_per_second", 0),
    ("cold_start_seconds", 480), ("hint_ttl_seconds", 5), ("tick_seconds", 0),
])
def test_invalid_settings_are_refused(field, value) -> None:
    with pytest.raises(ValueError):
        GpuScaleSettings(**{field: value})


def test_settings_read_from_environment() -> None:
    settings = GpuScaleSettings.from_environment({"RAVEN_GPU_SCALE_ENABLED": "true", "RAVEN_GPU_SCALE_MAX_CONTAINERS": "3"})
    assert settings.enabled and settings.max_containers == 3
    with pytest.raises(ValueError):
        GpuScaleSettings.from_environment({"RAVEN_GPU_SCALE_ENABLED": "yes"})


class FakeScaler:
    def __init__(self, ok: bool = True) -> None:
        self.calls: list[tuple[int, int]] = []
        self.ok = ok

    async def request(self, *, min_containers: int, ttl_seconds: int) -> bool:
        self.calls.append((min_containers, ttl_seconds))
        return self.ok


@pytest.mark.anyio
async def test_one_hint_per_change_a_renewal_and_a_release() -> None:
    now = [0.0]
    scaler = FakeScaler()
    controller = BacklogScaleController(settings=GpuScaleSettings(enabled=True), scaler=scaler, clock=lambda: now[0])
    assert await controller.tick(3500) == 3
    assert await controller.tick(3400) is None  # same floor, not yet due
    assert await controller.tick(1000) is None  # keep the floor while draining
    now[0] = 301.0
    assert await controller.tick(2000) == 3  # renewed before the 600 s expiry
    assert await controller.tick(0) == 0  # released
    assert scaler.calls == [(3, 600), (3, 600), (0, 600)]


@pytest.mark.anyio
async def test_disabled_sends_nothing_and_a_failed_hint_is_retried() -> None:
    scaler = FakeScaler()
    assert await BacklogScaleController(settings=GpuScaleSettings(), scaler=scaler).tick(3500) is None
    assert scaler.calls == []
    failing = FakeScaler(ok=False)
    controller = BacklogScaleController(settings=GpuScaleSettings(enabled=True), scaler=failing)
    assert await controller.tick(3500) is None
    assert await controller.tick(3500) is None
    assert len(failing.calls) == 2
