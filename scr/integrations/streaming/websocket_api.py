"""Authenticated Raven relay WebSocket endpoint, never a browser endpoint."""

from __future__ import annotations

import asyncio
import contextlib
import json
from uuid import UUID

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from scr.integrations.service_auth import require_service_websocket
from scr.shared.service_auth import ServicePurpose

from .contracts import STREAM_VERSION, RavenStreamEvent, RavenStreamSettings
from .event_store import RavenStreamEventStore

router = APIRouter()
_POLL_SECONDS = 0.15


async def _send(websocket: WebSocket, lock: asyncio.Lock, payload: dict) -> None:
    async with lock:
        await asyncio.wait_for(websocket.send_json(payload), timeout=5)


def _gap(snapshot: RavenStreamEvent) -> dict[str, object]:
    """A normal event envelope so relay validation cannot confuse it with data."""
    return snapshot.model_copy(update={"type": "gap", "state": "reset_required", "text": None}).model_dump(
        mode="json", exclude_none=True
    )


@router.websocket("/v1/raven/stream")
async def raven_stream(websocket: WebSocket) -> None:
    settings: RavenStreamSettings | None = getattr(websocket.app.state, "raven_stream_settings", None)
    store: RavenStreamEventStore | None = getattr(websocket.app.state, "raven_stream_store", None)
    if settings is None or store is None or not settings.enabled:
        await websocket.close(code=1008)
        return
    try:
        # The signed handshake is intentionally short lived. The relay must
        # reconnect at most every configured lease (<=60s), which reloads a
        # revoked/retired key before any new subscriptions are accepted.
        await require_service_websocket(
            websocket,
            purpose=ServicePurpose.STREAM_RELAY,
            expected_site=settings.site,
            legacy_token=settings.service_token,
        )
    except HTTPException:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    # A relay can subscribe just before its acceptance response's best-effort
    # Redis registration becomes visible.  Keep that bounded pending request;
    # it never queries durable job state or grants a browser discovery path.
    # The generation changes on every subscribe, including a re-subscribe to
    # the same job.  A pump iteration can await Redis while the receive loop
    # removes or replaces that subscription, so epoch/cursor alone are not a
    # sufficient identity fence.
    subscribed: dict[UUID, tuple[int, str | None, int]] = {}
    next_subscription_generation = 0
    send_lock = asyncio.Lock()
    stopped = asyncio.Event()

    async def _send_if_current(job_id: UUID, generation: int, payload: dict) -> bool:
        """Send only for the subscription identity observed before store I/O.

        An unsubscribe that reaches the receive loop while the store is being
        queried wins.  If it arrives after a backpressured socket write has
        begun, that one packet cannot be unsent, but it cannot recreate or
        advance the removed subscription.
        """

        async with send_lock:
            current = subscribed.get(job_id)
            if current is None or current[0] != generation:
                return False
            await asyncio.wait_for(websocket.send_json(payload), timeout=5)
            current = subscribed.get(job_id)
            return current is not None and current[0] == generation

    async def _advance_if_current(job_id: UUID, generation: int, epoch: str, cursor: int) -> bool:
        # Recheck under the same lock after delivery.  This avoids recreating
        # an entry removed or replaced while an awaited send was in progress.
        async with send_lock:
            current = subscribed.get(job_id)
            if current is None or current[0] != generation:
                return False
            subscribed[job_id] = (generation, epoch, cursor)
            return True

    async def pump() -> None:
        """Bounded shared-store polling; no database query is made per delta."""
        try:
            while not stopped.is_set():
                for job_id, (generation, epoch, cursor) in tuple(subscribed.items()):
                    snapshot = await store.snapshot(job_id=job_id, site=settings.site)
                    if snapshot is None:
                        continue
                    if epoch is None:
                        if await _send_if_current(job_id, generation, snapshot.model_dump(mode="json", exclude_none=True)):
                            await _advance_if_current(job_id, generation, snapshot.epoch, snapshot.seq)
                        continue
                    gap, events = await store.events_after(job_id=job_id, site=settings.site, after=cursor, after_epoch=epoch)
                    if gap:
                        if not await _send_if_current(job_id, generation, _gap(snapshot)):
                            continue
                        if not await _send_if_current(job_id, generation, snapshot.model_dump(mode="json", exclude_none=True)):
                            continue
                        await _advance_if_current(job_id, generation, snapshot.epoch, snapshot.seq)
                        continue
                    for event in events:
                        if not await _send_if_current(job_id, generation, event.model_dump(mode="json", exclude_none=True)):
                            break
                        if not await _advance_if_current(job_id, generation, event.epoch, event.seq):
                            break
                await asyncio.sleep(_POLL_SECONDS)
        # A malformed/invalid stream record is a store-side transport failure
        # for this relay connection.  It must close deterministically instead
        # of leaving the receive loop waiting after its pump task died.
        # Cancellation is intentionally excluded so shutdown keeps its normal
        # cancellation semantics.
        except (WebSocketDisconnect, RuntimeError, TimeoutError, OSError, ValueError):
            stopped.set()
            with contextlib.suppress(Exception):
                await websocket.close(code=1013)

    pump_task = asyncio.create_task(pump())
    try:
        async with asyncio.timeout(
            getattr(getattr(websocket.app.state, "raven_service_auth_settings", None), "websocket_lease_seconds", 60)
        ):
            while True:
                raw = await websocket.receive_text()
                if len(raw.encode("utf-8")) > settings.max_frame_bytes:
                    await websocket.close(code=1009)
                    return
                try:
                    command = json.loads(raw)
                    if not isinstance(command, dict) or command.get("version") != STREAM_VERSION:
                        raise ValueError
                    job_id = UUID(str(command.get("job_id", "")))
                    action = command.get("action")
                    after = command.get("after")
                    epoch = command.get("epoch")
                    if epoch is not None and (not isinstance(epoch, str) or len(epoch) > 64):
                        raise ValueError
                    if after is not None and (isinstance(after, bool) or not isinstance(after, int) or after < 0):
                        raise ValueError
                except (ValueError, TypeError, json.JSONDecodeError):
                    await _send(websocket, send_lock, {"version": STREAM_VERSION, "type": "error", "code": "invalid_command"})
                    continue
                if action == "unsubscribe":
                    async with send_lock:
                        subscribed.pop(job_id, None)
                    continue
                if action != "subscribe" or (job_id not in subscribed and len(subscribed) >= settings.max_subscriptions):
                    await _send(websocket, send_lock, {"version": STREAM_VERSION, "type": "error", "code": "subscription_rejected"})
                    continue
                # An unregistered id has no snapshot.  The site-bound relay learns
                # ids from its own acceptance receipt; it cannot use this socket as
                # a database job-discovery oracle.
                next_subscription_generation += 1
                generation = next_subscription_generation
                # Invalidate an older subscription before yielding to the
                # store for a same-job re-subscribe.
                async with send_lock:
                    subscribed.pop(job_id, None)
                snapshot = await store.snapshot(job_id=job_id, site=settings.site)
                if snapshot is None:
                    await _send(websocket, send_lock, {"version": STREAM_VERSION, "type": "snapshot", "job_id": str(job_id), "status": "unavailable"})
                    async with send_lock:
                        subscribed[job_id] = (generation, None, after or 0)
                    continue
                if after is None:
                    # Do not expose this subscription to the poller until the
                    # baseline snapshot is on the socket.  A later event is
                    # still recoverable because the cursor below is that
                    # snapshot's server sequence.
                    await _send(websocket, send_lock, snapshot.model_dump(mode="json", exclude_none=True))
                    async with send_lock:
                        subscribed[job_id] = (generation, snapshot.epoch, snapshot.seq)
                else:
                    # Keep the initial resume replay private to this receive
                    # turn.  Registering before this fetch can make the pump
                    # request the same cursor concurrently and emit duplicate
                    # or out-of-order events.
                    gap, events = await store.events_after(job_id=job_id, site=settings.site, after=after, after_epoch=epoch)
                    if gap:
                        await _send(websocket, send_lock, _gap(snapshot))
                        await _send(websocket, send_lock, snapshot.model_dump(mode="json", exclude_none=True))
                        cursor = snapshot.seq
                        current_epoch = snapshot.epoch
                    else:
                        cursor = after
                        current_epoch = epoch or snapshot.epoch
                        for event in events:
                            await _send(websocket, send_lock, event.model_dump(mode="json", exclude_none=True))
                            cursor = event.seq
                            current_epoch = event.epoch
                    async with send_lock:
                        subscribed[job_id] = (generation, current_epoch, cursor)
    except TimeoutError:
        with contextlib.suppress(Exception):
            await websocket.close(code=1008)
    except WebSocketDisconnect:
        return
    finally:
        stopped.set()
        pump_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump_task


def install_raven_stream_routes(app) -> None:
    app.include_router(router)
