"""Mirror test for ``scr/integrations/raven_job_trace_loader.py`` (M8.1).

The MariaDB tests seed one delivered native library answer through the real
writer (``NativeAnswerEvidenceRepository``), with a library version whose
extraction manifest holds the chunk texts, then load it and push it through
the real redaction boundary into a *fake* LangSmith client.  No test opens a
connection other than the loopback MariaDB.

Since M8.2 (2026-10-12) ``model_runs`` is gone: the loader reads no model run,
and the two runs (rewrite and answer) reach the trace in process, through
``TraceModelRunRecorder`` -> the sink's fact buffer, exactly as the
dispatcher composes them.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.orm import Session, sessionmaker

from scr.integrations.raven_job_trace_loader import SqlAlchemyJobTraceLoader, _manifest_chunks, _pages
from scr.trace_export import BoundedJobTraceSink, JobTraceRecord
from scr.trace_langsmith import LangSmithSettings, LangSmithTraceExporter
from scr.trace_redaction import FULL, IDENTIFIERS_ONLY, TraceRedactor

OWNER = "synthetic.student@example.invalid"
QUESTION = "ما أسباب فقر الدم بنقص الحديد عند الأطفال؟"
ANSWER = "أهم الأسباب نقص الحديد في الغذاء وفقدان الدم المزمن [S1]."
# Exact provider bytes differ from the rendered/persisted answer. Never borrow it.
RAW_COMPLETION = "  " + json.dumps({"answer": ANSWER, "citations": ["S1"]}, ensure_ascii=False) + "\n"
CHUNK_TEXTS = ("Iron deficiency anaemia in children: dietary causes. " * 20, "Chronic blood loss and malabsorption.")
PROMPT = [{"role": "system", "content": "Answer only from the sources [S1] [S2]."}, {"role": "user", "content": QUESTION}]


# ---------------------------------------------------------------------------
# pure helpers (no database)
# ---------------------------------------------------------------------------


def test_manifest_chunks_read_index_and_text_and_skip_garbage() -> None:
    manifest = json.dumps({"chunks": [
        {"index": 0, "text": "first"}, {"index": True, "text": "bool"}, {"index": -1, "text": "neg"},
        {"index": 2, "text": 7}, "junk", {"index": 3, "text": "fourth"},
    ]})
    assert _manifest_chunks(manifest) == [(0, "first"), (3, "fourth")]
    assert _manifest_chunks("{not json") == [] and _manifest_chunks(None) == [] and _manifest_chunks("[]") == []


def test_pages_are_read_strictly() -> None:
    assert _pages("[3,4]") == (3, 4)
    assert _pages("[true]") is None and _pages("{") is None and _pages(None) is None


def test_an_unknown_job_loads_nothing() -> None:
    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def get(self, _model, _key):
            return None

    loader = SqlAlchemyJobTraceLoader(lambda: _Session())
    assert loader.load_job_trace(uuid4()) is None
    assert repr(loader) == "SqlAlchemyJobTraceLoader(include_text=True)"


# ---------------------------------------------------------------------------
# MariaDB: the real rows
# ---------------------------------------------------------------------------


def _run_facts(job_id: UUID, rewrite_id: UUID, answer_id: UUID, native_ref, source_revision: int):
    """The two model calls as the dispatcher's recorder captures them in process."""
    from scr.integrations.model_telemetry import (
        ModelInvocation, ModelInvocationFinish, PromptMessageSnapshot, ProviderUsage, RequestParametersSnapshot,
        model_run_fact,
    )
    from scr.stores.access.backend_client import StudentAccessContext

    access = StudentAccessContext(OWNER, "student", ())
    started = datetime(2026, 10, 12, 9, 0, 1, tzinfo=UTC)
    facts = []
    for offset, (run_id, kind, prompt) in enumerate(((rewrite_id, "query_rewrite", None), (answer_id, "answer", PROMPT))):
        invocation = ModelInvocation(
            run_id=run_id, chat_id=None, kind=kind, configured_model="rag-query-medmo", owner=access,
            provider="gateway", logical_request_id=str(job_id), native_ref=native_ref,
            native_source_revision=source_revision,
            prompt_version="raven-library-query-rewrite-v1" if kind == "query_rewrite" else "raven-native-library-answer-v5",
            prompt_messages=tuple(PromptMessageSnapshot(**item) for item in prompt) if prompt is not None else None,
            request_parameters=RequestParametersSnapshot(model="rag-query-medmo", max_tokens=512) if prompt is not None else None,
        )
        finish = ModelInvocationFinish(
            outcome="succeeded", latency_ms=1_800 if kind == "answer" else 300, returned_model="rag-query-medmo",
            raw_completion=RAW_COMPLETION if kind == "answer" else "iron deficiency anaemia causes children",
            finish_reason="stop", usage=ProviderUsage(
                input_tokens=2_400 if kind == "answer" else 90, output_tokens=180 if kind == "answer" else 12,
                total_tokens=2_580 if kind == "answer" else 102, usage_source="upstream_reported",
            ),
        )
        begin = started + timedelta(seconds=2 * offset)
        facts.append(model_run_fact(invocation, finish, started_at=begin, completed_at=begin + timedelta(seconds=1)))
    return tuple(facts)


def _seed(engine) -> dict[str, object]:
    from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceRepository
    from scr.DB.crud.raven_provenance import canonical_raven_provenance_key
    from scr.DB.models import MessageFeedback
    from scr.DB.models.rag_chat_job import RagChatJob
    from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
    from scr.DB.schemas.native_library import NativeAnswerDecision, NativeLibrarySelection
    from scr.DB.schemas.raven_provenance import RavenMessageRef
    from scr.stores.library.pipeline import deterministic_point_id
    from test.scr.DB.crud._native_rows import verified_source

    channel = f"thread-{uuid4().hex}"
    question = verified_source(owner=OWNER, channel=channel, message_id="trace-question", content=QUESTION, role="user")
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64, chapter_refs=("chapter:verified",))
    job_id, rewrite_id, answer_id = uuid4(), uuid4(), uuid4()
    resource_id, version_id = uuid4(), uuid4()
    collection = "student_materials"
    points = [deterministic_point_id(collection_name=collection, version_id=version_id, chunk_index=index) for index in (4, 9)]
    manifest = json.dumps({"format": "library-extraction-v3", "chunks": [
        {"index": index, "page": index, "pages": [index], "source_spans": [], "text": f"filler {index}"}
        for index in range(12) if index not in (4, 9)
    ] + [
        {"index": 4, "page": 4, "pages": [4], "source_spans": [], "text": CHUNK_TEXTS[0]},
        {"index": 9, "page": 9, "pages": [9], "source_spans": [], "text": CHUNK_TEXTS[1]},
    ]}, ensure_ascii=False)
    native_ref = RavenMessageRef(owner_user_id=OWNER, site="synthetic.test", channel_id=channel, message_id=question.message_id)
    accepted = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    with Session(engine) as session:
        session.add(RagLibraryResource(
            id=resource_id, scope="private", owner_user_id=OWNER, course_ref="course/" + "a" * 64, chapter_ref=None,
            title="Paediatric Haematology — Lecture 7", created_by_user_id=OWNER,
        ))
        session.flush()
        session.add(RagLibraryVersion(
            id=version_id, resource_id=resource_id, version_number=1, state="active", source_name="haematology-07.pdf",
            source_media_type="application/pdf", extraction_manifest=manifest, original_retention="private",
            created_by_user_id=OWNER,
        ))
        session.add(RagChatJob(
            id=job_id, job_key=uuid4().hex * 2, kind="answer", owner_user_id=OWNER, site="synthetic.test",
            channel_id=channel, question_message_id=question.message_id, source_revision=question.source_revision,
            question=QUESTION, question_digest=sha256(QUESTION.encode()).hexdigest(), state="generating", lease_fence=7,
            traceparent="00-fedcba9876543210fedcba9876543210-0123456789abcdef-01",
            rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest,
            rag_library_selection_version=1, accepted_at=accepted, first_pre_dispatch_at=accepted + timedelta(milliseconds=50),
        ))
        sources = tuple(
            SimpleNamespace(
                resource_id=resource_id, version_id=version_id, chunk_index=index, page=index, scope="private",
                owner_user_id=OWNER, score=score, point_id=point, collection_name=collection, reranker_score=rerank,
            )
            for index, point, score, rerank in ((4, points[0], 0.88, 2.5), (9, points[1], 0.71, -0.4))
        )
        NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
            job_id=job_id, lease_fence=7, question=question, generation_run_id=answer_id, sources=sources, cited_labels=("S1",),
        )
        job = session.get(RagChatJob, job_id)
        decision = NativeAnswerDecision(
            outcome="model", finish_reason="stop", citation_status="valid", valid_citation_count=1,
            unknown_citation_count=0, source_count=2, threshold_status="not_configured", post_processing_status="reranked",
            query_status="rewrite_used", fallback_status="none", prompt_version="raven-native-library-answer-v5",
            cited_sentence_count=1, answer_sentence_count=1,
        )
        job.state = "delivered"
        job.answer_content = ANSWER
        job.answer_content_digest = sha256(ANSWER.encode()).hexdigest()
        job.answer_decision_json = decision.canonical_json
        job.raven_reply_message_id = "trace-reply"
        job.completed_at = accepted + timedelta(seconds=6)
        session.add(MessageFeedback(
            raven_owner_user_id=OWNER, raven_site="synthetic.test", raven_channel_id=channel,
            raven_message_id="trace-reply", feedback="like",
            raven_provenance_key=canonical_raven_provenance_key(
                record_type="message_feedback", values=(OWNER, "synthetic.test", channel, "trace-reply"),
            ),
        ))
        session.commit()
    return {
        "job_id": job_id, "answer_id": answer_id, "rewrite_id": rewrite_id, "version_id": version_id,
        "run_facts": _run_facts(job_id, rewrite_id, answer_id, native_ref, question.source_revision),
    }


@pytest.mark.non_rag_mariadb
def test_the_loader_reads_every_recorded_fact_of_a_delivered_answer(migrated_native_schema) -> None:
    seeded = _seed(migrated_native_schema)
    loader = SqlAlchemyJobTraceLoader(sessionmaker(migrated_native_schema))
    record = loader.load_job_trace(seeded["job_id"])  # type: ignore[arg-type]
    assert record is not None
    assert record.state == "delivered" and record.question_text == QUESTION and record.answer_text == ANSWER
    assert record.answer_outcome == "model" and record.citation_status == "valid" and record.query_rewrite_status == "rewrite_used"
    assert record.valid_citation_count == 1 and record.source_count == 2
    # M8.2: no model run comes from the database any more.
    assert record.model_runs == ()
    assert [item.selected_rank for item in record.evidence] == [1, 2]
    assert [item.cited for item in record.evidence] == [True, False]
    assert [item.chunk_index for item in record.evidence] == [4, 9]
    assert [item.chunk_text for item in record.evidence] == list(CHUNK_TEXTS)
    assert {item.text_origin for item in record.evidence} == {"extraction_manifest"}
    assert {item.model_run_id for item in record.evidence} == {None}
    assert len({item.retrieval_request_id for item in record.evidence}) == 1
    assert record.evidence[0].reranker_score == 2.5 and record.evidence[0].vector_score == 0.88
    assert record.evidence[0].source_title == "Paediatric Haematology — Lecture 7"
    assert record.evidence[0].source_name == "haematology-07.pdf"
    assert record.evidence[0].pages == (4,)
    assert record.feedback is not None and record.feedback.feedback == "like"


@pytest.mark.non_rag_mariadb
def test_identifiers_only_loads_no_text_at_all(migrated_native_schema) -> None:
    seeded = _seed(migrated_native_schema)
    record = SqlAlchemyJobTraceLoader(sessionmaker(migrated_native_schema), include_text=False).load_job_trace(seeded["job_id"])  # type: ignore[arg-type]
    assert record is not None
    assert record.question_text is None and record.answer_text is None
    assert record.model_runs == ()
    assert all(item.chunk_text is None and item.source_title is None for item in record.evidence)
    # The numbers still load: identifiers_only keeps scores, rank and the cited flag.
    assert [item.reranker_score for item in record.evidence] == [2.5, -0.4]
    assert [item.cited for item in record.evidence] == [True, False]
    # Tracing coverage (2026-11-01): the upload link and the point survive
    # without any text, and the channel comes from the stored channel id.
    assert all(item.resource_id is not None and item.version_id == seeded["version_id"] for item in record.evidence)
    assert all(isinstance(item.point_id, UUID) for item in record.evidence)
    assert record.request_channel == "raven"


@pytest.mark.non_rag_mariadb
def test_a_delivered_answer_reaches_a_fake_langsmith_client_as_one_full_run_tree(migrated_native_schema) -> None:
    """Database -> loader -> in-process stage facts -> redaction -> LangSmith runs (fake client)."""

    seeded = _seed(migrated_native_schema)
    job_id: UUID = seeded["job_id"]  # type: ignore[assignment]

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
    sink = BoundedJobTraceSink(
        loader=SqlAlchemyJobTraceLoader(sessionmaker(migrated_native_schema)), exporter=exporter,
        redactor=TraceRedactor(mode=FULL, pseudonym_key=b"k" * 32), capacity=4, max_age_seconds=60.0,
    )
    sink.record_retrieval_query(job_id, search_query="iron deficiency anaemia causes children", query_rewrite_status="rewrite_used")
    # The two model calls arrive in process, as the dispatcher's recorder files them.
    for fact in seeded["run_facts"]:  # type: ignore[union-attr]
        sink.record_model_run(str(job_id), fact)
    for stage, duration in (("query_embedding", 120), ("qdrant_query", 40), ("rerank", 300), ("library_retrieval", 600)):
        sink.observe_safe_event({"event": "stage_end", "stage": stage, "job_id": str(job_id), "duration_ms": duration})
    sink.observe_safe_event({"event": "stage_end", "stage": "job_delivery", "job_phase": "delivery_callback", "job_id": str(job_id), "duration_ms": 90})
    assert sink.submit_job_completed(job_id) is True
    assert asyncio.run(sink.drain_once()) == 1 and sink.counters.exported == 1

    by_name = {run["name"]: run for run in client.runs}
    assert {"rag_answer_job", "queue_wait", "retrieval", "embedding", "qdrant_search", "rerank", "query_rewrite",
            "prompt_build", "generation", "delivery", "feedback"} <= set(by_name)
    root = by_name["rag_answer_job"]
    assert root["inputs"] == {"question": QUESTION} and root["outputs"]["final_answer"] == ANSWER
    retrieval = by_name["retrieval"]
    assert retrieval["inputs"] == {"query": "iron deficiency anaemia causes children"}
    documents = retrieval["outputs"]["documents"]
    assert [document["page_content"] for document in documents] == list(CHUNK_TEXTS)
    assert [document["metadata"]["cited"] for document in documents] == [True, False]
    assert documents[0]["metadata"]["source_title"] == "Paediatric Haematology — Lecture 7"
    assert by_name["query_rewrite"]["outputs"]["rewritten_query"] == "iron deficiency anaemia causes children"
    generation = by_name["generation"]
    assert generation["inputs"]["messages"] == PROMPT
    assert generation["outputs"]["choices"][0]["message"]["content"] == RAW_COMPLETION
    assert generation["outputs"]["usage_metadata"] == {"input_tokens": 2_400, "output_tokens": 180, "total_tokens": 2_580}
    # M8.2: the request parameters captured in process reach LangSmith too.
    assert generation["extra"]["metadata"]["ls_max_tokens"] == 512
    assert OWNER not in repr(client.runs), "the student's identity leaves only as a pseudonym"


@pytest.mark.non_rag_mariadb
def test_the_loader_writes_nothing(migrated_native_schema) -> None:
    from sqlalchemy import event

    seeded = _seed(migrated_native_schema)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement.lstrip().split(None, 1)[0].upper())

    event.listen(migrated_native_schema, "before_cursor_execute", record)
    try:
        SqlAlchemyJobTraceLoader(sessionmaker(migrated_native_schema)).load_job_trace(seeded["job_id"])  # type: ignore[arg-type]
    finally:
        event.remove(migrated_native_schema, "before_cursor_execute", record)
    assert statements and set(statements) <= {"SELECT"}, statements


def test_identifiers_only_mode_is_the_loaders_include_text_false() -> None:
    """The dispatcher passes ``include_text`` from the trace mode (static check)."""

    import inspect

    import scr.integrations.raven_job_service as jobs

    source = inspect.getsource(jobs.run_native_dispatcher_from_environment)
    assert "include_text=trace_settings.mode == TRACE_FULL_TEXT_MODE" in source
    assert IDENTIFIERS_ONLY != FULL


def test_in_process_trace_keeps_provider_completion_distinct_from_delivered_answer() -> None:
    """Exercise the same model facts/export contract without a database or network."""
    from scr.DB.schemas.raven_provenance import RavenMessageRef
    from scr.trace_langsmith import build_verification_receipt

    job_id, rewrite_id, answer_id = uuid4(), uuid4(), uuid4()
    accepted = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    record = JobTraceRecord(
        job_id=job_id, kind="answer", state="delivered", owner_user_id=OWNER,
        site="synthetic.test", channel_id="trace-channel", question_message_id="trace-question",
        source_revision=1, question_text=QUESTION, answer_text=ANSWER,
        accepted_at=accepted, completed_at=accepted + timedelta(seconds=6), answer_outcome="model",
    )
    native_ref = RavenMessageRef(
        owner_user_id=OWNER, site=record.site, channel_id=record.channel_id,
        message_id=record.question_message_id,
    )

    class Loader:
        def load_job_trace(self, requested_id):
            assert requested_id == job_id
            return record

    class FakeClient:
        def __init__(self):
            self.runs = []

        def create_run(self, **kwargs):
            self.runs.append(kwargs)

    client = FakeClient()
    sink = BoundedJobTraceSink(
        loader=Loader(),
        exporter=LangSmithTraceExporter(
            LangSmithSettings(endpoint="https://api.smith.langchain.com", api_key="sentinel" * 4),
            client_factory=lambda _settings: client,
        ),
        redactor=TraceRedactor(mode=FULL, pseudonym_key=b"k" * 32), capacity=4, max_age_seconds=60.0,
    )
    for fact in _run_facts(job_id, rewrite_id, answer_id, native_ref, record.source_revision):
        sink.record_model_run(str(job_id), fact)
    assert sink.submit_job_completed(job_id) is True
    assert asyncio.run(sink.drain_once()) == 1 and sink.counters.exported == 1
    by_name = {run["name"]: run for run in client.runs}
    root, generation = by_name["rag_answer_job"], by_name["generation"]
    assert root["inputs"] == {"question": QUESTION}
    assert root["outputs"]["final_answer"] == ANSWER
    assert generation["inputs"]["messages"] == PROMPT
    assert generation["outputs"]["choices"][0]["message"]["content"] == RAW_COMPLETION
    assert RAW_COMPLETION != ANSWER
    assert OWNER not in repr(client.runs)
    # This fixture has no claim/start/bind lifecycle or captured context. Exported
    # text alone must not manufacture verification completeness.
    receipt = build_verification_receipt(client.runs, mode=FULL)
    assert receipt["completeness"]["complete"] is False
    assert "lifecycle_incomplete" in receipt["completeness"]["reasons"]
