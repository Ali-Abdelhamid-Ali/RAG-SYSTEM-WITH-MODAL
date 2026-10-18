"""M8.1: the library worker emits one ingestion trace per index attempt.

A separate file from ``test_worker.py`` on purpose (like the P11 dispatcher
wiring tests): these tests add a recording trace sink to the same local fakes
without touching that file.  Nothing here reaches a model, Qdrant or LangSmith.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

import scr.stores.library.worker as worker_module
from scr.stores.library.contracts import ClaimedLibraryJob, VersionDraft
from scr.stores.library.pipeline import LibraryExtractedChunk
from scr.stores.library.worker import LibraryWorker
from scr.trace_export import (
    IngestionTraceRecord,
)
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


@pytest.mark.parametrize('enabled',[True,False])
def test_retired_ingestion_trace_path_never_exports_chunks_or_prompts(enabled):
    from scr.stores.library.core import LibraryConflict
    sink=RecordingTraceSink()
    sink.enabled=enabled
    worker=LibraryWorker.__new__(LibraryWorker)
    worker._trace_sink=sink
    with pytest.raises(LibraryConflict,match='legacy_worker_retired'): worker.run_once()
    assert sink.records==[]
