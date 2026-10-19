"""Rerank frozen public chunk candidates from an existing cache only.

This diagnostic never dispatches a model.  It deliberately labels its historic
per-document cache as provenance-incomplete: the cache has no independently
bound reranker revision and scores every supplied chunk rather than the actual
signed retrieval candidate set.  It therefore cannot certify end-to-end
retrieval→reranker quality or activate an index policy.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import math
from pathlib import Path

from tools.evaluate_semantic_chunking import CACHE, ROOT, RERANK_QUERY_CONSTRUCTION, _QUERY_MODES, case_slice_metrics, evaluation_query, evaluation_rerank_query, load_signed_retrieval_rerank_capture, signed_capture_summary


def _metrics(rows):
    n = len(rows)
    if not n:
        return {"n": 0, "mrr": None, "recall_at_1": None, "recall_at_5": None}
    return {
        "n": n,
        "mrr": sum(1 / row["evidence_rank"] if row["evidence_rank"] else 0 for row in rows) / n,
        "recall_at_1": sum(row["evidence_rank"] == 1 for row in rows) / n,
        "recall_at_5": sum(row["evidence_rank"] is not None and row["evidence_rank"] <= 5 for row in rows) / n,
    }


def _rows_by_split(rows, questions_by_id):
    result = {}
    for split in ("development", "held_out"):
        selected = [row for row in rows if row["split"] == split]
        result[split] = {**_metrics(selected), "slices": case_slice_metrics(selected, questions_by_id)}
    return result


def _held_out_comparison(*, baseline, selected):
    baseline_metrics = baseline["metrics"]["held_out"]
    selected_metrics = selected["metrics"]["held_out"]
    recall_regression = selected_metrics["recall_at_5"] < baseline_metrics["recall_at_5"]
    mrr_regression = selected_metrics["mrr"] < baseline_metrics["mrr"]
    return {
        "baseline": baseline["name"],
        "selected": selected["name"],
        "baseline_metrics": baseline_metrics,
        "selected_metrics": selected_metrics,
        "recall_at_5_regression": recall_regression,
        "mrr_regression": mrr_regression,
        "promotion_status": "not_supported_by_held_out_evidence" if recall_regression or mrr_regression else "no_regression_observed_in_this_replay",
        "activation": "never_changed_by_evaluator",
        "end_to_end_retrieval_rerank": "not_measured: historic scores cover all chunk documents, not actual signed retrieval candidates",
    }


def _cached_rerank(cache, body):
    key = sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    try:
        result = cache[key]
    except KeyError:
        raise RuntimeError("reranker cache is incomplete; evaluator does not dispatch an unsigned diagnostic model request") from None
    if not isinstance(result, dict) or result.get("model") != "bge-reranker-v2-m3":
        raise ValueError("cached reranker response is invalid")
    values = result.get("data")
    if not isinstance(values, list):
        raise ValueError("cached reranker response is invalid")
    values = sorted(values, key=lambda item: item.get("index") if isinstance(item, dict) else -1)
    if [item.get("index") for item in values] != list(range(len(body["documents"]))):
        raise ValueError("cached reranker response is invalid")
    if not all(isinstance(item.get("relevance_score"), (int, float)) and not isinstance(item.get("relevance_score"), bool) and math.isfinite(item["relevance_score"]) for item in values):
        raise ValueError("cached reranker response is invalid")
    return values



def _bounded_input(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024:
        raise ValueError("calibration input exceeds the offline size limit")
    return data


def propose_calibration(*, dataset_path: Path, evidence_path: Path, captures: dict[str, Path],
                        questions: dict, expected_policy_sha256: str) -> dict:
    """Propose a development-only separating cutoff; never authorize activation.

    Review labels and captures remain external assertions. Byte/identity checks
    do not attest signed collection, label truth, or clinical generalization.
    """
    import re
    from scr.stores.library.reranker_calibration import _strict_json, validate_development_evidence
    if not isinstance(expected_policy_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", expected_policy_sha256) is None:
        raise ValueError("expected calibration chunk policy is invalid")
    dataset_raw, evidence_raw = _bounded_input(dataset_path), _bounded_input(evidence_path)
    dataset_sha = sha256(dataset_raw).hexdigest()
    positive, negative = validate_development_evidence(evidence_raw,
        {"development_dataset_sha256": dataset_sha, "rerank_query_construction": RERANK_QUERY_CONSTRUCTION},
        dataset_bytes=dataset_raw)
    dataset, evidence = _strict_json(dataset_raw), _strict_json(evidence_raw)
    observed = {case["id"]: case for case in evidence["cases"]}
    if set(captures) != set(observed):
        raise ValueError("calibration capture case set differs from reviewed development evidence")
    capture_hashes = {}
    manifests = set()
    for case in dataset["cases"]:
        case_id = case["id"]
        question = questions.get(case_id)
        if not isinstance(question, dict) or question.get("split") != "development":
            raise ValueError("calibration requires known development questions, never validation")
        capture_raw = _bounded_input(captures[case_id])
        _strict_json(capture_raw)  # reject duplicate keys before shared structural validation
        capture = load_signed_retrieval_rerank_capture(
            captures[case_id], query=evaluation_query(question, mode="runtime_parity"),
            rerank_query=evaluation_rerank_query(question, mode="runtime_parity"),
        )
        if case["prompt_sha256"] != capture.query_sha256:
            raise ValueError("calibration query hash does not match capture")
        # The scores are only meaningful for the text the reranker read (M9.7).
        if observed[case_id]["rerank_prompt_sha256"] != capture.rerank_query_sha256:
            raise ValueError("calibration rerank query hash does not match capture")
        scored = {(row["resource_id"], row["version_id"], row["chunk_index"]): row for row in observed[case_id]["candidates"]}
        if len(capture.candidates) != len(scored):
            raise ValueError("calibration capture candidate set differs from evidence")
        raw_scores = dict(capture.raw_reranker_scores)
        for candidate in capture.candidates:
            row = scored.get((str(candidate.resource_id), str(candidate.version_id), candidate.chunk_index))
            if (row is None or row["text_sha256"] != candidate.text_sha256
                or candidate.chunk_policy_sha256 != expected_policy_sha256
                or float(row["raw_score"]) != raw_scores[candidate.point_id]):
                raise ValueError("calibration capture policy/source/score binding mismatch")
            manifests.add(candidate.extraction_manifest_sha256)
        capture_hashes[case_id] = sha256(capture_raw).hexdigest()
    summary = {"format": "reranker-calibration-proposal-v1", "split": "development",
        "status": "unseparable", "activation": "never_changed", "quality_status": "unassessed",
        "review_required": True, "provenance": "structurally_validated_external_assertions",
        "development_dataset_sha256": dataset_sha, "evidence_sha256": sha256(evidence_raw).hexdigest(),
        "capture_sha256_by_case": capture_hashes, "chunk_policy_sha256": expected_policy_sha256,
        "extraction_manifest_sha256": sorted(manifests), "embedding_revision": evidence["embedding_revision"],
        "model_revision": evidence["model_revision"], "transform": "sigmoid-v1",
        "rerank_query_construction": RERANK_QUERY_CONSTRUCTION,
        "positive_count": len(positive), "negative_count": len(negative)}
    if positive and negative and max(negative) < min(positive):
        # Choosing the positive boundary avoids rounding a midpoint down onto
        # max-negative when adjacent binary floats leave no interior value.
        summary.update(status="development_proposal_needs_review", min_relevance=min(positive),
                       max_negative=max(negative), min_positive=min(positive))
    return summary


def _write_calibration_proposal(path: Path, proposal: dict) -> None:
    import os
    import tempfile
    if proposal["status"] != "development_proposal_needs_review":
        raise ValueError("unseparable development scores produce no proposal artifact")
    approved = os.getenv("RAVEN_LIBRARY_RERANK_CALIBRATION_PATH")
    if approved and path.resolve() == Path(approved).resolve():
        raise ValueError("proposal must not target the approved calibration path")
    fd, temporary = tempfile.mkstemp(prefix=".calibration-proposal-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(proposal, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)  # atomic, no overwrite, mode 0600
    finally:
        Path(temporary).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--contextual", action="store_true")
    parser.add_argument("--offline", action="store_true", help="accepted for compatibility; cache-only replay is mandatory")
    parser.add_argument("--output", help="new report name under .cache/semantic-chunking")
    parser.add_argument("--query-mode", choices=_QUERY_MODES, default="historical_raw", help="historical cache key format or actual runtime query construction")
    parser.add_argument("--signed-capture", help="validate one future signed retrieval→reranker capture without dispatching")
    parser.add_argument("--capture-question-id", help="frozen question ID used to reconstruct the runtime query for --signed-capture")
    parser.add_argument("--calibration-labels", type=Path)
    parser.add_argument("--calibration-evidence", type=Path)
    parser.add_argument("--calibration-capture", action="append", default=[], metavar="CASE_ID=PATH")
    parser.add_argument("--expected-policy-sha256")
    parser.add_argument("--calibration-proposal", type=Path)
    args = parser.parse_args()
    calibration = any((args.calibration_labels, args.calibration_evidence, args.calibration_capture,
                       args.expected_policy_sha256, args.calibration_proposal))
    if calibration:
        if not all((args.calibration_labels, args.calibration_evidence, args.calibration_capture,
                    args.expected_policy_sha256, args.calibration_proposal)) or args.signed_capture or args.capture_question_id or args.contextual or args.output:
            parser.error("calibration requires labels/evidence/captures/policy/proposal and cannot combine other modes")
        captures = {}
        for binding in args.calibration_capture:
            case_id, separator, path = binding.partition("=")
            if not separator or not case_id or not path or case_id in captures:
                parser.error("calibration capture requires unique CASE_ID=PATH bindings")
            captures[case_id] = Path(path)
        questions = json.loads((ROOT / "test/evaluation/ophthalmology_questions.v1.json").read_text())["questions"]
        development = {question["id"]: question for question in questions if question["split"] == "development"}
        proposal = propose_calibration(dataset_path=args.calibration_labels, evidence_path=args.calibration_evidence,
            captures=captures, questions=development, expected_policy_sha256=args.expected_policy_sha256)
        if proposal["status"] == "development_proposal_needs_review":
            _write_calibration_proposal(args.calibration_proposal, proposal)
        print(json.dumps({"status": proposal["status"], "positive_count": proposal["positive_count"],
                          "negative_count": proposal["negative_count"], "activation": "never_changed"}), flush=True)
        return
    questions = json.loads((ROOT / "test/evaluation/ophthalmology_questions.v1.json").read_text())["questions"]
    questions = [question for question in questions if question["gold_evidence"].get("source_page_anchor_id")]
    questions_by_id = {question["id"]: question for question in questions}
    if args.signed_capture or args.capture_question_id:
        if not args.signed_capture or not args.capture_question_id or args.query_mode != "runtime_parity":
            parser.error("--signed-capture and --capture-question-id require --query-mode runtime_parity")
        try:
            question = questions_by_id[args.capture_question_id]
        except KeyError:
            parser.error("--capture-question-id is not a frozen source-anchored question")
        capture = load_signed_retrieval_rerank_capture(
            Path(args.signed_capture), query=evaluation_query(question, mode="runtime_parity"),
            rerank_query=evaluation_rerank_query(question, mode="runtime_parity"),
        )
        print(json.dumps(signed_capture_summary(capture), sort_keys=True), flush=True)
        return
    # Historical replay alone depends on the selected-policy cache.  A signed
    # capture validator is intentionally standalone and must not read it.
    selected = json.loads((CACHE / "selected-policy.json").read_text())["name"]
    default = "rerank-contextual-exploratory-v4.json" if args.contextual else "rerank-frozen-v3.json"
    out = CACHE / (args.output or default)
    if out.exists():
        raise ValueError("evidence output exists; choose a new name")
    report = {
        "scope": "offline cached per-document reranker diagnostic; no generation, Raven, Qdrant, or signed retrieval execution",
        "cache_provenance": "legacy_unbound_reranker_revision",
        "candidate_scope": "all frozen chunk documents per question; not an actual retrieval candidate union",
        "selected": selected,
        "selection_frozen_before_held_out": not args.contextual,
        "offline_replay": True,
        "query_mode": args.query_mode,
        "query_construction_parity": args.query_mode == "runtime_parity",
        "runs": [],
    }
    cache_path = CACHE / "rerank-cache.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    for name in ["recursive_700_200", selected]:
        prefix = "comparison-v4-contextual-development" if args.contextual else "comparison-v3-development"
        chunks = json.loads((CACHE / f"{prefix}-{name}-chunks.json").read_text())
        if len(chunks) > 50:
            raise ValueError("reranker diagnostic candidate cap exceeded")
        texts = [chunk["metadata"].get("retrieval_text", chunk["text"]) for chunk in chunks]
        rows = []
        for question in questions:
            # The reranker reads the bare-question construction (M9.7).  In
            # ``historical_raw`` this is the historical key text unchanged; in
            # ``runtime_parity`` the cache keys change, so a replay fails closed
            # ("reranker cache is incomplete") until scores are re-captured.
            query = evaluation_rerank_query(question, mode=args.query_mode)
            body = {"model": "bge-reranker-v2-m3", "query": query, "documents": texts}
            values = _cached_rerank(cache, body)
            order = sorted(values, key=lambda item: (-item["relevance_score"], item["index"]))
            gold = question["gold_evidence"]
            source = gold["source_page_anchor_id"].split(":")[0]
            quote = " ".join(gold["quote_anchor"].split()).casefold()
            valid = [index for index, chunk in enumerate(chunks) if chunk["metadata"]["source"] == source and quote in " ".join(chunk["text"].split()).casefold()]
            rank = next((rank + 1 for rank, item in enumerate(order) if item["index"] in valid), None)
            rows.append({"question_id": question["id"], "split": question["split"], "evidence_rank": rank, "anchor_present": bool(valid), "top5": order[:5]})
        metrics = _rows_by_split(rows, questions_by_id)
        record = {"name": name, "metrics": metrics, "rows": rows}
        report["runs"].append(record)
        out.write_text(json.dumps(report, indent=2))
        print(name, json.dumps({split: {key: value for key, value in value.items() if key != "slices"} for split, value in metrics.items()}), flush=True)
    by_name = {run["name"]: run for run in report["runs"]}
    report["held_out_comparison"] = _held_out_comparison(baseline=by_name["recursive_700_200"], selected=by_name[selected])
    out.write_text(json.dumps(report, indent=2))
    print("Saved", out, flush=True)


if __name__ == "__main__":
    main()
