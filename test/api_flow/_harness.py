"""Compose the real application under a named runtime profile.

api-flow-marker: p15-harness-v1

The application is built by ``scr.main.create_app()`` and started through its
real lifespan.  The harness changes only what a deployment changes: the
environment (test-only values, never read from ``.env``), a keyring file of
throwaway keys, and the external ports answered in ``_fakes``.

Workers are the production entry points, run in background threads:

* ``run_native_dispatcher_from_environment`` (the answer worker), stopped by
  cancellation;
* ``run_library_worker_from_environment`` (the ingestion worker), stopped by
  making its idle ``sleep`` raise once a stop is requested.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlencode
from uuid import uuid4

# Imported first, on purpose: ``scr.main`` calls ``load_dotenv()`` at import
# time.  Importing it here -- before any test scrubs the environment -- means
# that one-time load cannot run *after* a scrub and re-introduce a developer's
# ``.env`` values into a profile.
import scr.main  # noqa: F401  (import side effect is the point)
from scr.shared.service_auth import (
    ServiceAuthRequest,
    ServiceKey,
    ServicePurpose,
    sign_http_request,
)
from scr.stores.library.contracts import canonical_course_ref

from . import _fakes
from ._safe_errors import WorkerFailure, diagnostic

# ---------------------------------------------------------------------------
# Fixed synthetic world
# ---------------------------------------------------------------------------

SITE = "api-flow.test"
API_AUTHORITY = "api.api-flow.test"
GATEWAY_HOST = "gateway.api-flow.test"
BRIDGE_HOST = "raven-bridge"
# WS2: the university site's standard REST API (``RAVEN_INTEGRATION_MODE=rest``).
FRAPPE_REST_HOST = "frappe.api-flow.test"
BRIDGE_AUTHORITY = "raven.api-flow.test"
QDRANT_URL = "http://qdrant.api-flow.test:6333"
REPLAY_REDIS_URL = "redis://replay.api-flow.test:6379/0"
LEASE_REDIS_URL = "redis://leases.api-flow.test:6379/1"
STREAM_REDIS_URL = "redis://stream.api-flow.test:6379/2"
CALLBACK_URL = f"http://{BRIDGE_HOST}/api/method/raven_chat_bridge.events.deliver_job_result"
IDENTITY_URL = f"http://{BRIDGE_HOST}/api/method/raven_chat_bridge.native_reader.library_identity"

PROGRAM = "api-flow-program"
SEMESTER = "api-flow-semester"
COURSE = "api-flow-course"
COURSE_REF = canonical_course_ref(PROGRAM, 2, SEMESTER, COURSE)
CHAPTER = "chapter:api-flow-cardiology"

STUDENT_A = "api.flow.student.a@example.invalid"
STUDENT_B = "api.flow.student.b@example.invalid"
MODERATOR = "api.flow.moderator@example.invalid"
OUTSIDER = "api.flow.outsider@example.invalid"
# M13 T13: the LMS sync service principal (``RAVEN_LMS_SYNC_PRINCIPAL``), the
# only owner the bridge's LMS change notice may be signed for.
LMS_SYNC_PRINCIPAL = "api-flow-lms-sync@service.invalid"
DEV_SERVICE_TOKEN = "t" * 40

INBOUND_PURPOSES = (
    ServicePurpose.JOBS,
    ServicePurpose.CHAT_METADATA,
    ServicePurpose.ADMIN,
    ServicePurpose.LIBRARY,
    ServicePurpose.LIBRARY_ADMIN,
    ServicePurpose.STREAM_RELAY,
)
OUTBOUND_PURPOSES = (ServicePurpose.NATIVE_READ, ServicePurpose.RESULT_WRITE, ServicePurpose.GATEWAY)

# One process-wide throwaway keyring; secrets never leave this module.
KEYS: dict[ServicePurpose, ServiceKey] = {
    purpose: ServiceKey(
        key_id=f"api-flow-{purpose.value}",
        purpose=purpose,
        site=SITE,
        secret=secrets.token_bytes(32),
    )
    for purpose in (*INBOUND_PURPOSES, *OUTBOUND_PURPOSES)
}
# A key the API has never been told about, for forged-signature cases.
FOREIGN_KEY = ServiceKey(key_id="api-flow-foreign", purpose=ServicePurpose.JOBS, site=SITE, secret=secrets.token_bytes(32))


def write_keyring(path: Path) -> Path:
    entries = [
        {
            "key_id": key.key_id,
            "purpose": key.purpose.value,
            "site": key.site,
            "secret": base64.b64encode(key.secret).decode("ascii"),
            "status": "active",
            "not_after": None,
        }
        for key in KEYS.values()
    ]
    path.write_text(json.dumps(entries), encoding="utf-8")
    path.chmod(0o600)
    return path


# ---------------------------------------------------------------------------
# Runtime profiles
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Runtime:
    """One deployable profile.  Every profile is native and signed.

    The ``legacy+library``, ``legacy`` and ``legacy-local`` profiles left the
    matrix on 2026-10-06 with the legacy (non-native) persistence mode they
    exercised: it could not serve the migrated head (``chats``/``messages``
    are retired), and ``legacy-local`` was the only profile in development
    auth mode with the local-anonymous cookie routes, both retired with it.
    """

    label: str
    library: bool


RUNTIMES: dict[str, Runtime] = {
    "native+library": Runtime("native+library", library=True),
    "native": Runtime("native", library=False),
}
RUNTIME_LABELS = tuple(RUNTIMES)

# Prefixes of every variable the application reads.  All are removed before a
# profile is applied, so a developer's ``.env`` (which ``scr.main`` loads at
# import) can never leak a real endpoint or credential into a test.
_SCRUBBED_PREFIXES = (
    "RAVEN_", "MODEL_GATEWAY", "MEDMO_", "GATEWAY_", "QDRANT_", "BGE_", "HYBRID_BGE_",
    "RERANKER_", "EMBEDDING_PROVIDER", "MODAL_", "RAG_", "DATABASE_", "DB_POOL_", "DB_MAX_", "MODEL_PATH",
    "FRAPPE_REST_", "LEGACY_BRIDGE_", "ASSISTANT_",
)


def scrub_environment(monkeypatch) -> None:
    for name in list(os.environ):
        if name.startswith(_SCRUBBED_PREFIXES):
            monkeypatch.delenv(name, raising=False)


def apply_runtime_environment(monkeypatch, runtime: Runtime, *, tmp_path: Path, stream: bool = True) -> None:
    """Set exactly the deployment variables a profile needs, all synthetic."""

    scrub_environment(monkeypatch)
    values: dict[str, str] = {
        "RAVEN_CHAT_SITE": SITE,
        "RAVEN_CHAT_SERVICE_TOKEN": DEV_SERVICE_TOKEN,
        # Validated as a string only; the session factory comes from the
        # guarded disposable schema (or never connects when none is used).
        "DATABASE_URL": "mysql+pymysql://api-flow.invalid/api_flow_unused",
        # ``DatabaseSettings`` also reads DB keys straight from the project
        # ``.env`` file when the process lacks them; pin every one here.
        "DATABASE_CONNECTION_MODE": "direct",
        "RAG_RUN_MODE": "api",
        "RAVEN_CHAT_REDIS_URL": LEASE_REDIS_URL,
        "MODEL_GATEWAY_URL": f"http://{GATEWAY_HOST}",
        "MODEL_GATEWAY_API_KEY": "g" * 40,
        "MEDMO_SERVED_MODEL_NAME": "medmo-api-flow",
        "RAVEN_CHAT_CURSOR_SECRET": "c" * 48,
        "RAVEN_CHAT_REQUEST_TIMEOUT_SECONDS": "20",
        "RAVEN_CHAT_LOCK_LEASE_SECONDS": "40",
        "RAVEN_CHAT_SUMMARY_TIMEOUT_SECONDS": "10",
        "RAVEN_CHAT_SUMMARY_TOTAL_TIMEOUT_SECONDS": "20",
        "RAVEN_JOB_GENERATION_LEASE_SECONDS": "60",
        "RAVEN_JOB_POLLING_SECONDS": "0.05",
        "RAVEN_JOB_DISPATCH_CONCURRENCY": "1",
        # Plan 2026-11-23, Part 3 (أ): the journeys run with database pin scopes
        # on (off is the production default until measured), so the network
        # guard proves no remote call runs inside one.
        "RAVEN_DB_CONNECTION_PIN_ENABLED": "true",
        "RAVEN_JOB_DELIVERY_RETRY_DELAY_SECONDS": "0.2",
        "RAVEN_JOB_KNOWN_REJECTION_DELAY_SECONDS": "0.2",
        "RAVEN_NATIVE_PERSISTENCE_ENABLED": "true",
        "RAVEN_BRIDGE_CALLBACK_URL": CALLBACK_URL,
        "RAVEN_BRIDGE_CALLBACK_TOKEN": "b" * 40,
        "RAVEN_BRIDGE_CALLBACK_HOST": BRIDGE_AUTHORITY,
        "RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_ENABLED": "false",
        # Plan C1 (2026-11-05): these journeys count one model call per
        # answer; the turn analysis is driven by its own unit tests
        # (test/scr/integrations/test_turn_routing.py).
        "RAVEN_TURN_ANALYSIS_ENABLED": "false",
        # 2026-11-10: the same for the yes/no attachment question, driven by
        # test/scr/integrations/test_raven_attachment_reference.py.
        "RAVEN_ATTACHMENT_REFERENCE_ENABLED": "false",
        # Both runtimes: the notice route is mounted (and gated) in both.
        "RAVEN_LMS_SYNC_PRINCIPAL": LMS_SYNC_PRINCIPAL,
        # WS4: the retired bridge's operations are off by default; this
        # harness drives every operation, so it turns them on explicitly, and
        # pins the bridge integration (``rest_mode_environment`` overrides it).
        "LEGACY_BRIDGE_ROUTES_ENABLED": "true",
        "RAVEN_INTEGRATION_MODE": "legacy_bridge",
    }
    keyring = write_keyring(tmp_path / "api-flow-keyring.json")
    values.update({
        "RAVEN_SERVICE_AUTH_MODE": "signed",
        "RAVEN_SERVICE_AUTH_ENVIRONMENT": "isolated",
        "RAVEN_SERVICE_AUTH_AUTHORITY": API_AUTHORITY,
        "RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP": "true",
        "RAVEN_SERVICE_AUTH_KEYRING_FILE": str(keyring),
        "RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL": REPLAY_REDIS_URL,
    })
    if stream:
        values.update({
            "RAVEN_STREAM_ENABLED": "true",
            "RAVEN_STREAM_REDIS_URL": STREAM_REDIS_URL,
            "RAVEN_STREAM_SITE": SITE,
        })
    if runtime.library:
        originals = tmp_path / "library-originals"
        originals.mkdir(exist_ok=True)
        values.update({
            "RAG_LIBRARY_ENABLED": "true",
            "RAVEN_LIBRARY_ORIGINAL_ROOT": str(originals),
            "RAVEN_LIBRARY_IDENTITY_URL": IDENTITY_URL,
            "RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS": "0",
            "RAVEN_LIBRARY_QDRANT_URL": QDRANT_URL,
            # hybrid-v1 is the only index profile (release track D1).
            "RAVEN_LIBRARY_HYBRID_ENABLED": "true",
            "RAVEN_LIBRARY_RERANK_ENABLED": "true",
            # The fake reranker scores word overlap (8 * overlap - 4), not BGE;
            # its relevance floor sits at overlap ~0.13: a follow-up with an
            # anchor still passes, a question sharing no word does not.
            "RAVEN_LIBRARY_MIN_RERANK_RELEVANCE": "0.05",
            "RAVEN_LIBRARY_JOB_POLL_SECONDS": "0.05",
            "RAVEN_LIBRARY_JOB_LEASE_SECONDS": "120",
            "RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS": "30",
        })
    for name, value in values.items():
        monkeypatch.setenv(name, value)


# ---------------------------------------------------------------------------
# Request recording (coverage evidence) and the downstream probe
# ---------------------------------------------------------------------------


@dataclass
class Hit:
    runtime: str
    method: str
    path: str
    status: int | None
    test: str | None
    safe_http_diagnostic: str | None = None
    http_capture_failed: bool = False


RECORDED: list[Hit] = []
CURRENT_TEST: list[str | None] = [None]
_HIT_SCOPE_KEY = "api_flow.recorded_hit"


class RecordingASGI:
    """Outermost wrapper: records every HTTP request a test actually sent."""

    def __init__(self, app, runtime: str) -> None:
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        hit = Hit(self.runtime, scope["method"], scope["path"], None, CURRENT_TEST[0])
        RECORDED.append(hit)
        scope[_HIT_SCOPE_KEY] = hit

        async def send_recorded(message) -> None:
            if message["type"] == "http.response.start":
                hit.status = message["status"]
            await send(message)

        await self.app(scope, receive, send_recorded)


def _capture_handled_http_errors(app) -> None:
    """Wrap this app's handler before startup; retain only bounded metadata."""
    from inspect import iscoroutinefunction

    from starlette.exceptions import HTTPException

    assert app.middleware_stack is None, "HTTP diagnostics must be installed before startup"
    original = app.exception_handlers[HTTPException]
    assert iscoroutinefunction(original), "The API HTTP handler must remain async"

    async def capture(request, error):
        hit = request.scope.get(_HIT_SCOPE_KEY)
        if type(error.status_code) is int and 500 <= error.status_code <= 599 and isinstance(hit, Hit):
            try:
                hit.safe_http_diagnostic = diagnostic(error)
            except Exception:  # A diagnostic must not change the original response.
                hit.http_capture_failed = True
        return await original(request, error)

    app.add_exception_handler(HTTPException, capture)


class DownstreamProbe:
    """Innermost user middleware: proves whether a request got past auth."""

    entered: list[tuple[str, str]] = []

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            DownstreamProbe.entered.append((scope["method"], scope["path"]))
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


def signed_headers(
    *,
    purpose: ServicePurpose | None,
    method: str,
    path: str,
    body: bytes,
    owner: str | None = None,
    channel: str | None = None,
    query: str = "",
    key: ServiceKey | None = None,
    content_type: str | None = "application/json",
    scheme: str = "http",
) -> dict[str, str]:
    active = key or KEYS[purpose]
    headers = sign_http_request(
        ServiceAuthRequest(method=method, scheme=scheme, authority=API_AUTHORITY, path=path, query=query, headers={}, body=body),
        key=active,
        owner_user_id=owner,
        channel_id=channel,
        nonce=uuid4().hex,
    )
    if content_type is not None:
        headers["content-type"] = content_type
    return headers


def encode_json(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------------------
# The running application
# ---------------------------------------------------------------------------


@dataclass
class World:
    """External services shared by the app and its workers for one test."""

    router: _fakes.NetworkRouter
    gateway: _fakes.FakeGateway
    bridge: _fakes.FakeRavenBridge
    qdrant: Any
    frappe: _fakes.FakeFrappeRest | None = None


def build_world(monkeypatch) -> World:
    import redis
    import redis.asyncio

    import scr.stores.library.qdrant as library_qdrant
    from scr.stores.library.hybrid_qdrant import LibraryHybridQdrantStore

    _fakes.FakeRedisServer.reset()
    router = _fakes.NetworkRouter()
    router.install(monkeypatch)
    gateway = _fakes.FakeGateway(host=GATEWAY_HOST, site=SITE, keys=tuple(KEYS.values()))
    bridge = _fakes.FakeRavenBridge(host=BRIDGE_HOST, authority=BRIDGE_AUTHORITY, site=SITE, keys=tuple(KEYS.values()))
    frappe = _fakes.FakeFrappeRest(host=FRAPPE_REST_HOST)
    router.register(GATEWAY_HOST, gateway)
    router.register(BRIDGE_HOST, bridge)
    router.register(FRAPPE_REST_HOST, frappe)
    monkeypatch.setattr(redis.asyncio, "from_url", _fakes.fake_redis_from_url)

    def _sync_redis_refused(*_args, **_kwargs):
        raise RuntimeError("api_flow: a synchronous Redis client was requested; no fake answers it")

    monkeypatch.setattr(redis, "from_url", _sync_redis_refused)
    qdrant = _fakes.build_fake_qdrant()
    monkeypatch.setattr(library_qdrant, "build_library_qdrant_client", lambda **_: qdrant)
    import scr.stores.library.hybrid_qdrant as library_hybrid_qdrant
    monkeypatch.setattr(library_hybrid_qdrant, "build_library_qdrant_client", lambda **_: qdrant)
    LibraryHybridQdrantStore(client=qdrant).provision()
    return World(router=router, gateway=gateway, bridge=bridge, qdrant=qdrant, frappe=frappe)


def rest_mode_environment(world: World, tmp_path: Path) -> dict[str, str]:
    """``RAVEN_INTEGRATION_MODE=rest`` against ``FakeFrappeRest`` (WS2); test key files only."""

    files: dict[str, str] = {}
    for name, credential in (("assistant", world.frappe.assistant_key), ("service", world.frappe.service_key)):
        path = tmp_path / f"frappe-{name}.key"
        path.write_text(f"{credential.api_key}:{credential.api_secret}\n", encoding="utf-8")
        path.chmod(0o600)
        files[name] = str(path)
    return {
        "RAVEN_INTEGRATION_MODE": "rest",
        "FRAPPE_REST_BASE_URL": f"http://{FRAPPE_REST_HOST}",
        "FRAPPE_REST_ASSISTANT_KEY_FILE": files["assistant"],
        "FRAPPE_REST_SERVICE_KEY_FILE": files["service"],
        "FRAPPE_REST_ASSISTANT_USER": world.frappe.assistant,
        "FRAPPE_REST_BACKOFF_SECONDS": "0",
        "FRAPPE_REST_BACKOFF_MAX_SECONDS": "0",
        "FRAPPE_REST_IDENTITY_CACHE_SECONDS": "0",
        "RAVEN_POLL_SETTLE_SECONDS": "0",
        "RAVEN_POLL_INITIAL_LOOKBACK_SECONDS": "3600",
        "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD": "true",
    }


def populate_raven(bridge: _fakes.FakeRavenBridge) -> None:
    bridge.add_user(STUDENT_A, roles=("Student",), program=PROGRAM, courses=(COURSE,))
    bridge.add_user(STUDENT_B, roles=("Student",), program=PROGRAM, courses=(COURSE,))
    bridge.add_user(MODERATOR, roles=("Moderator",), program=None, courses=())
    bridge.add_user(OUTSIDER, roles=("Student",), program=PROGRAM, courses=())


def seed_catalog(session_factory) -> None:
    """Import the course and its chapter -- there is no API for courses."""

    from scr.stores.library.contracts import AcademicNodeInput, LibraryActor
    from scr.stores.library.core import LibraryRepository

    actor = LibraryActor(MODERATOR, frozenset({"moderator"}), frozenset())
    with session_factory() as session, session.begin():
        repository = LibraryRepository(session)
        repository.import_academic_node(actor=actor, node=AcademicNodeInput(
            source_system="api-flow", source_id="course-1", source_context=PROGRAM,
            local_alias="course:api-flow", kind="course", title="Cardiology",
            course_source_id=COURSE, course_ref=COURSE_REF, study_level=2, semester_ref=SEMESTER,
        ))
        repository.import_academic_node(actor=actor, node=AcademicNodeInput(
            source_system="api-flow", source_id="chapter-1", source_context=COURSE_REF,
            local_alias=CHAPTER, kind="chapter", title="Heart failure", parent_alias="course:api-flow",
            course_ref=COURSE_REF, study_level=2, semester_ref=SEMESTER,
        ))


class ApiSession:
    """One started application plus helpers that sign like the Raven bridge."""

    def __init__(self, *, runtime: Runtime, world: World, client, app, engines: list) -> None:
        self.runtime = runtime
        self.world = world
        self.client = client
        self.app = app
        self._engines = engines
        self._workers: list[Any] = []
        self.has_database = False
        self.dns_refused: list[str] = []

    # -- requests -------------------------------------------------------
    def call(
        self,
        method: str,
        path: str,
        *,
        purpose: ServicePurpose | None = None,
        owner: str | None = None,
        channel: str | None = None,
        json_body: Any = None,
        body: bytes | None = None,
        params: dict[str, Any] | None = None,
        content_type: str | None = "application/json",
        key: ServiceKey | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        sign: bool = True,
    ):
        raw = body if body is not None else (encode_json(json_body) if json_body is not None else b"")
        query = urlencode(params or {}, doseq=True)
        request_headers: dict[str, str] = {}
        if sign and (purpose is not None or key is not None):
            request_headers = signed_headers(
                purpose=purpose, method=method, path=path, body=raw, owner=owner, channel=channel,
                query=query, key=key, content_type=content_type,
            )
        elif content_type is not None and raw:
            request_headers["content-type"] = content_type
        request_headers.update(headers or {})
        url = path + (f"?{query}" if query else "")
        if cookies:
            self.client.cookies.update(cookies)
        return self.client.request(method, url, content=raw, headers=request_headers)

    def chat_id(self, channel_id: str):
        return self.app.state.chat_service._adapter.chat_id_for_channel(channel_id)

    # -- the Raven REST inbox (WS2) ----------------------------------------
    def inbox(self):
        """The production inbox wiring on this started app, built once."""

        runtime = getattr(self, "_inbox_runtime", None)
        if runtime is None:
            from scr.integrations.frappe_rest.inbox_runtime import build_raven_inbox

            runtime = build_raven_inbox(self.app, owner="api-flow-inbox")
            self._inbox_runtime = runtime
        return runtime

    def poll_inbox(self):
        """One poll, on the application's own event loop (as the inbox process runs it)."""

        return self.client.portal.call(self.inbox().poller.poll_once)

    def reconcile_inbox(self):
        return self.client.portal.call(self.inbox().reconciler.reconcile_once)

    # -- workers ----------------------------------------------------------
    def start_workers(self) -> None:
        self._workers.append(_AnswerWorker())
        if self.runtime.library:
            self._workers.append(_LibraryWorker())
        for worker in self._workers:
            worker.start()

    def settle(self, *, timeout: float = 30.0) -> None:
        """Wait until every due durable job reached a resting state."""

        deadline = time.monotonic() + timeout
        factory = self.app.state.raven_chat_session_factory
        from sqlalchemy import text

        while True:
            for worker in self._workers:
                worker.raise_if_failed()
            # ``available_at`` is written from the API host's clock while
            # ``UTC_TIMESTAMP()`` is the database container's; they drift by
            # tens of milliseconds.  Compare against this process's clock plus
            # a margin so a just-accepted job is never mistaken for a future one.
            horizon = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=1.5)
            with factory() as session:
                chat_busy = session.execute(text(
                    "SELECT COUNT(*) FROM rag_chat_jobs WHERE state IN ('processing','generating','answered','delivering') "
                    "OR (state = 'pending' AND available_at <= :horizon)"
                    # A terminal answer failure is at rest only once its
                    # failure notice reached Raven (or was given up on):
                    # ``scr/DB/crud/jobs.py`` ``claim_next_failure_notice``.
                    " OR (kind = 'answer' AND state = 'failed' AND raven_reply_message_id IS NULL"
                    " AND failure_kind NOT IN ('stale_source','delivery_source_gone','native_source_stale','cancelled')"
                    " AND completed_at > :oldest AND available_at <= :horizon)"
                ), {"horizon": horizon, "oldest": horizon - timedelta(seconds=3_600)}).scalar_one()
                library_busy = 0
                if self.runtime.library:
                    library_busy = session.execute(text(
                        "SELECT COUNT(*) FROM rag_library_jobs WHERE state = 'processing' "
                        "OR (state = 'pending' AND available_at <= :horizon)"
                    ), {"horizon": horizon}).scalar_one()
            if not chat_busy and not library_busy:
                return
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"durable work did not settle within {timeout}s (chat={chat_busy}, library={library_busy})"
                )
            time.sleep(0.05)

    def durable_snapshot(self) -> str:
        """Every durable job row, content-free, for a failure message.

        Diagnostics only: ids, kinds, states, attempts, failure codes and
        ``available_at``/lease times as offsets from this process's clock --
        the facts needed to tell a product race (a job left mid-transition,
        a duplicate claim, a lease that expired) from a harness timing bug
        (a retry scheduled past the ``settle`` horizon).  It never carries a
        question, an answer or a document.
        """

        from sqlalchemy import text

        now = datetime.now(UTC).replace(tzinfo=None)

        def offset(value) -> str:
            return "-" if value is None else f"{(value - now).total_seconds():+.2f}s"

        lines: list[str] = []
        try:
            with self.app.state.raven_chat_session_factory() as session:
                for row in session.execute(text(
                    "SELECT kind, state, attempts, failure_kind, available_at, lease_expires_at, raven_reply_message_id "
                    "FROM rag_chat_jobs ORDER BY accepted_at, id"
                )).all():
                    lines.append(
                        f"chat {row.kind}: {row.state} attempts={row.attempts} failure={row.failure_kind} "
                        f"available={offset(row.available_at)} lease={offset(row.lease_expires_at)} "
                        f"reply={'set' if row.raven_reply_message_id else '-'}"
                    )
                if self.runtime.library:
                    for row in session.execute(text(
                        "SELECT HEX(id) AS id, kind, state, attempts, max_attempts, failure_code, available_at, "
                        "lease_expires_at FROM rag_library_jobs ORDER BY created_at, id"
                    )).all():
                        lines.append(
                            f"library {row.id[:8].lower()} {row.kind}: {row.state} attempts={row.attempts}/"
                            f"{row.max_attempts} failure={row.failure_code} available={offset(row.available_at)} "
                            f"lease={offset(row.lease_expires_at)}"
                        )
        except Exception as error:  # noqa: BLE001 - a diagnostic must never mask the failure it explains
            lines.append(f"durable snapshot unavailable: {type(error).__name__}")
        for worker in self._workers:
            lines.append(f"worker {type(worker).__name__}: {worker.status()}")
        return "\n".join(lines) or "no durable jobs"

    def stop_workers(self) -> None:
        for worker in reversed(self._workers):
            worker.stop()
        self._workers.clear()


class _AnswerWorker:
    """The production dispatcher entry point, on its own event loop thread."""

    def __init__(self) -> None:
        self._portal_cm = None
        self._future = None

    def start(self) -> None:
        from functools import partial

        from anyio.from_thread import start_blocking_portal

        from scr.integrations import raven_job_dispatcher, raven_job_service

        # The production composition root's choice of Raven adapters: no
        # keyword in the default ``legacy_bridge`` mode (exactly as before),
        # the REST integration in ``rest`` mode (WS2).
        entry = partial(
            raven_job_service.run_native_dispatcher_from_environment, **raven_job_dispatcher.raven_integration_ports()
        )
        self._portal_cm = start_blocking_portal(backend="asyncio")
        portal = self._portal_cm.__enter__()
        self._future = portal.start_task_soon(entry)

    def raise_if_failed(self) -> None:
        if self._future is not None and self._future.done() and not self._future.cancelled():
            error = self._future.exception()
            if error is not None:
                raise WorkerFailure("answer", error) from None

    def status(self) -> str:
        if self._future is None:
            return "not started"
        if not self._future.done():
            return "running"
        if self._future.cancelled():
            return "cancelled"
        error = self._future.exception()
        return f"stopped: {type(error).__name__}" if error is not None else "returned"

    def stop(self) -> None:
        if self._future is not None and not self._future.done():
            self._future.cancel()
            with contextlib.suppress(BaseException):
                self._future.result(timeout=15)
        if self._portal_cm is not None:
            with contextlib.suppress(BaseException):
                self._portal_cm.__exit__(None, None, None)


class _StopLibraryWorker(BaseException):
    pass


class _LibraryWorker:
    """The production ingestion entry point; its idle sleep is the stop hook."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None

    def start(self) -> None:
        import scr.stores.library.worker as worker_module

        stop = self._stop

        def idle(seconds: float) -> None:
            if stop.wait(min(max(seconds, 0.0), 0.05)):
                raise _StopLibraryWorker()

        # The module imported ``sleep`` by name; the worker's own loop calls it
        # only between polls.  Patching that one binding is the stop signal.
        self._original_sleep = worker_module.sleep
        worker_module.sleep = idle

        def run() -> None:
            try:
                worker_module.run_library_worker_from_environment()
            except _StopLibraryWorker:
                pass
            except BaseException as error:  # noqa: BLE001 - surfaced through raise_if_failed
                self._error = error

        self._thread = threading.Thread(target=run, name="api-flow-library-worker", daemon=True)
        self._thread.start()

    def raise_if_failed(self) -> None:
        if self._error is not None:
            raise WorkerFailure("library", self._error) from None

    def status(self) -> str:
        if self._thread is None:
            return "not started"
        if self._error is not None:
            return f"stopped: {type(self._error).__name__}"
        return "running" if self._thread.is_alive() else "exited"

    def stop(self) -> None:
        import scr.stores.library.worker as worker_module

        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=15)
        worker_module.sleep = self._original_sleep


@contextlib.contextmanager
def running_api(
    monkeypatch,
    *,
    runtime: Runtime,
    world: World,
    tmp_path: Path,
    stream: bool = True,
    env_overrides: dict[str, str] | None = None,
) -> Iterator[ApiSession]:
    """Start ``scr.main.create_app()`` through its own lifespan."""

    from fastapi.testclient import TestClient
    from starlette.middleware import Middleware

    import scr.DB.database as database_module

    apply_runtime_environment(monkeypatch, runtime, tmp_path=tmp_path, stream=stream)
    for name, value in (env_overrides or {}).items():
        monkeypatch.setenv(name, value)
    engines: list = []
    real_engine = database_module.create_database_engine

    def tracked_engine(*args, **kwargs):
        engine = real_engine(*args, **kwargs)
        engines.append(engine)
        return engine

    monkeypatch.setattr(database_module, "create_database_engine", tracked_engine)
    from scr.main import create_app

    app = create_app()
    _capture_handled_http_errors(app)
    # Innermost user middleware: anything recorded here passed the signed
    # pre-parse authentication layer.
    app.user_middleware.append(Middleware(DownstreamProbe))
    wrapped = RecordingASGI(app, runtime.label)
    base_url = f"http://{API_AUTHORITY}"
    session: ApiSession | None = None
    try:
        client_address = ("testclient", 50000)
        with TestClient(wrapped, base_url=base_url, raise_server_exceptions=False, client=client_address) as client:
            session = ApiSession(runtime=runtime, world=world, client=client, app=app, engines=engines)
            session.asgi_app = wrapped
            try:
                yield session
            finally:
                session.stop_workers()
    finally:
        for engine in engines:
            with contextlib.suppress(Exception):
                engine.dispose()


def now_utc() -> datetime:
    return datetime.now(UTC)
