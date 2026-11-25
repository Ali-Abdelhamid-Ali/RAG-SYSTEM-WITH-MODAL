"""Mirror test for ``scr/trace_langsmith.py`` -- the LangSmith backend (M8.1).

No test here opens a connection: every exporter is built with a fake client
(``FakeLangSmithClient``) that only records ``create_run`` calls, and the one
test that exercises the real constructor path replaces ``langsmith.Client``
before it is called.  The suite also runs with ``--disable-socket``.
"""

from __future__ import annotations

from dataclasses import replace

import asyncio
from datetime import UTC, datetime, timedelta
import logging
from pathlib import Path
from uuid import UUID, uuid4

import pytest

import scr.trace_langsmith as langsmith_backend
from scr.trace_export import BoundedJobTraceSink, build_ingestion_trace, build_job_trace
from scr.trace_langsmith import (
    AMBIENT_TRACING_VARIABLES,
    LangSmithSettings,
    LangSmithTraceExporter,
    build_langsmith_runs,
    langsmith_trace_exporter_factory,
    refuse_ambient_langchain_tracing,
)
from scr.trace_redaction import FULL, IDENTIFIERS_ONLY, TraceConfigurationRefused, TraceExportSettings, TraceRedactor
from test.scr.test_trace_export import (
    RAW_COMPLETION,
    DictLoader,
    FakeClock,
    ingestion_record,
    record,
    staged_record,
)
from test.scr.test_trace_redaction import ANSWER, ARABIC, FILE_NAME, QUESTION, STUDENT

# A low-entropy sentinel: distinctive enough to search for, never mistakable
# for a real credential by a secret scanner.
SECRET_KEY = "sentinel" * 5
KEY = b"k" * 32


class FakeLangSmithClient:
    """Records what would have been sent.  Has no network code at all."""

    def __init__(self, *, explode: bool = False) -> None:
        self.runs: list[dict] = []
        self.explode = explode
        self.flushed = False

    def create_run(self, **kwargs) -> None:
        if self.explode:
            raise RuntimeError(f"LangSmith unavailable (auth header Bearer {SECRET_KEY[:4]}...)")
        self.runs.append(kwargs)

    def flush(self, timeout: float | None = None) -> None:
        self.flushed = True


def settings(**overrides: object) -> LangSmithSettings:
    values: dict[str, object] = {"endpoint": "https://api.smith.langchain.com", "project": "raven-rag-test", "api_key": SECRET_KEY}
    values.update(overrides)
    return LangSmithSettings(**values)  # type: ignore[arg-type]


def exporter(client: FakeLangSmithClient | None = None) -> tuple[LangSmithTraceExporter, FakeLangSmithClient]:
    fake = client or FakeLangSmithClient()
    return LangSmithTraceExporter(settings(), client_factory=lambda _settings: fake), fake


def redacted(mode: str = FULL, item=None):
    trace = TraceRedactor(mode=mode, pseudonym_key=KEY).redact_trace(build_job_trace(item or staged_record()))  # type: ignore[arg-type]
    assert trace is not None
    return trace


# ---------------------------------------------------------------------------
# the run tree
# ---------------------------------------------------------------------------


def test_one_answer_becomes_one_langsmith_run_tree() -> None:
    runs = build_langsmith_runs(redacted(), project_name="p")
    by_name = {run["name"]: run for run in runs}
    assert set(by_name) == {
        "rag_answer_job", "queue_wait", "retrieval", "embedding", "qdrant_search", "rerank", "neighbor_lookup",
        "query_rewrite", "prompt_build", "generation", "delivery", "feedback",
    }
    root = by_name["rag_answer_job"]
    assert root["parent_run_id"] is None and root["trace_id"] == root["id"]
    ids = {run["id"] for run in runs}
    position = {run["id"]: index for index, run in enumerate(runs)}
    for run in runs:
        assert run["trace_id"] == root["id"] and run["project_name"] == "p"
        if run["parent_run_id"] is not None:
            assert run["parent_run_id"] in ids and position[run["parent_run_id"]] < position[run["id"]]
            parent = next(item for item in runs if item["id"] == run["parent_run_id"])
            assert run["dotted_order"].startswith(parent["dotted_order"] + ".")
            assert run["start_time"] >= parent["start_time"]
        assert run["end_time"] >= run["start_time"]
        assert isinstance(run["id"], UUID) and run["id"].version == 7
    retrieval = by_name["retrieval"]
    for name in ("embedding", "qdrant_search", "rerank", "neighbor_lookup"):
        assert by_name[name]["parent_run_id"] == retrieval["id"], name
    assert by_name["generation"]["run_type"] == "llm" and by_name["query_rewrite"]["run_type"] == "llm"
    assert retrieval["run_type"] == "retriever" and by_name["prompt_build"]["run_type"] == "prompt"


def test_full_mode_shows_question_rewrite_documents_prompt_answer_tokens_and_model() -> None:
    by_name = {run["name"]: run for run in build_langsmith_runs(redacted(), project_name="p")}
    root, retrieval, generation = by_name["rag_answer_job"], by_name["retrieval"], by_name["generation"]
    assert QUESTION in root["inputs"]["question"] and root["outputs"]["final_answer"] == ANSWER
    assert "answer" not in root["outputs"]
    assert root["outputs"]["answer_outcome"] == "model"
    assert retrieval["inputs"]["query"] == f"rewritten {QUESTION}"
    documents = retrieval["outputs"]["documents"]
    assert [document["metadata"]["label"] for document in documents] == ["S1", "S2"]
    assert [document["metadata"]["cited"] for document in documents] == [True, False]
    assert documents[0]["page_content"] == f"{ANSWER} chunk 1"
    assert documents[0]["metadata"]["reranker_score"] == 0.93 and documents[0]["metadata"]["source_title"] == FILE_NAME
    assert documents[0]["metadata"]["vector_score"] == 0.81 and documents[0]["metadata"]["page"] == 12
    assert by_name["rerank"]["outputs"]["scores"] == [
        {"label": "S1", "reranker_score": 0.93}, {"label": "S2", "reranker_score": 0.71},
    ]
    assert by_name["query_rewrite"]["outputs"]["rewritten_query"] == f"rewritten {QUESTION}"
    assert [message["content"] for message in by_name["prompt_build"]["outputs"]["messages"]] == [FILE_NAME, ARABIC]
    assert [message["content"] for message in generation["inputs"]["messages"]] == [FILE_NAME, ARABIC]
    choice = generation["outputs"]["choices"][0]
    assert choice["message"] == {"role": "assistant", "content": RAW_COMPLETION} and choice["finish_reason"] == "stop"
    assert generation["outputs"]["usage_metadata"] == {"input_tokens": 3100, "output_tokens": 240, "total_tokens": 3340}
    assert generation["extra"]["metadata"]["ls_model_name"] == "rag-query-medmo"
    assert generation["extra"]["metadata"]["latency_ms"] == 2000
    assert by_name["delivery"]["extra"]["metadata"]["duration_ms"] == 800
    assert STUDENT not in str(by_name), "identity leaves only as a pseudonym"


def test_identifiers_only_runs_carry_scores_and_shape_but_no_text() -> None:
    runs = build_langsmith_runs(redacted(IDENTIFIERS_ONLY), project_name="p")
    rendered = repr(runs)
    for secret in (QUESTION, ANSWER, ARABIC, FILE_NAME, STUDENT):
        assert secret not in rendered, secret
    retrieval = next(run for run in runs if run["name"] == "retrieval")
    assert [document["page_content"] for document in retrieval["outputs"]["documents"]] == ["", ""]
    assert retrieval["outputs"]["documents"][0]["metadata"]["reranker_score"] == 0.93


def test_evidence_without_an_observed_retrieval_stage_lands_on_an_untimed_retrieval_run() -> None:
    runs = build_langsmith_runs(redacted(FULL, record()), project_name="p")
    retrieval = [run for run in runs if run["name"] == "retrieval"]
    # Besides its timing it carries only the conversation's ``thread_id`` (2026-11-05).
    metadata = dict(retrieval[0]["extra"]["metadata"])
    metadata.pop("thread_id", None)
    assert len(retrieval) == 1 and metadata == {"timing": "not_observed"}
    assert len(retrieval[0]["outputs"]["documents"]) == 2


def test_run_ids_are_deterministic_so_a_re_export_is_idempotent() -> None:
    trace = redacted()
    first = [run["id"] for run in build_langsmith_runs(trace, project_name="p")]
    assert first == [run["id"] for run in build_langsmith_runs(trace, project_name="p")]
    assert len(set(first)) == len(first)


def test_one_ingestion_attempt_becomes_one_run_tree_with_every_chunk() -> None:
    trace = TraceRedactor(mode=FULL, pseudonym_key=KEY).redact_trace(build_ingestion_trace(ingestion_record()))
    assert trace is not None
    runs = build_langsmith_runs(trace, project_name="p")
    by_name = {run["name"]: run for run in runs}
    assert set(by_name) == {"library_ingestion_job", "extraction", "chunking", "embeddings", "qdrant_upsert", "publish"}
    chunking = by_name["chunking"]
    assert chunking["parent_run_id"] == by_name["extraction"]["id"]
    documents = chunking["outputs"]["documents"]
    assert [document["metadata"]["chunk_index"] for document in documents] == [0, 1, 2]
    assert all(len(document["page_content"]) == 2_000 for document in documents)
    assert [document["metadata"]["pages"] for document in documents] == [[1], [2], [3]]
    assert by_name["library_ingestion_job"]["inputs"]["source_name"] == FILE_NAME
    assert by_name["library_ingestion_job"]["outputs"] == {"chunk_count": 3, "ingestion_outcome": "completed"}
    assert by_name["embeddings"]["run_type"] == "embedding"


def test_a_failed_job_or_stage_is_an_errored_run() -> None:
    failed = redacted(FULL, staged_record(state="failed", failure_kind="paid_budget_refused"))
    root = next(run for run in build_langsmith_runs(failed, project_name="p") if run["name"] == "rag_answer_job")
    assert root["error"] == "paid_budget_refused"
    trace = TraceRedactor(mode=FULL, pseudonym_key=KEY).redact_trace(
        build_ingestion_trace(ingestion_record(outcome="failed", failure_code="qdrant_unavailable"))
    )
    assert trace is not None
    ingestion_root = build_langsmith_runs(trace, project_name="p")[0]
    assert ingestion_root["error"] == "qdrant_unavailable"


def test_an_uncertain_job_is_an_errored_run_and_auxiliary_jobs_are_named_by_kind() -> None:
    """M8.2 review: failed/uncertain answers and title/summary jobs are traced too."""

    uncertain = redacted(FULL, staged_record(state="uncertain", failure_kind="native_history_unavailable"))
    root = next(run for run in build_langsmith_runs(uncertain, project_name="p") if run["parent_run_id"] is None)
    assert root["name"] == "rag_answer_job" and root["error"] == "native_history_unavailable"
    for kind in ("title", "summary"):
        auxiliary = redacted(FULL, record(kind=kind, model_runs=tuple(
            replace(run, invocation_kind=kind) for run in record().model_runs if run.invocation_kind == "answer"
        ), evidence=()))
        runs = build_langsmith_runs(auxiliary, project_name="p")
        names = {run["name"] for run in runs}
        assert f"rag_{kind}_job" in names and f"model_run:{kind}" in names, names


# ---------------------------------------------------------------------------
# the exporter: fake client, never the network
# ---------------------------------------------------------------------------


def test_export_hands_every_run_to_the_client_in_parent_first_order() -> None:
    backend, client = exporter()
    asyncio.run(backend.export(redacted()))
    assert [run["name"] for run in client.runs][0] == "rag_answer_job"
    assert len(client.runs) == 12
    backend.close()
    assert client.flushed is True


def test_the_exporter_accepts_only_a_redacted_trace() -> None:
    backend, client = exporter()
    with pytest.raises(TypeError):
        backend.export_sync(build_job_trace(record()))  # type: ignore[arg-type]
    assert client.runs == []


def test_the_default_client_gets_the_key_and_the_classified_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    import langsmith

    built: list[dict] = []

    class RecordingClient:
        def __init__(self, **kwargs) -> None:
            built.append(kwargs)

    monkeypatch.setattr(langsmith, "Client", RecordingClient)
    LangSmithTraceExporter(settings(endpoint="https://eu.api.smith.langchain.com"))
    assert built == [{
        "api_url": "https://eu.api.smith.langchain.com", "api_key": SECRET_KEY, "auto_batch_tracing": True,
        "timeout_ms": 10_000, "omit_traced_runtime_info": True,
    }]


def test_a_dead_backend_is_counted_by_the_sink_and_never_raised(caplog: pytest.LogCaptureFixture) -> None:
    item = record()
    backend, _client = exporter(FakeLangSmithClient(explode=True))
    sink = BoundedJobTraceSink(
        loader=DictLoader({item.job_id: item}), exporter=backend,
        redactor=TraceRedactor(mode=FULL, pseudonym_key=KEY), capacity=2, max_age_seconds=60.0, clock=FakeClock(),
    )
    caplog.set_level(logging.DEBUG)
    sink.submit_job_completed(item.job_id)
    assert asyncio.run(sink.drain_once()) == 1
    assert sink.counters.failed == 1 and sink.counters.exported == 0
    assert SECRET_KEY not in caplog.text


# ---------------------------------------------------------------------------
# configuration: the key never shows, ambient tracing is refused
# ---------------------------------------------------------------------------


def _trace_settings(tmp_path: Path, **extra: str) -> TraceExportSettings:
    key = tmp_path / "key"
    key.write_bytes(KEY)
    key.chmod(0o600)
    return TraceExportSettings.from_environment({
        "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_PSEUDONYM_KEY_FILE": str(key), **extra,
    })


def test_the_api_key_never_appears_in_any_rendering(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    built = settings()
    backend, _client = exporter()
    rendered = repr(built) + str(built) + repr(backend) + str(backend)
    assert SECRET_KEY not in rendered and "sentinel" not in rendered and str(len(SECRET_KEY)) not in repr(built)
    assert built == settings(api_key="another-key"), "the key does not take part in equality either"
    assert SECRET_KEY not in caplog.text


@pytest.mark.parametrize("bad", ["", "   ", "two words", "tab\tkey", "x" * 513, "ключ"])
def test_a_missing_or_malformed_key_refuses_without_echoing_it(bad: str, tmp_path: Path) -> None:
    with pytest.raises(TraceConfigurationRefused, match="LANGSMITH_API_KEY") as refused:
        langsmith_trace_exporter_factory(_trace_settings(tmp_path), environ={"LANGSMITH_API_KEY": bad})
    if bad.strip():
        assert bad not in str(refused.value)


def test_the_factory_reads_key_project_and_the_classified_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[LangSmithSettings] = []
    monkeypatch.setattr(langsmith_backend, "_default_client", lambda value: captured.append(value) or FakeLangSmithClient())
    trace_settings = _trace_settings(tmp_path, LANGSMITH_ENDPOINT="https://eu.api.smith.langchain.com")
    backend = langsmith_trace_exporter_factory(
        trace_settings, environ={"LANGSMITH_API_KEY": SECRET_KEY, "LANGSMITH_PROJECT": "raven-prod"},
    )
    assert isinstance(backend, LangSmithTraceExporter)
    assert captured[0].endpoint == "https://eu.api.smith.langchain.com"
    assert captured[0].project == "raven-prod" and captured[0].api_key == SECRET_KEY
    default = langsmith_trace_exporter_factory(_trace_settings(tmp_path), environ={"LANGSMITH_API_KEY": SECRET_KEY})
    assert captured[1].project == "raven-rag" and captured[1].endpoint == "https://api.smith.langchain.com"
    assert default is not backend


@pytest.mark.parametrize("name", AMBIENT_TRACING_VARIABLES)
@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes"])
def test_langchain_ambient_tracing_is_refused_because_it_bypasses_the_boundary(name: str, value: str, tmp_path: Path) -> None:
    with pytest.raises(TraceConfigurationRefused, match=name) as refused:
        langsmith_trace_exporter_factory(_trace_settings(tmp_path), environ={"LANGSMITH_API_KEY": SECRET_KEY, name: value})
    assert SECRET_KEY not in str(refused.value)


@pytest.mark.parametrize("value", ["", "false", "FALSE", "0"])
def test_ambient_tracing_switched_off_is_accepted(value: str) -> None:
    refuse_ambient_langchain_tracing({name: value for name in AMBIENT_TRACING_VARIABLES})


def test_a_bad_project_name_is_refused() -> None:
    for project in ("", " padded ", "line\nbreak", "p" * 129):
        with pytest.raises(TraceConfigurationRefused, match="LANGSMITH_PROJECT"):
            settings(project=project)


def test_the_sdk_is_not_imported_by_merely_importing_the_backend() -> None:
    import subprocess
    import sys

    code = "import sys, scr.trace_langsmith; print('langsmith' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=Path(__file__).parents[2])
    assert result.stdout.strip() == "False"


def test_timestamps_survive_the_round_trip() -> None:
    trace = redacted()
    root = build_langsmith_runs(trace, project_name="p")[0]
    assert root["start_time"] == datetime(2026, 10, 6, 9, 0, tzinfo=UTC)
    assert root["end_time"] == datetime(2026, 10, 6, 9, 0, tzinfo=UTC) + timedelta(seconds=4)
    assert root["dotted_order"].startswith("20261006T090000000000Z")
    assert uuid4() != root["id"]


# ---------------------------------------------------------------------------
# Tracing coverage (2026-11-01)
# ---------------------------------------------------------------------------


def test_candidates_cold_start_wait_and_request_entry_render_in_langsmith() -> None:
    from test.scr.test_trace_export import coverage_record

    runs = build_langsmith_runs(redacted(FULL, coverage_record()), project_name="p")
    by_name = {run["name"]: run for run in runs}
    root = by_name["rag_answer_job"]
    wait = by_name["model_cold_start_wait"]
    assert wait["run_type"] == "chain" and wait["parent_run_id"] == root["id"]
    assert wait["extra"]["metadata"]["cold_start_wait_ms"] == 179_000
    assert wait["extra"]["metadata"]["cold_start_reschedules"] == 2
    assert root["extra"]["metadata"]["request_channel"] == "raven"
    assert root["extra"]["metadata"]["message_to_complete_ms"] == 188_000
    search = by_name["qdrant_search"]["outputs"]["candidates"]
    assert [item["metadata"]["rank"] for item in search] == [1, 2, 3]
    assert search[0]["page_content"] == f"{ARABIC} candidate one" and search[0]["type"] == "Document"
    assert "chunk_text" not in search[0]["metadata"]
    rerank = by_name["rerank"]["outputs"]["rerank"]
    assert [item["decision"] for item in rerank] == ["kept", "dropped", "kept"]
    assert "scores" in by_name["rerank"]["outputs"], "the M8.1 per-source scores stay"
    assert by_name["neighbor_lookup"]["outputs"]["merged_chunks"][0]["merged_chunk_indexes"] == [40, 42]


def test_identifiers_only_candidates_render_without_any_text() -> None:
    from test.scr.test_trace_export import coverage_record

    runs = build_langsmith_runs(redacted(IDENTIFIERS_ONLY, coverage_record()), project_name="p")
    search = next(run for run in runs if run["name"] == "qdrant_search")["outputs"]["candidates"]
    assert [item["page_content"] for item in search] == ["", "", ""]
    assert ARABIC not in repr(runs) and QUESTION not in repr(runs)


def test_an_ingestion_queue_wait_and_ocr_render_as_runs() -> None:
    item = ingestion_record(
        job_created_at=datetime(2026, 10, 6, 8, 59, tzinfo=UTC), job_available_at=datetime(2026, 10, 6, 8, 59, 30, tzinfo=UTC),
        claimed_at=datetime(2026, 10, 6, 9, 0, tzinfo=UTC), ocr_page_count=2,
        ocr_started_at=datetime(2026, 10, 6, 9, 0, 1, tzinfo=UTC), ocr_ended_at=datetime(2026, 10, 6, 9, 0, 3, tzinfo=UTC),
        resource_title=FILE_NAME,
    )
    trace = TraceRedactor(mode=FULL, pseudonym_key=KEY).redact_trace(build_ingestion_trace(item))
    by_name = {run["name"]: run for run in build_langsmith_runs(trace, project_name="p")}
    root = by_name["library_ingestion_job"]
    assert by_name["queue_wait"]["parent_run_id"] == root["id"]
    assert by_name["queue_wait"]["end_time"] - by_name["queue_wait"]["start_time"] == timedelta(seconds=30)
    assert by_name["ocr"]["run_type"] == "tool" and by_name["ocr"]["parent_run_id"] == by_name["extraction"]["id"]
    assert by_name["ocr"]["extra"]["metadata"]["ocr_page_count"] == 2
    assert root["inputs"]["resource_title"] == FILE_NAME


def test_every_run_of_a_conversation_carries_its_thread_id_and_no_raw_channel() -> None:
    """2026-11-05: LangSmith threads group a conversation's turns; the id is the pseudonym, on every run."""

    runs = build_langsmith_runs(redacted(), project_name="p")
    root = next(run for run in runs if run["parent_run_id"] is None)
    pseudonym = root["extra"]["metadata"].get("conversation_pseudonym")
    assert isinstance(pseudonym, str) and len(pseudonym) >= 16
    assert {run["extra"]["metadata"].get("thread_id") for run in runs} == {pseudonym}
    assert all("channel" not in str(run["extra"]["metadata"].get("thread_id")) for run in runs)


def test_a_trace_without_a_conversation_gets_no_thread_id() -> None:
    trace = TraceRedactor(mode=FULL, pseudonym_key=KEY).redact_trace(build_ingestion_trace(ingestion_record()))
    assert trace is not None
    assert all("thread_id" not in run["extra"]["metadata"] for run in build_langsmith_runs(trace, project_name="p"))


def test_all_langsmith_loggers_discard_transport_text_and_exceptions(caplog):
    import logging
    exporter()
    for name in ('langsmith.client', 'langsmith._internal.future_worker'):
        logger = logging.getLogger(name)
        try:
            raise ValueError('private student exception')
        except ValueError:
            logger.error('provider echoed %s', 'private student content', exc_info=True)
    assert 'private student' not in caplog.text
    assert 'provider echoed' not in caplog.text
    assert sum(record.name.startswith('langsmith.') for record in caplog.records) == 2
