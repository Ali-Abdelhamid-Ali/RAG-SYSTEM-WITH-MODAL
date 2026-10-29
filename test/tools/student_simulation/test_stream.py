"""The relay-stream consumer: signed per connection, resumes after the lease, keeps no text."""

from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
import threading
from pathlib import Path

import httpx
import pytest
import websockets.asyncio.client
from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

from scr.shared.service_auth import ServiceAuthError, ServiceAuthRequest, ServicePurpose, verify_http_request
from test.tools.student_simulation._support import (
    ANSWER_MARKER,
    FakeStreamServer,
    MemoryReplay,
    api_settings,
    committed_frames,
    write_keyrings,
)
from tools.student_simulation import guard
from tools.student_simulation import stream as stream_module
from tools.student_simulation.stream import (
    MAX_FRAME_BYTES,
    PUBLISHED_HOST,
    PUBLISHED_PORT,
    STREAM_URI,
    StreamClosed,
    StreamWorker,
    _WebsocketsConnection,
    connect_factory,
    consume_job_stream,
    stream_handshake_ok,
    websockets_connector,
)

JOB = "6b53325c-b99e-5eaa-823f-7cd49ff2c3f3"


@pytest.fixture(autouse=True)
def _no_network_or_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the stream tests must not start a process or open a real connection")

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(httpx.Client, "send", _forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", _forbidden)


@pytest.fixture()
def stream_settings(tmp_path: Path):
    keyrings = write_keyrings(tmp_path / "keyrings")
    client = guard.load_keyring(keyrings / "bridge-stream.json", frozenset({"stream-relay"}))
    return client, api_settings(keyrings / "bridge-stream.json")


class _Ticks:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        self.value += 1.0
        return self.value


def _consume(server: FakeStreamServer | None, settings, *, clock=None, max_reconnects: int = 30, connector=None):
    async def _no_sleep(_seconds: float) -> None:
        return None

    return asyncio.run(consume_job_stream(
        JOB, open_connection=connect_factory(settings, connector or server.connector), clock=clock or _Ticks(),
        stop=threading.Event(), max_reconnects=max_reconnects, sleep=_no_sleep,
    ))


def test_the_connector_gets_the_service_host_in_the_uri_and_the_published_port_as_socket(stream_settings) -> None:
    client, _server_settings = stream_settings
    server = FakeStreamServer([committed_frames(JOB)])
    _consume(server, client)
    connection = server.connections[0]
    assert connection["uri"] == STREAM_URI == "ws://rag-chat-api:8080/v1/raven/stream"
    assert (connection["host"], connection["port"]) == (PUBLISHED_HOST, PUBLISHED_PORT) == ("127.0.0.1", 18081)
    assert "host" not in {name.lower() for name in connection["headers"]}


def test_the_handshake_is_signed_for_ws_scheme_and_stream_relay_purpose(stream_settings) -> None:
    client, server_settings = stream_settings
    server = FakeStreamServer()
    assert stream_handshake_ok(client, server.connector)
    headers = server.connections[0]["headers"]

    def _verify(purpose: ServicePurpose, scheme: str):
        return asyncio.run(verify_http_request(
            ServiceAuthRequest(method="GET", scheme=scheme, authority="rag-chat-api:8080", path="/v1/raven/stream",
                               query="", headers=headers, body=b""),
            settings=server_settings, purpose=purpose, expected_site="raven.localhost",
            replay_store=MemoryReplay(), require_owner_channel=False,
        ))

    principal = _verify(ServicePurpose.STREAM_RELAY, "ws")
    assert principal.purpose is ServicePurpose.STREAM_RELAY and principal.owner_user_id is None
    with pytest.raises(ServiceAuthError):
        _verify(ServicePurpose.JOBS, "ws")
    with pytest.raises(ServiceAuthError):
        _verify(ServicePurpose.STREAM_RELAY, "http")
    # No subscribe was sent by a handshake check.
    assert server.sent == []
    assert not stream_handshake_ok(client, FakeStreamServer(fail_connect=OSError("refused")).connector)


def test_a_lease_close_reconnects_and_resubscribes_after_the_last_seq_and_epoch(stream_settings) -> None:
    client, _ = stream_settings
    frames = committed_frames(JOB)
    server = FakeStreamServer([frames[:3], frames[3:]])
    timeline = _consume(server, client)
    assert timeline.terminal == "committed" and timeline.reconnects == 1 and timeline.connections == 2
    first, second = (json.loads(message) for message in server.sent)
    assert first == {"version": 1, "action": "subscribe", "job_id": JOB, "after": 0}
    assert second == {"version": 1, "action": "subscribe", "job_id": JOB, "after": 2, "epoch": "e1"}
    signatures = [
        {name.lower(): value for name, value in connection["headers"].items()}["signature"]
        for connection in server.connections
    ]
    assert len(set(signatures)) == 2, "every reconnect must be signed anew"


def test_a_gap_waits_for_the_next_snapshot(stream_settings) -> None:
    client, _ = stream_settings
    base = {"version": 1, "job_id": JOB, "epoch": "e1"}
    script = [
        {**base, "type": "snapshot", "seq": 0, "state": "pending"},
        {**base, "type": "started", "seq": 1},
        {**base, "type": "gap", "seq": 9, "state": "reset_required"},
        {**base, "type": "delta", "seq": 10, "text": "ignored until the snapshot"},
        {**base, "type": "snapshot", "seq": 12, "state": "generating", "epoch": "e2"},
        {**base, "type": "delta", "seq": 13, "text": "kept", "epoch": "e2"},
        {**base, "type": "committed", "seq": 14, "epoch": "e2"},
    ]
    timeline = _consume(FakeStreamServer([script]), client)
    assert timeline.gaps == 1 and timeline.deltas == 1 and timeline.streamed_chars == 4
    assert (timeline.last_seq, timeline.last_epoch, timeline.terminal) == (14, "e2", "committed")


def test_reconnects_are_bounded(stream_settings) -> None:
    client, _ = stream_settings
    server = FakeStreamServer([[] for _ in range(10)])
    timeline = _consume(server, client, max_reconnects=3)
    assert timeline.exhausted and timeline.reconnects == 3 and timeline.connections == 4
    assert timeline.terminal is None


def test_ttft_is_the_first_nonempty_delta(stream_settings) -> None:
    client, _ = stream_settings
    timeline = _consume(FakeStreamServer([committed_frames(JOB)]), client, clock=_Ticks())
    # Ticks: snapshot=1, started=2, empty delta=3, first non-empty delta=4.
    assert timeline.first_frame == 1.0 and timeline.first_started == 2.0
    assert timeline.first_delta_nonempty == 4.0
    assert timeline.generation_finished == 6.0 and timeline.committed == 7.0
    assert timeline.deltas == 3 and timeline.answer_outcome == "model" and timeline.finish_reason == "stop"


def test_frames_keep_lengths_not_text(stream_settings) -> None:
    client, _ = stream_settings
    base = {"version": 1, "job_id": JOB, "epoch": "e1"}
    script = [
        {"version": 1, "type": "snapshot", "job_id": JOB, "status": "unavailable"},
        {"version": 1, "type": "error", "code": "subscription_rejected"},
        {"version": 1, "type": "error", "code": "Not A Code " + ANSWER_MARKER},
        "not json " + ANSWER_MARKER,
        *committed_frames(JOB)[1:],
        {**base, "type": "delta", "seq": 99, "text": "after the terminal frame"},
    ]
    timeline = _consume(FakeStreamServer([script]), client)
    assert ANSWER_MARKER not in repr(timeline)
    assert timeline.unavailable_snapshots == 1
    assert timeline.error_codes == ["subscription_rejected", "unknown", "invalid_frame"]
    lengths = [record.text_len for record in timeline.records if record.type == "delta"]
    assert lengths == [0, len(f"{ANSWER_MARKER} part one"), len(f"{ANSWER_MARKER} part two")]
    assert timeline.streamed_chars == sum(lengths)


def test_the_worker_runs_on_its_own_thread_and_reports_failures_by_type(stream_settings) -> None:
    client, _ = stream_settings
    worker = StreamWorker(JOB, open_connection=connect_factory(client, FakeStreamServer([committed_frames(JOB)]).connector),
                          clock=_Ticks()).start()
    timeline = worker.finish(grace=5.0)
    assert timeline is not None and timeline.terminal == "committed" and worker.error_type is None
    broken = FakeStreamServer([[RuntimeError("boom " + ANSWER_MARKER)]])
    failing = StreamWorker(JOB, open_connection=connect_factory(client, broken.connector), clock=_Ticks()).start()
    assert failing.finish(grace=5.0) is None and failing.error_type == "RuntimeError"


# ---------------------------------------------------------------------------
# The real connector (``websockets_connector``) over a fake ``websockets`` client
# ---------------------------------------------------------------------------


def _closed(code: int = 1008) -> ConnectionClosed:
    return ConnectionClosed(Close(code, ""), None)


class _FakeWebsocket:
    """What ``websockets.asyncio.client.connect`` returns: ``send``/``recv`` raise ``ConnectionClosed``."""

    def __init__(self, frames: list, sent: list) -> None:
        self.frames = list(frames)
        self.sent = sent
        self.closed = False

    async def send(self, message: str) -> None:
        if self.frames and self.frames[0] == "close-on-send":
            raise _closed(1011)
        self.sent.append(message)

    async def recv(self):
        if not self.frames:
            raise _closed(1008)  # the relay lease ended
        item = self.frames.pop(0)
        return item if isinstance(item, (str, bytes)) else json.dumps(item)

    async def close(self) -> None:
        self.closed = True


class _FakeWebsocketsClient:
    def __init__(self, scripts: list[list], *, fail: BaseException | None = None) -> None:
        self.scripts = list(scripts)
        self.fail = fail
        self.calls: list[tuple[str, dict]] = []
        self.sockets: list[_FakeWebsocket] = []
        self.sent: list[str] = []

    async def __call__(self, uri, **kwargs):
        self.calls.append((uri, kwargs))
        if self.fail is not None:
            raise self.fail
        socket = _FakeWebsocket(self.scripts.pop(0) if self.scripts else [], self.sent)
        self.sockets.append(socket)
        return socket


def test_the_real_connector_disables_proxies_and_bounds_the_handshake_and_frames(stream_settings, monkeypatch) -> None:
    """``proxy=None``: an HTTP(S)_PROXY/ALL_PROXY must never carry the signed relay handshake off the host."""

    client, _ = stream_settings
    fake = _FakeWebsocketsClient([[]])
    monkeypatch.setattr(stream_module, "websockets_connect", fake)
    assert stream_handshake_ok(client, websockets_connector)
    (uri, kwargs), = fake.calls
    assert uri == STREAM_URI
    assert kwargs["proxy"] is None and "proxy" in kwargs
    assert kwargs["max_size"] == MAX_FRAME_BYTES and kwargs["open_timeout"] == 10
    assert (kwargs["host"], kwargs["port"]) == ("127.0.0.1", 18081)
    assert "signature" in {name.lower() for name in kwargs["additional_headers"]}
    assert fake.sockets[0].closed and fake.sent == [], "a handshake check subscribes to nothing and closes"


def test_the_installed_websockets_client_accepts_the_proxy_argument() -> None:
    """The ``websockets>=15`` pin is what makes ``proxy=None`` mean "no proxy"; a looser pin fails here."""

    assert "proxy" in inspect.signature(websockets.asyncio.client.connect).parameters


def test_connection_closed_becomes_stream_closed_with_its_code() -> None:
    async def _exercise() -> tuple[int | None, int | None]:
        recv_code = send_code = None
        try:
            await _WebsocketsConnection(_FakeWebsocket([], [])).recv()
        except StreamClosed as closed:
            recv_code = closed.code
        try:
            await _WebsocketsConnection(_FakeWebsocket(["close-on-send"], [])).send("x")
        except StreamClosed as closed:
            send_code = closed.code
        return recv_code, send_code

    assert asyncio.run(_exercise()) == (1008, 1011)

    async def _bytes() -> str:
        return await _WebsocketsConnection(_FakeWebsocket([b"{}"], [])).recv()

    assert asyncio.run(_bytes()) == "{}"


def test_the_real_connector_reconnects_after_the_lease_closes_the_socket(stream_settings, monkeypatch) -> None:
    client, _ = stream_settings
    frames = committed_frames(JOB)
    fake = _FakeWebsocketsClient([frames[:3], frames[3:]])
    monkeypatch.setattr(stream_module, "websockets_connect", fake)
    timeline = _consume(None, client, connector=websockets_connector)
    assert timeline.terminal == "committed" and timeline.reconnects == 1 and timeline.connections == 2
    assert not timeline.exhausted
    assert [json.loads(message)["after"] for message in fake.sent] == [0, 2]
    assert all(socket.closed for socket in fake.sockets)


def test_a_failed_real_handshake_is_unavailable_not_an_error(stream_settings, monkeypatch) -> None:
    client, _ = stream_settings
    monkeypatch.setattr(stream_module, "websockets_connect", _FakeWebsocketsClient([], fail=OSError("refused")))
    assert stream_handshake_ok(client, websockets_connector) is False
    timeline = _consume(None, client, connector=websockets_connector, max_reconnects=2)
    assert timeline.exhausted and timeline.connections == 3 and timeline.terminal is None
