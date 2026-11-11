"""Only one replica sends GPU scale hints (plan 2026-11-11 wave 3.3)."""
from __future__ import annotations

import asyncio

import pytest

from scr.integrations.gpu_scale import GpuScaleSettings, run_scale_loop
from scr.integrations.leader_lease import RedisLeaderLease


class _FakeRedis:
    """Runs the lease script's logic on a dict (key -> (token, expires))."""

    def __init__(self) -> None:
        self.now = 0.0
        self.data: dict[str, tuple[str, float]] = {}
        self.broken = False

    async def eval(self, _script, _numkeys, key, token, ttl_ms):
        if self.broken:
            raise ConnectionError("redis down")
        current = self.data.get(key)
        if current is not None and current[1] <= self.now:
            current = None
        if current is None or current[0] == token:
            self.data[key] = (token, self.now + ttl_ms / 1000)
            return 1
        return 0


def test_one_holder_renews_and_another_takes_over_only_after_expiry() -> None:
    redis = _FakeRedis()
    first = RedisLeaderLease(client=redis, key="k", ttl_seconds=10)
    second = RedisLeaderLease(client=redis, key="k", ttl_seconds=10)

    async def scenario() -> list[bool]:
        seen = [await first.is_leader(), await second.is_leader()]
        redis.now = 9
        seen += [await first.is_leader(), await second.is_leader()]   # renewed to 19
        redis.now = 30
        seen += [await second.is_leader(), await first.is_leader()]   # expired: second takes it
        redis.broken = True
        seen.append(await second.is_leader())                         # Redis down: skip, never run twice
        return seen

    assert asyncio.run(scenario()) == [True, False, True, False, True, False, False]


def test_a_non_leader_never_ticks_and_the_lease_setting_is_bounded() -> None:
    ticks: list[int] = []

    class _Controller:
        async def tick(self, backlog):
            ticks.append(backlog)

    async def backlog():
        return 7

    async def not_leader():
        return False

    async def scenario() -> None:
        task = asyncio.create_task(run_scale_loop(_Controller(), backlog=backlog, tick_seconds=0.01, is_leader=not_leader))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert ticks == []
    assert GpuScaleSettings.from_environment({}).leader_lease_seconds == 0
    with pytest.raises(ValueError):
        GpuScaleSettings.from_environment({"RAVEN_GPU_SCALE_LEADER_LEASE_SECONDS": "5"})   # under two 5 s ticks
