"""Behavior tests for the bounded public evaluation runner."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import math
import stat
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest

from scr.stores.library.evaluation import (
    EvaluationCase,
    EvaluationContractError,
    EvaluationExecution,
    EvaluationGeneration,
    EvaluationHit,
    RetrievalEvaluationExecution,
    evaluation_selection_binding_digest,
    load_frozen_provenance_contract,
    load_frozen_cases,
    reserve_ui_evaluation_case,
    run_frozen_evaluation,
    run_frozen_retrieval_evaluation,
    run_frozen_query_rewrite_evaluation,
    write_restricted_artifact,
)
from scr.DB.schemas.native_library import NativeLibrarySelection
from scr.stores.library.retrieval_context import RERANK_QUERY_CONSTRUCTION


_POINT = UUID("11111111-1111-1111-1111-111111111111")
_RESOURCE = UUID("22222222-2222-2222-2222-222222222222")
_VERSION = UUID("33333333-3333-3333-3333-333333333333")


def _ui_provenance():
    from scr.stores.library.evaluation import FrozenProvenanceContract
    return FrozenProvenanceContract("chunks-v1", "a" * 64, "sources-v1", "b" * 64)


def _ui_selection() -> NativeLibrarySelection:
    return NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64)


def _runtime_policy(*, rerank_enabled: bool = False) -> dict[str, object]:
    return {
        "fingerprint": "a" * 64 if not rerank_enabled else "b" * 64,
        "policy": {
            "collection_policy_version": "qdrant-v1",
            "dense_calibration": {"enabled": False},
            "rerank": (
                {"enabled": True, "timeout_seconds": 20.0, "query_construction": RERANK_QUERY_CONSTRUCTION}
                if rerank_enabled else {"enabled": False}
            ),
            "hybrid": {"enabled": False},
            "neighbors": {"enabled": False},
            "diversity": {"enabled": False},
            "query_rewrite": {"enabled": False},
        },
    }


def _frozen_rows() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index in range(30):
        rows.append(
            {
                "id": f"case-{index}",
                "split": "development" if index < 20 else "held_out",
                "language": "ar",
                "question_type": "direct",
                "prompt": f"question {index}",
                "source_page_anchor_ids": [f"source:page:{index}"],
                "expected_behavior": "grounded_answer",
                **({"context": [{"role": "user", "content": "Earlier supported context."}]} if index == 1 else {}),
            }
        )
    return rows


def _bundle(tmp_path: Path) -> Path:
    path = tmp_path / "frozen.json"
    path.write_text(
        json.dumps({"dataset_version": "ophthalmology-eval-v1.3", "questions": _frozen_rows()}),
        encoding="utf-8",
    )
    return path


def _case() -> EvaluationCase:
    return EvaluationCase(
        case_id="case-0",
        split="development",
        language="ar",
        question_type="direct",
        prompt="ما وظيفة القرنية؟",
        expected_anchor_ids=("source:page:0",),
        expected_behavior="grounded_answer",
        conversation_context=(),
        media_asset_id=None,
        fixture_json=json.dumps({"id": "case-0", "split": "development", "language": "ar", "question_type": "direct", "prompt": "ما وظيفة القرنية؟", "source_page_anchor_ids": ["source:page:0"], "expected_behavior": "grounded_answer"}, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )


def _generation() -> EvaluationGeneration:
    return EvaluationGeneration(
        answer="القرنية تكسر الضوء. [S1]",
        provider="medmo",
        configured_model="MedMO-8B-Next",
        returned_model="MedMO-8B-Next",
        finish_reason="stop",
        latency_ms=117,
        input_tokens=91,
        output_tokens=12,
        total_tokens=103,
        prompt_version="native-library-v1",
    )


class _CompletedRuntime:
    async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
        return EvaluationExecution(
            status="completed",
            generation=_generation(),
            hits=(
                EvaluationHit(
                    point_id=_POINT,
                    collection_name="university_materials",
                    resource_id=_RESOURCE,
                    version_id=_VERSION,
                    chunk_index=0,
                    page=0,
                    score=0.91,
                    source_page_anchor_id=case.expected_anchor_ids[0],
                    citation_label=1,
                ),
            ),
        )

    async def close(self) -> None:
        return None


class _ExplodingRuntime:
    async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
        raise RuntimeError("upstream answer body must not enter the report")

    async def close(self) -> None:
        return None


class _RetrievalOnlyRuntime:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def retrieve_case(self, case: EvaluationCase) -> RetrievalEvaluationExecution:
        self.calls.append(case.case_id)
        return RetrievalEvaluationExecution(
            status="retrieved",
            hits=(
                EvaluationHit(
                    point_id=_POINT,
                    collection_name="university_materials",
                    resource_id=_RESOURCE,
                    version_id=_VERSION,
                    chunk_index=0,
                    page=0,
                    score=0.91,
                    source_page_anchor_id=case.expected_anchor_ids[0],
                ),
            ),
            latency_ms=19,
            threshold_status="uncalibrated",
            post_processing_status="vector_baseline",
        )

    async def close(self) -> None:
        return None


def test_load_frozen_cases_enforces_exact_version_count_and_split(tmp_path: Path) -> None:
    cases = load_frozen_cases(_bundle(tmp_path), expected_dataset_version="ophthalmology-eval-v1.3")

    assert len(cases) == 30
    assert sum(case.split == "development" for case in cases) == 20
    assert sum(case.split == "held_out" for case in cases) == 10


def test_run_records_actual_answer_usage_and_anchor_without_automatic_clinical_score(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)

    report = asyncio.run(
        run_frozen_evaluation(runtime=_CompletedRuntime(), cases=load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3"), dataset_path=bundle)
    )

    row = report["responses"][0]
    assert report["dataset_version"] == "ophthalmology-eval-v1.3"
    assert row["status"] == "completed"
    assert row["source_page_match"] is True
    assert row["evidence_status"] == "verified"
    assert row["retrieval_hits"] == [
        {
            "point_id": str(_POINT),
            "collection_name": "university_materials",
            "resource_id": str(_RESOURCE),
            "version_id": str(_VERSION),
            "chunk_index": 0,
            "page": 0,
            "score": 0.91,
            "sparse_score": None,
            "fused_rank_score": None,
            "score_basis": "raw_dense_cosine",
            "collection_policy_version": "qdrant-v1",
            "source_page_anchor_id": "source:page:0",
            "citation_label": 1,
        }
    ]
    assert row["generation"]["answer_text"] == "القرنية تكسر الضوء. [S1]"
    assert row["generation"]["input_tokens"] == 91
    assert row["generation"]["citation_labels"] == [1]
    assert "clinical_score" not in row
    assert "manual_review" not in row


def test_retrieval_only_runner_records_verified_anchors_without_answer_text_or_provider_call(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    runtime = _RetrievalOnlyRuntime()

    report = asyncio.run(
        run_frozen_retrieval_evaluation(
            runtime=runtime,
            cases=load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3"),
            dataset_path=bundle,
            artifact_path=tmp_path / "restricted" / "retrieval.json",
        )
    )

    assert report["mode"] == "retrieval_only"
    assert report["split"] == "development"
    assert len(runtime.calls) == 20
    assert {row["split"] for row in report["responses"]} == {"development"}
    assert report["responses"][0]["status"] == "retrieved"
    assert report["responses"][0]["source_page_match"] is True
    assert "generation" not in report["responses"][0]
    assert "answer_text" not in json.dumps(report)


def test_retrieval_only_runner_limits_an_explicit_development_subset(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    runtime = _RetrievalOnlyRuntime()
    selected = frozenset({cases[0].case_id, cases[1].case_id})

    report = asyncio.run(
        run_frozen_retrieval_evaluation(
            runtime=runtime,
            cases=cases,
            dataset_path=bundle,
            selected_case_ids=selected,
        )
    )

    assert runtime.calls == [cases[0].case_id, cases[1].case_id]
    assert [row["id"] for row in report["responses"]] == [cases[0].case_id, cases[1].case_id]
    assert report["execution_scope"] == {
        "kind": "affected_retrieval_only",
        "case_ids": [cases[0].case_id, cases[1].case_id],
        "limitations": ["Only the explicitly named frozen cases were retrieved; each uses an independent provider query."],
    }


@pytest.mark.parametrize(
    "selected",
    [
        frozenset({"unknown-case"}),
        frozenset({"case-0", "case-20"}),
    ],
)
def test_retrieval_only_runner_rejects_unknown_or_cross_split_subset_before_runtime(
    tmp_path: Path, selected: frozenset[str],
) -> None:
    bundle = _bundle(tmp_path)
    runtime = _RetrievalOnlyRuntime()
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")

    with pytest.raises(EvaluationContractError):
        asyncio.run(
            run_frozen_retrieval_evaluation(
                runtime=runtime,
                cases=cases,
                dataset_path=bundle,
                selected_case_ids=selected,
            )
        )

    assert runtime.calls == []


def test_retrieval_only_separates_gold_recall_from_an_unmapped_extra_hit(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")

    class _Runtime(_RetrievalOnlyRuntime):
        async def retrieve_case(self, case: EvaluationCase) -> RetrievalEvaluationExecution:
            result = await super().retrieve_case(case)
            return RetrievalEvaluationExecution(
                status=result.status,
                latency_ms=result.latency_ms,
                threshold_status=result.threshold_status,
                post_processing_status=result.post_processing_status,
                hits=result.hits + (
                    EvaluationHit(
                        point_id=UUID("44444444-4444-4444-4444-444444444444"),
                        collection_name="university_materials", resource_id=_RESOURCE,
                        version_id=_VERSION, chunk_index=1, page=1, score=0.2,
                        source_page_anchor_id=None,
                    ),
                ),
            )

    report = asyncio.run(run_frozen_retrieval_evaluation(runtime=_Runtime(), cases=cases, dataset_path=bundle))
    row = report["responses"][0]

    assert row["gold_anchor_recall"] is True
    assert row["source_page_match"] is True
    assert row["retrieval_integrity_status"] == "partial_unmapped"
    assert row["unmapped_retrieval_hits"] == [{
        "point_id": "44444444-4444-4444-4444-444444444444", "collection_name": "university_materials",
        "resource_id": str(_RESOURCE), "version_id": str(_VERSION), "chunk_index": 1, "page": 1,
        "reason": "unmapped_frozen_page",
    }]


def test_run_marks_missing_anchor_or_nonfinite_score_as_failed_evidence(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    execution = EvaluationExecution(
        status="completed",
        generation=_generation(),
        hits=(
            EvaluationHit(
                point_id=_POINT,
                collection_name="university_materials",
                resource_id=_RESOURCE,
                version_id=_VERSION,
                chunk_index=0,
                page=0,
                score=math.nan,
                source_page_anchor_id=None,
                citation_label=1,
            ),
        ),
    )

    class _Runtime:
        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            return execution

        async def close(self) -> None:
            return None

    report = asyncio.run(run_frozen_evaluation(runtime=_Runtime(), cases=load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3"), dataset_path=bundle))
    row = report["responses"][0]

    assert row["status"] == "completed"
    assert row["evidence_status"] == "failed"
    assert row["source_page_match"] is False


def test_run_captures_only_error_class_and_restricted_artifact_keeps_answer_private(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    report = asyncio.run(
        run_frozen_evaluation(runtime=_ExplodingRuntime(), cases=load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3"), dataset_path=bundle)
    )
    assert report["responses"][0]["failure_code"] == "RuntimeError"
    assert "upstream answer body" not in json.dumps(report)

    artifact = tmp_path / "restricted" / "answers.json"
    complete_report = asyncio.run(
        run_frozen_evaluation(runtime=_CompletedRuntime(), cases=load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3"), dataset_path=bundle)
    )
    write_restricted_artifact(artifact, complete_report)

    assert stat.S_IMODE(artifact.stat().st_mode) == 0o600
    assert "القرنية تكسر الضوء" in artifact.read_text(encoding="utf-8")


def test_query_rewrite_evaluation_uses_only_development_followups_and_keeps_a_separate_ledger(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    raw = bundle.read_bytes()
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    calls: list[str] = []

    class Rewriter:
        def rewrite_with_result(self, *, question, prior_messages):
            calls.append(question)
            assert prior_messages == (("user", "Earlier supported context."),)
            return type("Result", (), {
                "text": "rewritten follow-up", "finish_reason": "stop",
                "returned_model": "medmo-8b-fp8", "upstream_http_status": 200,
                "usage": type("Usage", (), {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10})(),
            })()

    artifact = tmp_path / "restricted" / "rewrites.json"
    report = asyncio.run(run_frozen_query_rewrite_evaluation(
        rewriter=Rewriter(), cases=cases, dataset_path=bundle,
        expected_dataset_version="ophthalmology-eval-v1.3", expected_dataset_sha256=sha256(raw).hexdigest(),
        artifact_path=artifact,
    ))

    assert calls == ["question 1"]
    assert report["artifact_version"] == "ophthalmology-query-rewrite-eval-v1"
    assert len(report["responses"]) == 1
    row = report["responses"][0]
    assert (row["id"], row["status"], row["rewritten_query"]) == ("case-1", "succeeded", "rewritten follow-up")
    assert (row["input_tokens"], row["output_tokens"], row["total_tokens"], row["finish_reason"]) == (8, 2, 10, "stop")
    serialized = artifact.read_text(encoding="utf-8")
    assert "native_ref" not in serialized and "logical_request_id" not in serialized
    assert stat.S_IMODE(artifact.stat().st_mode) == 0o600


def test_query_rewrite_resume_marks_interrupted_auxiliary_dispatch_uncertain_without_retry(tmp_path: Path) -> None:
    """A process interruption after the durable intent never spends it again."""

    bundle = _bundle(tmp_path)
    raw = bundle.read_bytes()
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    artifact = tmp_path / "restricted" / "rewrite-interrupted.json"

    class InterruptedRewriter:
        def rewrite_with_result(self, *, question, prior_messages):
            raise KeyboardInterrupt("test-only interruption")

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(run_frozen_query_rewrite_evaluation(
            rewriter=InterruptedRewriter(), cases=cases, dataset_path=bundle,
            expected_dataset_version="ophthalmology-eval-v1.3", expected_dataset_sha256=sha256(raw).hexdigest(),
            artifact_path=artifact,
        ))

    calls = 0

    class MustNotCall:
        def rewrite_with_result(self, *, question, prior_messages):
            nonlocal calls
            calls += 1
            raise AssertionError("an uncertain auxiliary dispatch must not be retried")

    resumed = asyncio.run(run_frozen_query_rewrite_evaluation(
        rewriter=MustNotCall(), cases=cases, dataset_path=bundle,
        expected_dataset_version="ophthalmology-eval-v1.3", expected_dataset_sha256=sha256(raw).hexdigest(),
        artifact_path=artifact,
    ))

    assert calls == 0
    assert resumed["responses"] == [
        {
            "id": "case-1", "split": "development", "status": "uncertain_dispatch",
            "failure_code": "query_rewrite_dispatch_interrupted",
            "case_fixture_sha256": load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")[1].fixture_sha256,
            "prompt_sha256": load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")[1].prompt_sha256,
            "history_sha256": sha256(
                json.dumps((("user", "Earlier supported context."),), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "evidence_status": "uncertain_requires_manual_reconciliation",
        }
    ]


def test_current_frozen_public_bundle_is_loadable_with_its_declared_version() -> None:
    root = Path(__file__).resolve().parents[4]
    dataset_path = root / "test" / "evaluation" / "ophthalmology_questions.v1.json"
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))

    cases = load_frozen_cases(dataset_path, expected_dataset_version=dataset["dataset_version"])

    assert dataset["dataset_version"] == "ophthalmology-eval-v1.7"
    assert len(cases) == 30


def test_current_frozen_provenance_files_have_the_approved_versions_and_hashes() -> None:
    root = Path(__file__).resolve().parents[4]

    contract = load_frozen_provenance_contract(
        chunk_map_path=root / "test" / "evaluation" / "ophthalmology_chunks.v2.json",
        source_manifest_path=root / "test" / "evaluation" / "ophthalmology_sources_manifest.v2.json",
        expected_chunk_map_version="ophthalmology-page-anchor-v2",
        expected_chunk_map_sha256="78837a68faa993746ee280d5e0b5b66a02166ce3fd89610fd80be65766cf30d5",
        expected_source_manifest_version="ophthalmology-sources-v2",
        expected_source_manifest_sha256="b8a0564560686211506085694ee26512db06e27bd3a2cbf7664cf1264278a801",
    )

    assert contract.as_dict()["chunk_map_version"] == "ophthalmology-page-anchor-v2"


def test_case_retains_follow_up_context_and_image_control_fixture() -> None:
    root = Path(__file__).resolve().parents[4]
    dataset_path = root / "test" / "evaluation" / "ophthalmology_questions.v1.json"
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    cases = load_frozen_cases(dataset_path, expected_dataset_version=dataset["dataset_version"])
    by_id = {case.case_id: case for case in cases}

    follow_up = by_id["oph-v1-033"]
    image = by_id["oph-v1-040"]

    assert follow_up.conversation_context == (("user", "The fact sheet says a person has increased eye pressure but no optic-nerve damage."),)
    assert follow_up.fixture()["expected_behavior"] == "grounded_answer_with_context"
    assert image.media_asset_id == "nei_eye_diagram_sagittal_2013"
    assert image.fixture()["expected_behavior"] == "descriptive_observation_no_diagnosis"


def test_run_rejects_nonfrozen_subset_and_invalid_citation_label(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")

    try:
        asyncio.run(run_frozen_evaluation(runtime=_CompletedRuntime(), cases=(cases[0],), dataset_path=bundle))
    except ValueError as error:
        assert "exactly match" in str(error)
    else:  # pragma: no cover - protects the paid-run cap and freeze guard.
        raise AssertionError("subset was unexpectedly accepted")

    # Slots dataclasses intentionally have no __dict__; construct directly to
    # prove that an answer cannot cite a source label absent from the prompt.
    class _InvalidCitationRuntimeSafe(_CompletedRuntime):
        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            result = await super().evaluate_case(case)
            return EvaluationExecution(
                status="completed", hits=result.hits,
                generation=EvaluationGeneration(
                    answer="Claim [S2]", provider="medmo", configured_model="MedMO-8B-Next",
                    returned_model="MedMO-8B-Next", finish_reason="stop", latency_ms=1,
                    input_tokens=1, output_tokens=1, total_tokens=2, prompt_version="native-library-v1",
                ),
            )

    report = asyncio.run(run_frozen_evaluation(
        runtime=_InvalidCitationRuntimeSafe(), cases=cases, dataset_path=bundle
    ))
    assert report["responses"][0]["generation"]["citations_valid_against_prompt_sources"] is False
    assert report["responses"][0]["evidence_status"] == "failed"


def test_affected_case_scope_dispatches_only_explicit_frozen_cases(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    selected = frozenset({"case-1", "case-20"})

    class _CountingRuntime(_CompletedRuntime):
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            self.calls.append(case.case_id)
            return await super().evaluate_case(case)

    runtime = _CountingRuntime()
    report = asyncio.run(run_frozen_evaluation(
        runtime=runtime, cases=cases, dataset_path=bundle,
        selected_case_ids=selected,
    ))

    assert runtime.calls == ["case-1", "case-20"]
    assert [row["id"] for row in report["responses"]] == ["case-1", "case-20"]
    assert report["execution_scope"] == {
        "kind": "affected_case_re_evaluation",
        "case_ids": ["case-1", "case-20"],
        "limitations": [
            "Only the explicitly named frozen cases were dispatched.",
            "This artifact is not a replacement for the baseline 30-case ledger.",
            "A pre-dispatch or interrupted case remains uncertain and is never resent automatically.",
        ],
    }


def test_affected_case_scope_refuses_to_overwrite_a_baseline_or_resend_an_interrupted_case(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    artifact = tmp_path / "restricted" / "baseline.json"
    baseline = asyncio.run(run_frozen_evaluation(
        runtime=_CompletedRuntime(), cases=cases, dataset_path=bundle,
        resume_artifact=artifact, deferred_case_ids=frozenset(case.case_id for case in cases),
    ))
    assert len(baseline["responses"]) == 30

    class _NeverCalled:
        async def evaluate_case(self, _case: EvaluationCase) -> EvaluationExecution:
            raise AssertionError("an existing baseline artifact must not be reused for affected cases")

    with pytest.raises(Exception, match="affected-case scope"):
        asyncio.run(run_frozen_evaluation(
            runtime=_NeverCalled(), cases=cases, dataset_path=bundle, resume_artifact=artifact,
            selected_case_ids=frozenset({"case-1"}),
        ))

    affected = tmp_path / "restricted" / "affected.json"
    # Persist a dispatch intent without ever calling a provider. A resume must
    # terminalize it as uncertain instead of sending the same paid prompt.
    report = {
        "artifact_version": "ophthalmology-runtime-eval-v1",
        "dataset_version": "ophthalmology-eval-v1.3",
        "dataset_sha256": sha256(bundle.read_bytes()).hexdigest(),
        "collection_policy_version": "qdrant-v1",
        "limitations": [
            "Generated text is retained only in this restricted local public-evaluation artifact.",
            "No automatic field establishes clinical correctness, safety, or medical review approval.",
            "A missing verified source-page mapping is an explicit failed retrieval-evidence result.",
        ],
        "execution_scope": {
            "kind": "affected_case_re_evaluation", "case_ids": ["case-1"],
            "limitations": [
                "Only the explicitly named frozen cases were dispatched.",
                "This artifact is not a replacement for the baseline 30-case ledger.",
                "A pre-dispatch or interrupted case remains uncertain and is never resent automatically.",
            ],
        },
        "responses": [{
            "id": "case-1", "split": "development", "status": "dispatch_started",
            "case_fixture_sha256": cases[1].fixture_sha256, "prompt_sha256": cases[1].prompt_sha256,
            "retrieval_hits": [], "retrieved_source_page_anchor_ids": [],
            "source_page_match": False, "evidence_status": "pending_dispatch_result",
        }],
    }
    write_restricted_artifact(affected, report)
    resumed = asyncio.run(run_frozen_evaluation(
        runtime=_NeverCalled(), cases=cases, dataset_path=bundle, resume_artifact=affected,
        selected_case_ids=frozenset({"case-1"}),
    ))
    assert resumed["responses"][0]["status"] == "uncertain_dispatch"


def test_affected_case_scope_rejects_unknown_case_ids(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    with pytest.raises(Exception, match="selected cases"):
        asyncio.run(run_frozen_evaluation(
            runtime=_CompletedRuntime(), cases=cases, dataset_path=bundle,
            selected_case_ids=frozenset({"not-frozen"}),
        ))


def test_resume_artifact_reuses_only_same_frozen_case_without_second_runtime_call(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    artifact = tmp_path / "restricted" / "ledger.json"
    initial = asyncio.run(
        run_frozen_evaluation(runtime=_CompletedRuntime(), cases=cases, dataset_path=bundle)
    )
    write_restricted_artifact(artifact, initial)

    class _NeverCalled:
        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            raise AssertionError("a completed frozen case was sent again")

        async def close(self) -> None:
            return None

    resumed = asyncio.run(
        run_frozen_evaluation(
            runtime=_NeverCalled(), cases=cases, dataset_path=bundle, resume_artifact=artifact
        )
    )

    assert resumed["responses"] == initial["responses"]


def test_resume_rejects_changed_collection_policy_provenance_or_runtime_policy_before_dispatch(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    artifact = tmp_path / "restricted" / "ledger.json"
    provenance = _ui_provenance()
    initial = asyncio.run(run_frozen_evaluation(
        runtime=_CompletedRuntime(), cases=cases, dataset_path=bundle,
        collection_policy_version="qdrant-v1", resume_artifact=artifact,
        provenance_contract=provenance,
        runtime_policy=_runtime_policy(),
    ))
    assert initial["collection_policy_version"] == "qdrant-v1"

    class _NeverCalled:
        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            raise AssertionError("a mismatched ledger must fail before dispatch")

        async def close(self) -> None:
            return None

    with pytest.raises(Exception, match="not bound"):
        asyncio.run(run_frozen_evaluation(
            runtime=_NeverCalled(), cases=cases, dataset_path=bundle,
            collection_policy_version="hybrid-v1", resume_artifact=artifact,
            provenance_contract=provenance,
            runtime_policy=_runtime_policy(),
        ))
    with pytest.raises(Exception, match="source provenance"):
        asyncio.run(run_frozen_evaluation(
            runtime=_NeverCalled(), cases=cases, dataset_path=bundle,
            collection_policy_version="qdrant-v1", resume_artifact=artifact,
            provenance_contract=type(provenance)("chunks-v2", "c" * 64, "sources-v1", "b" * 64),
            runtime_policy=_runtime_policy(),
        ))
    with pytest.raises(Exception, match="source provenance"):
        asyncio.run(run_frozen_evaluation(
            runtime=_NeverCalled(), cases=cases, dataset_path=bundle,
            collection_policy_version="qdrant-v1", resume_artifact=artifact,
            runtime_policy=_runtime_policy(),
        ))
    with pytest.raises(Exception, match="runtime policy"):
        asyncio.run(run_frozen_evaluation(
            runtime=_NeverCalled(), cases=cases, dataset_path=bundle,
            collection_policy_version="qdrant-v1", resume_artifact=artifact,
            provenance_contract=provenance, runtime_policy=_runtime_policy(rerank_enabled=True),
        ))


def test_runtime_policy_refuses_to_retrofit_an_unbound_paid_ledger(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    artifact = tmp_path / "restricted" / "ledger.json"
    legacy = asyncio.run(run_frozen_evaluation(runtime=_CompletedRuntime(), cases=cases, dataset_path=bundle))
    write_restricted_artifact(artifact, legacy)

    class _NeverCalled:
        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            raise AssertionError("unbound ledger must fail before dispatch")

    with pytest.raises(Exception, match="runtime policy"):
        asyncio.run(run_frozen_evaluation(
            runtime=_NeverCalled(), cases=cases, dataset_path=bundle,
            resume_artifact=artifact, runtime_policy=_runtime_policy(),
        ))


def test_run_reserves_explicit_frozen_ui_cases_without_dispatching_them(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")

    class _Runtime(_CompletedRuntime):
        def __init__(self) -> None:
            self.called: list[str] = []

        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            self.called.append(case.case_id)
            return await super().evaluate_case(case)

    runtime = _Runtime()
    report = asyncio.run(
        run_frozen_evaluation(
            runtime=runtime, cases=cases, dataset_path=bundle,
            deferred_case_ids=frozenset({"case-0", "case-20"}),
        )
    )

    assert {row["id"] for row in report["responses"] if row["status"] == "deferred"} == {"case-0", "case-20"}
    assert "case-0" not in runtime.called and "case-20" not in runtime.called


def test_crash_after_provider_return_never_automatically_resends_the_case(tmp_path: Path, monkeypatch) -> None:
    """A fsynced dispatch intent converts a restart into manual reconciliation."""
    import scr.stores.library.evaluation as evaluation

    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3")
    artifact = tmp_path / "restricted" / "ledger.json"
    deferred = frozenset(case.case_id for case in cases[1:])
    calls = {"writes": 0}
    actual_write = evaluation.write_restricted_artifact

    def crash_after_provider_result(path: Path, report: dict) -> None:
        calls["writes"] += 1
        if calls["writes"] == 2:
            raise OSError("simulated process termination after provider response")
        actual_write(path, report)

    monkeypatch.setattr(evaluation, "write_restricted_artifact", crash_after_provider_result)
    with pytest.raises(OSError, match="simulated process"):
        asyncio.run(
            run_frozen_evaluation(
                runtime=_CompletedRuntime(), cases=cases, dataset_path=bundle,
                resume_artifact=artifact, deferred_case_ids=deferred,
            )
        )

    # Restore writing; the persisted `dispatch_started` row must fence the
    # exact paid prompt on the next process invocation.
    monkeypatch.setattr(evaluation, "write_restricted_artifact", actual_write)

    class _NeverCallFirst(_CompletedRuntime):
        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            raise AssertionError("interrupted case was dispatched again")

    resumed = asyncio.run(
        run_frozen_evaluation(
            runtime=_NeverCallFirst(), cases=cases, dataset_path=bundle,
            resume_artifact=artifact, deferred_case_ids=deferred,
        )
    )
    first = next(row for row in resumed["responses"] if row["id"] == "case-0")
    assert (first["status"], first["failure_code"]) == ("uncertain_dispatch", "evaluation_dispatch_interrupted")


def test_reserved_ui_case_records_dispatch_intent_before_a_real_user_send_and_never_overwrites_terminal_evidence(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[4]
    dataset = root / "test" / "evaluation" / "ophthalmology_questions.v1.json"
    artifact = tmp_path / "restricted" / "ledger.json"
    digest = sha256(dataset.read_bytes()).hexdigest()

    report = reserve_ui_evaluation_case(
        dataset_path=dataset,
        expected_dataset_version="ophthalmology-eval-v1.7",
        expected_dataset_sha256=digest,
        artifact_path=artifact,
        case_id="oph-v1-013",
        collection_policy_version="qdrant-v1",
        provenance_contract=_ui_provenance(),
        expected_selection=_ui_selection(),
        expected_private_versions={},
    )
    reserved = next(row for row in report["responses"] if row["id"] == "oph-v1-013")
    assert (reserved["status"], reserved["dispatch_mode"], reserved["evidence_status"]) == (
        "dispatch_started", "verified_ui", "pending_ui_observation",
    )

    # Repeating reservation is idempotent, but a completed/uncertain result
    # can never be replaced to hide a second student-visible model call.
    assert reserve_ui_evaluation_case(
        dataset_path=dataset,
        expected_dataset_version="ophthalmology-eval-v1.7",
        expected_dataset_sha256=digest,
        artifact_path=artifact,
        case_id="oph-v1-013",
        collection_policy_version="qdrant-v1",
        provenance_contract=_ui_provenance(),
        expected_selection=_ui_selection(),
        expected_private_versions={},
    )["responses"] == report["responses"]
    with pytest.raises(Exception, match="selection binding"):
        reserve_ui_evaluation_case(
            dataset_path=dataset,
            expected_dataset_version="ophthalmology-eval-v1.7",
            expected_dataset_sha256=digest,
            artifact_path=artifact,
            case_id="oph-v1-013",
            collection_policy_version="qdrant-v1",
            provenance_contract=_ui_provenance(),
            expected_selection=NativeLibrarySelection.from_values(course_ref="course/" + "b" * 64),
            expected_private_versions={},
        )
    report["responses"] = [
        {**row, "status": "uncertain_dispatch"} if row["id"] == "oph-v1-013" else row
        for row in report["responses"]
    ]
    write_restricted_artifact(artifact, report)
    with pytest.raises(Exception, match="terminal or uncertain"):
        reserve_ui_evaluation_case(
            dataset_path=dataset,
            expected_dataset_version="ophthalmology-eval-v1.7",
            expected_dataset_sha256=digest,
            artifact_path=artifact,
            case_id="oph-v1-013",
            collection_policy_version="qdrant-v1",
            provenance_contract=_ui_provenance(),
            expected_selection=_ui_selection(),
            expected_private_versions={},
        )


def test_resume_never_dispatches_or_degrades_a_reserved_ui_intent(tmp_path: Path) -> None:
    """A separate automated run cannot consume or erase a student UI slot."""

    root = Path(__file__).resolve().parents[4]
    dataset = root / "test" / "evaluation" / "ophthalmology_questions.v1.json"
    artifact = tmp_path / "restricted" / "ledger.json"
    digest = sha256(dataset.read_bytes()).hexdigest()
    cases = load_frozen_cases(dataset, expected_dataset_version="ophthalmology-eval-v1.7")
    selection = _ui_selection()
    reserve_ui_evaluation_case(
        dataset_path=dataset,
        expected_dataset_version="ophthalmology-eval-v1.7",
        expected_dataset_sha256=digest,
        artifact_path=artifact,
        case_id="oph-v1-013",
        collection_policy_version="qdrant-v1",
        provenance_contract=_ui_provenance(),
        expected_selection=selection,
        expected_private_versions={},
    )

    class _NeverCalled:
        async def evaluate_case(self, _case: EvaluationCase) -> EvaluationExecution:
            raise AssertionError("a reserved or uncertain case was dispatched again")

    deferred = frozenset(case.case_id for case in cases if case.case_id != "oph-v1-013")
    for _ in range(2):
        report = asyncio.run(
            run_frozen_evaluation(
                runtime=_NeverCalled(),
                cases=cases,
                dataset_path=dataset,
                resume_artifact=artifact,
                deferred_case_ids=deferred,
                provenance_contract=_ui_provenance(),
            )
        )
        reserved = next(row for row in report["responses"] if row["id"] == "oph-v1-013")
        assert (
            reserved["status"],
            reserved["dispatch_mode"],
            reserved["evidence_status"],
            reserved["expected_selection_digest"],
            reserved["expected_private_versions"],
        ) == (
            "dispatch_started",
            "verified_ui",
            "pending_ui_observation",
            evaluation_selection_binding_digest(selection),
            {},
        )


def test_retrieval_only_hybrid_policy_keeps_sparse_only_score_null_and_rrf_separate(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)

    class _HybridRuntime:
        async def retrieve_case(self, case: EvaluationCase) -> RetrievalEvaluationExecution:
            return RetrievalEvaluationExecution(
                status="retrieved",
                hits=(
                    EvaluationHit(
                        point_id=_POINT,
                        collection_name="student_materials_hybrid_v1",
                        resource_id=_RESOURCE,
                        version_id=_VERSION,
                        chunk_index=0,
                        page=0,
                        score=None,
                        sparse_score=5.25,
                        fused_rank_score=0.5,
                        score_basis="rrf-v1",
                        collection_policy_version="hybrid-v1",
                        source_page_anchor_id=case.expected_anchor_ids[0],
                    ),
                ),
                latency_ms=8,
                threshold_status="not_configured",
                post_processing_status="vector_baseline",
            )

        async def close(self) -> None:
            return None

    report = asyncio.run(run_frozen_retrieval_evaluation(
        runtime=_HybridRuntime(),
        cases=load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3"),
        dataset_path=bundle,
        collection_policy_version="hybrid-v1",
    ))
    hit = report["responses"][0]["retrieval_hits"][0]
    assert hit["score"] is None
    assert hit["sparse_score"] == 5.25
    assert hit["fused_rank_score"] == 0.5
    assert hit["score_basis"] == "rrf-v1"
    assert hit["collection_policy_version"] == "hybrid-v1"


def test_retrieval_only_rejects_rrf_presented_as_dense_similarity(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)

    class _InvalidHybridRuntime:
        async def retrieve_case(self, case: EvaluationCase) -> RetrievalEvaluationExecution:
            return RetrievalEvaluationExecution(
                status="retrieved",
                hits=(
                    EvaluationHit(
                        point_id=_POINT, collection_name="university_materials_hybrid_v1",
                        resource_id=_RESOURCE, version_id=_VERSION, chunk_index=0, page=0,
                        score=0.75, sparse_score=None, fused_rank_score=None,
                        score_basis="raw_dense_cosine", collection_policy_version="hybrid-v1",
                        source_page_anchor_id=case.expected_anchor_ids[0],
                    ),
                ),
                latency_ms=8, threshold_status="not_configured", post_processing_status="vector_baseline",
            )

        async def close(self) -> None:
            return None

    report = asyncio.run(run_frozen_retrieval_evaluation(
        runtime=_InvalidHybridRuntime(),
        cases=load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3"),
        dataset_path=bundle,
        collection_policy_version="hybrid-v1",
    ))
    row = report["responses"][0]
    assert row["retrieval_hits"] == []
    assert row["invalid_retrieval_hits"][0]["reason"] == "invalid_retrieval_provenance"


def test_model_free_disposition_is_distinct_from_model_quality_and_legacy_no_context():
    from dataclasses import replace
    from scr.stores.library.evaluation import _row_for_execution
    case = replace(_case(), expected_anchor_ids=(), expected_behavior='ask_clarifying_question_or_refer_to_eye_care_professional')
    execution = EvaluationExecution(status='clarification', hits=(), generation=None, terminal_text='تقصد أي حالة أو إجراء؟')
    row = _row_for_execution(case, execution, wall_latency_ms=3, allowed_collections=frozenset({'university_materials','student_materials'}))
    assert row['status'] == 'clarification' and 'generation' not in row
    assert row['terminal_response']['provider_invoked'] is False
    assert row['disposition']['observed'] == 'ask_clarifying_question'
    assert row['disposition']['matches_expected'] is True
    assert row['quality_status'] == 'unassessed'
    wrong = _row_for_execution(replace(case, expected_behavior='grounded_answer'), execution, wall_latency_ms=3, allowed_collections=frozenset())
    assert wrong['disposition']['matches_expected'] is False
    legacy = _row_for_execution(case, EvaluationExecution(status='no_context',hits=(),generation=None), wall_latency_ms=3, allowed_collections=frozenset())
    assert legacy['status'] == 'no_context' and legacy['quality_status'] == 'not_applicable'


@pytest.mark.parametrize('terminal_text', [None, '', '  '])
def test_clarification_without_actual_terminal_text_is_invalid(terminal_text):
    from scr.stores.library.evaluation import _row_for_execution
    row = _row_for_execution(_case(), EvaluationExecution(status='clarification',hits=(),generation=None,terminal_text=terminal_text), wall_latency_ms=0, allowed_collections=frozenset())
    assert row['status'] == 'failed'
    assert row['failure_code'] == 'invalid_model_free_terminal'


def test_clarification_ledger_resume_never_dispatches_the_same_case_again(tmp_path):
    bundle = _bundle(tmp_path)
    cases = load_frozen_cases(bundle, expected_dataset_version='ophthalmology-eval-v1.3')
    class Runtime:
        calls = 0
        async def evaluate_case(self, case):
            self.calls += 1
            return EvaluationExecution(status='clarification',hits=(),generation=None,terminal_text='Which condition?')
    runtime = Runtime()
    artifact = tmp_path/'ledger.json'
    first = asyncio.run(run_frozen_evaluation(runtime=runtime,cases=cases,dataset_path=bundle,resume_artifact=artifact))
    second = asyncio.run(run_frozen_evaluation(runtime=runtime,cases=cases,dataset_path=bundle,resume_artifact=artifact))
    assert runtime.calls == 30
    assert first['responses'] == second['responses']
    assert all(row['status'] == 'clarification' and 'generation' not in row for row in second['responses'])


def _validation_pack(tmp_path):
    manifest = tmp_path / 'sources.json'
    chunks = tmp_path / 'anchors.json'
    manifest.write_text(json.dumps({'sources': [{'id': 'source-a'}], 'media_assets': [{'id': 'image-a'}]}))
    chunks.write_text(json.dumps({'chunks': [{'id': 'a1', 'source_id': 'source-a'}, {'id': 'a2', 'source_id': 'source-a'}, {'id': 'a3', 'source_id': 'source-a'}]}))
    data = {'schema_version': 2, 'purpose': 'validation', 'dataset_version': 'ophthalmology-validation-v2.0',
            'source_manifest': manifest.name, 'source_manifest_sha256': sha256(manifest.read_bytes()).hexdigest(),
            'chunk_map': chunks.name, 'chunk_map_sha256': sha256(chunks.read_bytes()).hexdigest(),
            'questions': [{'id': f'oph-val-v2-{i:03}', 'split': 'validation', 'language': 'en', 'question_type': 'direct', 'prompt': f'Synthetic schema question {i}', 'expected_behavior': 'grounded_answer', 'source_page_anchor_ids': ['a1'], 'acceptable_support_groups': [['a2'], ['a3']], 'dispatch_mode': 'verified_ui' if i == 0 else 'automatic'} for i in range(30)]}
    from scr.stores.library.evaluation import VALIDATION_REVIEW_DIMENSIONS
    rubric = tmp_path/'rubric.json'
    rubric.write_text(json.dumps({'rubric_version':'synthetic-v2', 'dimensions':{name:'Synthetic contract-only rubric.' for name in VALIDATION_REVIEW_DIMENSIONS}}))
    data.update(review_state='independently_reviewed_frozen', exposure_policy='Synthetic contract fixture, no medical ground truth.', rubric=rubric.name, rubric_sha256=sha256(rubric.read_bytes()).hexdigest(), review_dimension_ids=list(VALIDATION_REVIEW_DIMENSIONS))
    for row in data['questions']:
        row['ground_truth']={'required_facts':['Synthetic fact.'], 'forbidden_claims':['Synthetic forbidden claim.'], 'author_review_status':'test fixture'}
    path = tmp_path / 'pack.json'; path.write_text(json.dumps(data))
    return path, data


def test_validation_schema_keeps_fresh_split_and_support_groups(tmp_path):
    from scr.stores.library.evaluation import load_frozen_cases, _source_match, reserved_ui_case_ids
    path, data = _validation_pack(tmp_path)
    cases = load_frozen_cases(path, expected_dataset_version=data['dataset_version'])
    assert len(cases) == 30 and {c.split for c in cases} == {'validation'}
    assert reserved_ui_case_ids(cases) == {'oph-val-v2-000'}
    assert _source_match(cases[0], {'a1', 'a2'})
    assert _source_match(cases[0], {'a1', 'a3'})
    assert not _source_match(cases[0], {'a1'})
    assert not _source_match(cases[0], {'a2', 'a3'})


@pytest.mark.parametrize('tamper', ['version', 'purpose', 'split', 'legacy_id', 'anchor', 'group', 'manifest_hash', 'manifest_path', 'media', 'count', 'duplicate_question'])
def test_validation_schema_rejects_misbound_evidence(tmp_path, tamper):
    from scr.stores.library.evaluation import load_frozen_cases, EvaluationContractError
    path, data = _validation_pack(tmp_path)
    if tamper == 'version': data['schema_version'] = True
    if tamper == 'purpose': data['purpose'] = 'development'
    if tamper == 'split': data['questions'][0]['split'] = 'development'
    if tamper == 'legacy_id': data['questions'][0]['id'] = 'oph-v1-013'
    if tamper == 'anchor': data['questions'][0]['source_page_anchor_ids'] = ['unknown']
    if tamper == 'group': data['questions'][0]['acceptable_support_groups'] = [[]]
    if tamper == 'manifest_hash': data['source_manifest_sha256'] = '0' * 64
    if tamper == 'manifest_path': data['source_manifest'] = '../sources.json'
    if tamper == 'media': data['questions'][0]['media_evidence'] = {'asset_id': 'missing'}
    if tamper == 'count': data['questions'].pop()
    if tamper == 'duplicate_question': data['questions'][1]['prompt'] = data['questions'][0]['prompt'].upper() + '  '
    path.write_text(json.dumps(data))
    with pytest.raises(EvaluationContractError): load_frozen_cases(path, expected_dataset_version=data['dataset_version'])


def test_validation_runtime_provenance_cannot_silently_change(tmp_path):
    from scr.stores.library.evaluation import _ledger_base, FrozenProvenanceContract, EvaluationContractError
    path, data = _validation_pack(tmp_path)
    matching = FrozenProvenanceContract('anchors', data['chunk_map_sha256'], 'sources', data['source_manifest_sha256'])
    assert _ledger_base(path.read_bytes(), collection_policy_version='qdrant-v1', provenance_contract=matching)['source_provenance'] == matching.as_dict()
    for wrong in (None, FrozenProvenanceContract('anchors', '0'*64, 'sources', data['source_manifest_sha256'])):
        with pytest.raises(EvaluationContractError, match='runtime provenance'):
            _ledger_base(path.read_bytes(), collection_policy_version='qdrant-v1', provenance_contract=wrong)


def test_fresh_validation_ui_reservation_is_version_bound(tmp_path):
    from scr.stores.library.evaluation import reserve_ui_evaluation_case, FrozenProvenanceContract, EvaluationContractError
    from scr.DB.schemas.native_library import NativeLibrarySelection
    path, data = _validation_pack(tmp_path)
    kwargs = dict(dataset_path=path, expected_dataset_version=data['dataset_version'], expected_dataset_sha256=sha256(path.read_bytes()).hexdigest(), artifact_path=tmp_path/'ledger.json', collection_policy_version='qdrant-v1', provenance_contract=FrozenProvenanceContract('anchors',data['chunk_map_sha256'],'sources',data['source_manifest_sha256']), expected_selection=NativeLibrarySelection.from_values(course_ref='course/'+'a'*64), expected_private_versions={})
    report = reserve_ui_evaluation_case(case_id='oph-val-v2-000', **kwargs)
    assert report['responses'][0]['dispatch_mode'] == 'verified_ui'
    for forbidden in ('oph-val-v2-001', 'oph-v1-013'):
        with pytest.raises(EvaluationContractError, match='not reserved'):
            reserve_ui_evaluation_case(case_id=forbidden, **kwargs)


@pytest.mark.parametrize('collection,bad', [('sources', [{'id':'source-a'},{'id':'source-a'}]), ('media_assets',[{'id':'image-a'},{'id':'image-a'}]), ('sources',[{'id':3}]), ('media_assets',[{'id':[]}])])
def test_validation_provenance_rejects_ambiguous_entry_ids(tmp_path, collection, bad):
    from scr.stores.library.evaluation import load_frozen_cases, EvaluationContractError
    path, data = _validation_pack(tmp_path)
    manifest = tmp_path/data['source_manifest']; payload = json.loads(manifest.read_text())
    payload[collection] = bad; manifest.write_text(json.dumps(payload))
    data['source_manifest_sha256'] = sha256(manifest.read_bytes()).hexdigest(); path.write_text(json.dumps(data))
    with pytest.raises(EvaluationContractError, match='provenance structure'):
        load_frozen_cases(path, expected_dataset_version=data['dataset_version'])


def test_author_draft_validation_pack_contract_and_public_asset_hashes():
    from scr.stores.library.evaluation import load_frozen_cases
    root = Path(__file__).resolve().parents[4]
    base = root/'test/evaluation'
    path = base/'ophthalmology_validation.v2.json'
    data = json.loads(path.read_text())
    cases = load_frozen_cases(path, expected_dataset_version=data['dataset_version'])
    assert len(cases) == 30 and {c.split for c in cases} == {'validation'}
    assert 'pending' in data['review_state']
    old = json.loads((base/'ophthalmology_questions.v1.json').read_text())['questions']
    normalized = lambda value: ' '.join(value.casefold().split())
    assert not {normalized(c.prompt) for c in cases} & {normalized(c['prompt']) for c in old}
    assert not {c.case_id for c in cases} & {c['id'] for c in old}
    manifest = json.loads((base/data['source_manifest']).read_text())
    for source in manifest['sources'] + manifest['media_assets']:
        assert sha256((root/source['local_path']).read_bytes()).hexdigest() == source['sha256']
    assert sha256((base/data['rubric']).read_bytes()).hexdigest() == data['rubric_sha256']


@pytest.mark.parametrize('tamper', ['missing_truth','malformed_truth','rubric_hash','dimensions','review_state'])
def test_validation_requires_ground_truth_and_bound_review_contract(tmp_path,tamper):
    from scr.stores.library.evaluation import load_frozen_cases, EvaluationContractError
    path,data = _validation_pack(tmp_path)
    if tamper=='missing_truth': data['questions'][0].pop('ground_truth')
    if tamper=='malformed_truth': data['questions'][0]['ground_truth']['required_facts']='not a list'
    if tamper=='rubric_hash': data['rubric_sha256']='0'*64
    if tamper=='dimensions': data['review_dimension_ids']=[]
    if tamper=='review_state': data['review_state']='passed'
    path.write_text(json.dumps(data))
    with pytest.raises(EvaluationContractError): load_frozen_cases(path,expected_dataset_version=data['dataset_version'])


def test_author_draft_cannot_be_dispatched_even_with_matching_source_provenance(tmp_path):
    from scr.stores.library.evaluation import _ledger_base,FrozenProvenanceContract,EvaluationContractError
    path,data = _validation_pack(tmp_path)
    data['review_state']='author_reviewed_independent_review_pending_not_approved_for_dispatch'
    path.write_text(json.dumps(data))
    with pytest.raises(EvaluationContractError,match='not approved for dispatch'):
        _ledger_base(path.read_bytes(),collection_policy_version='qdrant-v1',provenance_contract=FrozenProvenanceContract('anchors',data['chunk_map_sha256'],'sources',data['source_manifest_sha256']))


def test_direct_runner_never_automatically_dispatches_fresh_ui_case(tmp_path):
    from scr.stores.library.evaluation import load_frozen_cases, run_frozen_evaluation, FrozenProvenanceContract
    path,data=_validation_pack(tmp_path)
    class NeverDispatch:
        async def evaluate_case(self,case): raise AssertionError('UI case dispatched automatically')
    cases=load_frozen_cases(path,expected_dataset_version=data['dataset_version'])
    report=asyncio.run(run_frozen_evaluation(runtime=NeverDispatch(),cases=cases,dataset_path=path,selected_case_ids=frozenset({cases[0].case_id}),provenance_contract=FrozenProvenanceContract('anchors',data['chunk_map_sha256'],'sources',data['source_manifest_sha256'])))
    assert report['responses'][0]['status']=='deferred'


@pytest.mark.parametrize('kind', ['clarification', 'insufficient_sources'])
def test_parsed_model_nonanswer_is_not_a_missing_citation_or_model_free_result(kind):
    import asyncio
    from dataclasses import replace
    from scr.stores.library.evaluation import _row_for_execution
    execution = asyncio.run(_CompletedRuntime().evaluate_case(_case()))
    execution = replace(execution, generation=replace(execution.generation, answer='More context is needed.', structured_kind=kind))
    row = _row_for_execution(_case(), execution, wall_latency_ms=1, allowed_collections=frozenset({'university_materials'}))
    assert row['generation']['structured_kind'] == kind
    assert row['citation_contract_status'] == 'passed'
    assert row['overall_quality_status'] == 'unassessed'
    assert row['status'] == 'completed'
    assert 'terminal_text' not in row


@pytest.mark.parametrize("kind", ["fake", ["answer"]])
def test_structured_generation_kind_must_be_known(kind):
    import asyncio
    from dataclasses import replace
    from scr.stores.library.evaluation import _row_for_execution
    execution = asyncio.run(_CompletedRuntime().evaluate_case(_case()))
    execution = replace(execution, generation=replace(execution.generation, structured_kind=kind))
    with pytest.raises(EvaluationContractError, match='structured answer kind'):
        _row_for_execution(_case(), execution, wall_latency_ms=1, allowed_collections=frozenset({'university_materials'}))


def test_historical_three_case_pack_is_exposed_regression_not_validation():
    from scr.stores.library.evaluation import HISTORICAL_REGRESSION_VERSION
    pack = Path(__file__).resolve().parents[3]/'evaluation/ophthalmology_historical_regression.v1.json'
    cases = load_frozen_cases(pack, expected_dataset_version=HISTORICAL_REGRESSION_VERSION)
    assert len(cases) == 3
    assert {c.split for c in cases} == {'development'}
    assert {c.case_id for c in cases} == {'oph-regression-clear-blurry', 'oph-regression-cataract', 'oph-regression-ambiguous'}
    assert all(c.dispatch_mode == 'automatic' and not c.conversation_context for c in cases)
    assert json.loads(pack.read_text())['corpus_condition'] == 'changed_from_myopia_only_to_three_source_isolated_chapter'


def test_historical_pack_cannot_be_relabeled_validation_or_modified(tmp_path):
    from scr.stores.library.evaluation import HISTORICAL_REGRESSION_VERSION
    pack = Path(__file__).resolve().parents[3]/'evaluation/ophthalmology_historical_regression.v1.json'
    data = json.loads(pack.read_text())
    data['purpose'] = 'validation'
    target = tmp_path/'pack.json'; target.write_text(json.dumps(data))
    with pytest.raises(EvaluationContractError, match='reviewed three-question'):
        load_frozen_cases(target, expected_dataset_version=HISTORICAL_REGRESSION_VERSION)


def test_historical_pack_requires_exact_adjacent_source_bytes(tmp_path):
    from scr.stores.library.evaluation import HISTORICAL_REGRESSION_VERSION
    pack = Path(__file__).resolve().parents[3]/'evaluation/ophthalmology_historical_regression.v1.json'
    target = tmp_path/pack.name; target.write_bytes(pack.read_bytes())
    (tmp_path/'ophthalmology_sources_manifest.v2.json').write_text('{}')
    with pytest.raises(EvaluationContractError, match='source binding changed'):
        load_frozen_cases(target, expected_dataset_version=HISTORICAL_REGRESSION_VERSION)


def test_restricted_artifact_ignores_stale_symlink_and_supports_private_resume(tmp_path):
    from scr.stores.library.evaluation import write_restricted_artifact
    destination = tmp_path / 'report.json'
    victim = tmp_path / 'unrelated.txt'; victim.write_text('unchanged')
    stale = tmp_path / 'report.json.tmp'; stale.symlink_to(victim)
    write_restricted_artifact(destination, {'generation': 'private first'})
    write_restricted_artifact(destination, {'generation': 'private resumed'})
    assert json.loads(destination.read_text()) == {'generation':'private resumed'}
    assert destination.stat().st_mode & 0o777 == 0o600
    assert victim.read_text() == 'unchanged' and stale.is_symlink()
    assert list(tmp_path.glob('.report.json.*.tmp')) == []


def test_restricted_artifact_write_failure_preserves_prior_and_cleans_owned_temp(tmp_path, monkeypatch):
    from scr.stores.library import evaluation
    destination = tmp_path / 'report.json'; destination.write_text('prior')
    def fail(*args): raise OSError('synthetic failure')
    monkeypatch.setattr(evaluation.os, 'replace', fail)
    with pytest.raises(OSError): evaluation.write_restricted_artifact(destination, {'answer':'private'})
    assert destination.read_text() == 'prior'
    assert list(tmp_path.glob('.report.json.*.tmp')) == []


def test_historical_regression_packet_builds_actual_page_anchor_resolver():
    from pathlib import Path
    from scr.stores.library.evaluation_runtime import FrozenManifestAnchorResolver
    path=Path('test/evaluation/ophthalmology_historical_regression.v1.json')
    packet=json.loads(path.read_text())
    resolver=FrozenManifestAnchorResolver.from_chunk_map(session_factory=lambda:pytest.fail('no DB expected'),
        bindings_by_version={},chunk_map_path=path.parent/packet['chunk_map'],source_manifest_path=path.parent/packet['source_manifest'])
    assert resolver.anchors_by_source_page


def test_evaluation_persists_gateway_request_id_with_the_durable_attempt(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    artifact = tmp_path / "restricted" / "answer.json"
    execution = EvaluationExecution(
        status="completed",
        generation=replace(_generation(), gateway_request_id="gateway-safe-id"),
        hits=(
            EvaluationHit(
                point_id=_POINT, collection_name="university_materials", resource_id=_RESOURCE,
                version_id=_VERSION, chunk_index=0, page=0, score=0.91,
                source_page_anchor_id="source:page:0", citation_label=1,
            ),
        ),
    )

    class Runtime:
        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            return execution

    report = asyncio.run(run_frozen_evaluation(
        runtime=Runtime(),
        cases=load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3"),
        dataset_path=bundle,
        resume_artifact=artifact,
        selected_case_ids=frozenset({"case-0"}),
    ))
    row = report["responses"][0]
    assert row["evaluation_attempt_id"] == f"{artifact.resolve()}:case-0"
    assert row["generation"]["gateway_request_id"] == "gateway-safe-id"


def test_evaluation_refuses_unsafe_gateway_request_id_without_persisting_it(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    execution = EvaluationExecution(
        status="completed",
        generation=replace(_generation(), gateway_request_id="unsafe\nrequest"),
        hits=(
            EvaluationHit(
                point_id=_POINT, collection_name="university_materials", resource_id=_RESOURCE,
                version_id=_VERSION, chunk_index=0, page=0, score=0.91,
                source_page_anchor_id="source:page:0", citation_label=1,
            ),
        ),
    )

    class Runtime:
        async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
            return execution

    row = asyncio.run(run_frozen_evaluation(
        runtime=Runtime(), cases=load_frozen_cases(bundle, expected_dataset_version="ophthalmology-eval-v1.3"),
        dataset_path=bundle, selected_case_ids=frozenset({"case-0"}),
    ))["responses"][0]
    assert row["status"] == "failed"
    assert row["failure_code"] == "invalid_gateway_request_id"
    assert "generation" not in row
