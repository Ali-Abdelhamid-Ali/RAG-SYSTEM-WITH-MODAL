"""The dispatcher's capacity knobs (capacity plan 2026-11-09, phase 3.1)."""

from __future__ import annotations

import asyncio
import threading

import anyio
import pytest

from scr.integrations.raven_job_capacity import (
    MAX_DISPATCH_CONCURRENCY,
    CachedReadinessGate,
    DispatcherCapacitySettings,
    DispatcherThreadLimiters,
)


def test_the_capacity_settings_have_typed_defaults_and_read_each_name_once() -> None:
    defaults = DispatcherCapacitySettings.from_environment({})
    assert defaults == DispatcherCapacitySettings()
    assert (defaults.delivery_concurrency, defaults.retrieval_threads, defaults.raven_threads) == (8, 40, 10)
    assert (defaults.db_threads, defaults.gpu_gate_cache_seconds, defaults.gpu_gate_retry_seconds) == (0, 5.0, 2.0)
    assert defaults.accept_lock_wait_seconds == 30.0
    production = DispatcherCapacitySettings.from_environment({
        "RAVEN_JOB_DELIVERY_CONCURRENCY": "8",
        "RAVEN_JOB_RETRIEVAL_THREADS": "320",
        "RAVEN_JOB_RAVEN_THREADS": "10",
        "RAVEN_JOB_DB_THREADS": "",
        "RAVEN_JOB_GPU_GATE_CACHE_SECONDS": "5",
        "RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS": "30",
    })
    assert production.retrieval_threads == 320 and production.db_threads == 0
    assert MAX_DISPATCH_CONCURRENCY == 512


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("RAVEN_JOB_DELIVERY_CONCURRENCY", "0"),
        ("RAVEN_JOB_DELIVERY_CONCURRENCY", "65"),
        ("RAVEN_JOB_RETRIEVAL_THREADS", "1025"),
        ("RAVEN_JOB_RAVEN_THREADS", "x"),
        ("RAVEN_JOB_DB_THREADS", "-1"),
        ("RAVEN_JOB_GPU_GATE_CACHE_SECONDS", "61"),
        ("RAVEN_JOB_GPU_GATE_RETRY_SECONDS", "0"),
        ("RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS", "121"),
        ("RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS", "nan"),
        ("RAVEN_JOB_DELIVERY_CONCURRENCY", "2.5"),
    ],
)
def test_an_out_of_range_capacity_setting_refuses_startup(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=name):
        DispatcherCapacitySettings.from_environment({name: value})
    with pytest.raises(ValueError):
        DispatcherCapacitySettings(delivery_concurrency=True)  # type: ignore[arg-type]


def test_database_threads_default_to_every_pooled_connection() -> None:
    assert DispatcherCapacitySettings().database_threads(pool_size=20, max_overflow=20) == 40
    assert DispatcherCapacitySettings(db_threads=12).database_threads(pool_size=20, max_overflow=20) == 12


def test_the_gate_reuses_one_answer_for_its_cache_window_and_shares_a_check_in_flight() -> None:
    now = [100.0]
    calls: list[int] = []

    def check() -> bool:
        calls.append(1)
        return len(calls) % 2 == 1

    async def scenario() -> None:
        gate = CachedReadinessGate(check, cache_seconds=5, clock=lambda: now[0])
        assert await asyncio.gather(*(gate.ready() for _ in range(300))) == [True] * 300
        assert len(calls) == 1
        now[0] += 5
        assert await gate.ready() is False and len(calls) == 2
        uncached = CachedReadinessGate(check, cache_seconds=0, clock=lambda: now[0])
        await uncached.ready()
        await uncached.ready()
        assert len(calls) == 4

    asyncio.run(scenario())
    with pytest.raises(ValueError):
        CachedReadinessGate(check, cache_seconds=61)


def test_retrieval_holding_every_one_of_its_threads_never_takes_a_database_thread() -> None:
    """The starvation the plan names: 300 retrievals held anyio's 40 threads."""

    release = threading.Event()

    async def scenario() -> tuple[tuple[int, int], int]:
        limiters = DispatcherThreadLimiters.install(
            DispatcherCapacitySettings(retrieval_threads=3, raven_threads=2), database_threads=2,
        )
        assert anyio.to_thread.current_default_thread_limiter().total_tokens == 2
        assert (limiters.retrieval.total_tokens, limiters.raven.total_tokens) == (3, 2)
        async with anyio.create_task_group() as group:
            for _ in range(6):
                group.start_soon(lambda: anyio.to_thread.run_sync(release.wait, limiter=limiters.retrieval))
            for _ in range(4):
                group.start_soon(lambda: anyio.to_thread.run_sync(release.wait, limiter=limiters.raven))
            await anyio.sleep(0.05)
            busy = (limiters.retrieval.borrowed_tokens, limiters.raven.borrowed_tokens)
            with anyio.fail_after(2):
                # A database call still gets a thread at once.
                answer = await anyio.to_thread.run_sync(lambda: 7)
            release.set()
        return busy, answer

    busy, answer = anyio.run(scenario)
    assert busy == (3, 2) and answer == 7
