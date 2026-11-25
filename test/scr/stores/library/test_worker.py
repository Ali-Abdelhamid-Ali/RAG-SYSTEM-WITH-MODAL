"""Fenced worker orchestration tests; all model/vector edges are local fakes."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from qdrant_client.http.exceptions import ResponseHandlingException
from sqlalchemy.exc import OperationalError

from scr.stores.documents.extraction import DocumentExtractionRejected, DocumentExtractionUnavailable
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import BGEProviderUnavailable
from scr.stores.library.contracts import ClaimedCleanupContext, ClaimedIndexContext, ClaimedLibraryJob, VersionDraft
from scr.stores.library.core import LibraryConflict
from scr.stores.library.pipeline import LibraryExtractedChunk
from scr.stores.library.worker import (
    LibraryWorker,
    LibraryWorkerRuntimeSettings,
    _PacedEmbedder,
    _configure_worker_observability,
    build_library_embedding_http_client,
    library_hybrid_enabled_from_environment,
)
import scr.stores.library.worker as worker_module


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
        self.due = True

    def claim_next_job(self, **kwargs):
        self.calls.append("claim")
        if not kwargs.get("include_index", True) and self.job and self.job.kind in {"index", "reindex"}:
            return None
        return self.job
    def due_gpu_job_exists(self, now): self.calls.append("due"); return self.due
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
        hybrid_qdrant=_DeleteRecorder(), lease_seconds=60,
    )
    return worker, repo, pipeline, originals, sessions


class _DeleteRecorder:
    def __init__(self) -> None:
        self.deleted: list[dict] = []

    def delete_version(self, **kwargs) -> None:
        self.deleted.append(kwargs)


def test_only_a_worker_with_the_lms_sync_claims_lms_sync_jobs(monkeypatch) -> None:
    """M13 T12: a plain worker never asks for ``lms_sync`` jobs; an LMS worker does."""

    seen: list[dict] = []

    class _ClaimRepo(_Repo):
        def claim_next_job(self, **kwargs):
            seen.append(kwargs)
            return None

    repo = _ClaimRepo(None, None)
    monkeypatch.setattr(worker_module, "LibraryRepository", lambda session: repo)
    common = dict(
        session_factory=lambda: _Session(repo), pipeline=_Pipeline(), originals=_Originals(),
        hybrid_qdrant=SimpleNamespace(), lease_seconds=60,
    )
    LibraryWorker(**common).run_once()
    LibraryWorker(**common, lms_sync=SimpleNamespace(run=lambda *a, **k: None)).run_once()

    assert "include_lms_sync" not in seen[0]
    assert seen[1]["include_lms_sync"] is True


def test_an_lms_sync_interval_needs_the_lms_sync_service() -> None:
    with pytest.raises(ValueError, match="LMS sync"):
        LibraryWorker(
            session_factory=lambda: None, pipeline=_Pipeline(), originals=_Originals(), hybrid_qdrant=SimpleNamespace(),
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


def test_worker_fences_private_index_without_deleting_retained_original(monkeypatch) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, originals, sessions = _worker(monkeypatch, job=job, context=context)

    result = worker.run_once()

    assert result.outcome == "completed"
    assert pipeline.calls == ["prepare", "index"]
    assert repo.calls == ["claim", "context", "renew", "record", "verify", "complete"]
    assert originals.removed == []
    assert sessions and all(session.closed and session.commits == 1 for session in sessions)


def test_worker_public_index_proves_then_deletes_original_under_same_fence(monkeypatch) -> None:
    context = _index_context(scope="public")
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, _, originals, _ = _worker(monkeypatch, job=job, context=context)

    assert worker.run_once().outcome == "completed"
    assert repo.calls == ["claim", "context", "renew", "record", "verify", "renew", "mark_deleted", "complete"]
    assert originals.removed == [context.original_relative_path]


def test_worker_reindex_persists_new_chunk_manifest_even_when_retained_text_exists(monkeypatch) -> None:
    context = _index_context(extracted="retained immutable extraction")
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "reindex", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)

    assert worker.run_once().outcome == "completed"
    assert repo.calls == ["claim", "context", "renew", "record", "verify", "complete"]


def test_worker_passes_fenced_heartbeat_to_long_index_work(monkeypatch) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)

    def index(**kwargs):
        pipeline.calls.append("index")
        kwargs["heartbeat"]()

    pipeline.index = index
    assert worker.run_once().outcome == "completed"
    assert repo.calls == ["claim", "context", "renew", "record", "renew", "verify", "complete"]


def test_worker_cleanup_is_version_scoped_then_completed(monkeypatch) -> None:
    context = ClaimedCleanupContext(uuid4(), 1, uuid4(), uuid4(), "private", "course/hash", 1, "d" * 64, "private/r/v/source.txt")
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "cleanup", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)
    deleted: list[tuple[str, object]] = []
    worker._hybrid_qdrant = SimpleNamespace(delete_version=lambda **kwargs: deleted.append((kwargs["collection_name"], kwargs["version_id"])))

    assert worker.run_once().outcome == "completed"
    assert repo.calls == ["claim", "cleanup_context", "complete", "finalize_resource"]
    assert deleted == [("student_materials_hybrid_v1", context.version_id)]
    assert worker._originals.removed == [f"private:{context.original_relative_path}"]


def test_worker_keeps_completed_cleanup_when_a_sibling_version_blocks_finalization(monkeypatch) -> None:
    context = ClaimedCleanupContext(uuid4(), 1, uuid4(), uuid4(), "private", "course/hash", 1, "d" * 64, None)
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "cleanup", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)
    repo.finalize_error = LibraryConflict("resource has versions awaiting cleanup")

    assert worker.run_once().outcome == "completed"
    assert repo.calls == ["claim", "cleanup_context", "complete", "finalize_resource"]


def test_idle_worker_reconciles_only_durable_tombstones(monkeypatch) -> None:
    worker, repo, _, _, _ = _worker(monkeypatch, job=None, context=None)

    assert worker.run_once().outcome == "idle"
    assert repo.calls == ["claim", "reconcile"]


def test_worker_retries_transient_cleanup_dependency_failure(monkeypatch) -> None:
    context = ClaimedCleanupContext(uuid4(), 1, uuid4(), uuid4(), "private", "course/hash", 1, "d" * 64, None)
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "cleanup", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)
    worker._hybrid_qdrant = SimpleNamespace(delete_version=lambda **_: (_ for _ in ()).throw(OSError("temporary qdrant outage")))

    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls == [{"job_id": job.id, "lease_fence": 1, "failure_code": "cleanup_unavailable", "retryable": True}]


def test_worker_retries_cleanup_completion_database_outage(monkeypatch) -> None:
    context = ClaimedCleanupContext(uuid4(), 1, uuid4(), uuid4(), "private", "course/hash", 1, "d" * 64, None)
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "cleanup", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)
    original_complete = repo.complete_job

    def completion_outage(**kwargs):
        original_complete(**kwargs)
        raise OperationalError("UPDATE", {}, OSError("temporary database outage"))

    repo.complete_job = completion_outage
    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls == [{"job_id": job.id, "lease_fence": 1, "failure_code": "cleanup_unavailable", "retryable": True}]


def test_worker_marks_retryable_vector_failure_without_completion(monkeypatch) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    pipeline.index = lambda **_: (_ for _ in ()).throw(RuntimeError("safe"))

    assert worker.run_once().outcome == "failed"
    assert repo.calls == ["claim", "context", "renew", "record", "fail"]


def test_worker_tolerates_failure_recording_outage_for_later_lease_reclaim(monkeypatch) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    pipeline.index = lambda **_: (_ for _ in ()).throw(RuntimeError("safe"))
    repo.fail_error = OSError("temporary database outage")

    assert worker.run_once().outcome == "failed"
    assert repo.calls == ["claim", "context", "renew", "record", "fail"]


def test_worker_converts_qdrant_transport_failure_to_a_fenced_retry(monkeypatch) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    pipeline.index = lambda **_: (_ for _ in ()).throw(ResponseHandlingException(OSError("offline")))

    assert worker.run_once().outcome == "failed"
    assert repo.calls == ["claim", "context", "renew", "record", "fail"]


def test_worker_marks_missing_extraction_capability_retryable_without_provider_label(monkeypatch) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    pipeline.prepare = lambda _context: (_ for _ in ()).throw(DocumentExtractionUnavailable("OCR unavailable"))

    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls == [{"job_id": job.id, "lease_fence": 1, "failure_code": "extraction_unavailable", "retryable": True}]


@pytest.mark.parametrize("code", ["extraction_unsupported_content", "extraction_quality_uncertain"])
def test_worker_rejects_unsafe_extraction_without_retry(monkeypatch, code) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, originals, _ = _worker(monkeypatch, job=job, context=context)
    pipeline.prepare = lambda _context: (_ for _ in ()).throw(
        DocumentExtractionRejected("unsupported visual lecture slide", code=code)
    )

    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls == [{
        "job_id": job.id,
        "lease_fence": 1,
        "failure_code": code,
        "retryable": False,
    }]

    assert originals.removed == []
    assert "verify" not in repo.calls and "complete" not in repo.calls


def test_worker_does_not_label_unexpected_runtime_error_as_embedding_failure(monkeypatch) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    pipeline.index = lambda **_: (_ for _ in ()).throw(RuntimeError("programming defect"))

    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls == [{"job_id": job.id, "lease_fence": 1, "failure_code": "worker_failure", "retryable": False}]


def test_worker_marks_explicit_bge_unavailability_retryable(monkeypatch) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    pipeline.index = lambda **_: (_ for _ in ()).throw(BGEProviderUnavailable("gateway unavailable"))

    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls == [{"job_id": job.id, "lease_fence": 1, "failure_code": "embedding_unavailable", "retryable": True}]


def test_worker_persists_context_profile_in_fenced_index_proof_and_completion(monkeypatch):
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)

    assert worker.run_once().outcome == "completed"
    assert repo.verify_calls == [{"job_id": context.job_id, "lease_fence": 1, "indexed_text_digest": "c" * 64, "index_profile": "hybrid-v1"}]
    assert repo.complete_calls == [{"job_id": context.job_id, "lease_fence": 1, "indexed_text_digest": "c" * 64, "index_profile": "hybrid-v1"}]


def test_a_hybrid_cleanup_deletes_its_points_from_its_own_collection(monkeypatch):
    context = ClaimedCleanupContext(uuid4(), 1, uuid4(), uuid4(), "private", "course/hash", 1, "d" * 64, None, index_profile="hybrid-v1")
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "cleanup", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)

    assert worker.run_once().outcome == "completed"
    assert worker._hybrid_qdrant.deleted == [
        {"collection_name": "student_materials_hybrid_v1", "version_id": context.version_id},
    ]


def test_a_historical_dense_v1_cleanup_skips_qdrant_and_completes_the_database(monkeypatch):
    """D1: the dense collections are gone, so there is nothing to delete there."""

    context = ClaimedCleanupContext(uuid4(), 1, uuid4(), uuid4(), "private", "course/hash", 1, "d" * 64, None, index_profile="dense-v1")
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "cleanup", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)

    assert worker.run_once().outcome == "completed"
    assert worker._hybrid_qdrant.deleted == []
    assert repo.failure_calls == []


def test_a_cleanup_with_an_unknown_profile_is_refused(monkeypatch):
    context = ClaimedCleanupContext(uuid4(), 1, uuid4(), uuid4(), "private", "course/hash", 1, "d" * 64, None, index_profile="sparse-v9")
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "cleanup", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)

    assert worker.run_once().outcome == "failed"
    assert repo.complete_calls == [] and worker._hybrid_qdrant.deleted == []
    assert repo.failure_calls == [{"job_id": job.id, "lease_fence": 1, "failure_code": "library_contract", "retryable": False}]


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
    monkeypatch.setattr(worker_module, 'LibraryHybridQdrantStore', lambda **_: Client('hybrid-store'))
    monkeypatch.setattr(worker_module, 'build_library_embedding_http_client', lambda _: Client('http'))
    monkeypatch.setattr(worker_module, 'ModalBGEHybridEmbeddingProvider', lambda **_: Client('hybrid-provider'))
    def reject(**_): raise ValueError('semantic tokenizer hash mismatch')
    monkeypatch.setattr(semantic_ingestion, 'build_library_ingestion_graph', reject)
    with pytest.raises(ValueError, match='hash mismatch'):
        worker_module.run_library_worker_from_environment()
    assert sorted(closed) == sorted(['hybrid-store', 'http', 'hybrid-provider'])


def test_the_worker_refuses_to_start_without_the_hybrid_gate(tmp_path, monkeypatch):
    """D1: hybrid-v1 is the only index profile, so nothing opens without it."""

    monkeypatch.setenv('RAVEN_LIBRARY_ORIGINAL_ROOT', str(tmp_path))
    monkeypatch.setattr(worker_module, '_configure_worker_observability', lambda: None)
    monkeypatch.setattr(worker_module, 'library_hybrid_enabled_from_environment', lambda: False)
    monkeypatch.setattr(worker_module, 'LibraryHybridQdrantStore', lambda **_: pytest.fail('no store before the gate'))
    with pytest.raises(RuntimeError, match='only hybrid-v1'):
        worker_module.run_library_worker_from_environment()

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


def test_scoped_worker_passes_exact_allowlist_and_skips_global_idle_reconciliation(monkeypatch):
    worker, repo, *_ = _worker(monkeypatch, job=None, context=None)
    expected = frozenset({uuid4()})
    worker._allowed_job_ids = expected
    seen = []
    def claim(**kwargs):
        seen.append(kwargs)
        return None
    repo.claim_next_job = claim
    assert worker.run_once().outcome == 'idle'
    assert seen == [{'lease_seconds': 60, 'allowed_job_ids': expected}]
    assert 'reconcile' not in repo.calls


def test_worker_rejects_signing_configuration_before_provision_or_claim(tmp_path, monkeypatch):
    """A missing signing/replay prerequisite must not consume a job."""
    closed: list[str] = []
    class Client:
        def __init__(self, name): self.name = name
        def close(self): closed.append(self.name)
        def provision(self): pytest.fail("signing failure must not provision collections")

    from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import HybridEmbeddingUnavailable

    class UnconfiguredEmbedder(Client):
        def validate_configuration(self):
            raise HybridEmbeddingUnavailable("gateway signing is unavailable")

    monkeypatch.setenv("RAVEN_LIBRARY_ORIGINAL_ROOT", str(tmp_path))
    monkeypatch.setattr(worker_module, "_configure_worker_observability", lambda: None)
    monkeypatch.setattr(worker_module, "library_hybrid_enabled_from_environment", lambda: True)
    monkeypatch.setattr(worker_module, "LibraryHybridQdrantStore", lambda **_: Client("hybrid-store"))
    monkeypatch.setattr(worker_module, "build_library_embedding_http_client", lambda _: Client("http"))
    monkeypatch.setattr(worker_module, "ModalBGEHybridEmbeddingProvider", lambda **_: UnconfiguredEmbedder("hybrid-provider"))
    monkeypatch.setattr(worker_module, "create_session_factory", lambda _: pytest.fail("signing failure must not reach DB claims"))

    with pytest.raises(HybridEmbeddingUnavailable, match="signing"):
        worker_module.run_library_worker_from_environment()
    assert sorted(closed) == ["http", "hybrid-provider", "hybrid-store"]


def test_real_signed_provider_missing_replay_fails_before_worker_claim(tmp_path, monkeypatch):
    import httpx
    from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ServiceAuthConfigurationError
    for key, value in {
        'RAVEN_LIBRARY_ORIGINAL_ROOT': str(tmp_path),
        'MODEL_GATEWAY_URL': 'http://paid-query-gateway:8000',
        'RAVEN_SERVICE_AUTH_MODE': 'signed',
        'RAVEN_SERVICE_AUTH_ENVIRONMENT': 'isolated',
        'RAVEN_SERVICE_AUTH_AUTHORITY': 'paid-query-gateway:8000',
        'RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP': 'true',
        'RAVEN_CHAT_SITE': 'raven.localhost',
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv('RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL', raising=False)
    monkeypatch.setattr(worker_module, '_configure_worker_observability', lambda: None)
    monkeypatch.setattr(worker_module, 'library_hybrid_enabled_from_environment', lambda: True)
    counts = {'http': 0, 'provision': 0, 'db': 0}
    def transport(_request):
        counts['http'] += 1
        raise AssertionError('no HTTP before configuration validation')
    client = httpx.Client(transport=httpx.MockTransport(transport))
    def provision():
        counts['provision'] += 1
        raise AssertionError('no provisioning before configuration validation')
    def database(_settings):
        counts['db'] += 1
        raise AssertionError('no DB claims before configuration validation')
    monkeypatch.setattr(worker_module, 'build_library_embedding_http_client', lambda _: client)
    monkeypatch.setattr(worker_module, 'LibraryHybridQdrantStore', lambda **_: SimpleNamespace(provision=provision, close=lambda: None))
    monkeypatch.setattr(worker_module, 'create_session_factory', database)
    with pytest.raises(ServiceAuthConfigurationError, match='replay Redis URL'):
        worker_module.run_library_worker_from_environment()
    assert counts == {'http': 0, 'provision': 0, 'db': 0}
    assert client.is_closed


# ---------------------------------------------------------------------------
# Gateway priority class and backpressure (docs/env-contract.md §5.22a).
# ---------------------------------------------------------------------------

import httpx as _httpx

from scr.stores.embeddings.gateway_admission import GatewayRefusedBeforeDispatch
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import (
    BGEProviderNotDispatched,
    ModalBGEEmbeddingProvider,
)
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
from scr.stores.library.search_pipeline import build_library_search_embedding_http_client
from scr.stores.library.worker import (
    BACKPRESSURE_DEFAULT_RETRY_AFTER_SECONDS,
    BACKPRESSURE_MAX_RESENDS,
    IngestionGatewayBackpressure,
)


def _gateway_env(monkeypatch, tmp_path) -> None:
    """Development-mode gateway auth; no real spend."""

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


def test_ingestion_transport_declares_exactly_one_batch_priority(monkeypatch, tmp_path) -> None:
    _gateway_env(monkeypatch, tmp_path)
    seen: list[_httpx.Request] = []
    _with_transport(monkeypatch, lambda request: (seen.append(request), _dense_ok(request))[1])
    monkeypatch.delenv("RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("RAVEN_LIBRARY_JOB_LEASE_SECONDS", raising=False)
    client = build_library_embedding_http_client(LibraryWorkerRuntimeSettings.from_environment())
    provider = ModalBGEEmbeddingProvider(http_client=client, service_auth_settings=_signed_settings())
    try:
        _PacedEmbedder(provider, minimum_interval_seconds=0.0).embed_texts(["chunk one", "chunk two"])
    finally:
        client.close()
    assert len(seen) == 1
    assert seen[0].url.path == "/v1/embeddings"
    # Exactly one header, exact lowercase value: a duplicate or any other value is a 400.
    assert seen[0].headers.get_list("X-RAG-Priority") == ["batch"]
    assert "signature" in seen[0].headers  # still the signed request, unchanged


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


def test_a_student_search_request_sends_no_priority_header(monkeypatch, tmp_path) -> None:
    _gateway_env(monkeypatch, tmp_path)
    seen: list[_httpx.Request] = []
    _with_transport(monkeypatch, lambda request: (seen.append(request), _dense_ok(request))[1])
    client = build_library_search_embedding_http_client()
    provider = ModalBGEEmbeddingProvider(http_client=client, service_auth_settings=_signed_settings())
    # The API composition root's form (scr/main.py): the provider owns its client.
    default_provider = ModalBGEEmbeddingProvider(service_auth_settings=_signed_settings())
    try:
        provider.embed_query("what is the cornea?")
        default_provider.embed_query("what is the cornea?")
    finally:
        client.close()
        default_provider.close()
    assert len(seen) == 2
    # Absent means ``interactive``: the search path declares nothing.
    assert all("X-RAG-Priority" not in request.headers for request in seen)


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


def test_exhausted_backpressure_requeues_the_job_as_retryable(monkeypatch) -> None:
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    pipeline.index = lambda **_: (_ for _ in ()).throw(IngestionGatewayBackpressure("busy"))

    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls == [
        {"job_id": job.id, "lease_fence": 1, "failure_code": "gateway_backpressure", "retryable": True}
    ]


def test_ingestion_resends_a_gateway_not_dispatched_refusal_end_to_end(monkeypatch, tmp_path) -> None:
    """Real provider, real worker transport: 429 not-dispatched, wait, re-send, succeed."""

    _gateway_env(monkeypatch, tmp_path)
    seen: list[_httpx.Request] = []

    def gateway(request: _httpx.Request) -> _httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return _httpx.Response(429, headers={"Retry-After": "3", "X-RAG-Dispatch-State": "not-dispatched"})
        return _dense_ok(request)

    _with_transport(monkeypatch, gateway)
    monkeypatch.delenv("RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("RAVEN_LIBRARY_JOB_LEASE_SECONDS", raising=False)
    client = build_library_embedding_http_client(LibraryWorkerRuntimeSettings.from_environment())
    sleeps: list[float] = []
    provider = ModalBGEEmbeddingProvider(http_client=client, service_auth_settings=_signed_settings())
    try:
        vectors = _PacedEmbedder(provider, minimum_interval_seconds=0.0, sleeper=sleeps.append).embed_texts(["chunk"])
    finally:
        client.close()
    assert vectors == [[0.5, 0.5]]
    assert len(seen) == 2 and sleeps == [3.0]
    assert all(request.headers.get_list("X-RAG-Priority") == ["batch"] for request in seen)


def test_ingestion_does_not_resend_an_unmarked_503_end_to_end(monkeypatch, tmp_path) -> None:
    _gateway_env(monkeypatch, tmp_path)
    seen: list[_httpx.Request] = []
    _with_transport(monkeypatch, lambda request: (seen.append(request), _httpx.Response(503, headers={"Retry-After": "1"}))[1])
    monkeypatch.delenv("RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("RAVEN_LIBRARY_JOB_LEASE_SECONDS", raising=False)
    client = build_library_embedding_http_client(LibraryWorkerRuntimeSettings.from_environment())
    sleeps: list[float] = []
    provider = ModalBGEEmbeddingProvider(http_client=client, service_auth_settings=_signed_settings())
    try:
        with pytest.raises(BGEProviderUnavailable):
            _PacedEmbedder(provider, minimum_interval_seconds=0.0, sleeper=sleeps.append).embed_texts(["chunk"])
    finally:
        client.close()
    assert len(seen) == 1 and sleeps == []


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


def test_qdrant_provisioning_step_provisions_only_the_hybrid_store_and_closes():
    calls: list[str] = []
    worker_module.provision_library_qdrant_from_environment(
        hybrid_store_factory=lambda: _RecordingStore("hybrid", calls),
    )
    assert calls == ["hybrid.provision", "hybrid.close"]


def test_qdrant_provisioning_step_closes_the_store_when_provisioning_fails():
    calls: list[str] = []
    with pytest.raises(RuntimeError, match="synthetic provisioning failure"):
        worker_module.provision_library_qdrant_from_environment(
            hybrid_store_factory=lambda: _RecordingStore("hybrid", calls, fail=True),
        )
    assert calls == ["hybrid.provision", "hybrid.close"]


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


def test_qdrant_provision_creates_only_absent_indexes_and_never_deletes():
    """The provisioning step is idempotent and non-destructive on a real store."""

    from scr.stores.library.hybrid_qdrant import LibraryHybridQdrantStore, _HYBRID_INDEXES as _COLLECTION_INDEXES

    class Client:
        def __init__(self) -> None:
            self.created_collections: list[str] = []
            self.created_indexes: list[tuple[str, str]] = []
            self.schema = {name: {} for name in _COLLECTION_INDEXES}

        def get_collections(self):
            return SimpleNamespace(collections=[SimpleNamespace(name=name) for name in self.schema])

        def create_collection(self, **kwargs):  # pragma: no cover - collections already exist here
            self.created_collections.append(kwargs["collection_name"])

        def create_payload_index(self, *, collection_name, field_name, field_schema, wait):
            self.created_indexes.append((collection_name, field_name))
            self.schema[collection_name][field_name] = SimpleNamespace(data_type=field_schema)

        def get_collection(self, name):
            return SimpleNamespace(payload_schema=self.schema[name])

        def __getattr__(self, name):
            if name.startswith("delete") or name.startswith("recreate"):
                raise AssertionError(f"provisioning must never call {name}")
            raise AttributeError(name)

    client = Client()
    # One index already exists; it must be kept, not recreated.
    client.schema["university_materials_hybrid_v1"]["version_id"] = SimpleNamespace(
        data_type=_COLLECTION_INDEXES["university_materials_hybrid_v1"]["version_id"])
    store = LibraryHybridQdrantStore(client=client)
    store._validate_collection = lambda _name: None  # vector params are covered by the store's own tests
    store._validate_indexes = lambda _name, _indexes: None
    store.provision()
    first = list(client.created_indexes)
    assert ("university_materials_hybrid_v1", "version_id") not in first
    assert len(first) == sum(len(indexes) for indexes in _COLLECTION_INDEXES.values()) - 1
    store.provision()
    assert client.created_indexes == first, "a second run must create nothing"
    assert client.created_collections == []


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


@pytest.mark.parametrize("kind", ["index", "cleanup"])
def test_periodic_runs_before_busy_claims_and_preserves_cadence(monkeypatch, kind):
    worker, repo, _, _, sessions = _periodic_worker(monkeypatch, kind=kind)
    clock = [100.0]
    monkeypatch.setattr(worker_module, 'monotonic', lambda: clock[0])
    for at in (100.0, 101.0, 159.999, 160.0, 161.0):
        clock[0] = at
        before = len(repo.calls)
        assert worker.run_once().outcome == 'completed'
        calls = repo.calls[before:]
        if at in (100.0, 160.0):
            assert calls[:2] == ['periodic', 'claim']
        else:
            assert calls[0] == 'claim' and 'periodic' not in calls
    assert repo.calls.count('periodic') == 2 and repo.calls.count('claim') == 5
    assert all(s.closed and s.commits == 1 and s.rollbacks == 0 for s in sessions)
    assert 'reconcile' not in repo.calls  # Resource deletion remains idle-only.


@pytest.mark.parametrize('restricted', [frozenset(), frozenset({uuid4()})])
def test_periodic_restricted_workers_never_queue_global_work(monkeypatch, restricted):
    worker, repo, *_ = _periodic_worker(monkeypatch, busy=False)
    worker._allowed_job_ids = restricted
    monkeypatch.setattr(worker_module, 'monotonic', lambda: pytest.fail('restricted worker must not check clock'))
    assert worker.run_once().outcome == 'idle'
    assert repo.calls == ['claim']


@pytest.mark.parametrize('disabled', ['service', 'interval'])
def test_periodic_disabled_or_no_interval_never_schedules(monkeypatch, disabled):
    worker, repo, *_ = _periodic_worker(monkeypatch, busy=False)
    if disabled == 'service': worker._lms_sync = None
    else: worker._lms_sync_interval_seconds = None
    monkeypatch.setattr(worker_module, 'monotonic', lambda: pytest.fail('disabled periodic must not check clock'))
    assert worker.run_once().outcome == 'idle'
    assert repo.calls == ['claim', 'reconcile']


def test_periodic_failure_rolls_back_before_any_claim_and_throttles(monkeypatch):
    worker, repo, _, _, sessions = _periodic_worker(monkeypatch)
    monkeypatch.setattr(worker_module, 'monotonic', lambda: 100.0)
    def fail(**kwargs):
        repo.calls.append('periodic_failed')
        raise OperationalError('periodic', {}, RuntimeError('synthetic unavailable'))
    repo.ensure_periodic_lms_sync = fail
    assert worker.run_once().outcome == 'failed'
    assert repo.calls == ['periodic_failed']
    assert len(sessions) == 1 and sessions[0].closed and sessions[0].rollbacks == 1 and sessions[0].commits == 0
    assert worker._next_lms_sync_check == 160.0


def test_idle_poll_checks_periodic_once_and_keeps_deletion_reconciliation(monkeypatch):
    worker, repo, *_ = _periodic_worker(monkeypatch, busy=False)
    monkeypatch.setattr(worker_module, 'monotonic', lambda: 100.0)
    assert worker.run_once().outcome == 'idle'
    assert repo.calls == ['periodic', 'claim', 'reconcile']


def test_local_cold_start_leaves_index_unclaimed_but_reconciles_deletions(monkeypatch):
    from scr.shared import local_gpu_gate
    monkeypatch.setattr(local_gpu_gate, 'local_gpu_ready', lambda: False)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=None, context=None)
    seen = []
    def claim(**kwargs):
        seen.append(kwargs)
        return None
    repo.claim_next_job = claim
    assert worker.run_once().outcome == 'idle'
    assert seen[0]['include_index'] is False
    assert 'reconcile' in repo.calls
    assert not pipeline.calls


class _ColdProbe:
    def __init__(self, *states: str) -> None:
        self.states = list(states)

    def __call__(self) -> str:
        return self.states.pop(0) if self.states else "starting"


def test_a_cold_model_refunds_the_attempt_and_the_worker_waits_until_it_is_ready(monkeypatch) -> None:
    """2026-11-04: while the GPU starts the worker claims nothing; then it takes the queue."""

    from scr.stores.library.model_wait import LibraryModelWaitSettings, ModelWaitGate

    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    probe = _ColdProbe("starting", "ready")
    now = [0.0]
    worker._model_gate = ModelWaitGate(
        probe=probe, settings=LibraryModelWaitSettings(max_wait_seconds=300, poll_seconds=10, proactive=False),
        clock=lambda: now[0],
    )
    pipeline.index = lambda **_: (_ for _ in ()).throw(BGEProviderUnavailable("BGE gateway request failed with status 503"))

    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls == [{"job_id": job.id, "lease_fence": 1, "failure_code": "embedding_unavailable",
                                   "retryable": True, "refund_attempt": True}]
    claims = repo.calls.count("claim")
    assert worker.run_once().outcome == "waiting_for_model" and repo.calls.count("claim") == claims + 1
    now[0] = 10.0
    assert worker.run_once().outcome != "waiting_for_model", "a ready model opens the gate"


def test_a_model_response_error_is_not_refunded(monkeypatch) -> None:
    from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import BGEProviderResponseError
    from scr.stores.library.model_wait import LibraryModelWaitSettings, ModelWaitGate

    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    worker._model_gate = ModelWaitGate(probe=_ColdProbe(), settings=LibraryModelWaitSettings(proactive=False))
    pipeline.index = lambda **_: (_ for _ in ()).throw(BGEProviderResponseError("bad shape"))

    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls[-1].get("refund_attempt") is None and not worker._model_gate.waiting


def _proactive_worker(monkeypatch, *states: str, due: bool = True):
    from scr.stores.library.model_wait import LibraryModelWaitSettings, ModelWaitGate

    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    repo.due = due
    seen: list[dict] = []
    original = repo.claim_next_job
    repo.claim_next_job = lambda **kwargs: (seen.append(kwargs), None if kwargs.get("include_index") is False else original(**kwargs))[1]
    probe = _ColdProbe(*states)
    now = [0.0]
    worker._model_gate = ModelWaitGate(
        probe=probe, settings=LibraryModelWaitSettings(max_wait_seconds=300, poll_seconds=10), clock=lambda: now[0],
    )
    return worker, repo, probe, seen, now


def test_the_proactive_gate_claims_index_jobs_only_against_a_fresh_ready(monkeypatch) -> None:
    """C1: not ready -> index excluded (lms_sync/cleanup still claimed); ready -> index included."""

    worker, repo, probe, seen, now = _proactive_worker(monkeypatch, "starting", "ready")
    worker.run_once()
    assert seen[-1]["include_index"] is False and "due" in repo.calls
    now[0] = 10.0
    worker.run_once()
    assert "include_index" not in seen[-1], "a verified ready opens the index claim"
    now[0] = 100.0
    worker.run_once()
    assert "include_index" not in seen[-1] and probe.states == [], "fresh inside the TTL: no new probe"


def test_the_proactive_gate_never_probes_when_no_gpu_job_is_due(monkeypatch) -> None:
    worker, repo, probe, seen, now = _proactive_worker(monkeypatch, "ready", due=False)
    probe.states = ["ready"]
    worker.run_once()
    assert probe.states == ["ready"], "no due GPU job, so the GPU is not woken"
    assert seen[-1]["include_index"] is False


def test_worker_stores_the_conflict_code_a_refusal_names(monkeypatch):
    """B4 (release 2026-11-08): ``failure_code`` says why, not one fixed ``library_contract``."""
    from scr.stores.library.contracts import LibraryConflict as _Conflict

    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, pipeline, _, _ = _worker(monkeypatch, job=job, context=context)
    pipeline.index = lambda **_: (_ for _ in ()).throw(_Conflict("no text", code="no_indexable_text"))

    assert worker.run_once().outcome == "failed"
    assert repo.failure_calls == [{"job_id": job.id, "lease_fence": 1, "failure_code": "no_indexable_text", "retryable": False}]


def test_model_wait_still_claims_non_index_work_and_reconciles(monkeypatch):
    worker, repo, _, _, _ = _worker(monkeypatch, job=None, context=None)
    worker._model_gate.may_claim = lambda: False
    seen = []
    repo.claim_next_job = lambda **kwargs: seen.append(kwargs) or None
    assert worker.run_once().outcome == "waiting_for_model"
    assert seen[0]["include_index"] is False
    assert "reconcile" in repo.calls


def test_worker_retries_deadlock_transaction_with_a_fresh_session(monkeypatch):
    worker, _, _, _, sessions = _worker(monkeypatch, job=None, context=None)
    attempts = []
    def operation(_repository):
        attempts.append(1)
        if len(attempts) == 1:
            raise OperationalError("update", {}, RuntimeError(1213, "deadlock"))
        return "ok"
    assert worker._transaction(operation) == "ok"
    assert len(attempts) == 2
    assert sessions[-2].rollbacks == 1 and sessions[-1].commits == 1


def test_exhausted_transaction_deadlock_requeues_job(monkeypatch):
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)
    def deadlock(*_args, **_kwargs):
        raise OperationalError("update", {}, RuntimeError(1213, "deadlock"))
    monkeypatch.setattr(worker, "_run_index", deadlock)
    worker.run_once()
    assert repo.failure_calls[-1]["retryable"] is True


def test_checkpoint_removed_after_manifest_commit_and_version_cleanup(monkeypatch):
    context = _index_context()
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "index", 1, 1)
    worker, repo, _, _, sessions = _worker(monkeypatch, job=job, context=context)
    removed = []
    def remove(version_id, digest):
        assert "record" in repo.calls and any(session.commits for session in sessions)
        removed.append((version_id, digest))
    worker._checkpoint = SimpleNamespace(remove_version=remove)
    assert worker.run_once().outcome == "completed"
    assert removed == [(context.version_id, context.original_digest)]


def test_cleanup_removes_version_checkpoint_before_completion(monkeypatch):
    context = ClaimedCleanupContext(uuid4(), 1, uuid4(), uuid4(), "private", "course/hash", 1, "d" * 64, None,
                                    index_profile="hybrid-v1", original_digest="a" * 64)
    job = ClaimedLibraryJob(context.job_id, context.resource_id, context.version_id, "cleanup", 1, 1)
    worker, repo, _, _, _ = _worker(monkeypatch, job=job, context=context)
    removed = []
    def remove(version_id, digest):
        assert "complete" not in repo.calls
        removed.append((version_id, digest))
    worker._checkpoint = SimpleNamespace(remove_version=remove)
    assert worker.run_once().outcome == "completed"
    assert removed == [(context.version_id, context.original_digest)]
