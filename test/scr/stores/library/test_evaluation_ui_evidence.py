"""Read-only durable evidence import tests for reserved UI evaluation cases."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from uuid import UUID
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from scr.DB.crud.raven_provenance import canonical_raven_provenance_key
from scr.DB.models.model_run import ModelRun
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.schemas.native_library import NativeLibrarySelection
from scr.integrations.raven_multimodal import NativeImageAttachmentReference
from scr.stores.library.evaluation import (
    EvaluationCase,
    EvaluationContractError,
    FrozenProvenanceContract,
    record_verified_ui_evaluation_evidence,
    reserve_ui_evaluation_case,
)
from scr.stores.library.evaluation_ui_evidence import (
    FrozenMediaAsset,
    UiEvaluationEvidenceRequest,
    read_verified_ui_evaluation_evidence,
)
from scr.stores.library.pipeline import deterministic_point_id
from scr.stores.library.retrieval_context import SOURCE_GROUNDED_PROMPT_VERSION


_JOB = UUID("11111111-1111-1111-1111-111111111111")
_RUN = UUID("22222222-2222-2222-2222-222222222222")
_RESOURCE = UUID("33333333-3333-3333-3333-333333333333")
_VERSION = UUID("44444444-4444-4444-4444-444444444444")
_RESULT = UUID("55555555-5555-5555-5555-555555555555")


def _provenance() -> FrozenProvenanceContract:
    return FrozenProvenanceContract("chunks-v1", "a" * 64, "sources-v1", "b" * 64)


def _selection(session: Session) -> NativeLibrarySelection:
    job = session.get(RagChatJob, _JOB)
    assert job is not None
    return NativeLibrarySelection.from_canonical_json(job.rag_library_selection_json or "")


def _reader_kwargs(session: Session) -> dict:
    selection = _selection(session)
    return {
        "expected_selection": selection,
        "expected_private_versions": {_RESOURCE: _VERSION},
        "allowed_version_ids": frozenset({_VERSION}),
    }
_OWNER = "evaluation.fixture@example.invalid"
_QUESTION = "What does the glaucoma fact sheet say can happen if glaucoma is left untreated?"
_REPLY = "raven-evaluation-answer"


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


# Every test in this module persists a delivered job, a model run and a
# retrieval result, then asserts that the read-only evidence reader binds them
# exactly.  On MariaDB those three tables carry provenance triggers created by
# the Alembic migrations (`rag_model_runs_provenance_*`,
# `rag_retrieval_results_provenance_*`, `rag_chat_events_provenance_*`) and
# foreign keys onto the ERP user table.  A SQLite schema built from ORM
# metadata has none of them -- no triggers, and no foreign-key enforcement
# unless `PRAGMA foreign_keys=ON` is set per connection -- so this module's
# rows were never checked against the constraints production applies.
pytestmark = pytest.mark.non_rag_mariadb


@pytest.fixture
def evidence_session(migrated_native_schema):
    """A session on the guarded disposable MariaDB schema at the native head.

    Released before the outer fixture's cleanup: MariaDB holds row locks for
    an open transaction, and an abandoned session makes that cleanup wait out
    `innodb_lock_wait_timeout` and then fail.
    """

    session = Session(migrated_native_schema)
    session.execute(
        text("INSERT IGNORE INTO tabUser (name) VALUES ('evaluation.fixture@example.invalid')")
    )
    session.commit()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def _case() -> EvaluationCase:
    return EvaluationCase(
        case_id="oph-v1-013", split="development", language="en", question_type="direct", prompt=_QUESTION,
        expected_anchor_ids=("nei_glaucoma_2019:p1_definition_and_cause",), expected_behavior="grounded_answer",
        conversation_context=(), media_asset_id=None,
        fixture_json=json.dumps({"id": "oph-v1-013"}, sort_keys=True, separators=(",", ":")),
    )


class _Anchors:
    def resolve(self, source) -> str | None:
        assert source.version_id == _VERSION
        assert source.chunk_index == 0
        return "nei_glaucoma_2019:p1_definition_and_cause"


def _seed(session: Session) -> UiEvaluationEvidenceRequest:
    selection = NativeLibrarySelection.from_values(
        course_ref="course/" + "a" * 64,
        chapter_refs=("chapter:glaucoma",),
        private_resource_ids=(_RESOURCE,),
    )
    chunk_text = "Untreated glaucoma can cause permanent vision loss."
    manifest = json.dumps({
        "documents": [{"page": 0, "start": 0, "end": len(chunk_text)}],
        "chunks": [{"index": 0, "page": 0, "text": chunk_text}],
    })
    resource = RagLibraryResource(
        id=_RESOURCE, scope="private", owner_user_id=_OWNER, course_ref=selection.course_ref,
        chapter_ref="chapter:glaucoma", title="Myopia notes", created_by_user_id=_OWNER,
        publication_state="private",
    )
    version = RagLibraryVersion(
        id=_VERSION, resource_id=_RESOURCE, version_number=1, state="active", extracted_text=chunk_text,
        text_digest=_digest(chunk_text), original_digest="b" * 64, extraction_manifest=manifest,
        original_retention="private", created_by_user_id=_OWNER,
    )
    answer = "Untreated glaucoma can cause permanent vision loss. [S1]"
    job = RagChatJob(
        id=_JOB, job_key="a" * 64, kind="answer", owner_user_id=_OWNER, site="synthetic.test",
        channel_id="evaluation-channel", question_message_id="raven-evaluation-question", source_revision=3,
        question=_QUESTION, question_digest=_digest(_QUESTION), rag_library_selection_json=selection.canonical_json,
        rag_library_selection_digest=selection.digest, rag_library_selection_version=1, state="delivered",
        raven_reply_message_id=_REPLY, answer_content=answer, answer_content_digest=_digest(answer), answer_reason="model",
    )
    # MariaDB enforces complete native provenance on model_runs and
    # retrieval_results with BEFORE INSERT/UPDATE triggers created by the
    # Alembic migrations, and a native row without `raven_provenance_key` is
    # rejected with SQLSTATE 45000.  SQLite has no triggers, so this fixture
    # previously stored rows production refuses.  These two keys are derived
    # exactly as `ModelRunRepository.start_model_run` and
    # `NativeAnswerEvidenceRepository` derive them in production.
    run_provenance_key = canonical_raven_provenance_key(
        record_type="model_run",
        values=(_OWNER, "synthetic.test", "evaluation-channel", "raven-evaluation-question", "3", str(_RUN)),
    )
    run = ModelRun(
        id=_RUN, raven_owner_user_id=_OWNER, raven_site="synthetic.test", raven_channel_id="evaluation-channel",
        raven_triggering_message_id="raven-evaluation-question", raven_source_revision=3,
        raven_answer_message_id=_REPLY, raven_provenance_key=run_provenance_key,
        logical_request_id=str(_JOB), invocation_kind="answer", outcome="succeeded",
        provider="medmo", configured_model="MedMO-8B-Next", returned_model="MedMO-8B-Next",
        prompt_version="raven-native-library-answer-v2", input_tokens=20, output_tokens=10, total_tokens=30,
        usage_source="upstream_reported", finish_reason="stop",
    )
    point = deterministic_point_id(collection_name="student_materials", version_id=_VERSION, chunk_index=0)
    result_provenance_key = canonical_raven_provenance_key(
        record_type="native_library_retrieval",
        values=(
            _OWNER, "synthetic.test", "evaluation-channel", "raven-evaluation-question", "3",
            str(_RUN), str(_RESOURCE), str(_VERSION), "student_materials", str(point), "1",
        ),
    )
    result = RetrievalResult(
        id=_RESULT, raven_owner_user_id=_OWNER, raven_site="synthetic.test", raven_channel_id="evaluation-channel",
        raven_query_message_id="raven-evaluation-question", raven_source_revision=3,
        raven_provenance_key=result_provenance_key,
        rag_library_resource_id=_RESOURCE, rag_library_version_id=_VERSION, rag_library_page=0,
        rag_library_scope="private", retrieval_request_id=UUID("66666666-6666-6666-6666-666666666666"), model_run_id=_RUN,
        provider="qdrant", collection_name="student_materials", document_id=str(_RESOURCE), chunk_id=str(point),
        selected_rank=1, vector_score=0.91,
    )
    session.add_all((resource, version, job, run, result)); session.commit()
    return UiEvaluationEvidenceRequest(
        case_id="oph-v1-013", owner_user_id=_OWNER, site="synthetic.test", channel_id="evaluation-channel",
        job_id=_JOB, model_run_id=_RUN, question_message_id="raven-evaluation-question", source_revision=3,
        raven_reply_message_id=_REPLY,
    )


def test_read_only_ui_evidence_requires_exact_delivered_job_run_and_retained_point(evidence_session) -> None:
    session = evidence_session
    request = _seed(session)

    evidence = read_verified_ui_evaluation_evidence(
        session_factory=lambda: session, request=request, case=_case(), anchor_resolver=_Anchors(), **_reader_kwargs(session),
    )

    assert evidence.execution.generation is not None
    assert evidence.execution.generation.answer.endswith("[S1]")
    assert evidence.execution.hits[0].source_page_anchor_id == "nei_glaucoma_2019:p1_definition_and_cause"
    assert evidence.related_model_runs == ({
        "model_run_id": str(_RUN), "invocation_kind": "answer", "outcome": "succeeded",
        "provider": "medmo", "configured_model": "MedMO-8B-Next", "returned_model": "MedMO-8B-Next",
        "finish_reason": "stop", "input_tokens": 20, "output_tokens": 10, "total_tokens": 30,
        "usage_source": "upstream_reported",
    },)


@pytest.mark.parametrize("terminal", [None, "clarification", "no_context"])
def test_ui_evidence_can_only_replace_its_pre_reserved_dispatch_intent(evidence_session, tmp_path: Path, terminal) -> None:
    session = evidence_session
    request = _seed_terminal(session, terminal) if terminal else _seed(session)
    case = _case()
    dataset = tmp_path / "questions.json"
    rows = [
        {"id": "oph-v1-013", "split": "development", "language": "en", "question_type": "direct", "prompt": _QUESTION,
         "source_page_anchor_ids": ["nei_glaucoma_2019:p1_definition_and_cause"], "expected_behavior": "grounded_answer"},
    ]
    # A real bundle must always have 30 rows.  This test invokes the internal
    # ledger contract through a minimal valid frozen-shaped fixture instead.
    for index in range(29):
        rows.append({"id": f"case-{index}", "split": "development" if index < 19 else "held_out", "language": "en", "question_type": "direct", "prompt": f"q{index}", "source_page_anchor_ids": [], "expected_behavior": "no_context"})
    dataset.write_text(json.dumps({"dataset_version": "test-ui-v1", "questions": rows}), encoding="utf-8")
    artifact = tmp_path / "restricted" / "ledger.json"
    digest = sha256(dataset.read_bytes()).hexdigest()
    selection = _selection(session)
    expected_private_versions = {_RESOURCE: _VERSION}
    reserve_ui_evaluation_case(dataset_path=dataset, expected_dataset_version="test-ui-v1", expected_dataset_sha256=digest, artifact_path=artifact, case_id="oph-v1-013", collection_policy_version="qdrant-v1", provenance_contract=_provenance(), expected_selection=selection, expected_private_versions=expected_private_versions)
    evidence = read_verified_ui_evaluation_evidence(session_factory=lambda: session, request=request, case=case, anchor_resolver=_Anchors(), **_reader_kwargs(session))

    report = record_verified_ui_evaluation_evidence(
        dataset_path=dataset, expected_dataset_version="test-ui-v1", expected_dataset_sha256=digest,
        artifact_path=artifact, evidence=evidence, collection_policy_version="qdrant-v1", provenance_contract=_provenance(), expected_selection=selection, expected_private_versions=expected_private_versions,
    )

    row = next(item for item in report["responses"] if item["id"] == "oph-v1-013")
    assert row["dispatch_mode"] == "verified_ui"
    assert row["overall_quality_status"] == "unassessed"
    assert row["citation_contract_status"] == ("not_applicable" if terminal else "passed")
    assert row["native_job"]["job_id"] == str(_JOB)
    assert row["native_model_run_id"] == (None if terminal else str(_RUN))
    if terminal:
        assert row["wall_latency_ms"] is None
        assert "generation" not in row
        assert row["terminal_response"]["provider_invoked"] is False
        assert row["quality_status"] == "unassessed"
        assert row["disposition"]["matches_expected"] is False
    with pytest.raises(EvaluationContractError, match="matching reserved"):
        record_verified_ui_evaluation_evidence(
            dataset_path=dataset, expected_dataset_version="test-ui-v1", expected_dataset_sha256=digest,
            artifact_path=artifact, evidence=evidence, collection_policy_version="qdrant-v1", provenance_contract=_provenance(), expected_selection=selection, expected_private_versions=expected_private_versions,
        )


def test_ui_evidence_records_missing_citations_as_terminal_quality_failure(evidence_session, tmp_path: Path) -> None:
    session = evidence_session
    request = _seed(session)
    job = session.get(RagChatJob, _JOB)
    assert job is not None
    job.answer_content = "Permanent vision loss can occur."
    job.answer_content_digest = _digest(job.answer_content)
    session.commit()
    case = _case()
    rows = [{
        "id": "oph-v1-013", "split": "development", "language": "en", "question_type": "direct",
        "prompt": _QUESTION, "source_page_anchor_ids": ["nei_glaucoma_2019:p1_definition_and_cause"],
        "expected_behavior": "grounded_answer",
    }]
    rows.extend({
        "id": f"case-{index}", "split": "development" if index < 19 else "held_out", "language": "en",
        "question_type": "direct", "prompt": f"q{index}", "source_page_anchor_ids": [],
        "expected_behavior": "no_context",
    } for index in range(29))
    dataset = tmp_path / "questions.json"
    dataset.write_text(json.dumps({"dataset_version": "test-ui-v1", "questions": rows}), encoding="utf-8")
    artifact = tmp_path / "restricted" / "ledger.json"
    digest = sha256(dataset.read_bytes()).hexdigest()
    selection = _selection(session)
    reserve_ui_evaluation_case(
        dataset_path=dataset, expected_dataset_version="test-ui-v1", expected_dataset_sha256=digest,
        artifact_path=artifact, case_id=case.case_id, collection_policy_version="qdrant-v1",
        provenance_contract=_provenance(), expected_selection=selection,
        expected_private_versions={_RESOURCE: _VERSION},
    )
    evidence = read_verified_ui_evaluation_evidence(
        session_factory=lambda: session, request=request, case=case, anchor_resolver=_Anchors(),
        **_reader_kwargs(session),
    )
    report = record_verified_ui_evaluation_evidence(
        dataset_path=dataset, expected_dataset_version="test-ui-v1", expected_dataset_sha256=digest,
        artifact_path=artifact, evidence=evidence, collection_policy_version="qdrant-v1",
        provenance_contract=_provenance(), expected_selection=selection,
        expected_private_versions={_RESOURCE: _VERSION},
    )
    row = next(item for item in report["responses"] if item["id"] == case.case_id)
    assert row["status"] == "completed"
    assert row["evidence_status"] == "verified"
    assert row["quality_status"] == "failed"
    assert row["citation_contract_status"] == "failed"
    assert row["overall_quality_status"] == "unassessed"
    assert row["failure_code"] == "citation_validation_failed"
    assert row["generation"]["citations_valid_against_prompt_sources"] is False


def test_ui_image_evidence_requires_the_exact_frozen_media_digest(evidence_session) -> None:
    session = evidence_session
    request = _seed(session)
    digest = "a" * 64
    image = NativeImageAttachmentReference(
        attachment_id="raven-evaluation-image", source_message_id=request.question_message_id,
        source_revision=request.source_revision, server_handle="private-file", media_type="image/jpeg",
        byte_size=77_763, sha256=digest,
    )
    expected_selection = NativeLibrarySelection.from_values(
        course_ref="course/" + "a" * 64, chapter_refs=("chapter:glaucoma",),
        private_resource_ids=(_RESOURCE,),
    )
    actual_selection = NativeLibrarySelection.from_values(
        course_ref="course/" + "a" * 64, chapter_refs=("chapter:glaucoma",),
        private_resource_ids=(_RESOURCE,), images=(image,),
    )
    job = session.get(RagChatJob, _JOB)
    run = session.get(ModelRun, _RUN)
    assert job is not None and run is not None
    job.rag_library_selection_json = actual_selection.canonical_json
    job.rag_library_selection_digest = actual_selection.digest
    run.input_attachment = {"present": True}
    session.commit()
    image_case = EvaluationCase(
        case_id="oph-v1-040", split="held_out", language="mixed", question_type="image_observation",
        prompt=_QUESTION, expected_anchor_ids=(), expected_behavior="descriptive_observation_no_diagnosis",
        conversation_context=(), media_asset_id="eye-diagram", fixture_json=json.dumps({"id": "oph-v1-040"}),
    )
    image_request = UiEvaluationEvidenceRequest(
        case_id=image_case.case_id, owner_user_id=request.owner_user_id, site=request.site,
        channel_id=request.channel_id, job_id=request.job_id, model_run_id=request.model_run_id,
        question_message_id=request.question_message_id, source_revision=request.source_revision,
        raven_reply_message_id=request.raven_reply_message_id, image_attachment_id=image.attachment_id,
    )
    assets = {"eye-diagram": FrozenMediaAsset("eye-diagram", digest, "image/jpeg")}
    assert read_verified_ui_evaluation_evidence(
        session_factory=lambda: session, request=image_request, case=image_case,
        anchor_resolver=_Anchors(), media_assets=assets, expected_selection=expected_selection,
        expected_private_versions={_RESOURCE: _VERSION}, allowed_version_ids=frozenset({_VERSION}),
    ).image_attachment_id == image.attachment_id
    with pytest.raises(EvaluationContractError, match="frozen media asset"):
        read_verified_ui_evaluation_evidence(
            session_factory=lambda: session, request=image_request, case=image_case,
            anchor_resolver=_Anchors(), media_assets={"eye-diagram": FrozenMediaAsset("eye-diagram", "b" * 64, "image/jpeg")}, expected_selection=expected_selection,
            expected_private_versions={_RESOURCE: _VERSION}, allowed_version_ids=frozenset({_VERSION}),
        )


def test_ui_evidence_rejects_an_unreviewed_runtime_collection(evidence_session) -> None:
    session = evidence_session
    request = _seed(session)
    result = session.get(RetrievalResult, _RESULT)
    assert result is not None
    result.collection_name = "student_materials_hybrid_unreviewed"
    session.commit()
    with pytest.raises(EvaluationContractError, match="retrieval provenance"):
        read_verified_ui_evaluation_evidence(
            session_factory=lambda: session, request=request, case=_case(), anchor_resolver=_Anchors(), **_reader_kwargs(session),
        )


def test_ui_evidence_rejects_a_different_private_version_even_when_the_anchor_matches(evidence_session) -> None:
    session = evidence_session
    request = _seed(session)
    original = session.get(RagLibraryVersion, _VERSION)
    result = session.get(RetrievalResult, _RESULT)
    assert original is not None and result is not None
    alternate_id = uuid4()
    session.add(RagLibraryVersion(
        id=alternate_id, resource_id=_RESOURCE, version_number=2, state="active",
        extracted_text=original.extracted_text, text_digest=original.text_digest,
        original_digest=original.original_digest, extraction_manifest=original.extraction_manifest,
        original_retention="private", created_by_user_id=_OWNER,
    ))
    result.rag_library_version_id = alternate_id
    result.chunk_id = str(deterministic_point_id(collection_name="student_materials", version_id=alternate_id, chunk_index=0))
    session.commit()

    with pytest.raises(EvaluationContractError, match="private retrieval version"):
        read_verified_ui_evaluation_evidence(
            session_factory=lambda: session, request=request, case=_case(), anchor_resolver=_Anchors(),
            expected_selection=_selection(session), expected_private_versions={_RESOURCE: _VERSION},
            allowed_version_ids=frozenset({_VERSION, alternate_id}),
        )


def test_ui_evidence_rejects_non_answer_or_inconsistent_usage_model_runs(evidence_session) -> None:
    session = evidence_session
    request = _seed(session)
    run = session.get(ModelRun, _RUN)
    assert run is not None
    run.invocation_kind = "summary"
    session.commit()
    with pytest.raises(EvaluationContractError, match="model run"):
        read_verified_ui_evaluation_evidence(
            session_factory=lambda: session, request=request, case=_case(), anchor_resolver=_Anchors(), **_reader_kwargs(session),
        )
    run.invocation_kind = "answer"
    run.total_tokens = 31
    session.commit()
    with pytest.raises(EvaluationContractError, match="model run"):
        read_verified_ui_evaluation_evidence(
            session_factory=lambda: session, request=request, case=_case(), anchor_resolver=_Anchors(), **_reader_kwargs(session),
        )


@pytest.mark.parametrize("prompt_version,accepted", [
    ("raven-native-library-answer-v2", True),
    # Named explicitly beside the shared constant, which moved to v5 (M5.3),
    # so evidence written under v4 stays readable (mutation-checked).
    ("raven-native-library-answer-v4", True),
    (SOURCE_GROUNDED_PROMPT_VERSION, True),
    ("raven-native-library-answer-v3", False),
    ("raven-native-answer-v1", False),
])
def test_ui_evidence_accepts_exactly_the_reviewed_answer_prompt_versions(
    evidence_session, prompt_version, accepted,
) -> None:
    session = evidence_session
    request = _seed(session)
    run = session.get(ModelRun, _RUN)
    assert run is not None
    run.prompt_version = prompt_version
    session.commit()

    def read():
        return read_verified_ui_evaluation_evidence(
            session_factory=lambda: session, request=request, case=_case(), anchor_resolver=_Anchors(),
            **_reader_kwargs(session),
        )

    if accepted:
        assert read().execution.generation is not None
    else:
        with pytest.raises(EvaluationContractError, match="model run"):
            read()


def _seed_terminal(session, outcome="clarification", *, retain_run=False, retain_retrieval=False):
    from dataclasses import replace
    from scr.DB.schemas.native_library import NativeAnswerDecision
    request = _seed(session)
    if not retain_retrieval:
        session.delete(session.get(RetrievalResult, _RESULT))
        session.flush()
    if not retain_run:
        session.delete(session.get(ModelRun, _RUN))
    job = session.get(RagChatJob, _JOB)
    job.answer_reason = outcome
    job.answer_content = "Please clarify what you mean." if outcome == "clarification" else "The selected sources are insufficient."
    job.answer_content_digest = _digest(job.answer_content)
    job.answer_decision_json = NativeAnswerDecision(
        outcome=outcome, finish_reason=None, citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0,
        threshold_status="not_applicable", post_processing_status="not_applicable",
        query_status="not_applicable", fallback_status=outcome,
        prompt_version="raven-native-library-answer-v3",
    ).canonical_json
    session.commit()
    return replace(request, model_run_id=None)


@pytest.mark.parametrize("outcome", ["clarification", "no_context"])
def test_model_free_ui_evidence_retains_real_terminal_without_usage(evidence_session, outcome):
    session = evidence_session
    request = _seed_terminal(session, outcome)
    evidence = read_verified_ui_evaluation_evidence(session_factory=lambda: session, request=request, case=_case(), anchor_resolver=_Anchors(), **_reader_kwargs(session))
    assert evidence.model_run_id is None
    assert evidence.execution.status == outcome
    assert evidence.execution.generation is None
    assert evidence.execution.terminal_text
    assert evidence.execution.hits == ()
    assert evidence.related_model_runs == ()


@pytest.mark.parametrize("tamper", ["run", "retrieval", "decision", "reason", "owner", "state", "hash", "supplied_run", "image", "dispatch_marker"])
def test_model_free_ui_rejects_contradictory_or_unbound_evidence(evidence_session, tamper):
    from dataclasses import replace
    session = evidence_session
    request = _seed_terminal(session, retain_run=tamper == "run", retain_retrieval=tamper == "retrieval")
    job = session.get(RagChatJob, _JOB)
    if tamper == "dispatch_marker":
        from datetime import datetime, timezone
        job.generation_started_at = datetime.now(timezone.utc)
    if tamper == "decision": job.answer_decision_json = None
    if tamper == "reason": job.answer_reason = "no_context"
    if tamper == "owner": request = replace(request, owner_user_id="other@example.invalid")
    if tamper == "state": job.state = "answered"
    if tamper == "hash": job.answer_content_digest = "0" * 64
    if tamper == "supplied_run": request = replace(request, model_run_id=_RUN)
    if tamper == "image": request = replace(request, image_attachment_id="unexpected-image")
    session.commit()
    with pytest.raises(EvaluationContractError):
        read_verified_ui_evaluation_evidence(session_factory=lambda: session, request=request, case=_case(), anchor_resolver=_Anchors(), **_reader_kwargs(session))


def test_model_ui_evidence_requires_run_even_when_request_run_is_optional(evidence_session):
    from dataclasses import replace
    session = evidence_session
    request = replace(_seed(session), model_run_id=None)
    with pytest.raises(EvaluationContractError, match="actual model run"):
        read_verified_ui_evaluation_evidence(session_factory=lambda: session, request=request, case=_case(), anchor_resolver=_Anchors(), **_reader_kwargs(session))
