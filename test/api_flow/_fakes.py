"""In-process stand-ins for every external port the API reaches.

api-flow-marker: p15-fakes-v1

Nothing here replaces application code.  Each fake sits *behind* the port the
production code already uses:

* ``NetworkRouter`` patches ``httpx.HTTPTransport.handle_request`` and
  ``httpx.AsyncHTTPTransport.handle_async_request`` -- the real-socket
  transports -- so the production ``httpx`` clients (gateway, bridge, library
  identity, callback delivery) run unchanged and their requests are answered
  by the in-process services below.  Any other host is refused and recorded,
  which is the network guard: ``ASGITransport``, ``MockTransport`` and
  Starlette's ``TestClient`` transport are different classes and keep working.
* ``FakeRedisServer`` answers ``redis.asyncio.from_url`` clients, so the real
  ``RedisReplayStore``, ``RedisLeaseManager`` and ``RedisRavenStreamEventStore``
  code runs against it.  The stream store's Lua script is ported line by line,
  including Lua's table-reference semantics.
* ``FakeQdrant`` is the real ``qdrant_client`` local engine plus the payload
  index metadata local mode does not keep.
* ``FakeGateway`` and ``FakeRavenBridge`` verify the RFC 9421 signatures the
  application sends, with the real shared verifier, before answering.
* ``FakeFrappeRest`` (WS2) is the university site's standard REST API for
  ``RAVEN_INTEGRATION_MODE=rest``: Raven messages, ``send_message`` and the
  reply ``PUT``, users, LMS enrolments and Education ``Student`` records,
  each checked against the account (assistant or service) the site requires.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import math
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Callable
from uuid import uuid4

import httpx

from scr.shared.service_auth import (
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    verify_http_request,
)

# ---------------------------------------------------------------------------
# Network guard and router
# ---------------------------------------------------------------------------


class NetworkRefused(httpx.ConnectError):
    """A request tried to leave the process for a host no fake answers."""


@dataclass
class FakeResponse:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    chunks: list[bytes] | None = None  # set for an incrementally streamed body


@dataclass
class RecordedCall:
    host: str
    method: str
    path: str
    purpose: str | None
    body: bytes


class _AsyncChunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            # Yield to the loop between frames so a consumer genuinely
            # observes an incremental, ordered stream rather than one blob.
            await asyncio.sleep(0)
            yield chunk


class _SyncChunks(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self):
        yield from self._chunks


class NetworkRouter:
    """Answer known hosts in process; refuse and record every other host."""

    def __init__(self) -> None:
        self._handlers: dict[str, Callable[[httpx.Request, bytes], FakeResponse]] = {}
        self.calls: list[RecordedCall] = []
        self.refused: list[str] = []
        #: Plan 2026-11-23, Part 3 (أ): hosts called while a database connection was pinned.
        self.pinned_calls: list[str] = []
        self._lock = threading.Lock()

    def register(self, host: str, handler: Callable[[httpx.Request, bytes], FakeResponse]) -> None:
        self._handlers[host.lower()] = handler

    def calls_to(self, host: str) -> list[RecordedCall]:
        with self._lock:
            return [call for call in self.calls if call.host == host.lower()]

    def _route(self, request: httpx.Request, body: bytes) -> FakeResponse:
        host = (request.url.host or "").lower()
        from scr.DB.connection_pin import pin_scope_active

        if pin_scope_active():
            # A pinned connection must never wait on a remote call.
            with self._lock:
                self.pinned_calls.append(host)
            raise NetworkRefused(f"api_flow: {host!r} was called inside a database pin scope", request=request)
        handler = self._handlers.get(host)
        with self._lock:
            if handler is None:
                self.refused.append(host)
            else:
                self.calls.append(
                    RecordedCall(
                        host=host,
                        method=request.method,
                        path=request.url.path,
                        purpose=request.headers.get("x-raven-purpose"),
                        body=body,
                    )
                )
        if handler is None:
            raise NetworkRefused(f"api_flow network guard refused a request to {host!r}", request=request)
        return handler(request, body)

    def handle_sync(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        answer = self._route(request, body)
        if answer.chunks is not None:
            return httpx.Response(answer.status, headers=answer.headers, stream=_SyncChunks(answer.chunks), request=request)
        return httpx.Response(answer.status, headers=answer.headers, content=answer.body, request=request)

    async def handle_async(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        answer = self._route(request, body)
        if answer.chunks is not None:
            return httpx.Response(answer.status, headers=answer.headers, stream=_AsyncChunks(answer.chunks), request=request)
        return httpx.Response(answer.status, headers=answer.headers, content=answer.body, request=request)

    def install(self, monkeypatch) -> None:
        router = self

        def sync_transport(self, request):  # noqa: ANN001 - httpx signature
            return router.handle_sync(request)

        async def async_transport(self, request):  # noqa: ANN001 - httpx signature
            return await router.handle_async(request)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync_transport)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_transport)


def json_response(status: int, payload: Any, headers: dict[str, str] | None = None) -> FakeResponse:
    return FakeResponse(
        status=status,
        body=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        headers={"content-type": "application/json", **(headers or {})},
    )


# ---------------------------------------------------------------------------
# Signature verification at the fake services
# ---------------------------------------------------------------------------


class _MemoryReplay:
    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._lock = threading.Lock()

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        with self._lock:
            if key in self._seen:
                return False
            self._seen.add(key)
            return True


_VERIFY_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="api-flow-verify")


def verify_inbound_signature(
    request: httpx.Request,
    body: bytes,
    *,
    settings: ServiceAuthSettings,
    purpose: ServicePurpose,
    site: str,
    replay: _MemoryReplay,
) -> tuple[str | None, str | None]:
    """Verify an outbound application request exactly as its receiver would."""

    headers = {key.lower(): value for key, value in request.headers.items()}
    authority = headers.get("host", request.url.netloc.decode("ascii") if isinstance(request.url.netloc, bytes) else str(request.url.netloc))
    shaped = ServiceAuthRequest(
        method=request.method,
        scheme=request.url.scheme,
        authority=authority,
        path=request.url.raw_path.decode("ascii").split("?", 1)[0],
        query=request.url.query.decode("ascii") if isinstance(request.url.query, bytes) else str(request.url.query),
        headers=headers,
        body=body,
    )
    coroutine = verify_http_request(
        shaped,
        settings=settings,
        purpose=purpose,
        expected_site=site,
        replay_store=replay,
        require_owner_channel=False,
        allow_owner_without_channel=True,
    )
    # Always verify on a private loop in a helper thread: the caller may be a
    # synchronous worker thread or the event loop of an async client.
    principal = _VERIFY_POOL.submit(asyncio.run, coroutine).result(timeout=30)
    return principal.owner_user_id, principal.channel_id


# ---------------------------------------------------------------------------
# Redis
# ---------------------------------------------------------------------------


class RedisScriptError(Exception):
    pass


class FakeRedisServer:
    """One logical Redis server per URL, shared by every client of that URL."""

    _registry: dict[str, "FakeRedisServer"] = {}
    _registry_lock = threading.Lock()

    def __init__(self, url: str) -> None:
        self.url = url
        self.kv: dict[str, tuple[str, float | None]] = {}
        self.streams: dict[str, list[tuple[int, dict[str, str]]]] = defaultdict(list)
        self.lock = threading.RLock()

    @classmethod
    def for_url(cls, url: str) -> "FakeRedisServer":
        with cls._registry_lock:
            server = cls._registry.get(url)
            if server is None:
                server = cls._registry[url] = cls(url)
            return server

    @classmethod
    def reset(cls) -> None:
        with cls._registry_lock:
            cls._registry = {}

    def _get(self, key: str) -> str | None:
        item = self.kv.get(key)
        if item is None:
            return None
        value, deadline = item
        if deadline is not None and deadline <= time.monotonic():
            del self.kv[key]
            return None
        return value

    def _set(self, key: str, value: Any, *, ttl_seconds: float | None = None) -> None:
        self.kv[key] = (str(value), time.monotonic() + ttl_seconds if ttl_seconds else None)


_TERMINAL_STREAM_STATES = {"delivered", "committed", "failed", "stale", "uncertain"}


class FakeRedis:
    """The subset of ``redis.asyncio.Redis`` the application calls."""

    def __init__(self, server: FakeRedisServer) -> None:
        self._server = server

    async def ping(self) -> bool:
        return True

    async def publish(self, channel: str, message: Any) -> int:
        """Pub/sub publish (the job-done hint); no subscriber in api_flow, so 0."""
        return 0

    async def get(self, key: str) -> str | None:
        with self._server.lock:
            return self._server._get(key)

    async def set(self, key: str, value: Any, *, nx: bool = False, px: int | None = None, ex: int | None = None,
                  get: bool = False) -> Any:
        """Redis 7 semantics, including ``NX GET`` (the replay store's one atomic write, plan 2026-11-23)."""
        with self._server.lock:
            previous = self._server._get(key)
            if nx and previous is not None:
                return previous if get else None
            ttl = (px / 1000.0) if px else (float(ex) if ex else None)
            self._server._set(key, value, ttl_seconds=ttl)
            return previous if get else True

    async def delete(self, *keys: str) -> int:
        with self._server.lock:
            removed = 0
            for key in keys:
                removed += int(self._server.kv.pop(key, None) is not None)
                removed += int(self._server.streams.pop(key, None) is not None)
            return removed

    async def config_get(self, name: str) -> dict[str, str]:
        durable = {"appendonly": "yes", "appendfsync": "always", "maxmemory-policy": "noeviction"}
        return {name: durable.get(name, "")}

    async def info(self, section: str | None = None) -> dict[str, Any]:
        if section == "server":
            return {"redis_version": "7.4.0"}
        return {"aof_enabled": 1, "aof_last_write_status": "ok"}

    async def xrange(self, key: str, min: str = "-", max: str = "+", count: int | None = None):  # noqa: A002
        with self._server.lock:
            rows = list(self._server.streams.get(key, ()))
        lower = None
        exclusive = False
        if min not in {"-", None}:
            text = str(min)
            if text.startswith("("):
                exclusive, text = True, text[1:]
            lower = int(text.split("-", 1)[0])
        selected = []
        for sequence, fields in rows:
            if lower is not None and (sequence <= lower if exclusive else sequence < lower):
                continue
            selected.append((f"{sequence}-0", dict(fields)))
            if count is not None and len(selected) >= count:
                break
        return selected

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        keys = [str(value) for value in args[:numkeys]]
        argv = list(args[numkeys:])
        if "redis.call('get', KEYS[1]) == ARGV[1]" in script:
            with self._server.lock:
                if self._server._get(keys[0]) == str(argv[0]):
                    self._server.kv.pop(keys[0], None)
                    return 1
                return 0
        if "raven cumulative stream text exceeds limit" in script:
            return self._publish(script, keys, argv)
        raise RedisScriptError("api_flow FakeRedis does not implement this script")

    def _publish(self, script: str, keys: list[str], argv: list[Any]) -> str:
        """Line-by-line port of ``RedisRavenStreamEventStore._PUBLISH_SCRIPT``.

        Lua tables are references.  The script copies ``event`` into a fresh
        ``snapshot`` table before retyping it, so the stream record keeps its
        own type and fragment text.  The port follows the *script it is
        given*: an aliasing ``local snapshot = event`` is reproduced as the
        same dict (the defect this harness found, confirmed on Redis 7), a
        copy as a copy, and anything else is refused rather than guessed.
        """

        if _LUA_SNAPSHOT_COPY in script:
            aliased = False
        elif _LUA_SNAPSHOT_ALIAS in script:
            aliased = True
        else:
            raise RedisScriptError("api_flow FakeRedis cannot tell how this publish script builds its snapshot")

        sequence_key, stream_key, snapshot_key, epoch_key = keys
        raw, maxlen, ttl, new_epoch, max_frame, max_text = argv
        ttl = float(ttl)
        with self._server.lock:
            previous = self._server._get(snapshot_key)
            if previous:
                prior = json.loads(previous)
                if prior.get("state") in _TERMINAL_STREAM_STATES:
                    return previous
            epoch = self._server._get(epoch_key) or str(new_epoch)
            event = json.loads(raw)
            sequence = int(self._server._get(sequence_key) or "0") + 1
            event["seq"] = sequence
            event["epoch"] = epoch
            text = None
            if previous:
                text = json.loads(previous).get("text")
            if event["type"] == "delta":
                text = (text or "") + (event.get("text") or "")
            elif event["type"] == "generation_finished":
                text = event.get("text") or text
            elif event["type"] == "started":
                text = None
            if text and len(text.encode("utf-8")) > int(max_text):
                raise RedisScriptError("raven cumulative stream text exceeds limit")
            snapshot = event if aliased else dict(event)
            state = event.get("state") or event["type"]
            snapshot["type"] = "snapshot"
            snapshot["state"] = state
            if text:
                snapshot["text"] = text
            else:
                snapshot.pop("text", None)
            snapshot_encoded = json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False)
            if len(snapshot_encoded.encode("utf-8")) > int(max_frame):
                raise RedisScriptError("raven cumulative stream snapshot exceeds frame limit")
            if not self._server._get(epoch_key):
                self._server._set(epoch_key, epoch, ttl_seconds=ttl)
            self._server._set(sequence_key, sequence, ttl_seconds=ttl)
            encoded = json.dumps(event, separators=(",", ":"), ensure_ascii=False)
            stream = self._server.streams[stream_key]
            stream.append((sequence, {"event": encoded}))
            del stream[: max(0, len(stream) - int(maxlen))]
            self._server._set(snapshot_key, snapshot_encoded, ttl_seconds=ttl)
            return encoded

    async def aclose(self) -> None:
        return None

    async def close(self) -> None:
        return None


_LUA_SNAPSHOT_COPY = "local snapshot = {}\nfor key, value in pairs(event) do snapshot[key] = value end\n"
_LUA_SNAPSHOT_ALIAS = "local snapshot = event\n"


def fake_redis_from_url(url: str, **_: Any) -> FakeRedis:
    return FakeRedis(FakeRedisServer.for_url(url))


# ---------------------------------------------------------------------------
# Qdrant
# ---------------------------------------------------------------------------


def build_fake_qdrant():
    """The real local Qdrant engine plus the payload-index metadata it drops."""

    from qdrant_client import QdrantClient
    from qdrant_client.http.models import PayloadIndexInfo

    class FakeQdrant(QdrantClient):
        def __init__(self) -> None:
            super().__init__(location=":memory:")
            self._api_flow_indexes: dict[str, dict[str, Any]] = defaultdict(dict)

        def create_payload_index(self, collection_name, field_name, field_schema=None, **kwargs):  # noqa: ANN001
            self._api_flow_indexes[collection_name][field_name] = field_schema
            return None

        def get_collection(self, collection_name, **kwargs):  # noqa: ANN001
            info = super().get_collection(collection_name, **kwargs)
            schema = {
                name: PayloadIndexInfo(data_type=kind, points=0)
                for name, kind in self._api_flow_indexes.get(collection_name, {}).items()
            }
            return info.model_copy(update={"payload_schema": schema})

        def close(self, *args, **kwargs):  # noqa: ANN001 - shared across stores
            return None

    return FakeQdrant()


# ---------------------------------------------------------------------------
# Deterministic embedding / rerank used by the fake gateway
# ---------------------------------------------------------------------------

_WORD = re.compile(r"\w+", re.UNICODE)
VECTOR_SIZE = 1024


def _tokens(text: str) -> list[str]:
    return [token.lower() for token in _WORD.findall(text) if len(token) > 2]


def embed_text(text: str) -> list[float]:
    """Hashed bag-of-words: cosine similarity tracks shared vocabulary."""

    vector = [0.0] * VECTOR_SIZE
    for token in _tokens(text) or ["empty"]:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % VECTOR_SIZE
        vector[index] += 1.0 if digest[4] % 2 == 0 else -1.0
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


HYBRID_EMBEDDING_MODEL = "bge-m3-hybrid-v1"
HYBRID_EMBEDDING_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"


def hybrid_dense_text(text: str) -> list[float]:
    """``embed_text`` plus one shared positive component.

    The weighted hybrid fusion drops a point whose score sum is not positive
    (no evidence at all).  The shared component keeps every cosine positive,
    so every authorized chunk still reaches the reranker, as it did when this
    harness searched the removed dense-v1 profile; shared vocabulary still
    decides the order.
    """

    vector = embed_text(text)
    vector[0] += 0.5
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


def sparse_embed_text(text: str) -> dict[str, list] | None:
    """Distinct hashed token ids with weight 1.0 (``None`` when there is no token)."""

    indices = sorted({
        int.from_bytes(hashlib.sha256(token.encode("utf-8")).digest()[:4], "big") % 250_002
        for token in _tokens(text)
    })
    if not indices:
        return None
    return {"indices": indices, "values": [1.0] * len(indices)}


def rerank_score(query: str, document: str) -> float:
    query_tokens = set(_tokens(query))
    document_tokens = set(_tokens(document))
    if not query_tokens:
        return -5.0
    overlap = len(query_tokens & document_tokens) / len(query_tokens)
    return round(8.0 * overlap - 4.0, 6)


# ---------------------------------------------------------------------------
# Model gateway
# ---------------------------------------------------------------------------

# Prompt v7 (M13 F2) opens each source block with a plain ``[S1] book ...``
# line; a multimodal message arrives JSON-dumped, so its newline is ``\n``.
_SOURCE_LABEL = re.compile(r'<source_data_json>(?:\n|\\n)\[(S[1-9][0-9]*)\]')


_CURRENT_QUESTION_HEADER = re.compile(r"CURRENT QUESTION \([^\n\\]*?\):(?:\n|\\n)")


def source_labels(messages: list[dict[str, Any]]) -> list[str]:
    """Labels of the ``source_data_json`` blocks actually sent in a prompt."""

    found: list[str] = []
    for message in messages:
        content = message.get("content")
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        found.extend(_SOURCE_LABEL.findall(text))
    return found


@dataclass
class ChatScript:
    """How the fake generation model answers the next completions."""

    mode: str = "echo"  # echo | structured | fixed | cite_unsent | http_500
    fixed_text: str | None = None
    # Which of the labels actually sent in the prompt the answer cites:
    # ``"first"`` (the default, in both answer profiles), ``"last"``, ``"all"``,
    # ``"none"`` or an explicit tuple of labels, cited exactly as given.  A completion
    # whose prompt carried no source (a title or a summary) never cites.
    cite: str | tuple[str, ...] = "first"
    # The inline marker text the answer carries instead of one ``[S#]`` per
    # chosen label, e.g. ``"[S1, S2]"`` or, in the structured profile, fewer
    # markers than the declared ``citations``.  ``None`` keeps the default.
    inline: str | None = None

    def chosen_labels(self, sent: list[str]) -> list[str]:
        if not sent:
            return []
        if self.cite == "first":
            return sent[:1]
        if self.cite == "last":
            return sent[-1:]
        if self.cite == "all":
            return list(sent)
        if self.cite == "none":
            return []
        if isinstance(self.cite, tuple):
            return list(self.cite)
        raise AssertionError(f"unknown cite script {self.cite!r}")


class FakeGateway:
    """OpenAI-compatible chat, BGE embeddings and BGE rerank behind one host."""

    def __init__(self, *, host: str, site: str, keys: tuple[ServiceKey, ...]) -> None:
        self.host = host
        self.site = site
        self.settings = ServiceAuthSettings(
            mode="signed",
            environment="isolated",
            authority=host,
            keys=tuple(key for key in keys if key.purpose is ServicePurpose.GATEWAY),
            replay_redis_url="redis://gateway-replay.api-flow.invalid/0",
            allow_insecure_same_host_http=True,
        )
        self._replay = _MemoryReplay()
        self.script = ChatScript()
        self.chat_requests: list[dict[str, Any]] = []
        self.embedding_inputs: list[list[str]] = []
        self.rerank_requests: list[dict[str, Any]] = []
        self.signature_failures = 0
        # ``GET /readyz`` is the real gateway's unauthenticated readiness
        # route: no body, no credential, not a model call.  The scripted
        # states let a test play a cold start ("starting" answers the real
        # gateway's 503 not_ready shape) before the model is ready.
        self.readiness_requests = 0
        self.readiness_script: list[str] = []
        # Statuses the next signed embedding requests answer with before the
        # fake serves vectors again: plays a gateway whose /readyz said ready
        # while its upstream still refused connections (M13 T4, a 502).
        self.embedding_failure_script: list[int] = []
        # ``(status, not_dispatched)`` the next chat completions answer with
        # before the fake answers again (the durable answer queue,
        # 2026-11-01): a marked 429/503 is the gateway's provable refusal
        # before dispatch, an unmarked 5xx may have reached the model.
        self.chat_failure_script: list[tuple[int, bool]] = []

    def __call__(self, request: httpx.Request, body: bytes) -> FakeResponse:
        if request.method == "GET" and request.url.path == "/readyz":
            return self._readyz(request, body)
        try:
            verify_inbound_signature(
                request, body, settings=self.settings, purpose=ServicePurpose.GATEWAY,
                site=self.site, replay=self._replay,
            )
        except Exception:  # noqa: BLE001 - any verifier refusal is a 401, as at the real gateway
            self.signature_failures += 1
            return json_response(401, {"detail": "unauthorized"})
        payload = json.loads(body.decode("utf-8"))
        path = request.url.path
        if path == "/v1/embeddings":
            texts = list(payload["input"])
            self.embedding_inputs.append(texts)
            if self.embedding_failure_script:
                status = self.embedding_failure_script.pop(0)
                if status == 429:
                    # The real gateway's pool-full refusal: marked as never
                    # dispatched, so the dispatcher may requeue the answer.
                    return json_response(
                        429, {"error": {"message": "bge-m3 is at capacity; retry shortly"}},
                        headers={"X-RAG-Dispatch-State": "not-dispatched", "Retry-After": "1"},
                    )
                return json_response(status, {"error": {"message": "Modal model service is unreachable"}})
            return json_response(200, {
                "data": [{"index": index, "embedding": embed_text(text)} for index, text in enumerate(texts)],
                "model": "bge-m3",
            })
        if path == "/v1/hybrid/embeddings":
            # hybrid-v1 is the library's only index profile (release track D1):
            # the dense part is the same hashed bag of words, the sparse part
            # its distinct token ids, so lexical overlap also scores.
            texts = list(payload["input"])
            self.embedding_inputs.append(texts)
            if self.embedding_failure_script:
                status = self.embedding_failure_script.pop(0)
                if status == 429:
                    return json_response(
                        429, {"error": {"message": "bge-m3 is at capacity; retry shortly"}},
                        headers={"X-RAG-Dispatch-State": "not-dispatched", "Retry-After": "1"},
                    )
                return json_response(status, {"error": {"message": "Modal model service is unreachable"}})
            return json_response(200, {
                "data": [
                    {"index": index, "embedding": hybrid_dense_text(text), "sparse_embedding": sparse_embed_text(text)}
                    for index, text in enumerate(texts)
                ],
                "model": HYBRID_EMBEDDING_MODEL, "model_revision": HYBRID_EMBEDDING_REVISION,
            })
        if path == "/v1/rerank":
            self.rerank_requests.append(payload)
            return json_response(200, {"data": [
                {"index": index, "relevance_score": rerank_score(payload["query"], document)}
                for index, document in enumerate(payload["documents"])
            ]})
        if path == "/v1/chat/completions":
            self.chat_requests.append(payload)
            if self.chat_failure_script:
                status, not_dispatched = self.chat_failure_script.pop(0)
                headers = {"X-RAG-Dispatch-State": "not-dispatched", "Retry-After": "1"} if not_dispatched else {}
                return json_response(status, {"error": {"message": "synthetic gateway refusal"}}, headers=headers)
            return self._chat(payload)
        return json_response(404, {"detail": "not_found"})

    def _readyz(self, request: httpx.Request, body: bytes) -> FakeResponse:
        self.readiness_requests += 1
        assert body == b"", "a readiness request carries no body"
        # The real gateway's plain /readyz is shallow (it contacts no upstream
        # unless GATEWAY_READYZ_PROBE_UPSTREAMS=true); waking is the explicit
        # ?probe=upstream request.
        assert request.url.params.get_list("probe") == ["upstream"], "readiness must ask for the upstream probe"
        assert "signature" not in {name.lower() for name in request.headers}, "readiness is unauthenticated"
        state = self.readiness_script.pop(0) if self.readiness_script else "ready"
        if state == "ready":
            return json_response(200, {"status": "ready", "verified": True, "pools": {
                "chat+embedding+hybrid+rerank": {"upstream": "ready", "circuit": "closed"}}})
        return json_response(503, {"status": "not_ready", "verified": True, "pools": {
            "chat+embedding+hybrid+rerank": {"upstream": "not_ready", "circuit": "closed"}}})

    def _answer_text(self, payload: dict[str, Any]) -> str:
        messages = payload.get("messages") or []
        question = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                content = message.get("content")
                question = content if isinstance(content, str) else json.dumps(content)
                # Echo the question itself, never the current-question line:
                # prompt v7 (M13 F2) ends that line with "e.g. [S1]", which
                # an echo would turn into a citation the script did not ask for.
                # The header holds no newline and no backslash, so the match
                # cannot run past it even in a JSON-dumped multimodal message
                # (one line, newlines as ``\n``); the last header is the
                # prompt's own, which closes the message.
                headers = list(_CURRENT_QUESTION_HEADER.finditer(question))
                if headers:
                    question = question[headers[-1].end():]
                break
        structured = isinstance(payload.get("response_format"), dict)
        labels = sorted(set(source_labels(messages)), key=lambda label: int(label[1:]))
        if self.script.mode == "fixed" and self.script.fixed_text is not None:
            text = self.script.fixed_text
        else:
            # A grounded fake quotes the actual sent excerpt, never the question.
            # Otherwise identifiers in a question become unsupported document facts.
            excerpts = []
            for message in messages:
                content = message.get("content")
                if not isinstance(content, str):
                    continue
                for block in re.findall(r"<source_data_json>\n(.*?)\n</source_data_json>", content, re.S):
                    header, _, encoded = block.partition("\n")
                    match = re.match(r"\[(S[1-9][0-9]*)\]", header)
                    if match:
                        excerpts.append((match.group(1), json.loads(encoded)))
            chosen_for_text = self.script.chosen_labels(labels)
            text = next((excerpt for label, excerpt in excerpts if label in chosen_for_text),
                        "The selected sources do not establish an answer.")
        chosen = self.script.chosen_labels(labels)
        markers = "".join(f"[{label}]" for label in chosen)
        if self.script.inline is not None and chosen:
            markers = self.script.inline
        if structured:
            if self.script.mode == "cite_unsent":
                return json.dumps({"kind": "answer", "text": "Fabricated [S99]", "citations": ["S99"]})
            if chosen:
                return json.dumps(
                    {"kind": "answer", "text": f"{text} {markers}", "citations": chosen}, ensure_ascii=False,
                )
            return json.dumps({"kind": "insufficient_sources", "text": "The selected sources do not cover this.", "citations": []})
        return f"{text} {markers}" if markers else text

    def _chat(self, payload: dict[str, Any]) -> FakeResponse:
        if self.script.mode == "http_500":
            return json_response(500, {"detail": "synthetic upstream failure"})
        text = self._answer_text(payload)
        usage = {"prompt_tokens": 11, "completion_tokens": max(1, len(text) // 4), "total_tokens": 11 + max(1, len(text) // 4)}
        if payload.get("stream"):
            pieces = [text[index:index + 7] for index in range(0, len(text), 7)] or [text]
            frames: list[bytes] = []
            for piece in pieces:
                chunk = {"id": "fake-run", "model": payload.get("model"), "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
                frames.append(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
            final = {"id": "fake-run", "model": payload.get("model"), "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            frames.append(f"data: {json.dumps(final)}\n\n".encode("utf-8"))
            frames.append(f"data: {json.dumps({'id': 'fake-run', 'model': payload.get('model'), 'choices': [], 'usage': usage})}\n\n".encode("utf-8"))
            frames.append(b"data: [DONE]\n\n")
            return FakeResponse(200, headers={"content-type": "text/event-stream"}, chunks=frames)
        return json_response(200, {
            "id": "fake-run",
            "model": payload.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": usage,
        })


# ---------------------------------------------------------------------------
# Raven bridge (Frappe) -- a tiny Raven world
# ---------------------------------------------------------------------------


@dataclass
class RavenUser:
    user_id: str
    roles: tuple[str, ...]
    program: str | None
    courses: tuple[str, ...]
    enabled: bool = True


@dataclass
class RavenMessage:
    message_id: str
    channel_id: str
    role: str
    content: str
    created_at: datetime
    revision: int = 0


@dataclass
class RavenChannel:
    channel_id: str
    owner: str
    bot: str
    created_at: datetime
    messages: list[RavenMessage] = field(default_factory=list)
    # A Raven AI thread opened from the student's assistant DM (the no-patch
    # MVP): its first message is the thread's root and lives in ``parent``.
    parent: str | None = None


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


_BRIDGE_PREFIX = "/api/method/raven_chat_bridge."


class FakeRavenBridge:
    """The bridge's whitelisted methods, answered from an in-memory Raven."""

    def __init__(self, *, host: str, authority: str, site: str, keys: tuple[ServiceKey, ...]) -> None:
        self.host = host
        self.site = site
        self.settings = ServiceAuthSettings(
            mode="signed",
            environment="isolated",
            authority=authority,
            keys=tuple(key for key in keys if key.purpose in {ServicePurpose.NATIVE_READ, ServicePurpose.RESULT_WRITE}),
            replay_redis_url="redis://bridge-replay.api-flow.invalid/0",
            allow_insecure_same_host_http=True,
        )
        self._replay = _MemoryReplay()
        self.users: dict[str, RavenUser] = {}
        self.channels: dict[str, RavenChannel] = {}
        self.deliveries: list[dict[str, Any]] = []
        self.signature_failures = 0
        self.unavailable = False
        self._clock = datetime(2026, 10, 1, 8, 0, tzinfo=UTC)
        self._lock = threading.RLock()

    # -- world building -------------------------------------------------
    def tick(self) -> datetime:
        with self._lock:
            self._clock += timedelta(seconds=7)
            return self._clock

    def add_user(self, user_id: str, *, roles=("Student",), program=None, courses=()) -> None:
        self.users[user_id] = RavenUser(user_id, tuple(roles), program, tuple(courses))

    def add_channel(self, channel_id: str, *, owner: str) -> RavenChannel:
        channel = RavenChannel(channel_id=channel_id, owner=owner, bot="raven-assistant-bot", created_at=self.tick())
        self.channels[channel_id] = channel
        return channel

    def add_thread(self, channel_id: str, *, owner: str, parent: str) -> RavenChannel:
        """An AI thread of ``parent`` (an existing DM of the same owner)."""

        assert self.channels[parent].owner == owner
        channel = self.add_channel(channel_id, owner=owner)
        channel.parent = parent
        return channel

    def post(self, channel_id: str, content: str, *, role: str = "user", message_id: str | None = None) -> RavenMessage:
        with self._lock:
            channel = self.channels[channel_id]
            message = RavenMessage(
                message_id=message_id or f"msg-{uuid4().hex[:12]}",
                channel_id=channel_id,
                role=role,
                content=content,
                created_at=self.tick(),
            )
            channel.messages.append(message)
            return message

    def message(self, channel_id: str, message_id: str) -> RavenMessage | None:
        channel = self.channels.get(channel_id)
        if channel is None:
            return None
        return next((item for item in channel.messages if item.message_id == message_id), None)

    # -- transport ------------------------------------------------------
    def __call__(self, request: httpx.Request, body: bytes) -> FakeResponse:
        path = request.url.path
        if not path.startswith(_BRIDGE_PREFIX):
            return json_response(404, {"exc_type": "DoesNotExistError"})
        method = path[len(_BRIDGE_PREFIX):]
        purpose = ServicePurpose.RESULT_WRITE if method == "events.deliver_job_result" else ServicePurpose.NATIVE_READ
        try:
            claimed_owner, claimed_channel = verify_inbound_signature(
                request, body, settings=self.settings, purpose=purpose, site=self.site, replay=self._replay,
            )
        except Exception:  # noqa: BLE001 - any verifier refusal is a 401, as at the real bridge
            self.signature_failures += 1
            return json_response(401, {"exc_type": "AuthenticationError"})
        if self.unavailable:
            return json_response(503, {"exc_type": "ServiceUnavailable"}, headers={"Retry-After": "3"})
        payload = json.loads(body.decode("utf-8"))
        if claimed_owner != payload.get("owner_user_id"):
            return json_response(403, {"exc_type": "PermissionError"})
        if claimed_channel is not None and claimed_channel != payload.get("channel_id"):
            return json_response(403, {"exc_type": "PermissionError"})
        handler = getattr(self, "_m_" + method.replace(".", "_"), None)
        if handler is None:
            return json_response(404, {"exc_type": "DoesNotExistError"})
        with self._lock:
            return handler(payload)

    def _owned_channel(self, payload: dict[str, Any]) -> RavenChannel | None:
        channel = self.channels.get(payload.get("channel_id"))
        if channel is None or channel.owner != payload.get("owner_user_id"):
            return None
        return channel

    def _candidate(self, channel: RavenChannel, message: RavenMessage) -> dict[str, Any]:
        last = channel.messages[-1].created_at if channel.messages else None
        return {
            "owner_user_id": channel.owner,
            "assigned_bot_id": channel.bot,
            "conversation_channel_id": channel.channel_id,
            # The real resolver reports a thread's root message in the parent
            # DM it was sent to (``native_reader._payload``).
            "message_channel_id": (
                channel.parent
                if channel.parent is not None and channel.messages and message is channel.messages[0]
                else channel.channel_id
            ),
            "source_title": None,
            "channel_created_at": _iso(channel.created_at),
            "channel_last_activity_at": _iso(last) if last else None,
            "message_id": message.message_id,
            "content": message.content,
            "content_type": "plain",
            "message_created_at": _iso(message.created_at),
            "role": message.role,
            "source_revision": message.revision,
        }

    def _m_native_reader_resolve_native_source(self, payload):
        channel = self._owned_channel(payload)
        message = self.message(payload.get("channel_id"), payload.get("message_id")) if channel else None
        if channel is None or message is None:
            return json_response(404, {"exc_type": "DoesNotExistError"})
        return json_response(200, {"message": self._candidate(channel, message)})

    def _m_native_reader_native_history_window(self, payload):
        channel = self._owned_channel(payload)
        if channel is None:
            return json_response(404, {"exc_type": "DoesNotExistError"})
        position = next((index for index, item in enumerate(channel.messages) if item.message_id == payload["message_id"]), None)
        if position is None:
            return json_response(404, {"exc_type": "DoesNotExistError"})
        limit = int(payload["limit"])
        window = channel.messages[max(0, position + 1 - limit): position + 1]
        return json_response(200, {"message": {
            "sources": [self._candidate(channel, item) for item in window],
            "has_more_before": position + 1 > limit,
        }})

    def _m_native_reader_native_conversation(self, payload):
        channel = self._owned_channel(payload)
        if channel is None:
            return json_response(404, {"exc_type": "DoesNotExistError"})
        last = channel.messages[-1].created_at if channel.messages else None
        return json_response(200, {"message": {
            "owner_user_id": channel.owner,
            "site": self.site,
            "conversation_channel_id": channel.channel_id,
            "assigned_bot_id": channel.bot,
            "created_at": _iso(channel.created_at),
            "last_activity_at": _iso(last or channel.created_at),
            "last_activity_is_creation_fallback": last is None,
        }})

    def _m_native_reader_native_history_page(self, payload):
        channel = self._owned_channel(payload)
        if channel is None:
            return json_response(404, {"exc_type": "DoesNotExistError"})
        ordered = sorted(channel.messages, key=lambda item: (item.created_at, item.message_id), reverse=True)
        if payload.get("before_timestamp"):
            boundary = (
                datetime.fromisoformat(payload["before_timestamp"].replace("Z", "+00:00")),
                payload["before_message_id"],
            )
            ordered = [item for item in ordered if (item.created_at, item.message_id) < boundary]
        limit = int(payload["limit"])
        return json_response(200, {"message": {
            "sources": [self._candidate(channel, item) for item in ordered[:limit]],
            "has_more": len(ordered) > limit,
        }})

    def _m_native_reader_library_identity(self, payload):
        # The bridge's ``lms-access-v1`` contract (since ``6ff4e8e``): a request
        # without the exact version is refused, and every body echoes it
        # (``raven_chat_bridge.native_reader.library_identity`` and
        # ``lms_access.require_access_contract`` at ``9120b96``).
        from scr.shared.lms_access import LMS_ACCESS_CONTRACT

        if payload.get("lms_access_contract") != LMS_ACCESS_CONTRACT:
            return json_response(403, {"exc_type": "PermissionError"})
        user = self.users.get(payload.get("owner_user_id"))
        if user is None:
            return json_response(403, {"exc_type": "PermissionError"})
        return json_response(200, {"message": {
            "lms_access_contract": LMS_ACCESS_CONTRACT,
            "owner_user_id": user.user_id,
            "enabled": user.enabled,
            "roles": list(user.roles),
            "program": user.program,
            "course_source_ids": list(user.courses),
            "has_student_record": True,
        }})

    def _m_events_deliver_job_result(self, payload):
        # ``events.deliver_job_result`` refused a delivery without the
        # ``lms-access-v1`` contract (``require_delivery_access`` at ``9120b96``).
        from scr.shared.lms_access import LMS_ACCESS_CONTRACT

        if payload.get("lms_access_contract") != LMS_ACCESS_CONTRACT:
            return json_response(403, {"exc_type": "PermissionError"})
        channel = self._owned_channel(payload)
        question = self.message(payload.get("channel_id"), payload.get("question_message_id")) if channel else None
        if channel is None or question is None:
            return json_response(404, {"exc_type": "DoesNotExistError"})
        if hashlib.sha256(question.content.encode("utf-8")).hexdigest() != payload.get("question_digest"):
            return json_response(409, {"exc_type": "StaleSource"})
        # The bridge names the Raven reply after the API's deterministic reply
        # UUID; the API refuses a receipt naming any other message.
        reply_id = str(payload["reply_message_id"])
        if self.message(channel.channel_id, reply_id) is None:
            self.post(channel.channel_id, payload["reply"], role="assistant", message_id=reply_id)
        self.deliveries.append(payload)
        return json_response(200, {"message": {"job_id": payload["job_id"], "status": "delivered", "raven_reply_message_id": reply_id}})


# ---------------------------------------------------------------------------
# The university's Frappe/Raven site over its standard REST API (WS2)
# ---------------------------------------------------------------------------
#
# ``FakeRavenBridge`` above answers the deleted bridge's whitelisted methods
# for the ``legacy_bridge`` mode and stays as it is.  ``FakeFrappeRest`` is
# the ``rest`` mode's counterpart: the unpatched site, reached only with the
# assistant account (Raven) and the read-only service account (users, LMS).
# It reuses the unit tests' ``FakeFrappe`` documents and checks, with real
# timestamps so the poller's cursor and the history order behave as on a site.


class _RavenSite:
    """``FakeFrappe`` with wall-clock timestamps, built lazily (it imports test helpers)."""

    @staticmethod
    def build(stamp: Callable[[], str]):
        from test.scr.integrations.frappe_rest._fake_frappe import FakeFrappe

        class Site(FakeFrappe):
            def send_timestamp(self) -> str:
                return stamp()

            def edit_timestamp(self) -> str:
                return stamp()

        return Site()


class FakeFrappeRest:
    """Raven messages, send/PUT, users, LMS enrolments and Student records, over REST."""

    def __init__(self, *, host: str) -> None:
        from test.scr.integrations.frappe_rest import _fake_frappe as rest

        self.host = host
        self.assistant = rest.ASSISTANT
        self.assistant_key = rest.ASSISTANT_KEY
        self.service_key = rest.SERVICE_KEY
        self._lock = threading.RLock()
        self._last = datetime.now(UTC)
        self.site = _RavenSite.build(self.stamp)
        #: WS3: OAuth access tokens of the ``eye_college_mobile`` client -> user.
        self.oauth_tokens: dict[str, str] = {}
        #: Every ``frappe.auth.get_logged_user`` call, by token (the cache test).
        self.logged_user_calls: list[str] = []
        #: Every ``introspect_token`` call, by token (2026-11-02).
        self.introspect_calls: list[str] = []

    # -- clock --------------------------------------------------------------
    def stamp(self) -> str:
        """A strictly increasing Frappe ``Datetime`` (site time zone UTC)."""

        with self._lock:
            now = datetime.now(UTC)
            self._last = now if now > self._last else self._last + timedelta(microseconds=1)
            return self._last.replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")

    # -- world building -------------------------------------------------------
    def add_user(self, user_id: str, *, roles=("Student",), lms_courses=(), student_record: bool | None = True) -> None:
        self.site.put("User", {"name": user_id, "enabled": 1, "roles": [{"role": role} for role in roles]})
        for course in lms_courses:
            self.site.put("LMS Enrollment", {"name": f"enr-{uuid4().hex[:8]}", "member": user_id, "course": course,
                                             "progress": 0})
        if student_record is not None:
            self.site.put("Student", {"name": f"EDU-STU-{uuid4().hex[:6]}", "user": user_id,
                                      "enabled": 1 if student_record else 0})

    def issue_token(self, user_id: str) -> str:
        """WS3: an OAuth access token the mobile app would hold for ``user_id``."""

        token = f"oauth-{uuid4().hex}"
        self.oauth_tokens[token] = user_id
        return token

    def revoke_token(self, token: str) -> None:
        self.oauth_tokens.pop(token, None)

    def dm(self, student: str) -> str:
        """The student's direct message with the assistant (created once)."""

        channel = f"{student} _ {self.assistant}"
        if channel not in self.site.documents.get("Raven Channel", {}):
            self.site.put("Raven Channel", {"name": channel, "is_direct_message": 1, "is_self_message": 0,
                                            "dm_user_1": student, "dm_user_2": self.assistant,
                                            "creation": self.stamp(), "last_message_timestamp": None})
            for index, member in enumerate((student, self.assistant)):
                self.site.put("Raven Channel Member", {"name": f"{channel}-m{index}", "channel_id": channel,
                                                       "user_id": member})
        return channel

    def post(self, channel: str, owner: str, content: str, *, message_type: str = "Text",
             batch: str | None = None) -> str:
        """A message a person sends in Raven's UI (Raven fills ``text`` and ``content``)."""

        stamp = self.stamp()
        name = f"msg-{uuid4().hex[:12]}"
        self.site.put("Raven Message", {
            "name": name, "owner": owner, "creation": stamp, "modified": stamp, "channel_id": channel,
            "text": f"<p>{content}</p>", "content": content, "message_type": message_type, "file": None,
            "is_edited": 0, "is_reply": 0, "linked_message": None, "is_bot_message": 0, "json": None,
            "message_batch_id": batch,
        })
        self.site.documents["Raven Channel"][channel]["last_message_timestamp"] = stamp
        return name

    def post_file(self, channel: str, owner: str, file_url: str, content: bytes) -> str:
        """W6: a file a person sends in Raven's UI (a ``File`` message; the bytes behind its URL)."""

        name = self.post(channel, owner, "", message_type="File")
        row = self.site.documents["Raven Message"][name]
        row.update(text=None, content=None, file=file_url)
        self.site.files[file_url] = content
        return name

    def thread(self, root: str, *, members: tuple[str, ...] | None = None) -> str:
        """W6: ``raven.api.threads.create_thread`` on message ``root`` of a DM (Raven 3).

        The thread channel is named after the root message, private,
        ``is_thread`` with ``is_dm_thread`` copied from the DM, and its members
        are the student and the DM peer.
        """

        message = self.site.documents["Raven Message"][root]
        parent = self.site.documents["Raven Channel"][message["channel_id"]]
        users = members or (parent["dm_user_1"], parent["dm_user_2"])
        self.site.put("Raven Channel", {"name": root, "channel_name": root, "type": "Private", "is_thread": 1,
                                        "is_dm_thread": parent.get("is_direct_message", 0), "is_ai_thread": 0,
                                        "is_direct_message": 0, "is_self_message": 0, "creation": self.stamp(),
                                        "last_message_timestamp": None})
        for index, member in enumerate(users):
            self.site.put("Raven Channel Member", {"name": f"{root}-m{index}", "channel_id": root, "user_id": member})
        message["is_thread"] = 1
        return root

    def edit(self, name: str, content: str) -> None:
        row = self.site.documents["Raven Message"][name]
        row.update(text=f"<p>{content}</p>", content=content, is_edited=1, modified=self.stamp())

    def delete(self, name: str) -> None:
        self.site.delete("Raven Message", name)

    def replies(self, question: str) -> list[dict[str, Any]]:
        """The assistant's replies to one question, oldest first."""

        rows = [row for row in self.site.documents.get("Raven Message", {}).values()
                if row["owner"] == self.assistant and row.get("linked_message") == question]
        return sorted(rows, key=lambda row: row["creation"])

    def requests(self, method: str | None = None, path_part: str = "") -> list[httpx.Request]:
        from urllib.parse import unquote

        return [request for request in self.site.requests
                if (method is None or request.method == method) and path_part in unquote(request.url.path)]

    # -- transport -------------------------------------------------------------
    def __call__(self, request: httpx.Request, body: bytes) -> FakeResponse:
        if request.url.path == "/api/method/frappe.integrations.oauth2.introspect_token":
            # 2026-11-02: Frappe 16's guest introspection; unknown token -> ``active: false`` (HTTP 200).
            from urllib.parse import parse_qs

            token = (parse_qs(body.decode("ascii", "replace")).get("token") or [""])[0]
            with self._lock:
                self.introspect_calls.append(token)
                user = self.oauth_tokens.get(token)
            facts: dict = {"active": False}
            if user is not None:
                facts = {"active": True, "client_id": "eye_college_mobile", "trusted_client": 0,
                         "exp": int(datetime.now(UTC).timestamp()) + 3600, "scope": "all openid", "email": user}
            return FakeResponse(status=200, body=json.dumps(facts).encode(),
                                headers={"content-type": "application/json"})
        if request.url.path == "/api/method/frappe.auth.get_logged_user":
            # WS3: ``{"message": "<user>"}`` for a live token, Frappe's 401 otherwise.
            authorization = request.headers.get("authorization", "")
            token = authorization[len("Bearer "):] if authorization.startswith("Bearer ") else ""
            with self._lock:
                self.logged_user_calls.append(token)
                user = self.oauth_tokens.get(token)
            if user is None:
                return FakeResponse(status=401, body=json.dumps({"exc_type": "AuthenticationError"}).encode(),
                                    headers={"content-type": "application/json"})
            return FakeResponse(status=200, body=json.dumps({"message": user}).encode(),
                                headers={"content-type": "application/json"})
        forwarded = httpx.Request(request.method, request.url, headers=request.headers, content=body)
        with self._lock:
            response = self.site(forwarded)
        return FakeResponse(status=response.status_code, body=response.content,
                            headers={"content-type": response.headers.get("content-type", "application/json")})
