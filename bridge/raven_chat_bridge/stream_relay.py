"""Dedicated, server-side Raven stream relay.

The browser never opens FastAPI's WebSocket or sees its service credential. A
separate relay process owns bounded multiplexed subscriptions and forwards only
validated preview events through Frappe realtime. Raven's normal committed
message callback remains the durable source of truth.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import socket
from contextlib import suppress
from dataclasses import dataclass, field, replace
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from .timing import BridgeTiming

STREAM_VERSION = 1
MAX_SUBSCRIPTIONS = 32  # FastAPI's per-WebSocket hard limit; capacity is explicit.
MAX_CONTROL_BYTES = 8_192
# Keep this transport ceiling aligned with FastAPI's
# ``MIN_STREAM_FRAME_BYTES``. A 60 KiB answer can grow beyond 65 KiB after
# JSON escaping inside a reconnect snapshot, so the relay must accept the
# complete verified envelope rather than disconnecting mid-recovery.
MAX_FRAME_BYTES = 131_072
MAX_EVENT_TEXT_BYTES = 60_000
TERMINAL_TYPES = frozenset({"committed", "failed", "uncertain"})
EVENT_TYPES = frozenset({"snapshot", "gap", "started", "delta", "generation_finished", *TERMINAL_TYPES})
_ANSWER_OUTCOMES = frozenset({"model", "no_context", "clarification", "outside_sources"})
_FINISH_REASONS = frozenset({"stop", "length", "content_filter", "unknown"})
_FALLBACK_STATUSES = frozenset({"none", "reranker_fallback", "rewrite_fallback", "no_context", "clarification"})


class StreamRelayError(RuntimeError):
    """Safe error: never disclose upstream addresses, tokens, or user content."""


@dataclass(frozen=True, slots=True)
class StreamSubscription:
    """Derived on the Raven server; no field comes from browser owner claims."""

    job_id: str
    site: str
    owner_user_id: str
    channel_id: str
    question_message_id: str
    bot_id: str
    question_digest: str
    source_revision: int = 0
    reply_message_id: str | None = None
    after: int = 0
    epoch: str | None = None

    def __post_init__(self) -> None:
        _uuid(self.job_id, "job")
        for value, label, maximum in (
            (self.site, "site", 255),
            (self.owner_user_id, "owner", 140),
            (self.channel_id, "channel", 255),
            (self.question_message_id, "question", 255),
            (self.bot_id, "bot", 255),
        ):
            _text(value, label, maximum)
        _hex_digest(self.question_digest, "question digest")
        _source_revision(self.source_revision)
        if self.reply_message_id is not None:
            _text(self.reply_message_id, "reply", 255)
        if not isinstance(self.after, int) or isinstance(self.after, bool) or self.after < 0:
            raise StreamRelayError("stream sequence is invalid")
        if self.epoch is not None:
            _text(self.epoch, "epoch", 64)


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """Canonical `/v1/raven/stream` event validated before publication."""

    type: str
    seq: int
    epoch: str
    job_id: str
    site: str
    owner_user_id: str
    channel_id: str
    question_message_id: str
    question_digest: str
    source_revision: int = 0
    reply_message_id: str | None = None
    text: str | None = None
    state: str | None = None
    answer_outcome: str | None = None
    finish_reason: str | None = None
    fallback_status: str | None = None
    observation_kind: str | None = None

    @classmethod
    def from_wire(cls, raw: Mapping[str, Any]) -> "StreamEvent":
        if not isinstance(raw, Mapping) or raw.get("version") != STREAM_VERSION:
            raise StreamRelayError("stream event version is invalid")
        event_type = raw.get("type")
        seq = raw.get("seq")
        if event_type not in EVENT_TYPES or not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise StreamRelayError("stream event shape is invalid")
        answer_outcome, finish_reason, fallback_status = _terminal_answer_metadata(raw, event_type)
        observation_kind = raw.get("observation_kind")
        if observation_kind is not None and (observation_kind != "visual_observation" or answer_outcome != "model"):
            raise StreamRelayError("visual observation metadata is invalid")
        event = cls(
            type=event_type,
            seq=seq,
            epoch=_optional_text(raw, "epoch", 64) or "",
            job_id=_required_text(raw, "job_id", 64),
            site=_required_text(raw, "site", 255),
            owner_user_id=_required_text(raw, "owner_user_id", 140),
            channel_id=_required_text(raw, "channel_id", 255),
            question_message_id=_required_text(raw, "question_message_id", 255),
            question_digest=_required_text(raw, "question_digest", 64),
            source_revision=_source_revision(raw.get("source_revision", 0)),
            reply_message_id=_optional_text(raw, "reply_message_id", 255),
            text=_optional_text(raw, "text", MAX_EVENT_TEXT_BYTES, bytes_limit=True),
            state=_optional_text(raw, "state", 32),
            answer_outcome=answer_outcome,
            finish_reason=finish_reason,
            fallback_status=fallback_status,
            observation_kind=observation_kind,
        )
        _uuid(event.job_id, "job")
        _hex_digest(event.question_digest, "question digest")
        return event


class StreamConnection(Protocol):
    async def send(self, payload: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


class StreamConnector(Protocol):
    async def __call__(self, url: str, headers: Mapping[str, str]) -> StreamConnection: ...


class NativeBindingAuthorizer(Protocol):
    """Bounded server-side native source/member/bot recheck."""
    def verify(self, subscription: StreamSubscription) -> bool | Awaitable[bool]: ...


class RealtimePublisher(Protocol):
    def publish(self, *, user: str, event: Mapping[str, Any]) -> object: ...


@dataclass(slots=True)
class _SubscriptionState:
    subscription: StreamSubscription
    last_seq: int
    epoch: str | None
    authorized_until: float
    timing: BridgeTiming
    first_realtime_published: bool = False
    first_text_realtime_published: bool = False
    terminal: bool = False
    unavailable_attempts: int = 0
    retry_at: float = 0.0


@dataclass(slots=True)
class RavenStreamRelay:
    """One site-scoped client with FastAPI's explicit 32 subscription capacity."""

    stream_url: str
    service_token: str | None = field(repr=False)
    site: str
    connector: StreamConnector
    authorizer: NativeBindingAuthorizer
    publisher: RealtimePublisher
    header_provider: Callable[[], Mapping[str, str]] | None = field(default=None, repr=False)
    auth_ttl_seconds: float = 60.0
    reconnect_delay_seconds: float = 1.0
    _subscriptions: dict[str, _SubscriptionState] = field(default_factory=dict, init=False)
    _connection: StreamConnection | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _stopped: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _publish_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(4), init=False)

    def __post_init__(self) -> None:
        _validate_stream_url(self.stream_url)
        if self.header_provider is None:
            if not isinstance(self.service_token, str) or len(self.service_token) < 32 or not self.service_token.isascii():
                raise StreamRelayError("stream service token is unavailable")
        elif not callable(self.header_provider):
            raise StreamRelayError("stream service authentication is unavailable")
        _text(self.site, "site", 255)
        if not 15 <= self.auth_ttl_seconds <= 60:
            raise StreamRelayError("stream authorization TTL must be 15..60 seconds")

    async def subscribe(self, subscription: StreamSubscription) -> None:
        """Register only after a native server-side check; no paid work occurs here."""
        if subscription.site != self.site or not await _verified(self.authorizer, subscription):
            raise StreamRelayError("stream subscription is not authorized")
        now = asyncio.get_running_loop().time()
        async with self._lock:
            old = self._subscriptions.get(subscription.job_id)
            if old is None and len(self._subscriptions) >= MAX_SUBSCRIPTIONS:
                raise StreamRelayError("stream capacity is unavailable")
            state = _SubscriptionState(
                subscription=replace(subscription, after=max(subscription.after, old.last_seq if old else 0), epoch=old.epoch if old else subscription.epoch),
                last_seq=max(subscription.after, old.last_seq if old else 0),
                epoch=old.epoch if old else subscription.epoch,
                authorized_until=now + self.auth_ttl_seconds,
                timing=old.timing if old else BridgeTiming.start(
                    job_id=subscription.job_id, source_id=subscription.question_message_id,
                ),
                first_realtime_published=old.first_realtime_published if old else False,
                first_text_realtime_published=old.first_text_realtime_published if old else False,
                terminal=old.terminal if old else False,
            )
            self._subscriptions[subscription.job_id] = state
            connection = self._connection
        if connection is not None and not state.terminal:
            await self._send_subscribe(connection, state)

    async def unsubscribe(self, job_id: str) -> None:
        async with self._lock:
            state = self._subscriptions.pop(job_id, None)
            connection = self._connection
        if state is not None and connection is not None:
            with suppress(Exception):
                await connection.send(_wire_action("unsubscribe", job_id, after=None, epoch=None))

    async def stop(self) -> None:
        self._stopped.set()
        async with self._lock:
            connection = self._connection
        if connection is not None:
            with suppress(Exception):
                await connection.close()

    async def run_forever(self) -> None:
        """Dedicated process entry; web requests never invoke this loop."""
        delay = self.reconnect_delay_seconds
        while not self._stopped.is_set():
            connection: StreamConnection | None = None
            try:
                headers = self._connection_headers()
                connection = await self.connector(self.stream_url, headers)
                async with self._lock:
                    self._connection = connection
                await self._resubscribe_all(connection)
                delay = self.reconnect_delay_seconds
                while not self._stopped.is_set():
                    try:
                        raw = await asyncio.wait_for(connection.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        await self._retry_unavailable(connection)
                        continue
                    await self.handle_wire_event(raw)
            except asyncio.CancelledError:
                raise
            except Exception:
                if not self._stopped.is_set():
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._stopped.wait(), timeout=delay)
                delay = min(delay * 2, 15.0)
            finally:
                async with self._lock:
                    if self._connection is connection:
                        self._connection = None
                if connection is not None:
                    with suppress(Exception):
                        await connection.close()

    async def handle_wire_event(self, raw: str | bytes | Mapping[str, Any]) -> bool:
        """Process one API frame. Invalid/control frames never reach a student."""
        try:
            payload = _decode_wire(raw)
        except StreamRelayError:
            return False
        if payload.get("type") == "gap":
            return await self._handle_gap_control(payload)
        if (payload.get("type") == "snapshot" and payload.get("status") == "unavailable") or payload.get("type") == "error":
            return await self._handle_unavailable_control(payload)
        try:
            event = StreamEvent.from_wire(payload)
        except StreamRelayError:
            return False
        async with self._lock:
            state = self._subscriptions.get(event.job_id)
        if state is None or not _event_matches(state.subscription, event) or state.terminal:
            return False
        if not await self._authorize_if_due(state):
            await self.unsubscribe(event.job_id)
            return False
        if event.type == "snapshot":
            # A snapshot with a new epoch is recovery only. It may reset Redis
            # sequence numbers but must never clear a previously committed reply.
            next_epoch, next_seq = event.epoch, event.seq
        else:
            if event.epoch != state.epoch or event.seq <= state.last_seq:
                return False
            next_epoch, next_seq = state.epoch, event.seq
        # Do not acknowledge this cursor until Raven realtime has accepted the
        # event. A publication error bubbles to run_forever, which reconnects
        # and requests a replay/snapshot from the prior acknowledged cursor.
        try:
            await self._publish(state.subscription.owner_user_id, _realtime_event(event))
        except Exception:
            # Never emit one log line for every failed token publication. The
            # first bridge-visible event and a terminal delivery are enough to
            # diagnose this bounded relay stage without exposing event text.
            if not state.first_realtime_published or event.type in TERMINAL_TYPES:
                state.timing.record(
                    stage="relay_realtime_publish", status="failed", elapsed_field="elapsed_from_subscription_ms",
                )
            raise
        if not state.first_realtime_published:
            state.first_realtime_published = True
            state.timing.record(
                stage="relay_first_realtime_publish", status="published", elapsed_field="elapsed_from_subscription_ms",
            )
        if not state.first_text_realtime_published and _contains_visible_text(event):
            state.first_text_realtime_published = True
            state.timing.record(
                stage="relay_first_text_realtime_publish", status="published", elapsed_field="elapsed_from_subscription_ms",
            )
        state.epoch, state.last_seq = next_epoch, next_seq
        if event.type in TERMINAL_TYPES:
            state.timing.record(
                stage="relay_realtime_completion", status=event.type, elapsed_field="elapsed_from_subscription_ms",
            )
            state.terminal = True
            await self.unsubscribe(event.job_id)
        return True

    async def _handle_gap_control(self, payload: Mapping[str, Any]) -> bool:
        try:
            job_id = _required_text(payload, "job_id", 64)
            _uuid(job_id, "job")
        except StreamRelayError:
            return False
        async with self._lock:
            state = self._subscriptions.get(job_id)
            connection = self._connection
        if state is None or state.terminal:
            return False
        # gap itself has no source binding. Emit only a locally reconstructed,
        # already-authorized status then request the authoritative snapshot.
        await self._publish(state.subscription.owner_user_id, {
            "channel_id": state.subscription.channel_id,
            "question_message_id": state.subscription.question_message_id,
            "type": "gap", "seq": state.last_seq, "epoch": state.epoch,
        })
        if connection is not None:
            await self._send_subscribe(connection, state)
        return True

    async def _handle_unavailable_control(self, payload: Mapping[str, Any]) -> bool:
        job_id = payload.get("job_id")
        if not isinstance(job_id, str):
            return False
        async with self._lock:
            state = self._subscriptions.get(job_id)
        if state is None or state.terminal:
            return False
        # Jobs can be accepted before Redis writes their first snapshot. Retain a
        # short bounded watch; this never submits, retries, or regenerates work.
        state.unavailable_attempts += 1
        state.retry_at = asyncio.get_running_loop().time() + min(2 ** state.unavailable_attempts, 15)
        if state.unavailable_attempts > 5:
            await self._publish(state.subscription.owner_user_id, {
                "channel_id": state.subscription.channel_id,
                "question_message_id": state.subscription.question_message_id,
                "type": "snapshot", "seq": state.last_seq, "epoch": state.epoch, "state": "unavailable",
            })
            await self.unsubscribe(job_id)
        return True

    async def _retry_unavailable(self, connection: StreamConnection) -> None:
        now = asyncio.get_running_loop().time()
        async with self._lock:
            states = tuple(state for state in self._subscriptions.values() if not state.terminal and state.retry_at and now >= state.retry_at)
        for state in states:
            if await self._authorize_if_due(state):
                state.retry_at = 0.0
                await self._send_subscribe(connection, state)
            else:
                await self.unsubscribe(state.subscription.job_id)

    async def _authorize_if_due(self, state: _SubscriptionState) -> bool:
        now = asyncio.get_running_loop().time()
        if now < state.authorized_until:
            return True
        if not await _verified(self.authorizer, state.subscription):
            return False
        state.authorized_until = now + self.auth_ttl_seconds
        return True

    async def _publish(self, user: str, event: Mapping[str, Any]) -> None:
        """Bound Frappe worker-thread publication so relay intake stays multiplexed."""
        async with self._publish_slots:
            await _publish(self.publisher, user=user, event=event)

    async def _resubscribe_all(self, connection: StreamConnection) -> None:
        async with self._lock:
            states = tuple(self._subscriptions.values())
        for state in states:
            if not state.terminal:
                await self._send_subscribe(connection, state)

    async def _send_subscribe(self, connection: StreamConnection, state: _SubscriptionState) -> None:
        await connection.send(_wire_action("subscribe", state.subscription.job_id, after=state.last_seq, epoch=state.epoch))

    def _connection_headers(self) -> Mapping[str, str]:
        """Generate a fresh signed envelope for every WebSocket reconnect."""
        if self.header_provider is not None:
            headers = self.header_provider()
            if not isinstance(headers, Mapping) or not headers:
                raise StreamRelayError("stream service authentication is unavailable")
            return dict(headers)
        assert isinstance(self.service_token, str)
        return {"Authorization": f"Bearer {self.service_token}"}


class UnixControlServer:
    """Filesystem-permission-protected IPC; it does not listen on TCP."""

    def __init__(self, path: str, relay: RavenStreamRelay) -> None:
        self.path = path
        self.relay = relay
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        if not os.path.isabs(self.path) or len(self.path) > 100:
            raise StreamRelayError("stream control socket path is invalid")
        path = Path(self.path)
        if path.exists():
            # Never unlink a path supplied by config: an operator must inspect a
            # stale socket rather than risk replacing an unrelated local file.
            raise StreamRelayError("stream control socket is already in use")
        path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        self._server = await asyncio.start_unix_server(self._handle, path=self.path)
        os.chmod(self.path, 0o660)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        with suppress(FileNotFoundError):
            Path(self.path).unlink()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.read(MAX_CONTROL_BYTES + 1), timeout=1.0)
            if len(raw) > MAX_CONTROL_BYTES:
                raise StreamRelayError("stream control request is too large")
            value = json.loads(raw.decode("utf-8"))
            if not isinstance(value, Mapping) or value.get("version") != STREAM_VERSION:
                raise StreamRelayError("stream control request is invalid")
            action = value.get("action")
            if action == "subscribe":
                await self.relay.subscribe(_subscription_from_control(value))
            elif action == "unsubscribe":
                job_id = _required_text(value, "job_id", 64)
                await self.relay.unsubscribe(job_id)
            else:
                raise StreamRelayError("stream control action is invalid")
            writer.write(b'{"status":"accepted"}')
        except Exception:
            writer.write(b'{"status":"rejected"}')
        finally:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(writer.drain(), timeout=1.0)
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()


def send_control_subscription(path: str, subscription: StreamSubscription, *, timeout_seconds: float = 1.0) -> None:
    """A short Frappe-request IPC operation; it never waits for FastAPI/MedMo."""
    command = {
        "version": STREAM_VERSION, "action": "subscribe", "job_id": subscription.job_id,
        "site": subscription.site, "owner_user_id": subscription.owner_user_id,
        "channel_id": subscription.channel_id, "question_message_id": subscription.question_message_id,
        "bot_id": subscription.bot_id, "question_digest": subscription.question_digest,
        "source_revision": subscription.source_revision,
        "reply_message_id": subscription.reply_message_id, "after": subscription.after, "epoch": subscription.epoch,
    }
    data = json.dumps(command, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_CONTROL_BYTES:
        raise StreamRelayError("stream control request is too large")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout_seconds)
            client.connect(path)
            client.sendall(data)
            raw = client.recv(128)
        response = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StreamRelayError("stream relay is unavailable") from exc
    if response != {"status": "accepted"}:
        raise StreamRelayError("stream relay rejected the subscription")


def default_websocket_connector() -> StreamConnector:
    """Lazy import permits unit tests without the bench WebSocket dependency."""
    try:
        from websockets.asyncio.client import connect
        async def connector(url: str, headers: Mapping[str, str]) -> StreamConnection:
            return await connect(url, additional_headers=headers, max_size=MAX_FRAME_BYTES)
        return connector
    except ImportError:
        try:
            from websockets import connect
            async def connector(url: str, headers: Mapping[str, str]) -> StreamConnection:
                return await connect(url, extra_headers=headers, max_size=MAX_FRAME_BYTES)
            return connector
        except ImportError as exc:
            raise StreamRelayError("websocket runtime dependency is unavailable") from exc


def _contains_visible_text(event: StreamEvent) -> bool:
    return event.type in {"snapshot", "delta", "generation_finished"} and bool(event.text and event.text.strip())


def _terminal_answer_metadata(raw: Mapping[str, Any], event_type: str) -> tuple[str | None, str | None, str | None]:
    """Reject partial or browser-shaped terminal decision metadata.

    The relay never interprets a provider payload.  It carries only the
    finite projection emitted by the API after the answer decision is fenced
    into the job ledger.
    """

    outcome = raw.get("answer_outcome")
    finish_reason = raw.get("finish_reason")
    fallback_status = raw.get("fallback_status")
    if outcome is None and finish_reason is None and fallback_status is None:
        return None, None, None
    if event_type not in {"generation_finished", "snapshot"}:
        raise StreamRelayError("terminal answer metadata is invalid")
    if outcome not in _ANSWER_OUTCOMES or fallback_status not in _FALLBACK_STATUSES:
        raise StreamRelayError("terminal answer metadata is invalid")
    if outcome in {"no_context", "clarification"}:
        if finish_reason is not None or fallback_status != outcome:
            raise StreamRelayError("terminal answer metadata is invalid")
    elif outcome == "outside_sources":
        # M5.3: a completed answer that displays no citation; after a
        # no-context retrieval its fallback is ``no_context``.  A visual
        # observation is refused by ``from_wire``.
        if finish_reason not in _FINISH_REASONS or fallback_status == "clarification":
            raise StreamRelayError("terminal answer metadata is invalid")
    elif finish_reason not in _FINISH_REASONS or fallback_status in {"no_context", "clarification"}:
        raise StreamRelayError("terminal answer metadata is invalid")
    return outcome, finish_reason, fallback_status


def raven_ui_terminal(
    outcome: str, finish_reason: str | None, fallback_status: str | None,
) -> tuple[str, str | None, str | None]:
    """Project a validated API terminal outcome for the frozen Raven UI.

    The API is the source of truth and publishes ``outside_sources`` (M5.3,
    decision ق-ت) as is.  The reviewed Raven UI patches (0005/0007) accept
    only ``model``, ``no_context`` and ``clarification``: any other value
    drops the whole ``generation_finished`` preview and shows a
    metadata-unavailable warning under the reply.  The fact that the answer is
    not from the selected sources is carried in the message text itself, so
    here it becomes a ``model`` terminal with the same finish reason (the
    length warning keeps working) and ``no_context`` becomes ``none``.  Remove
    this projection when the UI patches learn the new outcome (ق-ذ).
    """

    if outcome == "outside_sources":
        return "model", finish_reason, "none" if fallback_status == "no_context" else fallback_status
    return outcome, finish_reason, fallback_status


def _event_matches(subscription: StreamSubscription, event: StreamEvent) -> bool:
    return (
        subscription.site == event.site
        and subscription.owner_user_id == event.owner_user_id
        and subscription.channel_id == event.channel_id
        and subscription.question_message_id == event.question_message_id
        and subscription.question_digest == event.question_digest
        and subscription.source_revision == event.source_revision
        and (subscription.reply_message_id is None or event.reply_message_id in {None, subscription.reply_message_id})
    )


def _realtime_event(event: StreamEvent) -> dict[str, Any]:
    result: dict[str, Any] = {
        "channel_id": event.channel_id, "question_message_id": event.question_message_id,
        "type": event.type, "seq": event.seq, "epoch": event.epoch,
        "question_digest": event.question_digest,
        "source_revision": event.source_revision,
    }
    if event.reply_message_id is not None:
        result["reply_message_id"] = event.reply_message_id
    if event.text is not None:
        result["text"] = event.text
    if event.state is not None:
        result["state"] = event.state
    if event.answer_outcome is not None:
        # The browser receives the frozen UI's vocabulary (see
        # ``raven_ui_terminal``); the text is forwarded unchanged.
        result["answer_outcome"], result["finish_reason"], result["fallback_status"] = raven_ui_terminal(
            event.answer_outcome, event.finish_reason, event.fallback_status,
        )
        if event.observation_kind is not None:
            result["observation_kind"] = event.observation_kind
    return result


def _wire_action(action: str, job_id: str, *, after: int | None, epoch: str | None) -> str:
    result: dict[str, Any] = {"version": STREAM_VERSION, "action": action, "job_id": job_id}
    if after is not None:
        result["after"] = after
    if epoch is not None:
        result["epoch"] = epoch
    return json.dumps(result, separators=(",", ":"))


def _subscription_from_control(value: Mapping[str, Any]) -> StreamSubscription:
    return StreamSubscription(
        job_id=_required_text(value, "job_id", 64), site=_required_text(value, "site", 255),
        owner_user_id=_required_text(value, "owner_user_id", 140), channel_id=_required_text(value, "channel_id", 255),
        question_message_id=_required_text(value, "question_message_id", 255), bot_id=_required_text(value, "bot_id", 255),
        question_digest=_required_text(value, "question_digest", 64), reply_message_id=_optional_text(value, "reply_message_id", 255),
        source_revision=_source_revision(value.get("source_revision", 0)),
        after=value.get("after", 0), epoch=_optional_text(value, "epoch", 64),
    )


def _source_revision(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647:
        raise StreamRelayError("stream source revision is invalid")
    return value


def _decode_wire(raw: str | bytes | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StreamRelayError("stream frame is invalid") from exc
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_FRAME_BYTES:
        raise StreamRelayError("stream frame is invalid")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StreamRelayError("stream frame is invalid") from exc
    if not isinstance(value, Mapping):
        raise StreamRelayError("stream frame is invalid")
    return value


async def _verified(authorizer: NativeBindingAuthorizer, subscription: StreamSubscription) -> bool:
    value = authorizer.verify(subscription)
    return bool(await value) if inspect.isawaitable(value) else bool(value)


async def _publish(publisher: RealtimePublisher, *, user: str, event: Mapping[str, Any]) -> None:
    value = publisher.publish(user=user, event=event)
    if inspect.isawaitable(value):
        # Propagate timeout/failure. The relay keeps the old cursor so the next
        # connection requests replay rather than silently losing a preview.
        await asyncio.wait_for(value, timeout=1.0)


def _required_text(value: Mapping[str, Any], key: str, maximum: int) -> str:
    return _text(value.get(key), key, maximum)


def _optional_text(value: Mapping[str, Any], key: str, maximum: int, *, bytes_limit: bool = False) -> str | None:
    item = value.get(key)
    if item is None:
        return None
    result = _text(item, key, maximum if not bytes_limit else 1_000_000)
    if bytes_limit and len(result.encode("utf-8")) > maximum:
        raise StreamRelayError(f"stream {key} is too long")
    return result


def _text(value: Any, label: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise StreamRelayError(f"stream {label} is invalid")
    return value


def _uuid(value: str, label: str) -> None:
    try:
        UUID(value)
    except (TypeError, ValueError) as exc:
        raise StreamRelayError(f"stream {label} identifier is invalid") from exc


def _hex_digest(value: str, label: str) -> None:
    if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise StreamRelayError(f"stream {label} is invalid")


def _validate_stream_url(value: str) -> None:
    parsed = urlsplit(value)
    if parsed.scheme not in {"wss", "ws"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise StreamRelayError("stream URL is invalid")
    if parsed.scheme == "ws":
        # Plain WS is allowed only on the same host/network namespace. Cross-host
        # traffic must use WSS; RFC1918 and Tailnet ranges are not enough proof.
        if parsed.hostname == "rag-chat-api":
            return
        try:
            host = ip_address(parsed.hostname)
        except ValueError as exc:
            raise StreamRelayError("plain stream URL host is invalid") from exc
        if not host.is_loopback:
            raise StreamRelayError("plain stream URL host is invalid")


async def run_configured_relay() -> None:
    """Dedicated bench process entry, not a web request or Frappe worker."""
    from .stream_adapter import _control_socket_path, configured_relay
    relay = configured_relay(connector=default_websocket_connector())
    control = UnixControlServer(_control_socket_path(), relay)
    await control.start()
    try:
        await relay.run_forever()
    finally:
        await control.close()


def main() -> None:
    """Run via `bench --site <site> execute raven_chat_bridge.stream_relay.main`."""
    asyncio.run(run_configured_relay())


if __name__ == "__main__":
    main()
