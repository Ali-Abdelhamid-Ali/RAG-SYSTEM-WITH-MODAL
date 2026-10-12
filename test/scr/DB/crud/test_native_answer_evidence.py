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
            cited_labels=("S1", "S2"),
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
                row.collection_policy_version, row.reranker_score, row.cited,
            )
            for row in stored
        ] == [
            (
                "qdrant", "university_materials", str(public_point), str(public_resource),
                4, "public", 0.91, None, None, "raw_dense_cosine", "qdrant-v1", 0.83, True,
            ),
            (
                "qdrant", "student_materials", str(private_point), str(private_resource),
                None, "private", 0.72, None, None, "raw_dense_cosine", "qdrant-v1", None, True,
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
            cited_labels=("S1",),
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
            cited_labels=("S1",),
        )[0]
        result_id = stored.id
        session.commit()

    with Session(migrated_native_schema) as session:
        replayed = NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
            job_id=job_id, lease_fence=9, question=question, model_run_id=run_id, sources=(source,),
            cited_labels=("S1",),
        )
        assert replayed[0].id == result_id
        conflicting = SimpleNamespace(**{**source.__dict__, "source_spans": (
            {"page": 3, "start": 0, "end": 6}, {"page": 4, "start": 7, "end": 12},
        )})
        with pytest.raises(NativeAnswerEvidenceConflict, match="immutable provenance"):
            NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
                job_id=job_id, lease_fence=9, question=question, model_run_id=run_id, sources=(conflicting,),
                cited_labels=("S1",),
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


# ---------------------------------------------------------------------------
# M5.8: the displayed citations are exactly the candidates the answer cited.
# ---------------------------------------------------------------------------


class _UntouchableSession:
    """Fails on any use, proving label validation runs before any read or write."""

    def __getattr__(self, name):
        raise AssertionError(f"the session was used ({name}) before cited labels were validated")


def _labelled_source(rank: int, *, label: str | None = None):
    return SimpleNamespace(
        label=label if label is not None else f"S{rank}",
        resource_id=uuid4(), version_id=uuid4(), chunk_index=rank, page=rank,
        scope="public", owner_user_id=None, score=0.5, point_id=uuid4(),
        collection_name="university_materials", reranker_score=None,
    )


def _record_without_a_session(*, sources, cited_labels):
    question = verified_source(
        owner="synthetic.student@example.invalid", channel="thread-validation",
        message_id="validation-question", content="synthetic question", role="user",
    )
    return NativeAnswerEvidenceRepository(_UntouchableSession()).record_native_library_retrieval_results(
        job_id=uuid4(), lease_fence=1, question=question, model_run_id=uuid4(),
        sources=sources, cited_labels=cited_labels,
    )


@pytest.mark.parametrize(
    ("cited_labels", "message"),
    [
        (("S9",), "were not sent to the model"),
        (("S4",), "were not sent to the model"),
        (("S1", "S1"), "cited labels are invalid"),
        (("x",), "cited labels are invalid"),
        (("S01",), "cited labels are invalid"),
        (("S0",), "cited labels are invalid"),
        (("s1",), "cited labels are invalid"),
        ((" S1",), "cited labels are invalid"),
        ((1,), "cited labels are invalid"),
        ("S1", "cited labels are invalid"),
    ],
    ids=["unsent", "one-past-the-end", "duplicate", "not-a-label", "leading-zero", "zero", "lower-case",
         "padded", "not-a-string", "bare-string"],
)
def test_cited_labels_are_a_duplicate_free_subset_of_the_sent_labels(cited_labels, message) -> None:
    from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceConflict

    sources = tuple(_labelled_source(rank) for rank in (1, 2, 3))
    with pytest.raises(NativeAnswerEvidenceConflict, match=message):
        _record_without_a_session(sources=sources, cited_labels=cited_labels)


def test_a_source_label_must_equal_its_rank_label() -> None:
    """The label the model saw must be the label that will be displayed."""
    from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceConflict

    sources = (_labelled_source(1, label="S5"), _labelled_source(2))
    with pytest.raises(NativeAnswerEvidenceConflict, match="does not match its rank"):
        _record_without_a_session(sources=sources, cited_labels=("S2",))


def test_cited_labels_are_required_with_no_default() -> None:
    question = verified_source(
        owner="synthetic.student@example.invalid", channel="thread-required",
        message_id="required-question", content="synthetic question", role="user",
    )
    with pytest.raises(TypeError, match="cited_labels"):
        NativeAnswerEvidenceRepository(_UntouchableSession()).record_native_library_retrieval_results(  # type: ignore[call-arg]
            job_id=uuid4(), lease_fence=1, question=question, model_run_id=uuid4(),
            sources=(_labelled_source(1),),
        )


def _seed_cited_answer(session, *, owner: str, sources_count: int, lease_fence: int = 5):
    """Seed a generating library job, its succeeded run and ``sources_count`` resources."""
    from hashlib import sha256

    from scr.DB.crud.model_runs import ModelRunRepository
    from scr.DB.models.rag_chat_job import RagChatJob
    from scr.DB.models.rag_library import RagLibraryResource
    from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.DB.schemas.raven_provenance import RavenMessageRef
    from scr.stores.access.backend_client import StudentAccessContext

    access = StudentAccessContext(owner, "student", ())
    channel = f"thread-{uuid4().hex}"
    question = verified_source(
        owner=owner, channel=channel, message_id=f"cited-question-{uuid4().hex[:8]}",
        content="synthetic cited question", role="user",
    )
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "c" * 64, chapter_refs=("chapter:cited",))
    job_id, run_id = uuid4(), uuid4()
    native_ref = RavenMessageRef(owner_user_id=owner, site="synthetic.test", channel_id=channel, message_id=question.message_id)
    session.add(RagChatJob(
        id=job_id, job_key=uuid4().hex * 2, kind="answer", owner_user_id=owner,
        site="synthetic.test", channel_id=channel, question_message_id=question.message_id,
        source_revision=question.source_revision, question=question.content,
        question_digest=sha256(question.content.encode()).hexdigest(), state="generating", lease_fence=lease_fence,
        rag_library_selection_json=selection.canonical_json,
        rag_library_selection_digest=selection.digest, rag_library_selection_version=1,
    ))
    runs = ModelRunRepository(session)
    runs.start_model_run(owner=access, payload=ModelRunStart(
        run_id=run_id, native_ref=native_ref, native_source_revision=question.source_revision,
        invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
        logical_request_id=str(job_id),
    ))
    runs.finish_model_run(
        owner=access, run_id=run_id, native_ref=native_ref, native_source_revision=question.source_revision,
        payload=ModelRunFinish(outcome="succeeded", latency_ms=1),
    )
    sources = []
    for rank in range(1, sources_count + 1):
        resource_id = uuid4()
        session.add(RagLibraryResource(
            id=resource_id, scope="public", owner_user_id=None, course_ref="course/cited",
            title=f"Synthetic cited source {rank}", publication_state="published",
            created_by_user_id="synthetic.reviewer@example.invalid",
        ))
        sources.append(SimpleNamespace(
            label=f"S{rank}", resource_id=resource_id, version_id=uuid4(), chunk_index=rank, page=rank,
            scope="public", owner_user_id=None, score=0.9 - rank / 100, point_id=uuid4(),
            collection_name="university_materials", reranker_score=None,
        ))
    session.flush()
    return SimpleNamespace(
        job_id=job_id, run_id=run_id, question=question, channel=channel,
        lease_fence=lease_fence, sources=tuple(sources),
    )


def _deliver(session, seeded, *, reply_id: str) -> None:
    from datetime import UTC, datetime
    from hashlib import sha256

    from scr.DB.models.rag_chat_job import RagChatJob

    job = session.get(RagChatJob, seeded.job_id)
    answer = "synthetic delivered answer"
    job.state = "delivered"
    job.raven_reply_message_id = reply_id
    job.answer_content = answer
    job.answer_content_digest = sha256(answer.encode()).hexdigest()
    job.completed_at = datetime.now(UTC)


def _reply_ref(seeded, owner: str, reply_id: str):
    from scr.DB.schemas.raven_provenance import RavenMessageRef

    return RavenMessageRef(owner_user_id=owner, site="synthetic.test", channel_id=seeded.channel, message_id=reply_id)


@pytest.mark.non_rag_mariadb
def test_only_the_cited_candidate_is_read_back_and_the_rest_stay_for_audit(migrated_native_schema) -> None:
    """Three candidates sent, ``S2`` cited: ``S2`` alone is displayed, never renumbered."""
    from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceConflict
    from scr.DB.models import RetrievalResult

    owner = "synthetic.student@example.invalid"
    reply_id = f"cited-reply-{uuid4().hex[:8]}"
    with Session(migrated_native_schema) as session:
        seeded = _seed_cited_answer(session, owner=owner, sources_count=3)
        rows = NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
            job_id=seeded.job_id, lease_fence=seeded.lease_fence, question=seeded.question,
            model_run_id=seeded.run_id, sources=seeded.sources, cited_labels=("S2",),
        )
        assert [(row.selected_rank, row.cited) for row in rows] == [(1, False), (2, True), (3, False)]
        row_ids = [row.id for row in rows]
        session.commit()

    # Replaying the same citation is idempotent; a replay that cites another
    # label conflicts with the immutable provenance and writes nothing.
    with Session(migrated_native_schema) as session:
        replayed = NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
            job_id=seeded.job_id, lease_fence=seeded.lease_fence, question=seeded.question,
            model_run_id=seeded.run_id, sources=seeded.sources, cited_labels=("S2",),
        )
        assert [row.id for row in replayed] == row_ids
        with pytest.raises(NativeAnswerEvidenceConflict, match="immutable provenance"):
            NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
                job_id=seeded.job_id, lease_fence=seeded.lease_fence, question=seeded.question,
                model_run_id=seeded.run_id, sources=seeded.sources, cited_labels=("S1",),
            )
        session.rollback()

    with Session(migrated_native_schema) as session:
        _deliver(session, seeded, reply_id=reply_id)
        session.commit()

    with Session(migrated_native_schema) as session:
        repository = NativeAnswerEvidenceRepository(session)
        by_question = repository.list_delivered_native_library_citations(question=seeded.question)
        by_reply = repository.list_delivered_native_library_citations_for_reply(
            answer=_reply_ref(seeded, owner, reply_id),
        )
        stored = session.query(RetrievalResult).filter(RetrievalResult.model_run_id == seeded.run_id).all()

    for citations in (by_question, by_reply):
        assert [(citation.label, citation.rank, citation.title) for citation in citations] == [
            ("S2", 2, "Synthetic cited source 2"),
        ]
    assert sorted((row.selected_rank, row.cited) for row in stored) == [(1, False), (2, True), (3, False)]


@pytest.mark.non_rag_mariadb
def test_an_answer_that_cites_nothing_displays_no_citation(migrated_native_schema) -> None:
    from scr.DB.models import RetrievalResult

    owner = "synthetic.student@example.invalid"
    reply_id = f"uncited-reply-{uuid4().hex[:8]}"
    with Session(migrated_native_schema) as session:
        seeded = _seed_cited_answer(session, owner=owner, sources_count=2)
        NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
            job_id=seeded.job_id, lease_fence=seeded.lease_fence, question=seeded.question,
            model_run_id=seeded.run_id, sources=seeded.sources, cited_labels=(),
        )
        _deliver(session, seeded, reply_id=reply_id)
        session.commit()

    with Session(migrated_native_schema) as session:
        repository = NativeAnswerEvidenceRepository(session)
        assert repository.list_delivered_native_library_citations(question=seeded.question) == ()
        assert repository.list_delivered_native_library_citations_for_reply(
            answer=_reply_ref(seeded, owner, reply_id),
        ) == ()
        assert repository.native_library_citation_state_for_reply(
            answer=_reply_ref(seeded, owner, reply_id),
        ) == "available"
        stored = session.query(RetrievalResult).filter(RetrievalResult.model_run_id == seeded.run_id).all()
    assert sorted((row.selected_rank, row.cited) for row in stored) == [(1, False), (2, False)]


@pytest.mark.non_rag_mariadb
def test_invalid_cited_labels_write_no_row(migrated_native_schema) -> None:
    from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceConflict
    from scr.DB.models import RetrievalResult

    owner = "synthetic.student@example.invalid"
    with Session(migrated_native_schema) as session:
        seeded = _seed_cited_answer(session, owner=owner, sources_count=2)
        session.commit()

    for cited_labels in (("S9",), ("S1", "S1"), ("x",)):
        with Session(migrated_native_schema) as session:
            with pytest.raises(NativeAnswerEvidenceConflict):
                NativeAnswerEvidenceRepository(session).record_native_library_retrieval_results(
                    job_id=seeded.job_id, lease_fence=seeded.lease_fence, question=seeded.question,
                    model_run_id=seeded.run_id, sources=seeded.sources, cited_labels=cited_labels,
                )
            session.commit()
    with Session(migrated_native_schema) as session:
        assert session.query(RetrievalResult).filter(RetrievalResult.model_run_id == seeded.run_id).count() == 0
