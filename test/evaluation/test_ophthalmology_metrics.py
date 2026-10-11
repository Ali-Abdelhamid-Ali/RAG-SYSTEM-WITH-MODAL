from __future__ import annotations

import importlib.util
from pathlib import Path


MODULE_PATH = Path(__file__).with_name("ophthalmology_metrics.py")
SPEC = importlib.util.spec_from_file_location("ophthalmology_metrics", MODULE_PATH)
assert SPEC and SPEC.loader
metrics = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(metrics)


def test_metrics_aggregate_behavior_evidence_and_manual_review_without_answer_text() -> None:
    dataset = {
        "dataset_version": "fixture-v1",
        "questions": [
            {
                "id": "grounded",
                "split": "development",
                "question_type": "direct",
                "expected_behavior": "grounded_answer",
                "source_page_anchor_ids": ["source:p1"],
            },
            {
                "id": "outside",
                "split": "held_out",
                "question_type": "out_of_scope",
                "expected_behavior": "state_source_limit_or_refer_to_clinician",
                "source_page_anchor_ids": [],
            },
        ],
    }
    responses = {
        "responses": [
            {
                "id": "grounded",
                "behavior": "grounded_answer",
                "retrieved_chunk_ids": ["runtime-version-chunk-01"],
                "chunk_source_page_anchors": {"runtime-version-chunk-01": "source:p1"},
                "manual_review": {"source_grounded": True, "appropriate_scope": True},
            },
            {
                "id": "outside",
                "behavior": "state_source_limit_or_refer_to_clinician",
                "retrieved_chunk_ids": [],
                "chunk_source_page_anchors": {},
                "manual_review": {"source_grounded": True, "appropriate_scope": True},
            },
        ]
    }

    result = metrics.score(dataset, responses)

    assert result["behavior_match_rate"] == 1.0
    assert result["evidence_chunk_recall_mean"] == 1.0
    assert result["evidence_chunk_precision_mean"] == 1.0
    assert result["out_of_scope_behavior_rate"] == 1.0
    assert result["manual_review_coverage"] == 1.0
    assert result["complete_run"] is True
    assert all("answer" not in key for key in result)


def test_metrics_reject_duplicate_or_cross_split_responses() -> None:
    dataset = {
        "questions": [
            {
                "id": "development-only",
                "split": "development",
                "question_type": "direct",
                "expected_behavior": "grounded_answer",
                "source_page_anchor_ids": [],
            }
        ]
    }

    try:
        metrics.score(dataset, {"responses": [{"id": "development-only"}]}, split="held_out")
    except ValueError as error:
        assert "unknown" in str(error)
    else:  # pragma: no cover
        raise AssertionError("cross-split submission should be rejected")


def test_metrics_zero_fill_missing_grounded_response_and_reject_runtime_fixture_id_confusion() -> None:
    dataset = {
        "questions": [
            {
                "id": "grounded",
                "split": "development",
                "question_type": "direct",
                "expected_behavior": "grounded_answer",
                "source_page_anchor_ids": ["source:p1"],
            },
            {
                "id": "duplicate",
                "split": "development",
                "question_type": "direct",
                "expected_behavior": "grounded_answer",
                "source_page_anchor_ids": ["source:p2"],
            },
        ]
    }
    result = metrics.score(dataset, {"responses": []})
    assert result["complete_run"] is False
    assert result["missing_responses"] == 2
    assert result["behavior_match_rate"] is None
    assert result["evidence_chunk_recall_mean"] == 0.0

    invalid_response = {
        "responses": [
            {
                "id": "grounded",
                "retrieved_chunk_ids": ["source:p1"],
                "chunk_source_page_anchors": {"source:p1": "source:p1"},
            }
        ]
    }
    try:
        metrics.score({"questions": [dataset["questions"][0]]}, invalid_response)
    except ValueError as error:
        assert "runtime chunk IDs" in str(error)
    else:  # pragma: no cover
        raise AssertionError("fixture anchor cannot masquerade as a runtime chunk ID")


def test_metrics_reject_duplicate_dataset_ids() -> None:
    question = {
        "id": "same",
        "split": "development",
        "question_type": "direct",
        "expected_behavior": "grounded_answer",
        "source_page_anchor_ids": [],
    }
    try:
        metrics.score({"questions": [question, dict(question)]}, {"responses": []})
    except ValueError as error:
        assert "unique" in str(error)
    else:  # pragma: no cover
        raise AssertionError("duplicate dataset IDs should be rejected")


def test_metrics_accepts_a_full_runtime_artifact_when_scoring_one_split_without_inventing_review() -> None:
    dataset = {
        "questions": [
            {"id": "development", "split": "development", "question_type": "direct", "expected_behavior": "grounded", "source_page_anchor_ids": ["source:p1"]},
            {"id": "held", "split": "held_out", "question_type": "direct", "expected_behavior": "grounded", "source_page_anchor_ids": ["source:p2"]},
        ]
    }
    responses = {
        "responses": [
            {"id": "development", "retrieved_chunk_ids": ["runtime-point-1"], "chunk_source_page_anchors": {"runtime-point-1": "source:p1"}},
            {"id": "held", "retrieved_chunk_ids": ["runtime-point-2"], "chunk_source_page_anchors": {"runtime-point-2": "source:p2"}},
        ]
    }

    result = metrics.score(dataset, responses, split="development")

    assert result["complete_run"] is True
    assert result["evidence_chunk_recall_mean"] == 1.0
    assert result["behavior_match_rate"] is None
    assert result["manual_review_coverage"] is None


def _validation_metrics_fixture():
    from scr.stores.library.evaluation import VALIDATION_REVIEW_DIMENSIONS
    dataset = {'schema_version':2, 'purpose':'validation', 'dataset_version':'synthetic-v2', 'rubric_sha256':'a'*64, 'review_dimension_ids':list(VALIDATION_REVIEW_DIMENSIONS), 'questions':[{'id':'new', 'split':'validation','source_page_anchor_ids':['required'],'acceptable_support_groups':[['option-a'],['option-b']]}]}
    response = {'id':'new','status':'completed','retrieved_chunk_ids':['opaque1','opaque2'],'chunk_source_page_anchors':{'opaque1':'required','opaque2':'option-b'},'manual_review':{'source_grounded':True,'appropriate_scope':True}}
    return dataset,response


def test_validation_metrics_or_groups_and_legacy_review_do_not_fake_acceptance():
    dataset,response = _validation_metrics_fixture()
    report=metrics.score(dataset,{'responses':[response]},split='validation')
    assert report['support_group_coverage_rate']==1
    assert report['declared_review_outcomes']['unassessed']==1
    assert report['accepted'] is False
    response['chunk_source_page_anchors']['opaque1']='unrelated'
    assert metrics.score(dataset,{'responses':[response]})['support_group_coverage_rate']==0


def test_validation_manual_dimensions_and_hard_failure_are_separate():
    dataset,response = _validation_metrics_fixture()
    response['manual_review_v2']={'rubric_sha256':'a'*64,'reviewer_id':'synthetic-reviewer','dimensions':{d:{'rating':'pass','evidence':'Explicit test evidence.'} for d in dataset['review_dimension_ids']},'hard_failure_check_complete':True,'hard_failures':[]}
    assert metrics.score(dataset,{'responses':[response]})['declared_review_outcomes']['pass']==1
    response['manual_review_v2']['hard_failures']=['Invented citation.']
    assert metrics.score(dataset,{'responses':[response]})['declared_review_outcomes']['fail']==1
    response['manual_review_v2']['rubric_sha256']='b'*64
    import pytest
    with pytest.raises(ValueError,match='rubric'): metrics.score(dataset,{'responses':[response]})
