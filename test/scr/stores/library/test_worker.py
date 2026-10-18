"""Fenced worker orchestration tests; all model/vector edges are local fakes."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import httpx as _httpx
import pytest

import scr.stores.library.worker as worker_module
from scr.model_cost_ledger import LEDGER_PATH_ENV as _LEDGER_PATH_ENV
from scr.stores.embeddings.gateway_admission import GatewayRefusedBeforeDispatch
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import (
    BGEProviderNotDispatched,
    BGEProviderUnavailable,
    ModalBGEEmbeddingProvider,
)
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
from scr.stores.library.contracts import ClaimedCleanupContext, ClaimedIndexContext, ClaimedLibraryJob, VersionDraft
from scr.stores.library.core import LibraryConflict
from scr.stores.library.pipeline import LibraryExtractedChunk
from scr.stores.library.worker import (
    BACKPRESSURE_DEFAULT_RETRY_AFTER_SECONDS,
    BACKPRESSURE_MAX_RESENDS,
    IngestionGatewayBackpressure,
    LibraryWorker,
    LibraryWorkerRuntimeSettings,
    _configure_worker_observability,
    _PacedEmbedder,
    build_library_embedding_http_client,
    library_hybrid_enabled_from_environment,
)
from test.scr.test_model_cost_ledger import approved_test_envelope


def _index_context(*, scope: str = "private", extracted: str | None = None) -> ClaimedIndexContext:
    return ClaimedIndexContext(
        job_id=uuid4(), lease_fence=1, resource_id=uuid4(), version_id=uuid4(),
        scope=scope, owner_user_id="student@example.invalid" if scope == "private" else None,
        course_ref="course/hash", chapter_ref=None, version_number=1,
        original_relative_path="academic/r/v/source.txt" if scope == "public" else "private/r/v/source.txt",
        original_digest="a" * 64, source_name="source.txt", source_media_type="text/plain",
        source_kind="file", source_url=None,
        extracted_text=extracted, text_digest=("b" * 64 if extracted else None), extraction_manifest=None,
    )


class _Repo:
    def __init__(self, job, context) -> None:
        self.job, self.context = job, context
        self.calls: list[str] = []
        self.failure_calls: list[dict] = []
        self.verify_calls: list[dict] = []
        self.complete_calls: list[dict] = []
        self.fail_error: Exception | None = None
        self.finalize_error: Exception | None = None

    def claim_next_job(self, **_): self.calls.append("claim"); return self.job
    def get_claimed_index_context(self, **_): self.calls.append("context"); return self.context
    def get_claimed_cleanup_context(self, **_): self.calls.append("cleanup_context"); return self.context
    def record_extracted_text(self, **_): self.calls.append("record")
    def renew_job_lease(self, **_): self.calls.append("renew")
    def verify_claimed_index(self, **kwargs): self.calls.append("verify"); self.verify_calls.append(kwargs)
    def mark_claimed_academic_original_deleted(self, **_): self.calls.append("mark_deleted")
    def complete_job(self, **kwargs): self.calls.append("complete"); self.complete_calls.append(kwargs)
    def finalize_resource_deletion(self, **_):
        self.calls.append("finalize_resource")
        if self.finalize_error is not None:
            raise self.finalize_error
    def reconcile_pending_resource_deletions(self, **_): self.calls.append("reconcile"); return 0
    def fail_job(self, **kwargs):
        self.calls.append("fail")
        self.failure_calls.append(kwargs)
        if self.fail_error is not None:
            raise self.fail_error


class _Session:
    def __init__(self, repo) -> None: self.repo, self.commits, self.rollbacks, self.closed = repo, 0, 0, False
    def commit(self): self.commits += 1
    def rollback(self): self.rollbacks += 1
    def close(self): self.closed = True


class _Pipeline:
    def __init__(self) -> None: self.calls: list[str] = []
    def prepare(self, _):
        self.calls.append("prepare")
        return VersionDraft("text", "c" * 64, "{}"), [LibraryExtractedChunk(index=0, text="chunk", page=None)]
    def index(self, **_): self.calls.append("index")


class _Originals:
    def __init__(self) -> None: self.removed: list[str] = []
    def remove_verified_academic_original(self, path): self.removed.append(path)
    def remove_authorized_cleanup_original(self, *, relative_path, retention):
        self.removed.append(f"{retention}:{relative_path}")


def _worker(monkeypatch, *, job, context):
    repo = _Repo(job, context)
    sessions: list[_Session] = []
    monkeypatch.setattr(worker_module, "LibraryRepository", lambda session: session.repo)
    def factory():
        session = _Session(repo); sessions.append(session); return session
    pipeline, originals = _Pipeline(), _Originals()
    worker = LibraryWorker(
        session_factory=factory, pipeline=pipeline, originals=originals,
        qdrant=SimpleNamespace(delete_version=lambda **_: None), lease_seconds=60,
    )
    return worker, repo, pipeline, originals, sessions


def test_an_lms_sync_interval_needs_the_lms_sync_service() -> None:
    with pytest.raises(ValueError, match="LMS sync"):
        LibraryWorker(
            session_factory=lambda: None, pipeline=_Pipeline(), originals=_Originals(), qdrant=SimpleNamespace(),
            lms_sync_interval_seconds=3600,
        )


def test_worker_observability_uses_the_signed_runtime_environment(monkeypatch) -> None:
    captured: dict[str, str] = {}
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    monkeypatch.setattr(worker_module, "configure_observability_identity", lambda **kwargs: captured.update(kwargs))

    _configure_worker_observability()

    assert captured == {"service_name": "library-worker", "environment": "isolated"}


def test_worker_runtime_settings_reserve_a_cold_embedding_budget(monkeypatch) -> None:
    monkeypatch.delenv("RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("RAVEN_LIBRARY_JOB_LEASE_SECONDS", raising=False)
    settings = LibraryWorkerRuntimeSettings.from_environment()

    assert settings.embedding_timeout_seconds == 660
    assert settings.lease_seconds == 720
    assert settings.lease_seconds >= settings.embedding_timeout_seconds + 30
    assert settings.embedding_min_interval_seconds == 0
    client = build_library_embedding_http_client(settings)
    try:
        assert client.timeout.read == 660
        assert client.timeout.connect == 10
    finally:
        client.close()


def test_worker_runtime_settings_accepts_only_bounded_ingest_embedding_pacing(monkeypatch):
    monkeypatch.setenv("RAVEN_LIBRARY_INGEST_EMBEDDING_MIN_INTERVAL_SECONDS", "1")
    assert LibraryWorkerRuntimeSettings.from_environment().embedding_min_interval_seconds == 1
    monkeypatch.setenv("RAVEN_LIBRARY_INGEST_EMBEDDING_MIN_INTERVAL_SECONDS", "60.1")
    with pytest.raises(RuntimeError, match="MIN_INTERVAL"):
        LibraryWorkerRuntimeSettings.from_environment()


def test_worker_embedding_pacer_spaces_semantic_and_final_batches_without_extra_calls():
    now = [0.0]
    sleeps: list[float] = []
    calls: list[list[str]] = []
    class _Embedder:
        def embed_texts(self, texts, **_):
            calls.append(list(texts)); return list(texts)
    def sleeper(delay):
        sleeps.append(delay); now[0] += delay
    paced = _PacedEmbedder(_Embedder(), minimum_interval_seconds=1.0, clock=lambda: now[0], sleeper=sleeper)
    assert paced.embed_texts(['semantic']) == ['semantic']
    assert paced.embed_texts(['final']) == ['final']
    assert calls == [['semantic'], ['final']]
    assert sleeps == [1.0]


def test_worker_embedding_pacer_rechecks_guard_after_wait_before_next_dispatch():
    now, calls = [0.0], []
    class _Embedder:
        def embed_texts(self, texts, **_): calls.append(list(texts)); return list(texts)
    def sleeper(delay): now[0] += delay
    paced = _PacedEmbedder(_Embedder(), minimum_interval_seconds=1.0, clock=lambda: now[0], sleeper=sleeper)
    paced.embed_texts(['first'])
    with pytest.raises(TimeoutError, match='deadline'):
        paced.embed_texts_with_dispatch_guard(['second'], before_dispatch=lambda: (_ for _ in ()).throw(TimeoutError('deadline')))
    assert calls == [['first']]


@pytest.mark.parametrize(
    ("timeout", "lease", "message"),
    [
        ("661", "720", "EMBEDDING_TIMEOUT"),
        ("660", "689", "must cover embedding timeout"),
    ],
)
def test_worker_runtime_settings_reject_an_unbounded_or_underleased_cold_start(monkeypatch, timeout, lease, message) -> None:
    monkeypatch.setenv("RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS", timeout)
    monkeypatch.setenv("RAVEN_LIBRARY_JOB_LEASE_SECONDS", lease)

    with pytest.raises(RuntimeError, match=message):
        LibraryWorkerRuntimeSettings.from_environment()


@pytest.mark.parametrize(("value", "expected"), [("true", True), ("false", False), ("TRUE", True)])
def test_hybrid_worker_gate_is_strict_and_server_owned(monkeypatch, value, expected):
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", value)
    assert library_hybrid_enabled_from_environment() is expected


def test_hybrid_worker_gate_rejects_truthy_ambiguity(monkeypatch):
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "1")
    with pytest.raises(RuntimeError, match="true or false"):
        library_hybrid_enabled_from_environment()


def test_invalid_semantic_configuration_closes_clients_before_provisioning(tmp_path, monkeypatch):
    from scr.stores.library import semantic_ingestion
    closed = []
    class Client:
        def __init__(self, name): self.name = name
        def close(self): closed.append(self.name)
        def validate_configuration(self): pass
        def provision(self): pytest.fail('invalid configuration must not provision collections')
    monkeypatch.setenv('RAVEN_LIBRARY_ORIGINAL_ROOT', str(tmp_path))
    monkeypatch.setattr(worker_module, '_configure_worker_observability', lambda: None)
    monkeypatch.setattr(worker_module, 'library_hybrid_enabled_from_environment', lambda: True)
    monkeypatch.setattr(worker_module, 'LibraryQdrantStore', lambda: Client('dense-store'))
    monkeypatch.setattr(worker_module, 'LibraryHybridQdrantStore', lambda: Client('hybrid-store'))
    monkeypatch.setattr(worker_module, 'build_library_embedding_http_client', lambda _: Client('http'))
    monkeypatch.setattr(worker_module, 'ModalBGEEmbeddingProvider', lambda **_: Client('dense-provider'))
    monkeypatch.setattr(worker_module, 'ModalBGEHybridEmbeddingProvider', lambda **_: Client('hybrid-provider'))
    def reject(**_): raise ValueError('semantic tokenizer hash mismatch')
    monkeypatch.setattr(semantic_ingestion, 'build_library_ingestion_graph', reject)
    with pytest.raises(ValueError, match='hash mismatch'):
        worker_module.run_library_worker_from_environment()
    assert sorted(closed) == sorted(['dense-store', 'hybrid-store', 'http', 'http', 'dense-provider', 'hybrid-provider'])

@pytest.mark.parametrize('raw', ['', '{}', 'null', '[true]', '["bad"]', '[1]', '["00000000-0000-0000-0000-000000000001","00000000-0000-0000-0000-000000000001"]'])
def test_worker_rejects_invalid_explicit_job_allowlist(monkeypatch, raw):
    monkeypatch.setenv('RAVEN_LIBRARY_ALLOWED_JOB_IDS', raw)
    with pytest.raises(RuntimeError, match='UUID JSON list'):
        worker_module.library_allowed_job_ids_from_environment()


def test_worker_allowlist_absent_empty_and_canonical(monkeypatch):
    monkeypatch.delenv('RAVEN_LIBRARY_ALLOWED_JOB_IDS', raising=False)
    assert worker_module.library_allowed_job_ids_from_environment() is None
    monkeypatch.setenv('RAVEN_LIBRARY_ALLOWED_JOB_IDS', '[]')
    assert worker_module.library_allowed_job_ids_from_environment() == frozenset()
    value = uuid4()
    monkeypatch.setenv('RAVEN_LIBRARY_ALLOWED_JOB_IDS', '["' + str(value) + '"]')
    assert LibraryWorkerRuntimeSettings.from_environment().allowed_job_ids == frozenset({value})


def test_worker_rejects_signing_configuration_before_provision_or_claim(tmp_path, monkeypatch):
    """A missing signing/replay prerequisite must not consume a job."""
    closed: list[str] = []
    class Client:
        def __init__(self, name): self.name = name
        def close(self): closed.append(self.name)
        def provision(self): pytest.fail("signing failure must not provision collections")

    class UnconfiguredEmbedder(Client):
        def validate_configuration(self):
            raise BGEProviderUnavailable("gateway signing is unavailable")

    monkeypatch.setenv("RAVEN_LIBRARY_ORIGINAL_ROOT", str(tmp_path))
    monkeypatch.setattr(worker_module, "_configure_worker_observability", lambda: None)
    monkeypatch.setattr(worker_module, "library_hybrid_enabled_from_environment", lambda: False)
    monkeypatch.setattr(worker_module, "LibraryQdrantStore", lambda: Client("dense-store"))
    monkeypatch.setattr(worker_module, "build_library_embedding_http_client", lambda _: Client("http"))
    monkeypatch.setattr(worker_module, "ModalBGEEmbeddingProvider", lambda **_: UnconfiguredEmbedder("dense-provider"))
    monkeypatch.setattr(worker_module, "create_session_factory", lambda _: pytest.fail("signing failure must not reach DB claims"))

    with pytest.raises(BGEProviderUnavailable, match="signing"):
        worker_module.run_library_worker_from_environment()
    assert sorted(closed) == ["dense-provider", "dense-store", "http"]


# ---------------------------------------------------------------------------
# Gateway priority class and backpressure (docs/env-contract.md §5.22a).
# ---------------------------------------------------------------------------


def _gateway_env(monkeypatch, tmp_path) -> None:
    """Development-mode gateway auth plus a throwaway approved ledger; no real spend."""

    envelope = approved_test_envelope(
        tmp_path / "ledger",
        limits={"answer": 0, "auxiliary": 0, "embedding": 100, "rerank": 0},
        rates={"answer": 1, "auxiliary": 1, "embedding": 1, "rerank": 1},
    )
    monkeypatch.setenv(_LEDGER_PATH_ENV, str(envelope))
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")


def _signed_settings():
    from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose

    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(ServiceKey("api-gateway", ServicePurpose.GATEWAY, "raven.localhost", b"g" * 32),),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )


def _with_transport(monkeypatch, handler) -> None:
    """Route every client the code under test builds through ``handler``."""

    original = _httpx.Client

    def client(*args, **kwargs):
        kwargs["transport"] = _httpx.MockTransport(handler)
        return original(*args, **kwargs)

    monkeypatch.setattr(_httpx, "Client", client)


def _dense_ok(request: _httpx.Request) -> _httpx.Response:
    count = len(__import__("json").loads(request.content)["input"])
    return _httpx.Response(200, json={"data": [{"index": i, "embedding": [0.5, 0.5]} for i in range(count)]})


def test_hybrid_ingestion_requests_carry_the_batch_priority_too(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("RAVEN_LIBRARY_JOB_LEASE_SECONDS", raising=False)
    client = build_library_embedding_http_client(LibraryWorkerRuntimeSettings.from_environment())
    try:
        # Per-request headers (signature, trace) merge with the client default
        # and can never produce a second priority header.
        request = client.build_request(
            "POST", "http://gateway.internal:8000/v1/hybrid/embeddings",
            headers={"content-type": "application/json", "traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01"},
        )
    finally:
        client.close()
    assert request.headers.get_list("X-RAG-Priority") == ["batch"]


class _Refusing:
    """Refuses the first ``refusals`` sends with ``error``, then embeds."""

    def __init__(self, refusals: int, error_factory) -> None:
        self.calls: list[list[str]] = []
        self._refusals, self._error_factory = refusals, error_factory

    def embed_texts(self, texts, **_):
        self.calls.append(list(texts))
        if len(self.calls) <= self._refusals:
            raise self._error_factory()
        return [[1.0] for _ in texts]


def _not_dispatched(retry_after: int | None = 7):
    return BGEProviderNotDispatched("busy", status_code=429, retry_after_seconds=retry_after)


def test_a_not_dispatched_refusal_is_resent_after_retry_after() -> None:
    sleeps: list[float] = []
    guard_calls: list[str] = []
    wrapped = _Refusing(2, _not_dispatched)
    paced = _PacedEmbedder(wrapped, minimum_interval_seconds=0.0, sleeper=sleeps.append)
    result = paced.embed_texts_with_dispatch_guard(["a", "b"], before_dispatch=lambda: guard_calls.append("guard"))
    assert result == [[1.0], [1.0]]
    assert wrapped.calls == [["a", "b"]] * 3
    assert sleeps == [7.0, 7.0]
    # The lease/deadline guard runs before every re-send, not only the first.
    assert guard_calls == ["guard"] * 3


def test_a_marked_refusal_without_retry_after_waits_the_bounded_default() -> None:
    sleeps: list[float] = []
    paced = _PacedEmbedder(_Refusing(1, lambda: _not_dispatched(None)), minimum_interval_seconds=0.0, sleeper=sleeps.append)
    paced.embed_texts(["a"])
    assert sleeps == [BACKPRESSURE_DEFAULT_RETRY_AFTER_SECONDS]


@pytest.mark.parametrize("status", [429, 503])
def test_an_unmarked_refusal_is_never_waited_on_or_resent(status: int) -> None:
    """Without ``not-dispatched`` the request may have reached the GPU."""

    sleeps: list[float] = []
    wrapped = _Refusing(1, lambda: BGEProviderUnavailable(f"BGE gateway request failed with status {status}"))
    paced = _PacedEmbedder(wrapped, minimum_interval_seconds=0.0, sleeper=sleeps.append)
    with pytest.raises(BGEProviderUnavailable) as raised:
        paced.embed_texts(["a"])
    assert not isinstance(raised.value, GatewayRefusedBeforeDispatch)
    assert wrapped.calls == [["a"]] and sleeps == []


def test_backpressure_is_bounded_and_then_requeues_instead_of_bisecting() -> None:
    sleeps: list[float] = []
    wrapped = _Refusing(10**6, _not_dispatched)
    paced = _PacedEmbedder(wrapped, minimum_interval_seconds=0.0, sleeper=sleeps.append)
    with pytest.raises(IngestionGatewayBackpressure) as raised:
        paced.embed_texts(["a", "b"])
    assert isinstance(raised.value.__cause__, GatewayRefusedBeforeDispatch)
    assert len(wrapped.calls) == BACKPRESSURE_MAX_RESENDS + 1
    # Not a provider failure type, so the batch planner cannot bisect and
    # immediately re-send halves into a gateway that asked batch to back off.
    assert not isinstance(raised.value, ModalBGEEmbeddingProvider.RETRYABLE_FAILURES)
    assert not isinstance(raised.value, ModalBGEHybridEmbeddingProvider.RETRYABLE_FAILURES)


def test_backpressure_wait_budget_caps_a_long_retry_after() -> None:
    sleeps: list[float] = []
    wrapped = _Refusing(10**6, lambda: _not_dispatched(100))
    paced = _PacedEmbedder(wrapped, minimum_interval_seconds=0.0, sleeper=sleeps.append)
    with pytest.raises(IngestionGatewayBackpressure):
        paced.embed_texts(["a"])
    assert sleeps == [100.0] and len(wrapped.calls) == 2


def test_a_caller_deadline_that_expires_during_backpressure_requeues() -> None:
    def deadline():
        if wrapped.calls:
            raise TimeoutError("semantic chunking deadline exceeded")

    wrapped = _Refusing(1, _not_dispatched)
    paced = _PacedEmbedder(wrapped, minimum_interval_seconds=0.0, sleeper=lambda _delay: None)
    with pytest.raises(IngestionGatewayBackpressure):
        paced.embed_texts_with_dispatch_guard(["a"], before_dispatch=deadline)
    assert len(wrapped.calls) == 1


def test_a_lease_conflict_during_backpressure_still_stops_the_job() -> None:
    def lease():
        if wrapped.calls:
            raise LibraryConflict("library job lease renewal failed")

    wrapped = _Refusing(1, _not_dispatched)
    paced = _PacedEmbedder(wrapped, minimum_interval_seconds=0.0, sleeper=lambda _delay: None)
    with pytest.raises(LibraryConflict):
        paced.embed_texts_with_dispatch_guard(["a"], before_dispatch=lease)


# ---------------------------------------------------------------------------
# One-shot Qdrant provisioning (first-question fixes, 2026-10-11).  The API's
# readiness check is read-only, so the boot order needs a step that creates the
# collections and payload indexes before it serves.  These fakes record calls
# only; no Qdrant, database, embedder or model is constructed.
# ---------------------------------------------------------------------------


class _RecordingStore:
    def __init__(self, name: str, calls: list[str], *, fail: bool = False) -> None:
        self._name, self._calls, self._fail = name, calls, fail

    def provision(self) -> None:
        self._calls.append(f"{self._name}.provision")
        if self._fail:
            raise RuntimeError("synthetic provisioning failure")

    def close(self) -> None:
        self._calls.append(f"{self._name}.close")

    def __getattr__(self, name: str):
        # Anything but provision/close would be a mutation or a read this step
        # must not perform (upsert, delete_version, verify_ready, ...).
        raise AssertionError(f"provisioning must not call {name}")


@pytest.mark.parametrize(("hybrid", "expected"), [
    ("true", ["dense.provision", "hybrid.provision", "dense.close", "hybrid.close"]),
    ("false", ["dense.provision", "dense.close"]),
])
def test_qdrant_provisioning_step_provisions_only_and_closes(monkeypatch, hybrid, expected):
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", hybrid)
    calls: list[str] = []
    worker_module.provision_library_qdrant_from_environment(
        dense_store_factory=lambda: _RecordingStore("dense", calls),
        hybrid_store_factory=lambda: _RecordingStore("hybrid", calls),
    )
    assert calls == expected


def test_qdrant_provisioning_step_closes_both_stores_when_provisioning_fails(monkeypatch):
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")
    calls: list[str] = []
    with pytest.raises(RuntimeError, match="synthetic provisioning failure"):
        worker_module.provision_library_qdrant_from_environment(
            dense_store_factory=lambda: _RecordingStore("dense", calls, fail=True),
            hybrid_store_factory=lambda: _RecordingStore("hybrid", calls),
        )
    assert calls == ["dense.provision", "dense.close", "hybrid.close"]


def test_worker_entry_runs_only_provisioning_for_the_one_shot_argument(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(worker_module, "provision_library_qdrant_from_environment", lambda: seen.append("provision"))
    monkeypatch.setattr(worker_module, "run_library_worker_from_environment", lambda: seen.append("worker"))

    worker_module.main([worker_module.PROVISION_QDRANT_ARGUMENT])
    worker_module.main([])
    assert seen == ["provision", "worker"]
    with pytest.raises(SystemExit):
        worker_module.main(["--provision-qdrant", "--extra"])
    assert seen == ["provision", "worker"]


def _periodic_worker(monkeypatch, *, busy=True, kind="index"):
    context = (_index_context() if kind == "index" else
               ClaimedCleanupContext(uuid4(), 1, uuid4(), uuid4(), "private", "course/hash", 1, "d" * 64, None))
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, kind, 1, 1) if busy else None
    worker, repo, pipeline, originals, sessions = _worker(monkeypatch, job=job, context=context)
    worker._lms_sync = SimpleNamespace(run=lambda *args, **kwargs: None)
    worker._lms_sync_interval_seconds = 3600
    def periodic(**kwargs):
        assert kwargs == {'interval_seconds': 3600}
        repo.calls.append('periodic')
        return False  # Existing repository dedupe remains authoritative.
    repo.ensure_periodic_lms_sync = periodic
    return worker, repo, pipeline, originals, sessions


@pytest.mark.parametrize('kind',['index','reindex','cleanup','lms_sync'])
def test_retired_worker_cannot_claim_write_plaintext_publish_or_cleanup(kind):
    class NoIO:
        def __getattr__(self,name): pytest.fail('retired worker attempted side effect: '+name)
    worker=LibraryWorker.__new__(LibraryWorker)
    worker._session_factory=NoIO()
    worker._pipeline=NoIO()
    worker._trace_sink=NoIO()
    worker._lms_sync=NoIO()
    with pytest.raises(LibraryConflict,match='legacy_worker_retired'): worker.run_once()


@pytest.mark.parametrize('method,args,kwargs',[
    ('_run_index',(object(),),{'trace_id':'test'}),
    ('_run_cleanup',(object(),),{'trace_id':'test'}),
    ('_run_lms_sync',(object(),),{}),
    ('_begin_ingestion_trace',(object(),object()),{}),
    ('_finish_ingestion_trace',(),{'outcome':'completed'}),
])
def test_retired_worker_private_paths_cannot_bypass_refusal(method,args,kwargs):
    with pytest.raises(LibraryConflict,match='legacy_worker_retired'):
        getattr(LibraryWorker.__new__(LibraryWorker),method)(*args,**kwargs)
