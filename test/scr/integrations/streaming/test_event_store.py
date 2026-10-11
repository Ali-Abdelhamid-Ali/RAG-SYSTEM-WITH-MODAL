from __future__ import annotations

import asyncio
import os
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from scr.integrations.streaming.contracts import (
    MAX_STREAM_TEXT_BYTES,
    MIN_STREAM_FRAME_BYTES,
    RavenStreamEvent,
    RavenStreamSettings,
)
from scr.integrations.streaming.event_store import RavenStreamPublisher, RedisRavenStreamEventStore


@pytest.fixture
def redis_url() -> str:
    value = os.getenv("RAVEN_TEST_STREAM_REDIS_URL")
    if not value or os.getenv("RAVEN_TEST_STREAM_REDIS_DISPOSABLE") != "true":
        pytest.skip(
            "set RAVEN_TEST_STREAM_REDIS_URL and RAVEN_TEST_STREAM_REDIS_DISPOSABLE=true "
            "for the named disposable loopback Redis fixture"
        )
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise pytest.UsageError("RAVEN_TEST_STREAM_REDIS_URL must name the disposable loopback Redis fixture") from error
    if (
        parsed.scheme != "redis"
        or parsed.hostname != "127.0.0.1"
        or port != 16379
        or parsed.path != "/15"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise pytest.UsageError(
            "RAVEN_TEST_STREAM_REDIS_URL must be exactly a credential-free redis://127.0.0.1:16379/15 disposable fixture"
        )
    return value


def _settings(
    redis_url: str, *, stream_maxlen: int = 2, snapshot_ttl_seconds: int = 60
) -> RavenStreamSettings:
    return RavenStreamSettings(
        enabled=True,
        redis_url=redis_url,
        service_token="s" * 32,
        site="stream.test",
        stream_maxlen=stream_maxlen,
        snapshot_ttl_seconds=snapshot_ttl_seconds,
    )


def _event(
    *,
    job_id,
    reply_message_id,
    event_type: str,
    text: str | None = None,
    state: str | None = None,
) -> RavenStreamEvent:
    return RavenStreamEvent(
        type=event_type,
        seq=0,
        job_id=job_id,
        site="stream.test",
        owner_user_id="synthetic-student",
        channel_id="synthetic-channel",
        question_message_id="synthetic-question",
        source_revision=1,
        question_digest="a" * 64,
        reply_message_id=reply_message_id,
        text=text,
        state=state,
    )


def test_preview_publisher_is_an_explicit_noop_when_disabled_and_propagates_store_failure() -> None:
    event = _event(job_id=uuid4(), reply_message_id=uuid4(), event_type="started", state="generating")
    disabled = RavenStreamPublisher(None)
    assert disabled.enabled is False
    assert asyncio.run(disabled.publish(event)) is None

    class _FailingStore:
        async def publish(self, _event):
            raise OSError("synthetic preview transport outage")

    enabled = RavenStreamPublisher(_FailingStore())
    assert enabled.enabled is True
    with pytest.raises(OSError, match="preview transport"):
        asyncio.run(enabled.publish(event))


@pytest.mark.integration
def test_redis_store_keeps_full_bounded_cumulative_snapshot_and_detects_trim(redis_url: str) -> None:
    asyncio.run(_cumulative_snapshot_case(redis_url))


async def _cumulative_snapshot_case(redis_url: str) -> None:
    """A disposable Redis instance preserves ordered deltas up to the public answer limit."""

    settings = _settings(redis_url)
    store = RedisRavenStreamEventStore(settings)
    job_id = uuid4()
    reply_message_id = uuid4()
    try:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        started = await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type="started", state="generating")
        )
        first = await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type="delta", text="أ\n" * 7_500, state="generating")
        )
        second = await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type="delta", text="ب" * 18_750, state="generating")
        )
        snapshot = await store.snapshot(job_id=job_id, site="stream.test")
        assert snapshot is not None
        assert snapshot.type == "snapshot"
        assert snapshot.text == ("أ\n" * 7_500) + ("ب" * 18_750)
        assert len(snapshot.text.encode("utf-8")) == MAX_STREAM_TEXT_BYTES
        assert snapshot.seq == second.seq

        # The stream tail is intentionally trimmed, while the full bounded
        # recovery snapshot remains available and signals the resume gap.
        gap, events = await store.events_after(job_id=job_id, site="stream.test", after=0, after_epoch=started.epoch)
        assert gap is True
        assert [event.seq for event in events] == [first.seq, second.seq]

        # A third byte would exceed the contract's cumulative answer cap. Lua
        # rejects before sequence/stream/snapshot mutation: no silent preview
        # truncation and no corruption of the recovery snapshot.
        with pytest.raises(Exception, match="cumulative stream text exceeds limit"):
            await store.publish(
                _event(job_id=job_id, reply_message_id=reply_message_id, event_type="delta", text="x", state="generating")
            )
        unchanged = await store.snapshot(job_id=job_id, site="stream.test")
        assert unchanged is not None and unchanged.seq == second.seq and unchanged.text == snapshot.text
    finally:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        await store.close()


@pytest.mark.integration
def test_redis_store_terminal_committed_snapshot_suppresses_late_preview(redis_url: str) -> None:
    asyncio.run(_terminal_snapshot_case(redis_url))


async def _terminal_snapshot_case(redis_url: str) -> None:
    """A post-commit delta cannot overwrite the terminal delivery preview."""

    store = RedisRavenStreamEventStore(_settings(redis_url))
    job_id = uuid4()
    reply_message_id = uuid4()
    try:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        await store.publish(
            _event(
                job_id=job_id,
                reply_message_id=reply_message_id,
                event_type="generation_finished",
                text="durable preview",
                state="answered",
            )
        )
        committed = await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type="committed", state="delivered")
        )
        late = await store.publish(
            _event(
                job_id=job_id,
                reply_message_id=reply_message_id,
                event_type="delta",
                text=" must not appear",
                state="generating",
            )
        )
        snapshot = await store.snapshot(job_id=job_id, site="stream.test")
        assert snapshot is not None
        assert snapshot.state == "delivered"
        assert snapshot.text == "durable preview"
        assert late.seq == committed.seq
    finally:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        await store.close()


@pytest.mark.integration
@pytest.mark.parametrize("terminal_type", ["failed", "uncertain"])
def test_redis_store_terminal_failure_snapshots_keep_received_text(redis_url: str, terminal_type: str) -> None:
    asyncio.run(_terminal_failure_snapshot_case(redis_url, terminal_type=terminal_type))


async def _terminal_failure_snapshot_case(redis_url: str, *, terminal_type: str) -> None:
    store = RedisRavenStreamEventStore(_settings(redis_url))
    job_id, reply_message_id = uuid4(), uuid4()
    try:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type="delta", text="received prefix", state="generating")
        )
        terminal = await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type=terminal_type, state=terminal_type)
        )
        snapshot = await store.snapshot(job_id=job_id, site="stream.test")
        assert snapshot is not None
        assert snapshot.state == terminal_type
        assert snapshot.text == "received prefix"
        # A late preview cannot erase the useful received text of a terminal
        # failure/uncertainty state.
        late = await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type="delta", text=" late", state="generating")
        )
        assert late.seq == terminal.seq
        unchanged = await store.snapshot(job_id=job_id, site="stream.test")
        assert unchanged is not None and unchanged.text == "received prefix"
    finally:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        await store.close()


@pytest.mark.integration
def test_redis_store_isolates_foreign_site_and_signals_gap_after_a_new_epoch(redis_url: str) -> None:
    asyncio.run(_foreign_site_and_epoch_case(redis_url))


async def _foreign_site_and_epoch_case(redis_url: str) -> None:
    store = RedisRavenStreamEventStore(_settings(redis_url))
    job_id, reply_message_id = uuid4(), uuid4()
    try:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        first = await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type="started", state="generating")
        )
        assert await store.snapshot(job_id=job_id, site="other.test") is None
        assert await store.events_after(job_id=job_id, site="other.test", after=0, after_epoch=first.epoch) == (False, [])
        with pytest.raises(ValueError, match="site does not match"):
            await store.publish(
                _event(job_id=job_id, reply_message_id=reply_message_id, event_type="delta", text="no", state="generating")
                .model_copy(update={"site": "other.test"})
            )

        # Remove only this test UUID's keys. A later publish has a different
        # epoch, so a relay resuming with the old epoch must reset its view.
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        second = await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type="started", state="generating")
        )
        gap, events = await store.events_after(job_id=job_id, site="stream.test", after=first.seq, after_epoch=first.epoch)
        assert second.epoch != first.epoch
        assert gap is True
        # Sequence numbers restart with a new epoch. The relay sees ``gap``
        # and reloads the snapshot rather than treating the old cursor as a
        # compatible event cursor.
        assert events == []
    finally:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        await store.close()


@pytest.mark.integration
def test_redis_store_expiry_removes_only_its_uuid_scoped_recovery_state(redis_url: str) -> None:
    asyncio.run(_expiry_case(redis_url))


async def _expiry_case(redis_url: str) -> None:
    store = RedisRavenStreamEventStore(_settings(redis_url, snapshot_ttl_seconds=1))
    job_id, reply_message_id = uuid4(), uuid4()
    try:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        await store.publish(
            _event(job_id=job_id, reply_message_id=reply_message_id, event_type="started", state="generating")
        )
        await asyncio.sleep(1.2)
        assert await store.snapshot(job_id=job_id, site="stream.test") is None
        assert await store.events_after(job_id=job_id, site="stream.test", after=0, after_epoch=None) == (False, [])
    finally:
        await store._client.delete(
            store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id)
        )
        await store.close()


@pytest.mark.integration
def test_redis_stream_records_keep_their_own_type_and_fragment_text(redis_url: str) -> None:
    asyncio.run(_own_type_case(redis_url))


async def _own_type_case(redis_url: str) -> None:
    """Each XADD record is the published event, not the recovery snapshot.

    ``local snapshot = event`` in the Lua script aliased one table, so the
    snapshot rewrite retyped every record ``snapshot`` and replaced a delta's
    fragment with the cumulative text.  The relay then never saw
    ``committed`` and never marked a subscription terminal, and the frontend
    (which appends a delta) would have doubled the preview.
    """

    import json

    store = RedisRavenStreamEventStore(_settings(redis_url, stream_maxlen=16))
    job_id, reply_message_id = uuid4(), uuid4()
    keys = (store._sequence_key(job_id), store._stream_key(job_id), store._snapshot_key(job_id), store._epoch_key(job_id))
    try:
        await store._client.delete(*keys)
        published = [
            await store.publish(_event(job_id=job_id, reply_message_id=reply_message_id, event_type=kind, text=text, state=state))
            for kind, text, state in (
                ("started", None, "generating"),
                ("delta", "Oxygen ", "generating"),
                ("delta", "transport", "generating"),
                ("generation_finished", "Oxygen transport", "answered"),
                ("committed", None, "delivered"),
            )
        ]
        assert [event.type for event in published] == ["started", "delta", "delta", "generation_finished", "committed"]
        rows = await store._client.xrange(store._stream_key(job_id))
        records = [json.loads(fields["event"]) for _, fields in rows]
        assert [(record["type"], record.get("text")) for record in records] == [
            ("started", None),
            ("delta", "Oxygen "),
            ("delta", "transport"),
            ("generation_finished", "Oxygen transport"),
            ("committed", None),
        ]
        gap, events = await store.events_after(job_id=job_id, site="stream.test", after=0, after_epoch=published[0].epoch)
        assert gap is False and events[-1].type == "committed" and events[-1].state == "delivered"
        snapshot = await store.snapshot(job_id=job_id, site="stream.test")
        assert snapshot is not None
        assert (snapshot.type, snapshot.state, snapshot.text, snapshot.seq) == (
            "snapshot", "delivered", "Oxygen transport", published[-1].seq
        )
    finally:
        await store._client.delete(*keys)
        await store.close()
