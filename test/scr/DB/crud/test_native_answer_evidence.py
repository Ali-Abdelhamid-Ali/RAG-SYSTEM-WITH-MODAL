"""Native answer retrieval provenance and citations against disposable MariaDB.

``crud/native_answer_evidence.py`` (``answering``) holds these since
2026-10-11 (ق-ل); the tests moved here unchanged from
``test_native_analytics.py``.
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceRepository

from ._native_rows import verified_source


def test_reply_citation_state_retries_only_a_selected_answer_before_delivery_receipt() -> None:
    """The bridge may retry a receipt race, never an unselected/terminal reply."""
    from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceRepository
    from scr.DB.schemas.raven_provenance import RavenMessageRef

    reference = RavenMessageRef(
        owner_user_id="synthetic.student@example.invalid", site="synthetic.test",
        channel_id="thread-reply-state", message_id="answer-message",
    )

    class _Session:
        def __init__(self, job) -> None:
            self.job = job

        def scalar(self, _statement):
            return self.job

    pending = SimpleNamespace(rag_library_selection_json="{}", state="delivering")
    available = SimpleNamespace(rag_library_selection_json="{}", state="delivered")
    absent_library = SimpleNamespace(rag_library_selection_json=None, state="delivered")

    assert NativeAnswerEvidenceRepository(_Session(pending)).native_library_citation_state_for_reply(answer=reference) == "pending"
    assert NativeAnswerEvidenceRepository(_Session(available)).native_library_citation_state_for_reply(answer=reference) == "available"
    assert NativeAnswerEvidenceRepository(_Session(absent_library)).native_library_citation_state_for_reply(answer=reference) == "none"
    assert NativeAnswerEvidenceRepository(_Session(None)).native_library_citation_state_for_reply(answer=reference) == "none"


@pytest.mark.non_rag_mariadb
def test_native_library_retrieval_readback_preserves_per_hit_qdrant_provenance(migrated_native_schema) -> None:
    """A native answer records each actual vector point and collection, never a synthetic chunk ID."""
    from hashlib import sha256
    from types import SimpleNamespace

    from scr.DB.crud.model_runs import ModelRunRepository
    from scr.DB.models import RetrievalResult
    from scr.DB.models.rag_chat_job import RagChatJob
    from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.DB.schemas.raven_provenance import RavenMessageRef
    from scr.stores.access.backend_client import StudentAccessContext

    owner = "synthetic.student@example.invalid"
    access = StudentAccessContext(owner, "student", ())
    channel = f"thread-{uuid4().hex}"
    question = verified_source(
        owner=owner, channel=channel, message_id="library-question", content="synthetic library question", role="user"
    )
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64, chapter_refs=("chapter:verified",))
    job_id, run_id = uuid4(), uuid4()
    public_resource, public_version, public_point = uuid4(), uuid4(), uuid4()
    private_resource, private_version, private_point = uuid4(), uuid4(), uuid4()
    native_ref = RavenMessageRef(
        owner_user_id=owner, site="synthetic.test", channel_id=channel, message_id=question.message_id
    )
    with Session(migrated_native_schema) as session:
        session.add(RagChatJob(
            id=job_id, job_key=uuid4().hex * 2, kind="answer", owner_user_id=owner,
            site="synthetic.test", channel_id=channel, question_message_id=question.message_id,
            source_revision=question.source_revision, question=question.content,
            question_digest=sha256(question.content.encode()).hexdigest(), state="generating", lease_fence=7,
            rag_library_selection_json=selection.canonical_json,
            rag_library_selection_digest=selection.digest, rag_library_selection_version=1,
        ))
        analytics = ModelRunRepository(session)
        analytics.start_model_run(owner=access, payload=ModelRunStart(
            run_id=run_id, native_ref=native_ref, native_source_revision=question.source_revision,
            invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
            logical_request_id=str(job_id),
        ))
        analytics.finish_model_run(
            owner=access, run_id=run_id, native_ref=native_ref, native_source_revision=question.source_revision,
            payload=ModelRunFinish(outcome="succeeded", latency_ms=1),
        )
        sources = (
            SimpleNamespace(
                resource_id=public_resource, version_id=public_version, chunk_index=3, page=4,
                scope="public", owner_user_id=None, score=0.91, point_id=public_point,
                collection_name="university_materials", reranker_score=0.83,
            ),
            SimpleNamespace(
                resource_id=private_resource, version_id=private_version, chunk_index=8, page=None,
                scope="private", owner_user_id=owner, score=0.72, point_id=private_point,
                collection_name="student_materials", reranker_score=None,
            ),
        )
        rows = NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
            job_id=job_id, lease_fence=7, question=question, model_run_id=run_id, sources=sources,
        )
        assert len(rows) == 2
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = list(session.query(RetrievalResult).filter(RetrievalResult.model_run_id == run_id).order_by(RetrievalResult.selected_rank))
        assert [
            (
                row.provider, row.collection_name, row.chunk_id, row.document_id,
                row.rag_library_page, row.rag_library_scope, row.vector_score,
                row.sparse_score, row.fused_rank_score, row.score_basis,
                row.collection_policy_version, row.reranker_score,
            )
            for row in stored
        ] == [
            (
                "qdrant", "university_materials", str(public_point), str(public_resource),
                4, "public", 0.91, None, None, "raw_dense_cosine", "qdrant-v1", 0.83,
            ),
            (
                "qdrant", "student_materials", str(private_point), str(private_resource),
                None, "private", 0.72, None, None, "raw_dense_cosine", "qdrant-v1", None,
            ),
        ]


def test_native_library_hybrid_score_provenance_keeps_sparse_and_rrf_distinct() -> None:
    """Sparse-only RRF evidence never becomes an invented dense score."""
    from types import SimpleNamespace

    from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceConflict, NativeAnswerEvidenceRepository

    sparse_only = SimpleNamespace(
        score=None,
        sparse_score=8.5,
        fused_rank_score=0.75,
        score_basis="rrf-v1",
        collection_policy_version="hybrid-v1",
    )
    provenance = NativeAnswerEvidenceRepository._native_library_score_provenance(
        source=sparse_only, scope="private",
    )
    assert provenance.collection_name == "student_materials_hybrid_v1"
    assert provenance.vector_score is None
    assert provenance.sparse_score == 8.5
    assert provenance.fused_rank_score == 0.75
    assert provenance.score_basis == "rrf-v1"
    assert provenance.collection_policy_version == "hybrid-v1"

    with pytest.raises(NativeAnswerEvidenceConflict, match="hybrid library score provenance"):
        NativeAnswerEvidenceRepository._native_library_score_provenance(
            source=SimpleNamespace(
                score=None, sparse_score=None, fused_rank_score=0.75,
                score_basis="rrf-v1", collection_policy_version="hybrid-v1",
            ),
            scope="public",
        )

    with pytest.raises(NativeAnswerEvidenceConflict, match="dense library score provenance"):
        NativeAnswerEvidenceRepository._native_library_score_provenance(
            source=SimpleNamespace(
                score=0.4, sparse_score=None, fused_rank_score=0.75,
                score_basis="raw_dense_cosine", collection_policy_version="qdrant-v1",
            ),
            scope="public",
        )

    with pytest.raises(NativeAnswerEvidenceConflict, match="hybrid library score provenance"):
        NativeAnswerEvidenceRepository._native_library_score_provenance(
            source=SimpleNamespace(
                score=None, sparse_score=-0.1, fused_rank_score=1.1,
                score_basis="rrf-v1", collection_policy_version="hybrid-v1",
            ),
            scope="private",
        )


@pytest.mark.non_rag_mariadb
def test_native_library_hybrid_retrieval_readback_preserves_nullable_dense_and_rrf_provenance(migrated_native_schema) -> None:
    """A sparse-only hybrid hit remains sparse-only after a real SQL round trip."""
    from hashlib import sha256
    from types import SimpleNamespace

    from scr.DB.crud.model_runs import ModelRunRepository
    from scr.DB.models import RetrievalResult
    from scr.DB.models.rag_chat_job import RagChatJob
    from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.DB.schemas.raven_provenance import RavenMessageRef
    from scr.stores.access.backend_client import StudentAccessContext

    owner = f"synthetic.hybrid.{uuid4().hex}@example.invalid"
    access = StudentAccessContext(owner, "student", ())
    channel = f"thread-{uuid4().hex}"
    question = verified_source(
        owner=owner, channel=channel, message_id="hybrid-question", content="synthetic hybrid question", role="user"
    )
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "b" * 64, chapter_refs=("chapter:verified",))
    job_id, run_id = uuid4(), uuid4()
    resource_id, version_id, point_id = uuid4(), uuid4(), uuid4()
    native_ref = RavenMessageRef(owner_user_id=owner, site="synthetic.test", channel_id=channel, message_id=question.message_id)
    with Session(migrated_native_schema) as session:
        # ``rag_chat_jobs.owner_user_id`` intentionally has the real external
        # user foreign key.  Seed and remove only this test's fresh marker.
        session.execute(text("INSERT INTO tabUser (name) VALUES (:name)"), {"name": owner})
        session.add(RagChatJob(
            id=job_id, job_key=uuid4().hex * 2, kind="answer", owner_user_id=owner,
            site="synthetic.test", channel_id=channel, question_message_id=question.message_id,
            source_revision=question.source_revision, question=question.content,
            question_digest=sha256(question.content.encode()).hexdigest(), state="generating", lease_fence=9,
            rag_library_selection_json=selection.canonical_json,
            rag_library_selection_digest=selection.digest, rag_library_selection_version=1,
        ))
        analytics = ModelRunRepository(session)
        analytics.start_model_run(owner=access, payload=ModelRunStart(
            run_id=run_id, native_ref=native_ref, native_source_revision=question.source_revision,
            invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
            logical_request_id=str(job_id),
        ))
        analytics.finish_model_run(
            owner=access, run_id=run_id, native_ref=native_ref, native_source_revision=question.source_revision,
            payload=ModelRunFinish(outcome="succeeded", latency_ms=1),
        )
        row = NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
            job_id=job_id, lease_fence=9, question=question, model_run_id=run_id,
            sources=(SimpleNamespace(
                resource_id=resource_id, version_id=version_id, chunk_index=2, page=3,
                scope="private", owner_user_id=owner, score=None, sparse_score=4.25,
                fused_rank_score=0.5, score_basis="rrf-v1", collection_policy_version="hybrid-v1",
                point_id=point_id, collection_name="student_materials_hybrid_v1", reranker_score=None,
            ),),
        )[0]
        row_id = row.id
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(RetrievalResult, row_id)
    try:
        assert stored is not None
        assert (
            stored.collection_name, stored.vector_score, stored.sparse_score,
            stored.fused_rank_score, stored.score_basis, stored.collection_policy_version,
        ) == (
            "student_materials_hybrid_v1", None, 4.25, 0.5, "rrf-v1", "hybrid-v1",
        )
    finally:
        with Session(migrated_native_schema) as cleanup:
            cleanup.execute(text("DELETE FROM tabUser WHERE name = :name"), {"name": owner})
            cleanup.commit()


@pytest.mark.non_rag_mariadb
def test_native_library_cross_page_provenance_round_trips_replays_and_rejects_changed_spans(
    migrated_native_schema,
) -> None:
    """The real SQL row keeps immutable cross-page offsets through replay."""
    from hashlib import sha256

    from scr.DB.crud.model_runs import ModelRunRepository
    from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceConflict
    from scr.DB.models import RetrievalResult
    from scr.DB.models.rag_chat_job import RagChatJob
    from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.DB.schemas.raven_provenance import RavenMessageRef
    from scr.stores.access.backend_client import StudentAccessContext

    owner = f"synthetic.spans.{uuid4().hex}@example.invalid"
    access = StudentAccessContext(owner, "student", ())
    channel = f"thread-{uuid4().hex}"
    question = verified_source(
        owner=owner, channel=channel, message_id="span-question", content="synthetic span question", role="user",
    )
    job_id, run_id, resource_id, version_id, point_id = (uuid4() for _ in range(5))
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64, chapter_refs=("chapter:spans",))
    native_ref = RavenMessageRef(
        owner_user_id=owner, site="synthetic.test", channel_id=channel, message_id=question.message_id,
    )
    source = SimpleNamespace(
        resource_id=resource_id, version_id=version_id, chunk_index=2, page=None, pages=(3, 4),
        source_spans=({"page": 3, "start": 0, "end": 5}, {"page": 4, "start": 7, "end": 12}),
        scope="private", owner_user_id=owner, score=0.75, point_id=point_id,
        collection_name="student_materials", reranker_score=None,
    )
    with Session(migrated_native_schema) as session:
        session.execute(text("INSERT INTO tabUser (name) VALUES (:name)"), {"name": owner})
        session.add(RagChatJob(
            id=job_id, job_key=uuid4().hex * 2, kind="answer", owner_user_id=owner,
            site="synthetic.test", channel_id=channel, question_message_id=question.message_id,
            source_revision=question.source_revision, question=question.content,
            question_digest=sha256(question.content.encode()).hexdigest(), state="generating", lease_fence=9,
            rag_library_selection_json=selection.canonical_json,
            rag_library_selection_digest=selection.digest, rag_library_selection_version=1,
        ))
        analytics = ModelRunRepository(session)
        analytics.start_model_run(owner=access, payload=ModelRunStart(
            run_id=run_id, native_ref=native_ref, native_source_revision=question.source_revision,
            invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
            logical_request_id=str(job_id),
        ))
        analytics.finish_model_run(
            owner=access, run_id=run_id, native_ref=native_ref, native_source_revision=question.source_revision,
            payload=ModelRunFinish(outcome="succeeded", latency_ms=1),
        )
        stored = NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
            job_id=job_id, lease_fence=9, question=question, model_run_id=run_id, sources=(source,),
        )[0]
        result_id = stored.id
        session.commit()

    with Session(migrated_native_schema) as session:
        replayed = NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
            job_id=job_id, lease_fence=9, question=question, model_run_id=run_id, sources=(source,),
        )
        assert replayed[0].id == result_id
        conflicting = SimpleNamespace(**{**source.__dict__, "source_spans": (
            {"page": 3, "start": 0, "end": 6}, {"page": 4, "start": 7, "end": 12},
        )})
        with pytest.raises(NativeAnswerEvidenceConflict, match="immutable provenance"):
            NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
                job_id=job_id, lease_fence=9, question=question, model_run_id=run_id, sources=(conflicting,),
            )
        session.rollback()

    try:
        with Session(migrated_native_schema) as session:
            stored = session.get(RetrievalResult, result_id)
            assert stored is not None
            assert (stored.rag_library_page, stored.rag_library_pages_json, stored.rag_library_source_spans_json) == (
                None, "[3,4]", '[{"end":5,"page":3,"start":0},{"end":12,"page":4,"start":7}]',
            )
    finally:
        with Session(migrated_native_schema) as cleanup:
            cleanup.execute(text("DELETE FROM tabUser WHERE name = :name"), {"name": owner})
            cleanup.commit()
