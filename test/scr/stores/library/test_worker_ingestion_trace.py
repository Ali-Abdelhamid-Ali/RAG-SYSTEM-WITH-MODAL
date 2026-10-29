"""M8.1: the library worker emits one ingestion trace per index attempt.

A separate file from ``test_worker.py`` on purpose (like the P11 dispatcher
wiring tests): these tests add a recording trace sink to the same local fakes
without touching that file.  Nothing here reaches a model, Qdrant or LangSmith.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.stores.library.contracts import ClaimedLibraryJob, VersionDraft
from scr.stores.library.pipeline import LibraryExtractedChunk, LibraryIndexPipeline
from scr.stores.library.worker import LibraryWorker
from scr.trace_export import (
    INGESTION_CHUNK_TEXT_LIMIT,
    NULL_INGESTION_TRACE_SINK,
    BoundedIngestionTraceSink,
    IngestionTraceRecord,
    build_ingestion_trace,
)
from scr.trace_langsmith import LangSmithSettings, LangSmithTraceExporter
from scr.trace_redaction import FULL, TraceRedactor
import scr.stores.library.worker as worker_module
from test.scr.stores.library.test_pipeline import _Embedder, _Qdrant, _context
from test.scr.stores.library.test_worker import _index_context, _Originals, _Repo, _Session

LONG_CHUNK = "قلب " * 900  # 3,600 characters of Arabic student material


class RecordingTraceSink:
    enabled = True

    def __init__(self, *, explode: bool = False) -> None:
        self.records: list[IngestionTraceRecord] = []
        self.explode = explode

    def submit_ingestion(self, record: IngestionTraceRecord) -> bool:
        if self.explode:
            raise RuntimeError("trace sink failure must not reach the worker")
        self.records.append(record)
        return True

    def close(self) -> None:
        return None


class TracedPipeline:
    """Calls the stage observer exactly the way the real pipeline does."""

    def __init__(self, *, fail_index: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self.fail_index = fail_index

    def prepare(self, _context):
        return VersionDraft("x" * 9_000, "c" * 64, "{}"), [
            LibraryExtractedChunk(index=0, text=LONG_CHUNK, page=3),
            LibraryExtractedChunk(index=1, text="short chunk", page=4),
        ]

    def index(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_index is not None:
            raise self.fail_index
        observer = kwargs.get("stage_observer")
        if observer is not None:
            now = datetime.now().astimezone()
            observer("embeddings", now, now)
            observer("qdrant_upsert", now, now)


def _traced_worker(monkeypatch, *, sink, pipeline=None, kind: str = "index"):
    context = _index_context()
    job = ClaimedLibraryJob(
        id=context.job_id, resource_id=context.resource_id, version_id=context.version_id, kind=kind,
        lease_fence=1, attempts=1, traceparent="00-fedcba9876543210fedcba9876543210-0123456789abcdef-01",
    )
    repo = _Repo(job, context)
    monkeypatch.setattr(worker_module, "LibraryRepository", lambda session: session.repo)
    pipeline = pipeline or TracedPipeline()
    worker = LibraryWorker(
        session_factory=lambda: _Session(repo), pipeline=pipeline, originals=_Originals(),
        qdrant=SimpleNamespace(delete_version=lambda **_: None), lease_seconds=60, trace_sink=sink,
    )
    return worker, repo, pipeline, context


def test_a_completed_index_job_submits_one_trace_with_its_chunks(monkeypatch) -> None:
    sink = RecordingTraceSink()
    worker, repo, pipeline, context = _traced_worker(monkeypatch, sink=sink)

    assert worker.run_once().outcome == "completed"
    assert "complete" in repo.calls, "tracing never replaces a database write"
    assert len(sink.records) == 1
    record = sink.records[0]
    assert record.outcome == "completed" and record.failure_code is None
    assert record.job_id == context.job_id and record.version_id == context.version_id
    assert record.chunk_count == 2 and record.extracted_characters == 9_000
    assert [chunk.index for chunk in record.chunks] == [0, 1]
    assert len(record.chunks[0].text) == INGESTION_CHUNK_TEXT_LIMIT and record.chunks[0].characters == len(LONG_CHUNK)
    assert record.chunks[0].page == 3 and record.chunks[1].pages == (4,)
    assert [stage.stage for stage in record.stages] == ["extraction", "embeddings", "qdrant_upsert", "publish"]
    assert all(stage.ended_at >= stage.started_at for stage in record.stages)
    assert "stage_observer" in pipeline.calls[0]


def test_a_failed_index_job_submits_a_failed_trace_with_its_code(monkeypatch) -> None:
    from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import BGEProviderUnavailable

    sink = RecordingTraceSink()
    worker, repo, _pipeline, _context = _traced_worker(
        monkeypatch, sink=sink, pipeline=TracedPipeline(fail_index=BGEProviderUnavailable("gateway down")),
    )
    result = worker.run_once()
    assert result.outcome == "failed" and "fail" in repo.calls
    assert [(item.outcome, item.failure_code) for item in sink.records] == [("failed", "embedding_unavailable")]
    assert [stage.stage for stage in sink.records[0].stages] == ["extraction"]
    assert sink.records[0].chunk_count == 2


def test_a_broken_trace_sink_never_changes_the_job_outcome(monkeypatch) -> None:
    worker, repo, _pipeline, _context = _traced_worker(monkeypatch, sink=RecordingTraceSink(explode=True))
    assert worker.run_once().outcome == "completed"
    assert repo.calls[-1] == "complete"


def test_tracing_off_collects_nothing_and_passes_no_observer(monkeypatch) -> None:
    pipeline = TracedPipeline()
    worker, _repo, _pipeline, _context = _traced_worker(monkeypatch, sink=None, pipeline=pipeline)
    assert worker._trace_sink is NULL_INGESTION_TRACE_SINK
    assert worker.run_once().outcome == "completed"
    assert "stage_observer" not in pipeline.calls[0] and worker._active_trace is None


def test_a_cleanup_job_is_not_traced(monkeypatch) -> None:
    from scr.stores.library.contracts import ClaimedCleanupContext

    sink = RecordingTraceSink()
    worker, repo, _pipeline, _context = _traced_worker(monkeypatch, sink=sink, kind="cleanup")
    repo.context = ClaimedCleanupContext(
        job_id=repo.job.id, lease_fence=1, resource_id=repo.job.resource_id, version_id=repo.job.version_id,
        scope="private", course_ref="course/hash", version_number=1, indexed_text_digest=None,
        original_relative_path=None,
    )
    worker.run_once()
    assert sink.records == []


def test_the_worker_trace_reaches_a_fake_langsmith_client_with_every_chunk(monkeypatch) -> None:
    """End to end in process: worker -> bounded sink -> redaction -> LangSmith runs (fake client)."""

    class FakeClient:
        def __init__(self) -> None:
            self.runs: list[dict] = []

        def create_run(self, **kwargs) -> None:
            self.runs.append(kwargs)

    client = FakeClient()
    exporter = LangSmithTraceExporter(
        LangSmithSettings(endpoint="https://api.smith.langchain.com", api_key="sentinel" * 4),
        client_factory=lambda _settings: client,
    )
    sink = BoundedIngestionTraceSink(exporter=exporter, redactor=TraceRedactor(mode=FULL, pseudonym_key=b"k" * 32), capacity=4)
    worker, _repo, _pipeline, _context = _traced_worker(monkeypatch, sink=sink)
    assert worker.run_once().outcome == "completed"
    assert sink.drain_once() == 1 and sink.counters.exported == 1
    chunking = next(run for run in client.runs if run["name"] == "chunking")
    documents = chunking["outputs"]["documents"]
    assert [len(document["page_content"]) for document in documents] == [INGESTION_CHUNK_TEXT_LIMIT, len("short chunk")]
    assert [document["metadata"]["page"] for document in documents] == [3, 4]
    names = {run["name"] for run in client.runs}
    assert names == {"library_ingestion_job", "extraction", "chunking", "embeddings", "qdrant_upsert", "publish"}
    assert "student@example.invalid" not in repr(client.runs)


def test_the_real_pipeline_reports_embeddings_and_upsert_to_the_observer() -> None:
    seen: list[tuple[str, datetime, datetime]] = []
    pipeline = LibraryIndexPipeline(originals=SimpleNamespace(), qdrant=_Qdrant(), embedder=_Embedder(), graph=None)
    manifest = '{"format":"library-extraction-v2","chunks":[{"index":0,"page":1,"text":"first"}]}'
    pipeline.index(
        context=_context(), chunks=[LibraryExtractedChunk(index=0, text="first", page=1)], extraction_manifest=manifest,
        stage_observer=lambda name, start, end: seen.append((name, start, end)),
    )
    assert [name for name, *_ in seen] == ["embeddings", "qdrant_upsert"]
    assert all(end >= start for _name, start, end in seen)


def test_a_raising_observer_never_fails_indexing() -> None:
    qdrant = _Qdrant()
    pipeline = LibraryIndexPipeline(originals=SimpleNamespace(), qdrant=qdrant, embedder=_Embedder(), graph=None)

    def explode(*_args) -> None:
        raise RuntimeError("observer failure")

    pipeline.index(
        context=_context(), chunks=[LibraryExtractedChunk(index=0, text="first", page=1)],
        extraction_manifest='{"format":"library-extraction-v2","chunks":[{"index":0,"page":1,"text":"first"}]}',
        stage_observer=explode,
    )
    assert qdrant.calls, "the upsert still happened"


def test_the_entry_point_refuses_an_enabled_trace_before_opening_anything(monkeypatch, tmp_path) -> None:
    from scr.trace_redaction import TraceConfigurationRefused

    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    for name in ("LANGSMITH_ENDPOINT", "LANGSMITH_API_KEY", "LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "RAG_TRACE_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RAVEN_LIBRARY_ORIGINAL_ROOT", str(tmp_path))
    monkeypatch.setenv("RAG_TRACE_EXPORT_ENABLED", "true")
    monkeypatch.setenv("RAG_TRACE_PSEUDONYM_KEY_FILE", str(key))
    monkeypatch.setattr(worker_module, "_configure_worker_observability", lambda: None)
    monkeypatch.setattr(worker_module, "LibraryQdrantStore", lambda: pytest.fail("Qdrant opened before the trace refusal"))
    with pytest.raises(TraceConfigurationRefused, match="LANGSMITH_API_KEY"):
        worker_module.run_library_worker_from_environment()


def test_the_trace_built_from_a_worker_record_is_rooted_at_the_ingestion_job(monkeypatch) -> None:
    sink = RecordingTraceSink()
    worker, *_ = _traced_worker(monkeypatch, sink=sink)
    worker.run_once()
    raw = build_ingestion_trace(sink.records[0])
    assert raw.spans[0].name == "ingestion_job" and raw.trace_id == "fedcba9876543210fedcba9876543210"
    assert uuid4() != sink.records[0].job_id
