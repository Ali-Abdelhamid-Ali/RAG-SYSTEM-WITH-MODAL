"""``job_done_notify``: settings, the Redis publisher and the one-per-process listener (2026-11-10, B2/B10)."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest

from scr.integrations.assistant_mobile.contract import TERMINAL_JOB_STATES
from scr.integrations.job_done_notify import (
    JOB_DONE_STATES,
    JobDoneListenerUnavailable,
    JobDoneNotifySettings,
    JobDonePublisher,
    JobDoneWaiter,
    RedisJobDoneListener,
    RedisJobDonePublisher,
    job_done_channel,
)

FAST = JobDoneNotifySettings(reconnect_seconds=0.1)


def test_the_final_states_are_the_mobile_contracts_terminal_states() -> None:
    assert JOB_DONE_STATES == TERMINAL_JOB_STATES


def test_settings_have_defaults_env_names_and_ranges() -> None:
    assert JobDoneNotifySettings.from_environment({}) == JobDoneNotifySettings(
        enabled=True, channel_prefix="job_done:", publish_timeout_seconds=1.0, reconnect_seconds=5.0)
    parsed = JobDoneNotifySettings.from_environment({
        "JOB_DONE_NOTIFY_ENABLED": "false", "JOB_DONE_NOTIFY_CHANNEL_PREFIX": "site-a:job_done:",
        "JOB_DONE_NOTIFY_PUBLISH_TIMEOUT_SECONDS": "0.5", "JOB_DONE_NOTIFY_RECONNECT_SECONDS": "2",
    })
    assert parsed == JobDoneNotifySettings(False, "site-a:job_done:", 0.5, 2.0)
    for env in ({"JOB_DONE_NOTIFY_ENABLED": "maybe"}, {"JOB_DONE_NOTIFY_CHANNEL_PREFIX": "bad prefix"},
                {"JOB_DONE_NOTIFY_PUBLISH_TIMEOUT_SECONDS": "11"}, {"JOB_DONE_NOTIFY_RECONNECT_SECONDS": "x"}):
        with pytest.raises(RuntimeError):
            JobDoneNotifySettings.from_environment(env)


# -- publisher ----------------------------------------------------------------------


class _PublishClient:
    def __init__(self, error: Exception | None = None, delay: float = 0.0) -> None:
        self.error, self.delay, self.published = error, delay, []

    async def publish(self, channel: str, message: str) -> int:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        self.published.append((channel, message))
        return 1

    async def aclose(self) -> None:
        return None


def test_the_publisher_announces_the_jobs_own_channel() -> None:
    client = _PublishClient()
    publisher = RedisJobDonePublisher(JobDoneNotifySettings(), client)
    assert isinstance(publisher, JobDonePublisher)
    job_id = uuid4()
    asyncio.run(publisher.publish(job_id))
    assert client.published == [(f"job_done:{job_id}", "1")]
    assert job_done_channel("job_done:", job_id) == f"job_done:{job_id}"


@pytest.mark.parametrize("client", [_PublishClient(error=ConnectionError("redis down")), _PublishClient(delay=5)])
def test_a_redis_failure_or_hang_never_reaches_the_dispatcher(client) -> None:
    publisher = RedisJobDonePublisher(JobDoneNotifySettings(publish_timeout_seconds=0.05), client)
    asyncio.run(publisher.publish(uuid4()))  # no exception, bounded by the timeout
    assert client.published == []


# -- listener -----------------------------------------------------------------------


class _Broker:
    """An in-memory Redis: pattern subscriptions and ``publish``; ``down`` refuses connections."""

    def __init__(self) -> None:
        self.down = False
        self.queues: list[asyncio.Queue[Any]] = []
        self.connections = 0

    def client(self) -> "_Client":
        if self.down:
            raise ConnectionError("redis down")
        self.connections += 1
        return _Client(self)

    async def publish(self, channel: str) -> None:
        for queue in self.queues:
            await queue.put({"type": "pmessage", "pattern": None, "channel": channel.encode(), "data": b"1"})

    async def drop(self) -> None:
        for queue in self.queues:
            await queue.put(ConnectionError("connection lost"))


class _Client:
    def __init__(self, broker: _Broker) -> None:
        self.broker = broker

    def pubsub(self, **_kwargs: Any) -> "_PubSub":
        return _PubSub(self.broker)

    async def aclose(self) -> None:
        return None


class _PubSub:
    def __init__(self, broker: _Broker) -> None:
        self.broker = broker
        self.queue: asyncio.Queue[Any] = asyncio.Queue()

    async def psubscribe(self, pattern: str) -> None:
        assert pattern == "job_done:*"
        self.broker.queues.append(self.queue)

    async def listen(self):
        while True:
            item = await self.queue.get()
            if isinstance(item, Exception):
                self.broker.queues.remove(self.queue)
                raise item
            yield item

    async def aclose(self) -> None:
        if self.queue in self.broker.queues:
            self.broker.queues.remove(self.queue)


async def _until(predicate, seconds: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition never became true"
        await asyncio.sleep(0.005)


def test_a_waiter_wakes_as_soon_as_its_job_is_announced_and_not_for_another_job() -> None:
    async def scenario() -> tuple[bool, bool, float]:
        broker = _Broker()
        listener = RedisJobDoneListener(FAST, broker.client)
        assert isinstance(listener, JobDoneWaiter)
        job_id = uuid4()
        async with listener.subscribe(job_id) as signal:
            await _until(lambda: listener.connected)
            await broker.publish(f"job_done:{uuid4()}")  # someone else's job
            await broker.publish("job_done:not-a-uuid")  # ignored
            other = await signal.wait(0.05)
            started = asyncio.get_running_loop().time()
            asyncio.get_running_loop().call_later(0.02, lambda: asyncio.ensure_future(broker.publish(f"job_done:{job_id}")))
            woke = await signal.wait(5.0)
            elapsed = asyncio.get_running_loop().time() - started
            assert listener.waiting == 1
        assert listener.waiting == 0, "the wait unregisters when its context closes"
        await listener.close()
        return other, woke, elapsed

    other, woke, elapsed = asyncio.run(scenario())
    assert other is False
    assert woke is True and elapsed < 1.0, "woken early, not at the 5 s timeout"


def test_one_connection_serves_every_waiter_of_the_process() -> None:
    async def scenario() -> tuple[int, list[bool]]:
        broker = _Broker()
        listener = RedisJobDoneListener(FAST, broker.client)
        job_ids = [uuid4() for _ in range(50)]
        async with listener.subscribe(job_ids[0]) as first:
            await _until(lambda: listener.connected)
            signals = [first]
            contexts = [listener.subscribe(job_id) for job_id in job_ids[1:]]
            signals += [await context.__aenter__() for context in contexts]
            for job_id in job_ids:
                await broker.publish(f"job_done:{job_id}")
            results = [await signal.wait(1.0) for signal in signals]
            for context in contexts:
                await context.__aexit__(None, None, None)
        await listener.close()
        return broker.connections, results

    connections, results = asyncio.run(scenario())
    assert connections == 1 and all(results)


def test_redis_down_means_every_wait_just_times_out_then_the_listener_comes_back() -> None:
    async def scenario() -> tuple[bool, bool]:
        broker = _Broker()
        broker.down = True
        listener = RedisJobDoneListener(FAST, broker.client)
        job_id = uuid4()
        async with listener.subscribe(job_id) as signal:
            down = await signal.wait(0.05)  # the fallback: the caller re-reads the row
            broker.down = False
            await _until(lambda: listener.connected)
            await broker.drop()  # a lost connection is reconnected too
            await _until(lambda: not listener.connected)
            await _until(lambda: listener.connected)
            await broker.publish(f"job_done:{job_id}")
            back = await signal.wait(1.0)
        await listener.close()
        return down, back

    assert asyncio.run(scenario()) == (False, True)


def test_a_message_that_did_not_end_the_wait_does_not_spin_the_next_one() -> None:
    async def scenario() -> tuple[bool, bool]:
        broker = _Broker()
        listener = RedisJobDoneListener(FAST, broker.client)
        job_id = uuid4()
        async with listener.subscribe(job_id) as signal:
            await _until(lambda: listener.connected)
            await broker.publish(f"job_done:{job_id}")
            first = await signal.wait(1.0)
            second = await signal.wait(0.05)
        await listener.close()
        return first, second

    assert asyncio.run(scenario()) == (True, False)


def test_subscribing_outside_an_event_loop_is_refused() -> None:
    listener = RedisJobDoneListener(FAST, _Broker().client)
    with pytest.raises(JobDoneListenerUnavailable):
        listener._ensure_running()
