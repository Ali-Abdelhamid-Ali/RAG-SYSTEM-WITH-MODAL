from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from scr.integrations.service_auth import SignedServiceAuthMiddleware
from scr.integrations.streaming.contracts import RavenStreamEvent, RavenStreamSettings
import scr.integrations.streaming.websocket_api as websocket_api
from scr.integrations.streaming.websocket_api import install_raven_stream_routes
from scr.shared.service_auth import (
    MAX_SIGNED_BODY_BYTES,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    sign_http_request,
)


class _Replay:
    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        return True


class _EmptyStore:
    async def snapshot(self, *, job_id, site):
        return None

    async def events_after(self, *, job_id, site, after, after_epoch):
        return False, ()


class _ReplayOnce:
    def __init__(self) -> None:
        self._seen: set[str] = set()

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        if key in self._seen:
            return False
        self._seen.add(key)
        return True


class _Store:
    def __init__(self, snapshot: RavenStreamEvent | None, *, gap: bool = False, events: tuple[RavenStreamEvent, ...] = ()) -> None:
        self.snapshot_value = snapshot
        self.gap = gap
        self.events = events
        self.calls: list[tuple[UUID, str, int, str | None]] = []

    async def snapshot(self, *, job_id, site):
        if self.snapshot_value is not None and self.snapshot_value.job_id == job_id and site == self.snapshot_value.site:
            return self.snapshot_value
        return None

    async def events_after(self, *, job_id, site, after, after_epoch):
        self.calls.append((job_id, site, after, after_epoch))
        return self.gap, self.events


def _event(*, job_id: UUID, epoch: str = "epoch-a", seq: int = 3, state: str = "generating") -> RavenStreamEvent:
    return RavenStreamEvent(
        type="snapshot",
        seq=seq,
        epoch=epoch,
        job_id=job_id,
        site="raven.localhost",
        owner_user_id="student-a",
        channel_id="thread-a",
        question_message_id="question-a",
        source_revision=1,
        question_digest="a" * 64,
        reply_message_id=uuid4(),
        state=state,
        text="partial Arabic \u0646\u0635",
    )


def _signed_headers(*, purpose: ServicePurpose = ServicePurpose.STREAM_RELAY, nonce: str = "w" * 24) -> dict[str, str]:
    key = ServiceKey(
        key_id="stream-a" if purpose is ServicePurpose.STREAM_RELAY else "jobs-a",
        purpose=purpose,
        site="raven.localhost",
        secret=b"s" * 32,
    )
    return sign_http_request(
        ServiceAuthRequest(
            method="GET",
            scheme="ws",
            authority="testserver",
            path="/v1/raven/stream",
            query="",
            headers={},
            body=b"",
        ),
        key=key,
        owner_user_id=None,
        channel_id=None,
        nonce=nonce,
    )


def _app(store, *, replay=None, max_subscriptions: int = 32, lease_seconds: int = 60) -> FastAPI:
    stream_key = ServiceKey(
        key_id="stream-a",
        purpose=ServicePurpose.STREAM_RELAY,
        site="raven.localhost",
        secret=b"s" * 32,
    )
    jobs_key = ServiceKey(
        key_id="jobs-a",
        purpose=ServicePurpose.JOBS,
        site="raven.localhost",
        secret=b"s" * 32,
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="testserver",
        keys=(stream_key, jobs_key),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
        websocket_lease_seconds=lease_seconds,
    )
    app.state.raven_service_auth_replay_store = replay or _Replay()
    app.state.raven_stream_settings = RavenStreamSettings(
        enabled=True,
        redis_url="redis://stream:6379/0",
        service_token="x" * 32,
        site="raven.localhost",
        max_subscriptions=max_subscriptions,
    )
    app.state.raven_stream_store = store
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    install_raven_stream_routes(app)
    return app


def _stream_headers() -> dict[str, str]:
    key = ServiceKey(
        key_id="stream-a",
        purpose=ServicePurpose.STREAM_RELAY,
        site="raven.localhost",
        secret=b"s" * 32,
    )
    return sign_http_request(
        ServiceAuthRequest(
            method="GET",
            scheme="ws",
            authority="testserver",
            path="/v1/raven/stream",
            query="",
            headers={},
            body=b"",
        ),
        key=key,
        owner_user_id=None,
        channel_id=None,
        nonce="w" * 24,
    )


def test_stream_rejects_missing_wrong_purpose_and_replayed_signed_handshakes() -> None:
    app = _app(_EmptyStore(), replay=_ReplayOnce())
    headers = _signed_headers(nonce="r" * 24)
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as missing:
            with client.websocket_connect("/v1/raven/stream"):
                pass
        assert missing.value.code == 1008

        with pytest.raises(WebSocketDisconnect) as wrong_purpose:
            with client.websocket_connect("/v1/raven/stream", headers=_signed_headers(purpose=ServicePurpose.JOBS, nonce="s" * 24)):
                pass
        assert wrong_purpose.value.code == 1008

        with client.websocket_connect("/v1/raven/stream", headers=headers):
            pass
        with pytest.raises(WebSocketDisconnect) as replayed:
            with client.websocket_connect("/v1/raven/stream", headers=headers):
                pass
        assert replayed.value.code == 1008


def test_stream_sends_only_site_bound_snapshot_and_handles_invalid_and_capped_subscriptions() -> None:
    job_id = uuid4()
    app = _app(_Store(_event(job_id=job_id)), max_subscriptions=1)
    with TestClient(app) as client:
        with client.websocket_connect("/v1/raven/stream", headers=_signed_headers(nonce="a" * 24)) as socket:
            socket.send_text("not-json")
            assert socket.receive_json() == {"version": 1, "type": "error", "code": "invalid_command"}

            socket.send_json({"version": 1, "action": "subscribe", "job_id": str(job_id)})
            snapshot = socket.receive_json()
            assert snapshot["job_id"] == str(job_id)
            assert snapshot["site"] == "raven.localhost"
            assert snapshot["owner_user_id"] == "student-a"
            assert snapshot["channel_id"] == "thread-a"

            socket.send_json({"version": 1, "action": "subscribe", "job_id": str(uuid4())})
            assert socket.receive_json() == {"version": 1, "type": "error", "code": "subscription_rejected"}


def test_stream_never_returns_foreign_site_snapshot_or_accepts_an_oversized_frame() -> None:
    job_id = uuid4()
    foreign = _event(job_id=job_id).model_copy(update={"site": "other.localhost"})
    app = _app(_Store(foreign))
    with TestClient(app) as client:
        with client.websocket_connect("/v1/raven/stream", headers=_signed_headers(nonce="c" * 24)) as socket:
            socket.send_json({"version": 1, "action": "subscribe", "job_id": str(job_id)})
            assert socket.receive_json() == {
                "version": 1,
                "type": "snapshot",
                "job_id": str(job_id),
                "status": "unavailable",
            }

        with client.websocket_connect("/v1/raven/stream", headers=_signed_headers(nonce="d" * 24)) as socket:
            socket.send_text("x" * 131_073)
            with pytest.raises(WebSocketDisconnect) as oversized:
                socket.receive_json()
    assert oversized.value.code == 1009


def test_stream_enforces_the_configured_32_subscription_cap() -> None:
    app = _app(_EmptyStore(), max_subscriptions=32)
    with TestClient(app) as client:
        with client.websocket_connect("/v1/raven/stream", headers=_signed_headers(nonce="e" * 24)) as socket:
            for _ in range(32):
                job_id = uuid4()
                socket.send_json({"version": 1, "action": "subscribe", "job_id": str(job_id)})
                assert socket.receive_json()["status"] == "unavailable"
            socket.send_json({"version": 1, "action": "subscribe", "job_id": str(uuid4())})
            assert socket.receive_json() == {"version": 1, "type": "error", "code": "subscription_rejected"}


def test_pending_subscription_receives_a_later_snapshot_and_unsubscribe_stops_its_pump() -> None:
    """Registration may precede API acceptance; unsubscribed ids cannot resume delivery."""

    first_job, replacement_job = uuid4(), uuid4()

    class _MutableStore:
        def __init__(self) -> None:
            self.snapshots: dict[UUID, RavenStreamEvent] = {}
            self.calls: list[UUID] = []

        async def snapshot(self, *, job_id, site):
            assert site == "raven.localhost"
            self.calls.append(job_id)
            return self.snapshots.get(job_id)

        async def events_after(self, *, job_id, site, after, after_epoch):
            raise AssertionError("a pending snapshot must be sent before cursor polling")

    store = _MutableStore()
    app = _app(store, max_subscriptions=1)
    with TestClient(app) as client:
        with client.websocket_connect("/v1/raven/stream", headers=_signed_headers(nonce="p" * 24)) as socket:
            socket.send_json({"version": 1, "action": "subscribe", "job_id": str(first_job)})
            assert socket.receive_json() == {
                "version": 1,
                "type": "snapshot",
                "job_id": str(first_job),
                "status": "unavailable",
            }

            # The relay control request can safely arrive before the durable
            # acceptance is visible to its Redis publisher.
            store.snapshots[first_job] = _event(job_id=first_job, seq=4)
            later = socket.receive_json()
            assert later["type"] == "snapshot"
            assert later["job_id"] == str(first_job)
            assert later["seq"] == 4

            socket.send_json({"version": 1, "action": "unsubscribe", "job_id": str(first_job)})
            calls_after_unsubscribe = len(store.calls)
            # Give more than two pump periods. A removed id must no longer be
            # queried, so it cannot emit a late preview after unsubscribe.
            time.sleep(websocket_api._POLL_SECONDS * 3)
            assert len(store.calls) == calls_after_unsubscribe

            # Removing the old id releases the configured single-subscription
            # slot for a different pending job.
            socket.send_json({"version": 1, "action": "subscribe", "job_id": str(replacement_job)})
            assert socket.receive_json() == {
                "version": 1,
                "type": "snapshot",
                "job_id": str(replacement_job),
                "status": "unavailable",
            }


def test_unsubscribe_during_an_inflight_snapshot_never_restores_or_delivers_the_subscription(monkeypatch) -> None:
    """An unsubscribe wins even when the poller already captured its old entry."""

    job_id, replacement_job = uuid4(), uuid4()
    snapshot = _event(job_id=job_id, seq=9)
    replacement_snapshot = _event(job_id=replacement_job, seq=10)

    class _BarrierStore:
        def __init__(self) -> None:
            self.calls: dict[UUID, int] = {}
            self.poll_started = asyncio.Event()
            self.release_poll = asyncio.Event()

        async def snapshot(self, *, job_id: UUID, site: str):
            assert site == snapshot.site
            self.calls[job_id] = self.calls.get(job_id, 0) + 1
            call = self.calls[job_id]
            if job_id == replacement_job:
                # The receive-loop registration remains pending; a later pump
                # iteration makes the replacement subscription observable.
                return None if call == 1 else replacement_snapshot
            assert job_id == snapshot.job_id
            if call == 1:
                # The initial registration cannot see a job that has not
                # reached the publisher yet.
                return None
            if call == 2:
                self.poll_started.set()
                await self.release_poll.wait()
            return snapshot

        async def events_after(self, **_kwargs):  # pragma: no cover - no cursor survives the unsubscribe
            return False, ()

    class _Socket:
        def __init__(self, store: _BarrierStore) -> None:
            self.store = store
            self.app = SimpleNamespace(
                state=SimpleNamespace(
                    raven_stream_settings=RavenStreamSettings(
                        enabled=True,
                        redis_url="redis://stream:6379/0",
                        service_token="x" * 32,
                        site="raven.localhost",
                    ),
                    raven_stream_store=store,
                    raven_service_auth_settings=SimpleNamespace(websocket_lease_seconds=60),
                )
            )
            self.commands: asyncio.Queue[str | None] = asyncio.Queue()
            self.unsubscribe_received = asyncio.Event()
            self.replacement_seen = asyncio.Event()
            self.sent: list[dict] = []
            self.close_codes: list[int] = []

        async def accept(self) -> None:
            return None

        async def receive_text(self) -> str:
            command = await self.commands.get()
            if command is None:
                raise WebSocketDisconnect()
            if json.loads(command).get("action") == "unsubscribe":
                self.unsubscribe_received.set()
            return command

        async def send_json(self, payload: dict) -> None:
            self.sent.append(payload)
            if payload.get("job_id") == str(replacement_job) and payload.get("seq") == replacement_snapshot.seq:
                self.replacement_seen.set()

        async def close(self, *, code: int) -> None:
            self.close_codes.append(code)

    async def _scenario() -> None:
        store = _BarrierStore()
        socket = _Socket(store)

        async def authenticated(*_args, **_kwargs):
            return object()

        monkeypatch.setattr(websocket_api, "require_service_websocket", authenticated)
        await socket.commands.put(json.dumps({"version": 1, "action": "subscribe", "job_id": str(job_id)}))
        task = asyncio.create_task(websocket_api.raven_stream(socket))
        try:
            await asyncio.wait_for(store.poll_started.wait(), timeout=1)
            await socket.commands.put(json.dumps({"version": 1, "action": "unsubscribe", "job_id": str(job_id)}))
            await asyncio.wait_for(socket.unsubscribe_received.wait(), timeout=1)
            # Let the receive loop remove the entry before releasing the
            # stale poll iteration which captured it earlier.
            await asyncio.sleep(0)
            store.release_poll.set()
            await socket.commands.put(json.dumps({"version": 1, "action": "subscribe", "job_id": str(replacement_job)}))
            # This later pump result proves the connection made progress after
            # the released old poll and that a new subscription remains usable.
            await asyncio.wait_for(socket.replacement_seen.wait(), timeout=1)

            assert not [payload for payload in socket.sent if payload.get("seq") == snapshot.seq]
        finally:
            await socket.commands.put(None)
            await asyncio.wait_for(task, timeout=1)

    asyncio.run(_scenario())


def test_resubscribe_same_job_fences_an_inflight_old_cursor_poll(monkeypatch) -> None:
    """A same-id re-subscribe is a new subscription even with the same cursor."""

    job_id = uuid4()
    snapshot = _event(job_id=job_id, seq=1)
    stale_event = _event(job_id=job_id, seq=2).model_copy(update={"type": "delta", "text": "old poll"})
    fresh_event = _event(job_id=job_id, seq=3).model_copy(update={"type": "delta", "text": "new poll"})

    class _BarrierStore:
        def __init__(self) -> None:
            self.event_poll_started = asyncio.Event()
            self.release_event_poll = asyncio.Event()
            self.event_calls = 0

        async def snapshot(self, *, job_id: UUID, site: str):
            assert (job_id, site) == (snapshot.job_id, snapshot.site)
            return snapshot

        async def events_after(self, *, job_id: UUID, site: str, after: int, after_epoch: str | None):
            assert (job_id, site, after, after_epoch) == (snapshot.job_id, snapshot.site, 1, snapshot.epoch)
            self.event_calls += 1
            if self.event_calls == 1:
                self.event_poll_started.set()
                await self.release_event_poll.wait()
                return False, (stale_event,)
            return False, (fresh_event,)

    class _Socket:
        def __init__(self, store: _BarrierStore) -> None:
            self.store = store
            self.app = SimpleNamespace(
                state=SimpleNamespace(
                    raven_stream_settings=RavenStreamSettings(
                        enabled=True,
                        redis_url="redis://stream:6379/0",
                        service_token="x" * 32,
                        site="raven.localhost",
                    ),
                    raven_stream_store=store,
                    raven_service_auth_settings=SimpleNamespace(websocket_lease_seconds=60),
                )
            )
            self.commands: asyncio.Queue[str | None] = asyncio.Queue()
            self.resubscribe_received = asyncio.Event()
            self.fresh_event_seen = asyncio.Event()
            self.sent: list[dict] = []

        async def accept(self) -> None:
            return None

        async def receive_text(self) -> str:
            command = await self.commands.get()
            if command is None:
                raise WebSocketDisconnect()
            payload = json.loads(command)
            if payload.get("action") == "subscribe" and len(self.sent) > 0:
                self.resubscribe_received.set()
            return command

        async def send_json(self, payload: dict) -> None:
            self.sent.append(payload)
            if payload.get("seq") == fresh_event.seq:
                self.fresh_event_seen.set()

        async def close(self, *, code: int) -> None:  # pragma: no cover - failure-only
            raise AssertionError(f"unexpected close {code}")

    async def _scenario() -> None:
        store = _BarrierStore()
        socket = _Socket(store)

        async def authenticated(*_args, **_kwargs):
            return object()

        monkeypatch.setattr(websocket_api, "require_service_websocket", authenticated)
        command = json.dumps({"version": 1, "action": "subscribe", "job_id": str(job_id)})
        await socket.commands.put(command)
        task = asyncio.create_task(websocket_api.raven_stream(socket))
        try:
            await asyncio.wait_for(store.event_poll_started.wait(), timeout=1)
            await socket.commands.put(json.dumps({"version": 1, "action": "unsubscribe", "job_id": str(job_id)}))
            await socket.commands.put(command)
            await asyncio.wait_for(socket.resubscribe_received.wait(), timeout=1)
            await asyncio.sleep(0)
            store.release_event_poll.set()
            # The later generation polls again and delivers its own event,
            # proving the old barrier result did not stall the new subscriber.
            await asyncio.wait_for(socket.fresh_event_seen.wait(), timeout=1)

            assert not [payload for payload in socket.sent if payload.get("seq") == stale_event.seq]
            assert any(payload.get("seq") == fresh_event.seq for payload in socket.sent)
        finally:
            await socket.commands.put(None)
            await asyncio.wait_for(task, timeout=1)

    asyncio.run(_scenario())


def test_initial_resume_replay_finishes_before_the_pump_observes_its_cursor(monkeypatch) -> None:
    """A resume cursor has one ordered replay before shared polling begins."""

    job_id = uuid4()
    snapshot = _event(job_id=job_id, seq=1)
    replay_event = _event(job_id=job_id, seq=2).model_copy(update={"type": "delta", "text": "replay"})
    later_event = _event(job_id=job_id, seq=3).model_copy(update={"type": "delta", "text": "later"})

    class _BarrierStore:
        def __init__(self) -> None:
            self.replay_started = asyncio.Event()
            self.release_replay = asyncio.Event()
            self.later_sent = asyncio.Event()
            self.calls = 0

        async def snapshot(self, *, job_id: UUID, site: str):
            assert (job_id, site) == (snapshot.job_id, snapshot.site)
            return snapshot

        async def events_after(self, *, job_id: UUID, site: str, after: int, after_epoch: str | None):
            assert (job_id, site, after_epoch) == (snapshot.job_id, snapshot.site, snapshot.epoch)
            self.calls += 1
            if self.calls == 1:
                assert after == 0
                self.replay_started.set()
                await self.release_replay.wait()
                return False, (replay_event,)
            assert after == replay_event.seq
            return False, (later_event,)

    class _Socket:
        def __init__(self, store: _BarrierStore) -> None:
            self.store = store
            self.app = SimpleNamespace(
                state=SimpleNamespace(
                    raven_stream_settings=RavenStreamSettings(
                        enabled=True,
                        redis_url="redis://stream:6379/0",
                        service_token="x" * 32,
                        site="raven.localhost",
                    ),
                    raven_stream_store=store,
                    raven_service_auth_settings=SimpleNamespace(websocket_lease_seconds=60),
                )
            )
            self.commands: asyncio.Queue[str | None] = asyncio.Queue()
            self.sent: list[dict] = []

        async def accept(self) -> None:
            return None

        async def receive_text(self) -> str:
            command = await self.commands.get()
            if command is None:
                raise WebSocketDisconnect()
            return command

        async def send_json(self, payload: dict) -> None:
            self.sent.append(payload)
            if payload.get("seq") == later_event.seq:
                self.store.later_sent.set()

        async def close(self, *, code: int) -> None:  # pragma: no cover - failure-only
            raise AssertionError(f"unexpected close {code}")

    async def _scenario() -> None:
        store = _BarrierStore()
        socket = _Socket(store)

        async def authenticated(*_args, **_kwargs):
            return object()

        monkeypatch.setattr(websocket_api, "require_service_websocket", authenticated)
        await socket.commands.put(
            json.dumps({"version": 1, "action": "subscribe", "job_id": str(job_id), "after": 0, "epoch": snapshot.epoch})
        )
        task = asyncio.create_task(websocket_api.raven_stream(socket))
        try:
            await asyncio.wait_for(store.replay_started.wait(), timeout=1)
            assert store.calls == 1
            store.release_replay.set()
            await asyncio.wait_for(store.later_sent.wait(), timeout=1)
            assert [payload.get("seq") for payload in socket.sent if payload.get("seq") is not None] == [2, 3]
            assert store.calls == 2
        finally:
            await socket.commands.put(None)
            await asyncio.wait_for(task, timeout=1)

    asyncio.run(_scenario())


def test_stream_resume_gap_resets_then_sends_current_snapshot_and_disconnect_cancels_pump() -> None:
    job_id = uuid4()
    snapshot = _event(job_id=job_id, epoch="new-epoch", seq=7, state="committed")
    store = _Store(snapshot, gap=True)
    app = _app(store)
    with TestClient(app) as client:
        with client.websocket_connect("/v1/raven/stream", headers=_signed_headers(nonce="b" * 24)) as socket:
            socket.send_json(
                {
                    "version": 1,
                    "action": "subscribe",
                    "job_id": str(job_id),
                    "after": 2,
                    "epoch": "old-epoch",
                }
            )
            gap = socket.receive_json()
            current = socket.receive_json()
            assert gap["type"] == "gap"
            assert gap["state"] == "reset_required"
            assert gap["epoch"] == "new-epoch"
            assert current["type"] == "snapshot"
            assert current["seq"] == 7
    # The socket context exits without a hanging poll task; the store was used
    # only for this relay-authorized job id and configured site.
    assert store.calls == [(job_id, "raven.localhost", 2, "old-epoch")]


def test_stream_store_decode_failure_closes_the_relay_without_leaking_its_pump(monkeypatch) -> None:
    job_id = uuid4()
    snapshot = _event(job_id=job_id)

    class _InvalidStore:
        def __init__(self) -> None:
            self.snapshot_calls = 0

        async def snapshot(self, *, job_id, site):
            self.snapshot_calls += 1
            if self.snapshot_calls == 1:
                return snapshot
            raise ValueError("malformed stream record")

        async def events_after(self, **_kwargs):  # pragma: no cover - pump fails before cursor read
            return False, ()

    class _Socket:
        def __init__(self) -> None:
            self.app = SimpleNamespace(
                state=SimpleNamespace(
                    raven_stream_settings=RavenStreamSettings(
                        enabled=True,
                        redis_url="redis://stream:6379/0",
                        service_token="x" * 32,
                        site="raven.localhost",
                    ),
                    raven_stream_store=_InvalidStore(),
                    raven_service_auth_settings=SimpleNamespace(websocket_lease_seconds=2),
                )
            )
            self._first = True
            self.closed = asyncio.Event()
            self.close_codes: list[int] = []
            self.sent: list[dict] = []

        async def accept(self) -> None:
            return None

        async def receive_text(self) -> str:
            if self._first:
                self._first = False
                return json.dumps({"version": 1, "action": "subscribe", "job_id": str(job_id)})
            await self.closed.wait()
            raise WebSocketDisconnect()

        async def send_json(self, payload: dict) -> None:
            self.sent.append(payload)

        async def close(self, *, code: int) -> None:
            self.close_codes.append(code)
            self.closed.set()

    socket = _Socket()

    async def authenticated(*_args, **_kwargs):
        return object()

    monkeypatch.setattr(websocket_api, "require_service_websocket", authenticated)
    asyncio.run(websocket_api.raven_stream(socket))

    assert socket.sent[0]["type"] == "snapshot"
    assert socket.close_codes == [1013]


def test_signed_stream_relay_closes_at_the_bounded_key_recheck_lease() -> None:
    """An authenticated relay cannot keep an old key alive beyond 60 seconds.

    This uses a one-second test lease, while production settings validate the
    same path at a maximum of sixty seconds.  The server closes 1008 instead
    of silently accepting further subscriptions after the lease expires.
    """

    key = ServiceKey(
        key_id="stream-a",
        purpose=ServicePurpose.STREAM_RELAY,
        site="raven.localhost",
        secret=b"s" * 32,
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="testserver",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
        websocket_lease_seconds=1,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_stream_settings = RavenStreamSettings(
        enabled=True,
        redis_url="redis://stream:6379/0",
        service_token="x" * 32,
        site="raven.localhost",
    )
    app.state.raven_stream_store = _EmptyStore()
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    install_raven_stream_routes(app)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/raven/stream", headers=_stream_headers()) as socket:
            socket.send_json({"version": 1, "action": "subscribe", "job_id": str(uuid4())})
            assert socket.receive_json()["status"] == "unavailable"
            time.sleep(1.1)
            with pytest.raises(WebSocketDisconnect) as disconnected:
                socket.receive_json()
    assert disconnected.value.code == 1008
