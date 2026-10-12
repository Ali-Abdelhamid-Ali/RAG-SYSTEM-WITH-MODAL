"""Explicit, hash-pinned development calibration; never an automatic cutoff."""
from dataclasses import dataclass
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re

from scr.gpu_modal.bge_reranker_v2_m3_inference.model_provenance import MODEL_REVISION
from .retrieval_context import RERANK_QUERY_CONSTRUCTION, reranker_relevance_from_raw_score


@dataclass(frozen=True)
class RerankerCalibration:
    min_relevance: float
    version: str
    evidence_sha256: str
    development_dataset_sha256: str


def load_reranker_calibration() -> RerankerCalibration | None:
    enabled = os.getenv("RAVEN_LIBRARY_RERANK_CALIBRATION_ENABLED", "false").lower().strip()
    if enabled in {"", "false", "0", "no", "off"}:
        return None
    if enabled not in {"true", "1", "yes", "on"}:
        raise ValueError("invalid reranker calibration enable flag")
    expected = os.getenv("RAVEN_LIBRARY_RERANK_CALIBRATION_SHA256", "")
    if re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise ValueError("reranker calibration requires a pinned artifact")
    try:
        path = Path(os.environ["RAVEN_LIBRARY_RERANK_CALIBRATION_PATH"])
        if path.stat().st_size > 16384:
            raise ValueError("oversized calibration")
        raw = path.read_bytes()
        value = _strict_json(raw)
    except (OSError, KeyError, ValueError):
        raise ValueError("reranker calibration artifact is unavailable") from None
    if sha256(raw).hexdigest() != expected:
        raise ValueError("reranker calibration artifact hash mismatch")
    # Legacy formats refuse by name before the shape check, whatever their keys.
    if isinstance(value, dict) and value.get("format") == "reranker-calibration-v1":
        raise ValueError("reranker calibration legacy opaque evidence is refused; re-derive under v3")
    # v2 thresholds were derived from raw scores of the labelled search query;
    # the reranker now reads the bare question (M9.7), so they cannot apply.
    if isinstance(value, dict) and value.get("format") == "reranker-calibration-v2":
        raise ValueError("reranker calibration v2 scores predate bare-question reranking; re-derive under v3")
    if not isinstance(value, dict) or set(value) != {
        "format", "model_revision", "transform", "version", "min_relevance",
        "evidence_sha256", "development_dataset_sha256", "split", "rerank_query_construction",
    }:
        raise ValueError("reranker calibration artifact shape is invalid")
    score = value["min_relevance"]
    try:
        finite_score = type(score) in (int, float) and math.isfinite(float(score))
    except (OverflowError, ValueError):
        finite_score = False
    if (value["format"] != "reranker-calibration-v3" or value["model_revision"] != MODEL_REVISION
        or value["rerank_query_construction"] != RERANK_QUERY_CONSTRUCTION
        or value["transform"] != "sigmoid-v1" or value["split"] != "development"
        or not isinstance(value["version"], str) or not value["version"].strip() or len(value["version"]) > 128
        or isinstance(score, bool) or not isinstance(score, (int, float)) or not finite_score or not 0 <= score <= 1
        or any(not isinstance(value[key], str) or re.fullmatch(r"[0-9a-f]{64}", value[key]) is None
               for key in ("evidence_sha256", "development_dataset_sha256"))):
        raise ValueError("reranker calibration provenance is invalid")
    try:
        evidence_path = Path(os.environ["RAVEN_LIBRARY_RERANK_CALIBRATION_EVIDENCE_PATH"])
        if evidence_path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("oversized evidence")
        evidence = evidence_path.read_bytes()
    except (OSError, KeyError, ValueError):
        raise ValueError("reranker calibration evidence is unavailable") from None
    if sha256(evidence).hexdigest() != value["evidence_sha256"]:
        raise ValueError("reranker calibration evidence hash mismatch")
    _load_reviewed_development_evidence(evidence, value)
    return RerankerCalibration(float(score), value["version"], value["evidence_sha256"], value["development_dataset_sha256"])


def _load_reviewed_development_evidence(raw: bytes, artifact: dict) -> None:
    positive, negative = validate_development_evidence(raw, artifact)
    if not positive or not negative or not max(negative) < artifact['min_relevance'] <= min(positive):
        raise ValueError('reranker calibration evidence has no empirical development separation for this cutoff')


def validate_development_evidence(raw: bytes, artifact: dict, *, dataset_bytes: bytes | None = None) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """Validate development identities/scores and return labelled score groups.

    Review labels are external assertions pinned by bytes. This is not a
    semantic entailment grader or proof of how the evidence was collected.

    Raw reranker scores depend on the exact text the reranker read (M9.7), so
    the evidence itself names that construction (``rerank_query_construction``)
    and carries, per case, the hash of the rerank query its scores were taken
    on (``rerank_prompt_sha256``).  This loader cannot recompute that hash: it
    has no question text.  ``tools/evaluate_chunk_reranking.propose_calibration``
    binds it to the signed capture's ``rerank_query_sha256``.
    """
    from uuid import UUID
    from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as EMBEDDING_REVISION

    try:
        evidence = _strict_json(raw)
        if dataset_bytes is None:
            dataset_path = Path(os.environ['RAVEN_LIBRARY_RERANK_CALIBRATION_DATASET_PATH'])
            if dataset_path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError('oversized dataset')
            dataset_bytes = dataset_path.read_bytes()
        if len(dataset_bytes) > 4 * 1024 * 1024 or len(raw) > 4 * 1024 * 1024:
            raise ValueError('oversized development evidence')
        if sha256(dataset_bytes).hexdigest() != artifact['development_dataset_sha256']:
            raise ValueError('dataset hash mismatch')
        dataset = _strict_json(dataset_bytes)
    except (OSError, KeyError, ValueError, UnicodeError):
        raise ValueError('reranker calibration development dataset/evidence is unavailable or mismatched') from None
    # v1 evidence scored the labelled search query, before bare-question
    # reranking; it refuses by name, before the shape check, whatever its keys.
    if isinstance(evidence, dict) and evidence.get('format') == 'reranker-development-evidence-v1':
        raise ValueError('reranker development evidence v1 predates bare-question reranking; re-derive under v2')
    if (not isinstance(dataset, dict) or set(dataset) != {'format','split','review_status','cases'}
        or dataset['format'] != 'reranker-development-labels-v1' or dataset['split'] != 'development'
        or dataset['review_status'] != 'reviewed_development_labels'
        or not isinstance(evidence, dict) or set(evidence) != {'format','split','development_dataset_sha256','embedding_revision','model_revision','transform','rerank_query_construction','cases'}
        or evidence['format'] != 'reranker-development-evidence-v2' or evidence['split'] != 'development'
        or evidence['rerank_query_construction'] != RERANK_QUERY_CONSTRUCTION
        or evidence['rerank_query_construction'] != artifact['rerank_query_construction']
        or evidence['development_dataset_sha256'] != artifact['development_dataset_sha256']
        or evidence['embedding_revision'] != EMBEDDING_REVISION or evidence['model_revision'] != MODEL_REVISION
        or evidence['transform'] != 'sigmoid-v1'):
        raise ValueError('reranker calibration development evidence provenance is invalid')

    identity_fields = {'resource_id','version_id','chunk_index','source_page_anchor_id','text_sha256'}
    def digest(value):
        return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None
    def identity(candidate):
        try:
            if any(not isinstance(candidate[key], str) for key in ('resource_id','version_id')):
                raise ValueError()
            resource, version = UUID(candidate['resource_id']), UUID(candidate['version_id'])
            index = candidate['chunk_index']
            if (type(index) is not int or index < 0 or not digest(candidate['text_sha256'])
                or not isinstance(candidate['source_page_anchor_id'], str)
                or not 1 <= len(candidate['source_page_anchor_id']) <= 256):
                raise ValueError()
            return resource, version, index
        except (ValueError, KeyError, TypeError):
            raise ValueError('reranker calibration evidence candidate identity is invalid') from None
    def cases_by_id(value, keys):
        if not isinstance(value, list) or not 1 <= len(value) <= 500:
            raise ValueError('reranker calibration evidence cases are invalid')
        result = {}
        for case in value:
            if (not isinstance(case, dict) or set(case) != keys
                or not isinstance(case['id'], str) or not 1 <= len(case['id']) <= 128
                or case['id'] in result or any(not digest(case[key]) for key in keys if key.endswith('_sha256'))
                or not isinstance(case['candidates'], list) or not 1 <= len(case['candidates']) <= 50):
                raise ValueError('reranker calibration evidence cases are invalid')
            result[case['id']] = case
        return result
    labels = cases_by_id(dataset['cases'], {'id','prompt_sha256','candidates'})
    observed = cases_by_id(evidence['cases'], {'id','prompt_sha256','rerank_prompt_sha256','candidates'})
    if labels.keys() != observed.keys():
        raise ValueError('reranker calibration evidence case set differs from development labels')
    positive, negative = [], []
    for case_id, labelled in labels.items():
        measured = observed[case_id]
        if labelled['prompt_sha256'] != measured['prompt_sha256']:
            raise ValueError('reranker calibration evidence query differs from development labels')
        candidates = {}
        for candidate in labelled['candidates']:
            if not isinstance(candidate, dict) or set(candidate) != identity_fields | {'relevant'} or type(candidate['relevant']) is not bool:
                raise ValueError('reranker calibration evidence labels are invalid')
            key = identity(candidate)
            if key in candidates:
                raise ValueError('reranker calibration evidence duplicates a candidate')
            candidates[key] = candidate
        seen = set()
        for candidate in measured['candidates']:
            if not isinstance(candidate, dict) or set(candidate) != identity_fields | {'raw_score','relevance'}:
                raise ValueError('reranker calibration evidence scores are invalid')
            key = identity(candidate)
            if key in seen or key not in candidates:
                raise ValueError('reranker calibration evidence candidate set differs from labels')
            seen.add(key)
            label = candidates[key]
            if any(candidate[field] != label[field] for field in ('source_page_anchor_id','text_sha256')):
                raise ValueError('reranker calibration evidence source differs from labels')
            try:
                raw_score, relevance = candidate['raw_score'], candidate['relevance']
                if any(isinstance(v, bool) or not isinstance(v, (int,float)) for v in (raw_score,relevance)):
                    raise ValueError()
                raw_score, relevance = float(raw_score), float(relevance)
                if not math.isfinite(raw_score) or not math.isfinite(relevance):
                    raise ValueError()
                derived = reranker_relevance_from_raw_score(raw_score)
                if not math.isclose(relevance, derived, rel_tol=0, abs_tol=1e-12):
                    raise ValueError()
            except (ValueError, OverflowError, TypeError):
                raise ValueError('reranker calibration evidence raw/sigmoid scores are invalid') from None
            (positive if label['relevant'] else negative).append(derived)
        if seen != candidates.keys():
            raise ValueError('reranker calibration evidence omits labelled candidates')
    return tuple(positive), tuple(negative)


def _strict_json(raw: bytes):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate calibration JSON field')
            result[key] = value
        return result
    def reject_constant(value):
        raise ValueError('non-finite calibration JSON value')
    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject_constant)
