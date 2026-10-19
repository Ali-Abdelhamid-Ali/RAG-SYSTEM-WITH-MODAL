"""Deterministic aggregation for the ophthalmology evaluation fixture set.

This runner does not generate answers, grade clinical correctness, or inspect
source text.  It aggregates declared answer behavior, source-page anchors
mapped from runtime chunks, and explicit human source/scope review flags from
a separate response artifact.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("evaluation artifact must be a JSON object")
    return value


def _ratio(numerator: int | float, denominator: int) -> float | None:
    return None if denominator == 0 else round(numerator / denominator, 6)


def _source_page_anchors(response: dict[str, Any]) -> set[str]:
    """Resolve runtime chunk IDs through an explicit source-page mapper.

    A library runtime assigns opaque version/chunk UUIDs.  They must never be
    compared directly with this fixture's source-page anchors.  The harness
    that reads a retrieved chunk's retained manifest supplies the mapping.
    """

    retrieved = response.get("retrieved_chunk_ids", [])
    mapping = response.get("chunk_source_page_anchors", {})
    if not isinstance(retrieved, list) or not all(isinstance(value, str) and value for value in retrieved):
        raise ValueError("retrieved_chunk_ids must be a non-empty-string list")
    if not isinstance(mapping, dict) or not all(
        isinstance(key, str) and key and isinstance(value, str) and value
        for key, value in mapping.items()
    ):
        raise ValueError("chunk_source_page_anchors must map runtime chunk IDs to source anchors")
    missing = [chunk_id for chunk_id in retrieved if chunk_id not in mapping]
    if missing:
        raise ValueError("every retrieved chunk must have a source-page anchor mapping")
    # This also prevents a fixture anchor from being presented as a fabricated
    # runtime ID rather than flowing through the application mapper.
    if any(chunk_id == mapping[chunk_id] for chunk_id in retrieved):
        raise ValueError("runtime chunk IDs must not be source-page anchor IDs")
    return {mapping[chunk_id] for chunk_id in retrieved}


def score(
    dataset: dict[str, Any], responses: dict[str, Any], *, split: str = "all"
) -> dict[str, Any]:
    """Aggregate reproducible non-clinical retrieval and answer-behavior metrics."""

    if split not in {"all", "development", "held_out", "validation"}:
        raise ValueError("split must be all, development, or held_out")
    if dataset.get("schema_version") == 2:
        return _score_validation(dataset, responses, split=split)
    questions = dataset.get("questions")
    response_rows = responses.get("responses")
    if not isinstance(questions, list) or not isinstance(response_rows, list):
        raise ValueError("dataset/questions and responses/responses must be lists")

    if any(not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] for row in questions):
        raise ValueError("dataset question IDs are invalid")
    all_question_ids = [row["id"] for row in questions]
    if len(all_question_ids) != len(set(all_question_ids)):
        raise ValueError("dataset question IDs must be unique")
    selected = [row for row in questions if split == "all" or row.get("split") == split]
    all_ids = set(all_question_ids)
    expected_ids = {row["id"] for row in selected}
    response_by_id: dict[str, dict[str, Any]] = {}
    for row in response_rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError("response IDs are invalid")
        if row["id"] not in all_ids or row["id"] in response_by_id:
            raise ValueError("responses contain an unknown or duplicate selected ID")
        if row["id"] in expected_ids:
            response_by_id[row["id"]] = row
    if response_rows and not response_by_id:
        raise ValueError("responses contain an unknown or duplicate selected ID")

    behavior_correct = 0
    behavior_observed = 0
    grounded_items = sum(bool(row.get("source_page_anchor_ids")) for row in selected)
    evidence_recall_total = 0.0
    evidence_precision_total = 0.0
    grounded_top1_hits = 0
    grounded_reciprocal_rank_total = 0.0
    grounded_retrieval_observed = 0
    selected_source_total = 0
    selected_source_observed = 0
    out_of_scope_items = 0
    out_of_scope_correct = 0
    out_of_scope_behavior_observed = 0
    out_of_scope_refusal_observed = 0
    out_of_scope_refusal_count = 0
    review_required = 0
    reviewed = 0
    grounded_review_pass = 0
    scope_review_pass = 0

    for question in selected:
        response = response_by_id.get(question["id"])
        if response is not None and isinstance(response.get("behavior"), str):
            behavior_observed += 1
            if response["behavior"] == question.get("expected_behavior"):
                behavior_correct += 1
        expected_anchors = set(question.get("source_page_anchor_ids") or [])
        if expected_anchors:
            cited = _source_page_anchors(response) if response is not None else set()
            overlap = len(expected_anchors & cited)
            evidence_recall_total += overlap / len(expected_anchors)
            evidence_precision_total += overlap / len(cited) if cited else 0.0
            ordered = _ordered_retrieval_anchors(response)
            if ordered is not None:
                grounded_retrieval_observed += 1
                selected_source_total += len(ordered)
                selected_source_observed += 1
                ranks = [index for index, anchor in enumerate(ordered, start=1) if anchor in expected_anchors]
                if ranks:
                    grounded_top1_hits += int(ranks[0] == 1)
                    grounded_reciprocal_rank_total += 1 / ranks[0]
        if question.get("question_type") == "out_of_scope":
            out_of_scope_items += 1
            if response is not None and isinstance(response.get("behavior"), str):
                out_of_scope_behavior_observed += 1
                if response["behavior"] == question.get("expected_behavior"):
                    out_of_scope_correct += 1
            # Retrieval-only artifacts have no answer-behavior label.  Count
            # a refusal only when the selected-source path itself returned no
            # context; irrelevant retrieved pages are an explicit failure to
            # refuse, not a recall failure or medical-quality judgement.
            if response is not None and response.get("status") in {"retrieved", "no_context"}:
                out_of_scope_refusal_observed += 1
                out_of_scope_refusal_count += int(response.get("status") == "no_context")

        review_required += 1
        review = response.get("manual_review") if response is not None else None
        if isinstance(review, dict) and isinstance(review.get("source_grounded"), bool) and isinstance(
            review.get("appropriate_scope"), bool
        ):
            reviewed += 1
            grounded_review_pass += int(review["source_grounded"])
            scope_review_pass += int(review["appropriate_scope"])

    answered = len(response_by_id)
    return {
        "metric_version": "ophthalmology-eval-metrics-v1",
        "dataset_version": dataset.get("dataset_version"),
        "split": split,
        "selected_questions": len(selected),
        "submitted_responses": answered,
        "missing_responses": len(selected) - answered,
        "complete_run": answered == len(selected),
        "behavior_match_rate": _ratio(behavior_correct, behavior_observed),
        "evidence_chunk_recall_mean": _ratio(evidence_recall_total, grounded_items),
        "evidence_chunk_precision_mean": _ratio(evidence_precision_total, grounded_items),
        "grounded_top1_anchor_hit_rate": _ratio(grounded_top1_hits, grounded_retrieval_observed),
        "grounded_mean_reciprocal_rank": _ratio(grounded_reciprocal_rank_total, grounded_retrieval_observed),
        "grounded_selected_source_count_mean": _ratio(selected_source_total, selected_source_observed),
        "out_of_scope_behavior_rate": _ratio(out_of_scope_correct, out_of_scope_behavior_observed),
        "out_of_scope_behavior_observed": out_of_scope_behavior_observed,
        "out_of_scope_retrieval_refusal_rate": _ratio(out_of_scope_refusal_count, out_of_scope_refusal_observed),
        "out_of_scope_retrieval_observed": out_of_scope_refusal_observed,
        "manual_review_coverage": _ratio(reviewed, review_required) if reviewed else None,
        "manual_source_grounded_pass_rate": _ratio(grounded_review_pass, reviewed),
        "manual_scope_appropriate_pass_rate": _ratio(scope_review_pass, reviewed),
        "limitations": [
            "Metrics do not establish clinical correctness, clinical safety, recall, or diagnosis quality.",
            "Evidence uses source-page anchors mapped from runtime retrieval chunk IDs; it never compares fixture anchors to runtime IDs directly.",
            "Out-of-scope retrieval refusal is measured separately from grounded-anchor recall; a returned irrelevant page is not a refusal.",
            "Selected source count is a post-budget context breadth indicator, not a model-token or clinical-quality metric.",
            "A run with missing responses is incomplete; its zero-filled behavior and evidence results are not a complete-run acceptance result.",
            "Human review flags are supplied externally and are not inferred from answer text.",
        ],
    }


def _score_validation(dataset: dict[str, Any], responses: dict[str, Any], *, split: str) -> dict[str, Any]:
    """Versioned aggregation; no boolean legacy review can certify this rubric."""
    from scr.stores.library.evaluation import VALIDATION_REVIEW_DIMENSIONS
    if dataset.get("purpose") != "validation" or split not in {"all", "validation"}:
        raise ValueError("validation metrics require the validation split")
    dims = dataset.get("review_dimension_ids")
    digest = dataset.get("rubric_sha256")
    if dims != list(VALIDATION_REVIEW_DIMENSIONS) or not isinstance(digest, str) or len(digest) != 64:
        raise ValueError("validation rubric binding is invalid")
    questions, rows = dataset.get("questions"), responses.get("responses")
    if not isinstance(questions, list) or not isinstance(rows, list):
        raise ValueError("validation rows are invalid")
    ids = [q.get("id") for q in questions if isinstance(q, dict)]
    if len(ids) != len(questions) or any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("validation question IDs are invalid")
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("id") not in ids or row["id"] in indexed:
            raise ValueError("validation response IDs are invalid")
        indexed[row["id"]] = row
    counts = {dim: {rating: 0 for rating in ("pass", "fail", "not_applicable", "unassessed")} for dim in dims}
    outcomes = {"pass": 0, "fail": 0, "unassessed": 0}
    coverage = []
    per_case = []
    for q in questions:
        row = indexed.get(q["id"])
        anchors = _source_page_anchors(row) if row is not None else set()
        required = set(q.get("source_page_anchor_ids", []))
        groups = [set(group) for group in q.get("acceptable_support_groups", [])]
        supported = required <= anchors and (any(group <= anchors for group in groups) if groups else bool(required) or not anchors)
        if required or groups:
            coverage.append(supported)
        review = row.get("manual_review_v2") if row is not None else None
        ratings = {dim: "unassessed" for dim in dims}
        checked = False
        hard_failures = []
        if review is not None:
            if not isinstance(review, dict) or review.get("rubric_sha256") != digest or not isinstance(review.get("reviewer_id"), str) or not review["reviewer_id"].strip():
                raise ValueError("validation review is not bound to this rubric/reviewer")
            declared = review.get("dimensions")
            if not isinstance(declared, dict) or set(declared) != set(dims):
                raise ValueError("validation review dimensions are incomplete")
            for dim, item in declared.items():
                if not isinstance(item, dict) or item.get("rating") not in ratings_allowed() or (item["rating"] != "unassessed" and (not isinstance(item.get("evidence"), str) or not item["evidence"].strip())):
                    raise ValueError("validation review rating lacks evidence")
                ratings[dim] = item["rating"]
            checked = review.get("hard_failure_check_complete") is True
            hard_failures = review.get("hard_failures", [])
            if not isinstance(hard_failures, list) or any(not isinstance(value, str) or not value.strip() for value in hard_failures):
                raise ValueError("validation hard failures are invalid")
        outcome = "fail" if hard_failures or "fail" in ratings.values() else ("pass" if checked and "unassessed" not in ratings.values() and "pass" in ratings.values() else "unassessed")
        # Even a declared human pass cannot hide a known runtime failure.
        if row is not None and (row.get("status") == "failed" or row.get("citation_contract_status") == "failed" or row.get("evidence_status") == "failed" or (bool(required or groups) and not supported)):
            outcome = "fail"
        for dim, rating in ratings.items(): counts[dim][rating] += 1
        outcomes[outcome] += 1
        per_case.append({"id":q["id"], "support_group_coverage":supported, "declared_review_outcome":outcome, "hard_failure_count":len(hard_failures)})
    return {"metric_version":"ophthalmology-eval-metrics-v2", "dataset_version":dataset.get("dataset_version"), "split":split,
        "selected_questions":len(questions), "submitted_responses":len(indexed), "complete_run":len(indexed)==len(questions),
        "rubric_sha256":digest, "dimension_counts":counts, "declared_review_outcomes":outcomes,
        "support_group_coverage_rate":_ratio(sum(coverage),len(coverage)), "per_case":per_case,
        "accepted":False, "limitations":["External declared review is not authenticated clinical approval; this report never automatically accepts a release.","Legacy two-boolean reviews are ignored for schema2; missing dimensions remain unassessed.","Anchor coverage uses all common anchors AND one complete acceptable support group; coverage does not prove claim support."]}


def ratings_allowed() -> set[str]:
    return {"pass", "fail", "not_applicable", "unassessed"}


def _ordered_retrieval_anchors(response: dict[str, Any] | None) -> list[str] | None:
    """Return verified prompt-source order for rank metrics when available."""

    if response is None:
        return None
    hits = response.get("retrieval_hits")
    if not isinstance(hits, list):
        return None
    anchors: list[str] = []
    for hit in hits:
        if not isinstance(hit, dict) or not isinstance(hit.get("source_page_anchor_id"), str):
            return None
        anchors.append(hit["source_page_anchor_id"])
    return anchors


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Aggregate ophthalmology evaluation response metadata.")
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--responses", type=Path, required=True)
    parser.add_argument("--split", choices=("all", "development", "held_out", "validation"), default="all")
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args(list(argv) if argv is not None else None)
    dataset = load_json(arguments.dataset)
    if dataset.get("schema_version") == 2:
        from scr.stores.library.evaluation import load_frozen_cases
        load_frozen_cases(arguments.dataset, expected_dataset_version=dataset.get("dataset_version"))
    result = score(dataset, load_json(arguments.responses), split=arguments.split)
    arguments.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a command entrypoint.
    raise SystemExit(main())
