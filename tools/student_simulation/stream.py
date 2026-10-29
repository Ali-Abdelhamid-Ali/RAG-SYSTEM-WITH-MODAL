"""Signed consumer of the Raven relay stream ``/v1/raven/stream`` that keeps no text.

The harness connects as the bridge's stream relay would: one RFC 9421
handshake signed for the ``ws`` scheme and the ``stream-relay`` purpose, then
one ``subscribe`` per job.  The server closes every relay socket after its
lease (60 s at most), so the consumer re-signs, reconnects and resubscribes
after the last ``seq``/``epoch`` it saw, a bounded number of times.

Per frame it records the type, ``seq``, state, receive instant, the *length*
of any text and the terminal answer codes.  The text itself is dropped as soon
as its length is taken; nothing in this module holds it.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol

from websockets.asyncio.client import connect as websockets_connect
from websockets.exceptions import ConnectionClosed

from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServicePurpose, sign_http_request

SITE = "raven.localhost"
SERVICE_AUTHORITY = "rag-chat-api:8080"
STREAM_PATH = "/v1/raven/stream"
#: The URI names the service the signature binds (its Host header); the socket
#: goes to the port the isolated stack publishes on the host loopback.
STREAM_URI = f"ws://{SERVICE_AUTHORITY}{STREAM_PATH}"
PUBLISHED_HOST = "127.0.0.1"
PUBLISHED_PORT = 18081
STREAM_VERSION = 1
MAX_RECONNECTS = 30
MAX_FRAME_BYTES = 262_144
MAX_RECORDED_FRAMES = 2_048
EVENT_TYPES = frozenset({"snapshot", "gap", "started", "delta", "generation_finished", "committed", "failed", "uncertain"})
TERMINAL_TYPES = frozenset({"committed", "failed"})
_CODE = re.compile(r"\A[a-z0-9_]{1,64}\Z")
_UUID = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


class StreamClosed(Exception):
    """The server closed the socket; ``code`` is the WebSocket close code, if any."""

    def __init__(self, code: int | None) -> None:
        self.code = code
        super().__init__(f"stream closed ({code})")


class StreamUnavailable(Exception):
    """The handshake could not be completed (refused, unreachable or timed out)."""


class StreamConnection(Protocol):
    async def send(self, message: str) -> None: ...

    async def recv(self) -> str: ...


Connector = Callable[..., Any]
"""``connector(uri, *, host, port, headers)`` -> async context manager of a ``StreamConnection``."""


class _WebsocketsConnection:
    def __init__(self, connection) -> None:
        self._connection = connection

    async def send(self, message: str) -> None:
        try:
            await self._connection.send(message)
        except ConnectionClosed as closed:
            raise StreamClosed(closed.rcvd.code if closed.rcvd is not None else None) from None

    async def recv(self) -> str:
        try:
            message = await self._connection.recv()
        except ConnectionClosed as closed:
            raise StreamClosed(closed.rcvd.code if closed.rcvd is not None else None) from None
        return message if isinstance(message, str) else message.decode("utf-8", errors="replace")


@asynccontextmanager
async def websockets_connector(uri: str, *, host: str, port: int, headers: dict[str, str]) -> AsyncIterator[StreamConnection]:
    """The real connector: no proxy, bounded handshake, bounded frames."""

    try:
        connection = await websockets_connect(
            uri,
            host=host,
            port=port,
            additional_headers=headers,
            open_timeout=10,
            max_size=MAX_FRAME_BYTES,
            proxy=None,
        )
    except Exception:  # noqa: BLE001 - every handshake failure is one closed outcome
        raise StreamUnavailable("handshake failed") from None
    try:
        yield _WebsocketsConnection(connection)
    finally:
        try:
            await connection.close()
        except Exception:  # noqa: BLE001 - closing a dead socket is not a failure
            pass


def signed_stream_headers(settings: ServiceAuthSettings) -> dict[str, str]:
    """A fresh relay handshake signature (new nonce every connection)."""

    return sign_http_request(
        ServiceAuthRequest(
            method="GET", scheme="ws", authority=SERVICE_AUTHORITY, path=STREAM_PATH, query="", headers={}, body=b"",
        ),
        key=settings.signing_key(purpose=ServicePurpose.STREAM_RELAY, site=SITE),
        owner_user_id=None,
        channel_id=None,
        nonce=secrets.token_urlsafe(24),
    )


def connect_factory(settings: ServiceAuthSettings, connector: Connector) -> Callable[[], Any]:
    """Zero-argument factory: every call signs anew and opens one connection."""

    def _open():
        return connector(STREAM_URI, host=PUBLISHED_HOST, port=PUBLISHED_PORT, headers=signed_stream_headers(settings))

    return _open


async def _handshake(open_connection: Callable[[], Any]) -> None:
    async with open_connection():
        return


def stream_handshake_ok(settings: ServiceAuthSettings, connector: Connector) -> bool:
    """Signed handshake then immediate close, without subscribing to anything."""

    try:
        asyncio.run(_handshake(connect_factory(settings, connector)))
    except Exception:  # noqa: BLE001 - any failure means the stream is unavailable
        return False
    return True


@dataclass(frozen=True)
class FrameRecord:
    type: str
    seq: int | None
    state: str | None
    at: float
    text_len: int | None
    answer_outcome: str | None = None
    finish_reason: str | None = None
    fallback_status: str | None = None


@dataclass
class StreamTimeline:
    """Monotonic instants and counts derived from one job's stream.  No text."""

    frames: int = 0
    first_frame: float | None = None
    first_started: float | None = None
    first_delta_nonempty: float | None = None
    generation_finished: float | None = None
    committed: float | None = None
    failed: float | None = None
    uncertain: float | None = None
    deltas: int = 0
    streamed_chars: int = 0
    connections: int = 0
    reconnects: int = 0
    gaps: int = 0
    unavailable_snapshots: int = 0
    error_codes: list[str] = field(default_factory=list)
    last_seq: int | None = None
    last_epoch: str | None = None
    awaiting_snapshot: bool = False
    terminal: str | None = None
    answer_outcome: str | None = None
    finish_reason: str | None = None
    fallback_status: str | None = None
    reply_message_id: str | None = None
    exhausted: bool = False
    records: list[FrameRecord] = field(default_factory=list)


def subscribe_command(job_id: str, timeline: StreamTimeline) -> dict[str, Any]:
    command: dict[str, Any] = {"version": STREAM_VERSION, "action": "subscribe", "job_id": job_id}
    if timeline.last_epoch is not None and timeline.last_seq is not None:
        command.update(after=timeline.last_seq, epoch=timeline.last_epoch)
    else:
        command["after"] = 0
    return command


def _code(value: object) -> str | None:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def observe_frame(timeline: StreamTimeline, raw: str, at: float) -> None:
    """Fold one raw frame into the timeline, keeping lengths and codes only."""

    try:
        frame = json.loads(raw)
    except ValueError:
        timeline.error_codes.append("invalid_frame")
        return
    if not isinstance(frame, dict):
        timeline.error_codes.append("invalid_frame")
        return
    text = frame.pop("text", None)
    text_len = len(text) if isinstance(text, str) else None
    del text
    kind = frame.get("type")
    if kind == "error":
        timeline.error_codes.append(_code(frame.get("code")) or "unknown")
        return
    if kind == "snapshot" and frame.get("status") == "unavailable":
        timeline.unavailable_snapshots += 1
        return
    if kind not in EVENT_TYPES:
        timeline.error_codes.append("unknown_type")
        return
    seq = frame.get("seq") if type(frame.get("seq")) is int else None
    epoch = frame.get("epoch") if isinstance(frame.get("epoch"), str) and len(frame["epoch"]) <= 64 else None
    state = _code(frame.get("state"))
    outcome = _code(frame.get("answer_outcome"))
    finish = _code(frame.get("finish_reason"))
    fallback = _code(frame.get("fallback_status"))
    timeline.frames += 1
    if timeline.first_frame is None:
        timeline.first_frame = at
    if len(timeline.records) < MAX_RECORDED_FRAMES:
        timeline.records.append(FrameRecord(kind, seq, state, at, text_len, outcome, finish, fallback))
    reply = frame.get("reply_message_id")
    if isinstance(reply, str) and _UUID.fullmatch(reply):
        timeline.reply_message_id = reply
    if kind == "gap":
        timeline.gaps += 1
        timeline.awaiting_snapshot = True
        return
    if kind == "snapshot":
        timeline.awaiting_snapshot = False
    elif timeline.awaiting_snapshot:
        return
    if seq is not None:
        timeline.last_seq = seq
    if epoch is not None:
        timeline.last_epoch = epoch
    if outcome is not None:
        timeline.answer_outcome, timeline.finish_reason, timeline.fallback_status = outcome, finish, fallback
    if kind == "started" and timeline.first_started is None:
        timeline.first_started = at
    elif kind == "delta":
        timeline.deltas += 1
        timeline.streamed_chars += text_len or 0
        if text_len and timeline.first_delta_nonempty is None:
            timeline.first_delta_nonempty = at
    elif kind == "generation_finished" and timeline.generation_finished is None:
        timeline.generation_finished = at
    elif kind == "uncertain" and timeline.uncertain is None:
        timeline.uncertain = at
    elif kind in TERMINAL_TYPES:
        setattr(timeline, kind, at)
        timeline.terminal = kind
    elif kind == "snapshot" and state in TERMINAL_TYPES and timeline.terminal is None:
        setattr(timeline, state, at)
        timeline.terminal = state


async def consume_job_stream(
    job_id: str,
    *,
    open_connection: Callable[[], Any],
    clock: Callable[[], float],
    stop: threading.Event,
    max_reconnects: int = MAX_RECONNECTS,
    receive_timeout: float = 1.0,
    retry_delay: float = 1.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> StreamTimeline:
    """Follow one job until a terminal frame, ``stop``, or the reconnect bound."""

    timeline = StreamTimeline()
    while not stop.is_set() and timeline.terminal is None:
        if timeline.connections:
            if timeline.reconnects >= max_reconnects:
                timeline.exhausted = True
                break
            timeline.reconnects += 1
        timeline.connections += 1
        try:
            async with open_connection() as connection:
                await connection.send(json.dumps(subscribe_command(job_id, timeline), separators=(",", ":")))
                while not stop.is_set() and timeline.terminal is None:
                    try:
                        raw = await asyncio.wait_for(connection.recv(), timeout=receive_timeout)
                    except TimeoutError:
                        continue
                    observe_frame(timeline, raw, clock())
        except StreamClosed:
            # The lease (or a server restart) ended the socket; re-sign and resume.
            continue
        except StreamUnavailable:
            await sleep(retry_delay)
            continue
    return timeline


class StreamWorker:
    """Runs ``consume_job_stream`` on its own thread and event loop."""

    def __init__(self, job_id: str, *, open_connection: Callable[[], Any], clock: Callable[[], float]) -> None:
        self._stop = threading.Event()
        self._done = threading.Event()
        self._job_id = job_id
        self._open = open_connection
        self._clock = clock
        self.timeline: StreamTimeline | None = None
        self.error_type: str | None = None
        self._thread = threading.Thread(target=self._run, name="student-simulation-stream", daemon=True)

    def _run(self) -> None:
        try:
            self.timeline = asyncio.run(
                consume_job_stream(self._job_id, open_connection=self._open, clock=self._clock, stop=self._stop)
            )
        except Exception as error:  # noqa: BLE001 - recorded by type name only
            self.error_type = type(error).__name__
        finally:
            self._done.set()

    def start(self) -> "StreamWorker":
        self._thread.start()
        return self

    def finish(self, grace: float = 5.0, timeout: float = 10.0) -> StreamTimeline | None:
        """Give the stream ``grace`` seconds to see its terminal frame, then stop it."""

        self._done.wait(grace)
        self._stop.set()
        self._thread.join(timeout)
        return self.timeline
