"""Shared fakes for the student-simulation harness tests.

Nothing here reaches Docker, Modal, Redis or a socket: Docker is a scripted
argv router, Modal is a scripted runner, the API is an ``httpx.MockTransport``
that verifies every RFC 9421 signature with the real verifier, and the relay
stream is an in-process fake connector.  Keyrings and envelopes are written to
``tmp_path`` with random secrets.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import secrets
import signal
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from scr.integrations.raven_job_contract import deterministic_reply_id
from scr.model_cost_ledger import approved_envelope
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServicePurpose, verify_http_request
from scr.stores.library.evaluation_budget import V3_WHO_RATES
from tools.check_modal_runtime_cost import CommandResult
from tools.student_simulation import guard
from tools.student_simulation.questions import DEFAULT_QUESTION_FILE, load_question_file
from tools.student_simulation.stream import StreamClosed

BASE_TIME = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
ALLOCATION = "serving-20261012-m34-test"
OWNER = "rag-library-cohort-20261001-student-1@example.invalid"
PARENT = "5shl6i2gsq"
API_CONTAINER = "raven-isolated-api-raven-isolated-api-1"
DISPATCHER_CONTAINER = "raven-isolated-api-rag-chat-native-dispatcher-1"
GATEWAY_CONTAINER = "raven-isolated-api-raven-isolated-gateway-1"
ANSWER_MARKER = "ANSWER-MARKER-7f3c"
TITLE_MARKER = "TITLE-MARKER-9d1e"
#: The second displayed citation's title: distinct, so the order of the title digests is observable.
SECOND_TITLE_MARKER = "TITLE-MARKER-2b4a"
SMOKE = load_question_file(DEFAULT_QUESTION_FILE)
SMOKE_TEXTS = tuple(question.text for question in SMOKE.file.questions)


# ---------------------------------------------------------------------------
# Clock
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def utcnow(self) -> datetime:
        return BASE_TIME + timedelta(seconds=self.now - 1_000.0)


# ---------------------------------------------------------------------------
# Keyrings and envelopes
# ---------------------------------------------------------------------------


def _entry(purpose: str) -> dict[str, Any]:
    return {
        "key_id": f"test-{purpose}-v1",
        "purpose": purpose,
        "site": "raven.localhost",
        "secret": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
        "status": "active",
        "not_after": None,
    }


def write_keyring(path: Path, purposes: tuple[str, ...], *, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([_entry(purpose) for purpose in purposes]), encoding="utf-8")
    os.chmod(path, mode)
    return path


def write_keyrings(directory: Path) -> Path:
    write_keyring(directory / "bridge-outbound.json", ("jobs", "chat-metadata"))
    write_keyring(directory / "bridge-stream.json", ("stream-relay",))
    return directory


def api_settings(keyring: Path) -> ServiceAuthSettings:
    """The receiving side: the same keys, as the API would hold them."""

    return ServiceAuthSettings.from_keyring_file(
        environment="isolated",
        authority="rag-chat-api:8080",
        keyring_file=keyring,
        replay_redis_url="redis://replay.invalid:6379/0",
        allow_insecure_same_host_http=True,
    )


def envelope_document(
    *,
    now: datetime = BASE_TIME,
    allocation_id: str = ALLOCATION,
    limits: dict[str, int] | None = None,
    cap: int = 8_750_000,
    starts: timedelta = timedelta(minutes=-5),
    expires: timedelta = timedelta(hours=3),
    scope: str = "raven-serving-paid-models-v1",
    approval: str = "explicitly-approved",
) -> dict[str, Any]:
    return {
        "version": 1,
        "scope": scope,
        "approval": approval,
        "allocation_id": allocation_id,
        "starts_at": (now + starts).isoformat(),
        "expires_at": (now + expires).isoformat(),
        "limits": limits or {"answer": 5, "auxiliary": 6, "embedding": 6, "rerank": 5},
        "estimated_micro_usd_per_call": dict(V3_WHO_RATES),
        "max_estimated_micro_usd": cap,
    }


def write_envelope(repo_root: Path, document: dict[str, Any] | None = None, *, mode: int = 0o600) -> Path:
    path = repo_root / ".cache" / "serving-ledger" / "test-allocation" / "envelope.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document or envelope_document()), encoding="utf-8")
    os.chmod(path, mode)
    return path


# ---------------------------------------------------------------------------
# The ledger as the containers see it
# ---------------------------------------------------------------------------


@dataclass
class FakeLedger:
    envelope: dict[str, Any]
    digest: str
    units: dict[str, int] = field(default_factory=lambda: {"answer": 0, "auxiliary": 0, "embedding": 0, "rerank": 0})
    rows: int = 0
    api_digest: str | None = None
    dispatcher_digest: str | None = None
    refuse_code: str | None = None

    def spend(self, category: str, units: int = 1) -> None:
        self.units[category] += units
        self.rows += units

    @property
    def committed(self) -> int:
        rates = self.envelope["estimated_micro_usd_per_call"]
        return sum(self.units[category] * rates[category] for category in self.units)

    def payload(self, command: str, role: str) -> dict[str, Any]:
        if self.refuse_code is not None:
            return {"ok": False, "code": self.refuse_code}
        state = {
            "allocation_id": self.envelope["allocation_id"],
            "committed_micro_usd": self.committed,
            "max_estimated_micro_usd": self.envelope["max_estimated_micro_usd"],
            "units_by_category": dict(self.units),
            "limits": dict(self.envelope["limits"]),
            "reserved_rows": 0,
            "settled_rows": self.rows,
        }
        if command == "verify":
            digest = self.api_digest if role == "api" else self.dispatcher_digest
            return {"ok": True, "digest": digest or self.digest, **state}
        return {"ok": True, **state}


# ---------------------------------------------------------------------------
# The isolated Raven world: bench, API and stream
# ---------------------------------------------------------------------------


@dataclass
class Job:
    job_id: str
    source: str
    thread: str
    question: str
    polls: int = 0
    delivered: bool = False
    reply: str = field(default_factory=lambda: str(uuid4()))
    title_pending: bool = False
    terminal_status: str = "delivered"
    snapshots_after_delivery: int = 0


class World:
    """One synthetic student's conversation as the bench and API would report it."""

    def __init__(
        self,
        ledger: FakeLedger,
        *,
        polls_until_delivered: int = 2,
        extra_status_key: bool = False,
        terminal_status: str = "delivered",
        handoff_by_ask: dict[int, str] | None = None,
        random_reply_names: bool = False,
        feedback_response: tuple[int, Any] = (200, {"status": "updated"}),
        memory_listing: str = "normal",
        delete_response: tuple[int, Any] = (200, {"status": "deleted"}),
        keep_deleted_facts: bool = False,
        extra_message_ids: tuple[str, ...] = (),
        citation_label: str = "S1",
        untitled_citation_label: str | None = None,
        visible: str = "normal",
        open_response: Any = None,
        title_source: str = "generated",
    ) -> None:
        self.ledger = ledger
        #: ``failed`` delivers the closed failure notice under the deterministic reply name
        #: (CLAUDE.md §5.14); ``cancelled`` and ``stale`` (a failed job whose source changed)
        #: deliver nothing; ``uncertain`` never settles.
        self.terminal_status = terminal_status
        self.handoff_by_ask = dict(handoff_by_ask or {})
        self.random_reply_names = random_reply_names
        self.feedback_response = feedback_response
        #: ``normal``, ``null`` (``{"facts": null}``) or ``without_new`` (the fact never lists).
        self.memory_listing = memory_listing
        self.delete_response = delete_response
        self.keep_deleted_facts = keep_deleted_facts
        self.extra_message_ids = extra_message_ids
        self.citation_label = citation_label
        #: When set, a third displayed citation with this label and no ``title`` key.
        self.untitled_citation_label = untitled_citation_label
        #: ``normal``; ``no_job`` (the handoff never shows a job id); ``no_thread`` (a job id, never a thread).
        self.visible = visible
        #: Replaces the ``open`` event's ``{"status": "recorded"}`` when set.
        self.open_response = open_response
        self.title_source = title_source
        #: Late bot replies (e.g. an earlier question's failure notice) already in a thread.
        self.stray_replies: dict[str, list[str]] = {}
        self.jobs: dict[str, Job] = {}
        self.by_source: dict[str, Job] = {}
        self.polls_until_delivered = polls_until_delivered
        self.extra_status_key = extra_status_key
        self.asked_stdin: list[str] = []
        self.feedback: list[tuple[str, dict[str, Any]]] = []
        self.facts: dict[str, str] = {}
        self.deleted_facts: list[str] = []
        self.events: list[dict[str, Any]] = []
        self.counter = 0
        self.raise_on: str | None = None
        self.titled_threads: set[str] = set()

    # -- bench -----------------------------------------------------------
    def bench(self, command: str, stdin: str) -> dict[str, Any]:
        request = json.loads(stdin)
        assert request["site"] == "raven.localhost"
        if command == "check":
            assert request["owner_user_id"] == OWNER and request["parent_channel_id"] == PARENT
            return {"student_ok": True, "parent_channel_ok": True, "selection_courses": 1}
        if command == "ask":
            self.asked_stdin.append(stdin)
            self.counter += 1
            source = f"src{self.counter:07d}"
            thread = source if request["channel_id"] == PARENT else request["channel_id"]
            assert request["selection_channel_id"] == PARENT
            reply = str(uuid4()) if self.random_reply_names else str(deterministic_reply_id("raven.localhost", thread, source))
            job = Job(job_id=str(uuid4()), source=source, thread=thread, question=request["question"], reply=reply,
                      terminal_status=self.terminal_status)
            self.jobs[job.job_id] = job
            self.by_source[source] = job
            # The query embedding, the rerank and the answer reserve at once.
            for category in ("embedding", "rerank", "answer"):
                self.ledger.spend(category)
            if thread not in self.titled_threads:
                self.titled_threads.add(thread)
                job.title_pending = True
            return {"sent_at_utc": "2026-10-12T09:00:00.000000Z", "client_id": str(uuid4()), "source_message_id": source}
        if command == "status":
            if self.raise_on == "status":
                raise RuntimeError("bench status failed")
            job = self.by_source[request["source_message_id"]]
            stray = [
                {"name": name, "creation_utc": "2026-10-12T09:00:01.000000Z", "chars": 40, "arabic_letters": 0,
                 "latin_letters": 30, "cite_markers_total": 0, "cite_labels": []}
                for name in self.stray_replies.get(job.thread, [])
            ]
            replies = stray + [
                {
                    "name": item.reply, "creation_utc": "2026-10-12T09:00:05.000000Z", "chars": 120,
                    "arabic_letters": 90 if any("؀" <= c <= "ۿ" for c in item.question) else 0,
                    "latin_letters": 5 if any("؀" <= c <= "ۿ" for c in item.question) else 80,
                    "cite_markers_total": 3, "cite_labels": [1, 2],
                }
                for item in self.jobs.values() if item.thread == job.thread and item.delivered
            ]
            handoff = self.handoff_by_ask.get(int(job.source[3:]), "accepted")
            if handoff != "accepted":
                return {"handoff_state": handoff, "job_id": None, "attempts": 1, "thread": None, "bot_replies": []}
            if self.visible == "no_job":
                return {"handoff_state": "pending", "job_id": None, "attempts": 0, "thread": None, "bot_replies": []}
            if self.visible == "no_thread":
                return {"handoff_state": "accepted", "job_id": job.job_id, "attempts": 1, "thread": None,
                        "bot_replies": []}
            payload = {"handoff_state": "accepted", "job_id": job.job_id, "attempts": 1, "thread": job.thread,
                       "bot_replies": replies}
            if self.extra_status_key:
                payload["text"] = ANSWER_MARKER
            return payload
        raise AssertionError(command)

    # -- API ---------------------------------------------------------------
    def _job_for_status(self, payload: dict[str, Any]) -> Job:
        return self.by_source[payload["question_message_id"]]

    def api(self, method: str, path: str, payload: Any, query: str) -> tuple[int, Any]:
        if path == "/v1/raven/jobs/status":
            if self.raise_on == "job_status":
                raise RuntimeError("status route failed")
            if self.raise_on == "interrupt":
                raise KeyboardInterrupt
            if self.raise_on == "sigterm":
                self.raise_on = None
                os.kill(os.getpid(), signal.SIGTERM)
            job = self._job_for_status(payload)
            job.polls += 1
            settled = job.polls >= self.polls_until_delivered
            if settled and job.terminal_status == "uncertain":
                return 200, {"job_id": job.job_id, "status": "uncertain", "updated_at": "2026-10-12T09:00:05Z",
                             "terminal": None}
            if settled and job.terminal_status in {"delivered", "failed"}:
                # A delivered answer, or a failed job's failure notice: either way a bot reply lands.
                job.delivered = True
            if not settled:
                status, terminal = "generating", None
            elif job.terminal_status == "delivered":
                status, terminal = "delivered", {"outcome": "model", "finish_reason": "stop", "fallback_status": "none"}
            else:
                status, terminal = job.terminal_status, None
            return 200, {"job_id": job.job_id, "status": status, "updated_at": "2026-10-12T09:00:05Z", "terminal": terminal}
        if path == "/v1/raven/jobs/terminal/reply":
            return 200, {"state": "available",
                         "terminal": {"outcome": "model", "finish_reason": "stop", "fallback_status": "none"}}
        if path == "/v1/raven/jobs/citations/reply":
            citations = [
                {"label": self.citation_label, "title": TITLE_MARKER, "page_number_zero_based": None, "rank": 1,
                 "scope": "public"},
                {"label": "S3", "title": SECOND_TITLE_MARKER, "page_number_zero_based": 4, "rank": 2,
                 "scope": "private"},
            ]
            if self.untitled_citation_label is not None:
                citations.append({"label": self.untitled_citation_label, "page_number_zero_based": 1, "rank": 3,
                                  "scope": "public"})
            return 200, {"state": "available", "citations": citations}
        if path == "/v1/raven/jobs/relevance/reply":
            return 200, {"state": "available", "sources": [
                {"label": "S1", "reranker_relevance": 0.91, "reranker_relevance_transform": "sigmoid-v1"},
                {"label": "S3", "reranker_relevance": 0.42, "reranker_relevance_transform": "sigmoid-v1"},
            ]}
        if path.endswith("/events"):
            if self.raise_on == "close_interrupt" and payload["event_type"] == "close":
                raise KeyboardInterrupt
            self.events.append(payload)
            if payload["event_type"] == "open" and self.open_response is not None:
                return 200, self.open_response
            return 200, {"status": "recorded"}
        if path.endswith("/feedback"):
            if self.raise_on == "feedback":
                raise RuntimeError("feedback route failed")
            self.feedback.append((path, payload))
            return self.feedback_response
        if path.endswith("/memory/facts") and method == "POST":
            if self.raise_on == "memory":
                raise RuntimeError("memory route failed")
            fact_id = str(uuid4())
            job = self.by_source[payload["native_source_message_id"]]
            self.facts[fact_id] = job.question
            return 200, {"source": "native", "fact_id": fact_id, "content": job.question, "kind": "preference",
                         "source_chat_id": None, "source_message_id": None, "native_source": {},
                         "approved_at": "2026-10-12T09:00:06Z", "last_used_at": None,
                         "expires_at": payload["expires_at"]}
        if path.endswith("/memory/facts") and method == "GET":
            if self.memory_listing == "null":
                return 200, {"facts": None}
            listed = {} if self.memory_listing == "without_new" else self.facts
            return 200, {"facts": [{"fact_id": key, "content": value} for key, value in listed.items()]}
        if "/memory/facts/" in path and method == "DELETE":
            if self.raise_on == "delete_interrupt":
                raise KeyboardInterrupt
            fact_id = path.rsplit("/", 1)[-1]
            if not self.keep_deleted_facts:
                self.facts.pop(fact_id, None)
            self.deleted_facts.append(fact_id)
            return self.delete_response
        if path.endswith("/messages") and method == "GET":
            messages = []
            for job in self.jobs.values():
                messages.append({"source": "native", "message_id": None, "role": "user", "content": job.question,
                                 "native_message": {"conversation_channel_id": job.thread, "message_id": job.source}})
                if job.delivered:
                    messages.append({"source": "native", "message_id": None, "role": "assistant",
                                     "content": ANSWER_MARKER,
                                     "native_message": {"conversation_channel_id": job.thread, "message_id": job.reply}})
            for extra in self.extra_message_ids:
                messages.append({"source": "native", "message_id": None, "role": "assistant", "content": ANSWER_MARKER,
                                 "native_message": {"conversation_channel_id": "x", "message_id": extra}})
            return 200, {"messages": messages, "next_cursor": None, "has_more": False}
        if path.startswith("/v1/chats/") and method == "GET":
            return 200, {"source": "native", "chat_id": None, "title": TITLE_MARKER, "title_source": self.title_source}
        raise AssertionError(f"unexpected route {method} {path}")

    def on_snapshot(self) -> None:
        """A title lands one ledger read *after* the first delivery in a conversation."""

        for job in self.jobs.values():
            if job.delivered and job.title_pending:
                job.snapshots_after_delivery += 1
                if job.snapshots_after_delivery >= 2:
                    job.title_pending = False
                    self.ledger.spend("auxiliary")


class MemoryReplay:
    def __init__(self) -> None:
        self.seen: set[str] = set()

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        if key in self.seen:
            return False
        self.seen.add(key)
        return True


def expected_purpose(path: str) -> ServicePurpose:
    if path.startswith("/v1/raven/jobs"):
        return ServicePurpose.JOBS
    if path.startswith("/v1/chats"):
        return ServicePurpose.CHAT_METADATA
    raise AssertionError(path)


def mock_transport(world: World, settings: ServiceAuthSettings, *, verified: list | None = None,
                   requests: list | None = None) -> httpx.MockTransport:
    replay = MemoryReplay()

    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            # Everything that left the harness for the API: method, URL, headers and body.
            requests.append((request.method, str(request.url), dict(request.headers), request.content))
        if request.url.path == "/v1/health/chat/ready":
            assert "signature" not in request.headers
            return httpx.Response(200, json={"status": "ready"})
        purpose = expected_purpose(request.url.path)
        principal = asyncio.run(verify_http_request(
            ServiceAuthRequest(
                method=request.method,
                scheme=request.url.scheme,
                authority=request.headers["host"],
                path=request.url.path,
                query=request.url.query.decode("ascii"),
                headers=dict(request.headers),
                body=request.content,
            ),
            settings=settings,
            purpose=purpose,
            expected_site="raven.localhost",
            replay_store=replay,
            require_owner_channel=True,
        ))
        if verified is not None:
            verified.append((request.method, request.url.path, purpose.value, principal.owner_user_id, principal.channel_id))
        payload = json.loads(request.content) if request.content else None
        status, body = world.api(request.method, request.url.path, payload, request.url.query.decode("ascii"))
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


class FakeConnection:
    def __init__(self, frames: list[Any], sent: list[str]) -> None:
        self._frames = list(frames)
        self._sent = sent

    async def send(self, message: str) -> None:
        self._sent.append(message)

    async def recv(self) -> str:
        if not self._frames:
            raise StreamClosed(1008)
        item = self._frames.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item if isinstance(item, str) else json.dumps(item)


class FakeStreamServer:
    """Scripted relay: each connection replays one scripted list of frames."""

    def __init__(self, scripts: list[list[Any]] | None = None, *, fail_connect: BaseException | None = None) -> None:
        self.scripts = list(scripts or [])
        self.fail_connect = fail_connect
        self.connections: list[dict[str, Any]] = []
        self.sent: list[str] = []

    def connector(self, uri: str, *, host: str, port: int, headers: dict[str, str]):
        @asynccontextmanager
        async def _open():
            self.connections.append({"uri": uri, "host": host, "port": port, "headers": dict(headers)})
            if self.fail_connect is not None:
                raise self.fail_connect
            frames = self.scripts.pop(0) if self.scripts else []
            yield FakeConnection(frames, self.sent)

        return _open()


def committed_frames(job_id: str, *, reply: str | None = None) -> list[dict[str, Any]]:
    base = {"version": 1, "job_id": job_id, "epoch": "e1"}
    return [
        {**base, "type": "snapshot", "seq": 0, "state": "pending"},
        {**base, "type": "started", "seq": 1},
        {**base, "type": "delta", "seq": 2, "text": ""},
        {**base, "type": "delta", "seq": 3, "text": f"{ANSWER_MARKER} part one"},
        {**base, "type": "delta", "seq": 4, "text": f"{ANSWER_MARKER} part two"},
        {**base, "type": "generation_finished", "seq": 5, "answer_outcome": "model", "finish_reason": "stop",
         "fallback_status": "none"},
        {**base, "type": "committed", "seq": 6, "reply_message_id": reply or str(uuid4())},
    ]


class WorldStream(FakeStreamServer):
    """A relay whose script is derived from the job the client subscribes to."""

    def __init__(self, world: World, *, fail: BaseException | None = None) -> None:
        super().__init__()
        self.world = world
        self.fail = fail

    def connector(self, uri: str, *, host: str, port: int, headers: dict[str, str]):
        server = self

        class _Conn:
            def __init__(self) -> None:
                self.frames: list[Any] | None = None

            async def send(self, message: str) -> None:
                server.sent.append(message)
                command = json.loads(message)
                job = server.world.jobs.get(command["job_id"])
                self.frames = committed_frames(command["job_id"], reply=job.reply if job else None)

            async def recv(self) -> str:
                if server.fail is not None:
                    raise server.fail
                if not self.frames:
                    raise StreamClosed(1008)
                return json.dumps(self.frames.pop(0))

        @asynccontextmanager
        async def _open():
            server.connections.append({"uri": uri, "host": host, "port": port, "headers": dict(headers)})
            yield _Conn()

        return _open()


# ---------------------------------------------------------------------------
# Docker, Modal and the runtime-cost check
# ---------------------------------------------------------------------------


class FakeDocker:
    def __init__(self, ledger: FakeLedger, world: World | None = None, *, gateway_states: list[int] | None = None,
                 services: dict[str, str] | None = None, bench_status: str = "running",
                 bench_check: dict[str, Any] | None = None, clock: FakeClock | None = None,
                 snapshot_fail_all: bool = False, snapshot_fail_calls: frozenset[int] = frozenset(),
                 logs_exit: int = 0) -> None:
        self.ledger = ledger
        self.world = world
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.gateway_states = list(gateway_states if gateway_states is not None else [503, 503, 200])
        self.services = services if services is not None else {
            "raven-isolated-api": f"{API_CONTAINER}\trunning",
            "rag-chat-native-dispatcher": f"{DISPATCHER_CONTAINER}\trunning",
            "raven-isolated-gateway": f"{GATEWAY_CONTAINER}\trunning",
        }
        self.bench_status = bench_status
        self.bench_check = bench_check
        self.clock = clock
        self.snapshot_calls = 0
        #: Ledger ``snapshot`` probes (1-based call numbers, or all) that answer ``ledger_not_configured``.
        self.snapshot_fail_all = snapshot_fail_all
        self.snapshot_fail_calls = snapshot_fail_calls
        self.logs_exit = logs_exit
        #: ``utcnow`` at every bench ``ask``, to check the ``docker logs --since`` stamp.
        self.ask_times: list[datetime] = []
        #: A 200 ``verified`` readiness answer with no pools at all.
        self.ready_pools_empty = False
        self.modal: FakeModal | None = None
        #: Pool ``upstream`` the gateway reports on a 200, and its ``verified`` flag.
        self.ready_upstream = "ready"
        self.ready_verified = True

    def __call__(self, argv, stdin, timeout) -> CommandResult:
        argv = tuple(argv)
        self.calls.append((argv, stdin))
        if argv[:2] == ("ps", "-a"):
            service = next(item.rsplit("=", 1)[1] for item in argv if item.startswith("label=com.docker.compose.service="))
            row = self.services.get(service)
            return CommandResult(0, (row + "\n") if row else "")
        if argv[:1] == ("inspect",):
            return CommandResult(0, self.bench_status + "\n")
        if argv[:2] == ("image", "inspect"):
            return CommandResult(0, "2026-10-12T08:00:00.123456789Z\n")
        if argv[:1] == ("logs",):
            if self.logs_exit:
                return CommandResult(self.logs_exit, "")
            return CommandResult(0, self.logs())
        if argv[:1] == ("exec",):
            if argv[2] in (API_CONTAINER, DISPATCHER_CONTAINER):
                command = argv[-1]
                role = "api" if argv[2] == API_CONTAINER else "dispatcher"
                if command == "snapshot":
                    self.snapshot_calls += 1
                    if self.snapshot_fail_all or self.snapshot_calls in self.snapshot_fail_calls:
                        return CommandResult(0, json.dumps({"ok": False, "code": "ledger_not_configured"}) + "\n")
                    if self.world is not None:
                        self.world.on_snapshot()
                return CommandResult(0, json.dumps(self.ledger.payload(command, role)) + "\n")
            if argv[2] == GATEWAY_CONTAINER:
                code = self.gateway_states.pop(0) if len(self.gateway_states) > 1 else self.gateway_states[0]
                if self.modal is not None and self.ready_verified:
                    self.modal.woken = True
                upstream = self.ready_upstream if code == 200 else "not_ready"
                pools = {} if code == 200 and self.ready_pools_empty else {
                    "chat": {"upstream": upstream, "circuit": "closed"}}
                verified = self.ready_verified if code == 200 else True
                return CommandResult(0, json.dumps({"status_code": code, "verified": verified, "pools": pools}) + "\n")
            if "raven-isolated-bench-1" in argv:
                command = argv[-1]
                if command == "ask" and self.modal is not None:
                    self.modal.woken = True
                if command == "ask" and self.clock is not None:
                    self.ask_times.append(self.clock.utcnow())
                if command == "check" and self.bench_check is not None:
                    return CommandResult(0, json.dumps(self.bench_check) + "\n")
                assert self.world is not None
                return CommandResult(0, json.dumps(self.world.bench(command, stdin)) + "\n")
        raise AssertionError(f"unexpected docker argv {argv[:3]}")

    def logs(self) -> str:
        lines = ["plain log line without metrics", "x rag_metric {not json"]
        if self.world is not None:
            for job in self.world.jobs.values():
                for stage, duration in (("query_embedding", 120), ("rerank", 80), ("library_retrieval", 400),
                                        ("job_generation", 2100), ("job_delivery", 30)):
                    lines.append("2026-10-12 INFO rag.metrics rag_metric " + json.dumps(
                        {"event": "stage_end", "stage": stage, "job_id": job.job_id, "duration_ms": duration,
                         "kind": "answer", "question": job.question}))
                lines.append("rag_metric " + json.dumps(
                    {"event": "medmo_generation", "job_id": job.job_id, "kind": "answer", "prompt_tokens": 1700,
                     "completion_tokens": 90}))
        return "\n".join(lines) + "\n"

    def argv_strings(self) -> list[str]:
        return [part for argv, _stdin in self.calls for part in argv]


class FakeModal:
    """The scale-to-zero live app: no container until something wakes it (``warm`` starts with one)."""

    def __init__(self, *, deployed: bool = True, containers_never_zero: bool = False, stop_exit: int = 0,
                 warm: bool = False, containers_linger_polls: int = 0, app_state: str = "deployed",
                 stays_live_after_stop: bool = False) -> None:
        self.deployed = deployed
        #: ``stopped``: the app exists but a previous teardown stopped it (not live).
        self.stopped = app_state == "stopped"
        #: After ``app stop`` the listing still says ``deployed`` (no containers).
        self.stays_live_after_stop = stays_live_after_stop
        self.containers_never_zero = containers_never_zero
        self.stop_exit = stop_exit
        self.woken = warm
        #: Container listings after the stop that still show the container.
        self.containers_linger_polls = containers_linger_polls
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args) -> CommandResult:
        args = tuple(args)
        self.calls.append(args)
        if args == ("app", "list", "--json"):
            if not self.deployed:
                return CommandResult(0, "[]")
            state = "stopped" if self.stopped and not self.stays_live_after_stop else "deployed"
            return CommandResult(0, json.dumps([{
                "app_id": "ap-LiveLiveLiveLive01", "description": "rag-query-path-inference", "state": state,
                "tasks": "0" if self.stopped else "1", "created_at": "2026-10-12 11:00:00+03:00", "stopped_at": None,
            }]))
        if args == ("container", "list", "--json"):
            if self.stopped and self.containers_linger_polls > 0:
                self.containers_linger_polls -= 1
            elif self.stopped and not self.containers_never_zero:
                return CommandResult(0, "[]")
            if not self.woken and not self.stopped:
                return CommandResult(0, "[]")
            return CommandResult(0, json.dumps([{
                "container_id": "ta-fake", "app_id": "ap-LiveLiveLiveLive01", "app_name": "rag-query-path-inference",
                "start_time": "2026-10-12 12:04:00+03:00",
            }]))
        if args[:2] == ("app", "stop"):
            if self.stop_exit == 0:
                self.stopped = True
            return CommandResult(self.stop_exit, "")
        raise AssertionError(f"unexpected modal argv {args}")


class FakeCheckTool:
    def __init__(self, *exits: int) -> None:
        self.exits = list(exits or (0,))
        self.calls = 0

    def __call__(self) -> guard.CheckToolResult:
        self.calls += 1
        code = self.exits.pop(0) if len(self.exits) > 1 else self.exits[0]
        return guard.CheckToolResult(code, code == 0)


class GitFake:
    def __call__(self, argv) -> CommandResult:
        argv = tuple(argv)
        if argv[:2] == ("log", "-1"):
            return CommandResult(0, "2026-10-12T10:00:00+03:00\n")
        if argv[:1] == ("rev-parse",):
            return CommandResult(0, "8d98789aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n")
        if argv[:1] == ("status",):
            return CommandResult(0, "")
        raise AssertionError(argv)


@dataclass
class Rig:
    deps: guard.Deps
    clock: FakeClock
    ledger: FakeLedger
    world: World
    docker: FakeDocker
    modal: FakeModal
    check: FakeCheckTool
    stream: FakeStreamServer
    envelope_path: Path
    keyrings: Path
    stdout: io.StringIO
    verified: list
    requests: list


def build_rig(tmp_path: Path, *, environ: dict[str, str] | None = None, envelope: dict[str, Any] | None = None,
              check_exits: tuple[int, ...] = (0,), modal: FakeModal | None = None,
              world_options: dict[str, Any] | None = None, stream: FakeStreamServer | None = None,
              docker_options: dict[str, Any] | None = None) -> Rig:
    clock = FakeClock()
    repo = tmp_path / "repo"
    keyrings = write_keyrings(repo / "keyrings")
    envelope_path = write_envelope(repo, envelope)
    document, digest = approved_envelope(envelope_path, now=clock.utcnow())
    ledger = FakeLedger(document, digest)
    world = World(ledger, **(world_options or {}))
    docker = FakeDocker(ledger, world, clock=clock, **(docker_options or {}))
    modal = modal or FakeModal()
    check = FakeCheckTool(*check_exits)
    stream = stream if stream is not None else WorldStream(world)
    verified: list = []
    requests: list = []
    docker.modal = modal
    stdout = io.StringIO()
    deps = guard.Deps(
        docker=docker,
        modal_runner=modal,
        check_tool=check,
        http_transport=mock_transport(world, api_settings(keyrings / "bridge-outbound.json"), verified=verified,
                                      requests=requests),
        stream_connector=stream.connector,
        git=GitFake(),
        utcnow=clock.utcnow,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        environ=environ if environ is not None else {"RAVEN_LIVE_STUDENT_E2E": "1"},
        repo_root=repo,
        keyring_dir=keyrings,
        stdout=stdout,
        install_signal_handlers=False,
    )
    return Rig(deps, clock, ledger, world, docker, modal, check, stream, envelope_path, keyrings, stdout, verified,
               requests)


def write_question_file(path: Path, *, questions: int, conversations: int = 1) -> Path:
    """A valid question file for the rig's student: ``questions`` spread over ``conversations``."""

    per = [questions // conversations + (1 if index < questions % conversations else 0) for index in range(conversations)]
    counter = iter(range(questions))
    document = {
        "schema": "student-simulation-questions/1",
        "id": "unit-file",
        "site": "raven.localhost",
        "student": {"owner_user_id": OWNER, "parent_channel_id": PARENT},
        "conversations": [
            {"id": f"c{conversation + 1}", "questions": [
                {"id": f"q{number}", "language": "en", "kind": "in_sources",
                 "text": f"Explain topic number {number} please?"}
                for number in (next(counter) for _ in range(count))
            ]}
            for conversation, count in enumerate(per)
        ],
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def preflight_options(rig: Rig, **overrides: Any) -> guard.PreflightOptions:
    values = {
        "questions_path": DEFAULT_QUESTION_FILE,
        "envelope_path": str(rig.envelope_path),
        "confirm_allocation": ALLOCATION,
    }
    values.update(overrides)
    return guard.PreflightOptions(**values)
