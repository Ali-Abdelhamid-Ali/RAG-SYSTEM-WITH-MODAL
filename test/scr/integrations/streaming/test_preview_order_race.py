"""Ordering and cancellation of native streaming previews."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.integrations.raven_job_service import RavenJobDispatcher, _PreviewDeltaBuffer
from scr.integrations.streaming.contracts import RavenStreamSettings
from scr.integrations.streaming.event_store import RavenStreamPublisher, RedisRavenStreamEventStore
from test.api_flow._fakes import FakeRedis, FakeRedisServer


def _setup():
    settings = RavenStreamSettings(site="synthetic.test", redis_url="redis://synthetic",
                                   enabled=True, service_token="s" * 32)
    store = RedisRavenStreamEventStore.__new__(RedisRavenStreamEventStore)
    store._settings = settings
    store._client = FakeRedis(FakeRedisServer("redis://synthetic"))
    dispatcher = RavenJobDispatcher.__new__(RavenJobDispatcher)
    dispatcher._stream_publisher = RavenStreamPublisher(store)
    job = SimpleNamespace(id=uuid4(), site=settings.site, owner_user_id="student@example.invalid",
                          owner_identity_epoch="a" * 64, channel_id="dm", question_message_id="question",
                          question_digest="b" * 64, source_revision=0, reply_message_id=None, kind="answer")
    return dispatcher, store, job


async def _events(store, job):
    _, events = await store.events_after(job_id=job.id, site=job.site, after=0, after_epoch=None)
    return events


@pytest.mark.anyio
async def test_started_precedes_queued_delta_and_preserves_snapshot():
    dispatcher, store, job = _setup()
    started = asyncio.Event()
    release = asyncio.Event()
    real_publish = dispatcher._stream_publisher.publish

    async def delayed(event):
        if event.type == "started":
            started.set()
            await release.wait()
        return await real_publish(event)

    dispatcher._stream_publisher = SimpleNamespace(publish=delayed)
    buffer = _PreviewDeltaBuffer(dispatcher, job)
    try:
        buffer.start()
        async with asyncio.timeout(2):
            await started.wait()
            await buffer.push("fragment")
            assert await _events(store, job) == []
            release.set()
            while True:
                snapshot = await store.snapshot(job_id=job.id, site=job.site)
                if snapshot and snapshot.text == "fragment":
                    break
                await asyncio.sleep(0.01)
        assert [event.type for event in await _events(store, job)] == ["started", "delta"]
        assert snapshot.text == "fragment"
    finally:
        release.set()
        await buffer.close()


@pytest.mark.anyio
async def test_blocked_started_never_blocks_push_or_emits_after_close():
    dispatcher, store, job = _setup()
    started = asyncio.Event()
    release = asyncio.Event()
    real_publish = dispatcher._stream_publisher.publish

    async def blocked(event):
        if event.type == "started":
            started.set()
            await release.wait()
        return await real_publish(event)

    dispatcher._stream_publisher = SimpleNamespace(publish=blocked)
    buffer = _PreviewDeltaBuffer(dispatcher, job)
    buffer.start()
    try:
        async with asyncio.timeout(2):
            await started.wait()
            for _ in range(buffer._MAX_QUEUE + 5):
                await buffer.push("x")
            assert buffer._queue.qsize() == buffer._MAX_QUEUE
            await buffer.close()
            release.set()
            await asyncio.sleep(0)
            assert await _events(store, job) == []
    finally:
        release.set()
        await buffer.close()


@pytest.mark.anyio
async def test_failed_started_suppresses_deltas():
    dispatcher, store, job = _setup()

    async def failed(_event):
        raise RuntimeError("synthetic preview outage")

    dispatcher._stream_publisher = SimpleNamespace(publish=failed)
    buffer = _PreviewDeltaBuffer(dispatcher, job)
    buffer.start()
    try:
        await buffer.push("fragment")
        async with asyncio.timeout(2):
            await buffer._task
        assert buffer._unavailable
        assert await _events(store, job) == []
    finally:
        await buffer.close()
