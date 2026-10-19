"""Unit rules for pool admission, priority classes, breaker and rate limits."""

from __future__ import annotations

import asyncio

import pytest

from scr.gpu_modal.gateway.admission import (
    CLOSED,
    HALF_OPEN,
    OPEN,
    AdmissionRefused,
    CircuitBreaker,
    FixedWindowRateLimiter,
    PoolAdmission,
    parse_priority,
)
from scr.gpu_modal.gateway.config import PRIORITY_BATCH, PRIORITY_INTERACTIVE, PoolPlan


def _pool(capacity: int = 4, reserve: int = 2, *, ceilings: dict[str, int] | None = None, wait: float = 0.05,
          waiters: int = 4) -> PoolAdmission:
    routes = ("chat", "embedding")
    ceilings = ceilings or {route: capacity for route in routes}
    plan = PoolPlan(
        label="chat+embedding", upstream="https://pool.invalid", routes=routes, readiness_path="/readyz",
        global_capacity=capacity, global_interactive_reserve=reserve, capacity=capacity,
        interactive_reserve=reserve, route_ceilings=tuple(sorted(ceilings.items())),
    )
    return PoolAdmission(plan, max_waiters=waiters, wait_seconds=wait, batch_retry_after=7)


def test_priority_header_absent_is_interactive_and_only_two_exact_values_exist() -> None:
    assert parse_priority([]) == PRIORITY_INTERACTIVE
    assert parse_priority(["batch"]) == PRIORITY_BATCH
    assert parse_priority([" interactive "]) == PRIORITY_INTERACTIVE
    for bad in (["Batch"], ["BATCH"], ["bulk"], [""], ["batch", "batch"], ["interactive", "batch"]):
        with pytest.raises(ValueError):
            parse_priority(bad)


def test_batch_is_refused_at_the_batch_ceiling_while_interactive_still_has_reserved_slots() -> None:
    async def scenario() -> None:
        pool = _pool(capacity=4, reserve=2)
        batch = [await pool.acquire("embedding", PRIORITY_BATCH) for _ in range(2)]
        with pytest.raises(AdmissionRefused) as refused:
            await pool.acquire("embedding", PRIORITY_BATCH)
        assert (refused.value.reason, refused.value.retry_after) == ("pool_capacity", 7)
        # The two reserved slots are still there for interactive work.
        interactive = [await pool.acquire("chat", PRIORITY_INTERACTIVE) for _ in range(2)]
        assert pool.inflight == 4
        for slot in batch + interactive:
            slot.release()
        assert pool.inflight == 0

    asyncio.run(scenario())


def test_batch_yields_to_interactive_load_not_only_to_its_own_count() -> None:
    """Interactive work alone pushes in-flight to B; batch must then be refused."""

    async def scenario() -> None:
        pool = _pool(capacity=4, reserve=2)
        held = [await pool.acquire("chat", PRIORITY_INTERACTIVE) for _ in range(2)]
        with pytest.raises(AdmissionRefused):
            await pool.acquire("embedding", PRIORITY_BATCH)
        for slot in held:
            slot.release()

    asyncio.run(scenario())


def test_whenever_interactive_is_refused_batch_was_already_refused() -> None:
    """Exhaustive over every in-flight level and class mix of a small pool."""

    async def scenario() -> None:
        for capacity in range(2, 7):
            for reserve in range(1, capacity):
                for interactive_held in range(capacity + 1):
                    for batch_held in range(capacity - reserve + 1):
                        if interactive_held + batch_held > capacity:
                            continue
                        pool = _pool(capacity=capacity, reserve=reserve, wait=0)
                        slots = []
                        for _ in range(batch_held):
                            slots.append(await pool.acquire("embedding", PRIORITY_BATCH))
                        for _ in range(interactive_held):
                            slots.append(await pool.acquire("chat", PRIORITY_INTERACTIVE))
                        interactive_ok = pool._refusal_reason("chat", PRIORITY_INTERACTIVE) is None
                        batch_ok = pool._refusal_reason("embedding", PRIORITY_BATCH) is None
                        assert not (batch_ok and not interactive_ok)
                        assert pool.by_priority[PRIORITY_BATCH] <= capacity - reserve
                        for slot in slots:
                            slot.release()

    asyncio.run(scenario())


def test_batch_never_queues_and_interactive_queue_is_bounded_in_depth_and_time() -> None:
    async def scenario() -> None:
        pool = _pool(capacity=2, reserve=1, wait=0.02, waiters=1)
        held = [await pool.acquire("chat", PRIORITY_INTERACTIVE) for _ in range(2)]
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(AdmissionRefused) as batch:
            await pool.acquire("embedding", PRIORITY_BATCH)
        assert batch.value.retry_after == 7
        assert loop.time() - started < 0.01  # immediate, no queueing
        waiter = asyncio.create_task(pool.acquire("embedding", PRIORITY_INTERACTIVE))
        await asyncio.sleep(0)
        assert pool.queue_depth == 1
        with pytest.raises(AdmissionRefused) as full:
            await pool.acquire("embedding", PRIORITY_INTERACTIVE)
        assert full.value.reason == "queue_full"
        with pytest.raises(AdmissionRefused) as expired:
            await waiter
        assert expired.value.reason == "queue_timeout"
        assert pool.queue_depth == 0
        for slot in held:
            slot.release()

    asyncio.run(scenario())


def test_a_released_slot_is_handed_to_the_oldest_queued_interactive_request() -> None:
    async def scenario() -> None:
        pool = _pool(capacity=2, reserve=1, wait=1.0)
        held = [await pool.acquire("chat", PRIORITY_INTERACTIVE) for _ in range(2)]
        waiter = asyncio.create_task(pool.acquire("embedding", PRIORITY_INTERACTIVE))
        await asyncio.sleep(0)
        held[0].release()
        slot = await asyncio.wait_for(waiter, timeout=0.5)
        assert (slot.route, pool.inflight, pool.queue_depth) == ("embedding", 2, 0)
        slot.release()
        held[1].release()
        held[0].release()  # idempotent: a double release never frees a phantom slot
        assert pool.inflight == 0

    asyncio.run(scenario())


def test_a_cancelled_waiter_leaves_no_slot_and_no_queue_entry() -> None:
    async def scenario() -> None:
        pool = _pool(capacity=2, reserve=1, wait=1.0)
        held = [await pool.acquire("chat", PRIORITY_INTERACTIVE) for _ in range(2)]
        waiter = asyncio.create_task(pool.acquire("chat", PRIORITY_INTERACTIVE))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert (pool.inflight, pool.queue_depth) == (2, 0)
        for slot in held:
            slot.release()
        assert pool.inflight == 0

    asyncio.run(scenario())


def test_route_ceiling_inside_a_shared_pool_keeps_room_for_retrieval() -> None:
    async def scenario() -> None:
        pool = _pool(capacity=4, reserve=1, ceilings={"chat": 2, "embedding": 4}, wait=0)
        chats = [await pool.acquire("chat", PRIORITY_INTERACTIVE) for _ in range(2)]
        with pytest.raises(AdmissionRefused) as refused:
            await pool.acquire("chat", PRIORITY_INTERACTIVE)
        assert refused.value.reason == "queue_full"  # wait=0: interactive refused at once
        assert pool._refusal_reason("chat", PRIORITY_INTERACTIVE) == "route_capacity"
        search = await pool.acquire("embedding", PRIORITY_INTERACTIVE)
        for slot in chats + [search]:
            slot.release()

    asyncio.run(scenario())


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _breaker(clock: _Clock, **overrides: int | float) -> CircuitBreaker:
    options = dict(failure_threshold=3, open_seconds=30.0, half_open_max_probes=1, close_successes=1)
    options.update(overrides)
    return CircuitBreaker("chat", clock=clock, **options)  # type: ignore[arg-type]


def test_breaker_opens_after_the_consecutive_failure_threshold_and_refuses_fast() -> None:
    clock = _Clock()
    breaker = _breaker(clock)
    for _ in range(2):
        breaker.admit().failure()
    breaker.admit().success()  # a success resets the consecutive count
    for _ in range(2):
        breaker.admit().failure()
    assert breaker.state == CLOSED
    breaker.admit().failure()
    assert breaker.state == OPEN
    clock.now += 10
    with pytest.raises(AdmissionRefused) as refused:
        breaker.admit()
    assert (refused.value.reason, refused.value.retry_after) == ("circuit_open", 20)


def test_breaker_half_opens_after_the_window_admits_bounded_trials_and_closes_on_success() -> None:
    clock = _Clock()
    breaker = _breaker(clock, failure_threshold=1)
    breaker.admit().failure()
    clock.now += 30
    assert breaker.state == HALF_OPEN
    trial = breaker.admit()
    with pytest.raises(AdmissionRefused):
        breaker.admit()  # only one concurrent trial
    trial.success()
    assert breaker.state == CLOSED


def test_a_failed_half_open_trial_reopens_for_a_full_window() -> None:
    clock = _Clock()
    breaker = _breaker(clock, failure_threshold=1)
    breaker.admit().failure()
    clock.now += 30
    breaker.admit().failure()
    assert breaker.state == OPEN
    clock.now += 29
    assert breaker.state == OPEN
    clock.now += 1
    assert breaker.state == HALF_OPEN


def test_a_cancelled_permit_records_no_outcome_and_frees_its_trial() -> None:
    clock = _Clock()
    breaker = _breaker(clock, failure_threshold=1)
    breaker.admit().failure()
    clock.now += 30
    breaker.admit().cancel()
    assert breaker.state == HALF_OPEN
    breaker.admit().cancel()  # the trial slot was given back
    failures_before = breaker.consecutive_failures
    for _ in range(5):
        breaker.admit().cancel()
    assert breaker.state == HALF_OPEN
    assert breaker.consecutive_failures == failures_before


def test_close_threshold_requires_the_configured_number_of_trial_successes() -> None:
    clock = _Clock()
    breaker = _breaker(clock, failure_threshold=1, close_successes=2)
    breaker.admit().failure()
    clock.now += 30
    breaker.admit().success()
    assert breaker.state == HALF_OPEN
    breaker.admit().success()
    assert breaker.state == CLOSED


def test_rate_limiter_refuses_batch_while_interactive_still_has_its_reserve() -> None:
    async def scenario() -> None:
        limiter = FixedWindowRateLimiter(limit=4, interactive_reserve=2)
        assert await limiter.check("tenant", PRIORITY_BATCH) is None
        assert await limiter.check("tenant", PRIORITY_BATCH) is None
        assert await limiter.check("tenant", PRIORITY_BATCH) is not None
        assert await limiter.check("tenant", PRIORITY_INTERACTIVE) is None
        assert await limiter.check("tenant", PRIORITY_INTERACTIVE) is None
        assert await limiter.check("tenant", PRIORITY_INTERACTIVE) is not None
        # Tenants are independent.
        assert await limiter.check("other-tenant", PRIORITY_INTERACTIVE) is None

    asyncio.run(scenario())
