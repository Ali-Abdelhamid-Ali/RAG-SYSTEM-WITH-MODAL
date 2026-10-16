"""Explicit, isolated construction for the frozen public evaluation runner."""
from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any
from uuid import UUID

from sqlalchemy import inspect, text

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.DB.schemas.native_library import NativeLibrarySelection
from scr.integrations.raven_chat_service import MedMoHttpChatClient, RavenChatServiceSettings
from scr.integrations.raven_job_service import compose_native_library_context, native_image_prompt_contract_evidence
from scr.shared.service_auth import ServiceAuthSettings
from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as HYBRID_MODEL_REVISION
from scr.gpu_modal.bge_reranker_v2_m3_inference.model_provenance import MODEL_REVISION as RERANKER_MODEL_REVISION

from .evaluation import (
    HISTORICAL_REGRESSION_VERSION,
    EvaluationCase,
    EvaluationContractError,
    FrozenProvenanceContract,
    approved_evaluation_collections,
    load_frozen_cases,
    load_frozen_provenance_contract,
    run_frozen_evaluation,
    reserved_ui_case_ids,
    run_frozen_query_rewrite_evaluation,
    run_frozen_retrieval_evaluation,
    write_restricted_artifact,
)
from .evaluation_budget import require_configured_v2_budget
from .evaluation_runtime import (
    FrozenManifestAnchorResolver,
    FrozenSourceVersionBinding,
    InjectedControlBinding,
    IsolatedNativeLibraryEvaluationRuntime,
    RetainedEvaluationControlResolver,
)


_RESERVED_UI_CASES = frozenset({"oph-v1-013", "oph-v1-040"})
# ``20261015_retrieval_cited`` adds ``retrieval_results.cited``, which the
# evaluation evidence reader now loads with every ``RetrievalResult`` entity.
# Each older head lacks the column, so the required head is the only one
# accepted.  ``20261016_drop_trace_tables`` (M8.2) dropped
# ``retrieval_results.model_run_id`` and the trace tables; the head the code
# is written for is now that one.  ``20261017_library_lms_content`` (M13)
# adds the LMS library columns the ORM now loads with every node/resource.
# ``20261018_course_selection`` (M13 T15) adds the conversation
# course choice the ORM now loads with every conversation-state row.
# ``20261019_library_lms_sync_job`` (M13 T12) adds the LMS sync job scope
# column the ORM now loads with every library job row.
# The owned browser-session migration is the current complete schema head.
_EVALUATION_SCHEMA_HEAD = "20261020_student_feedback_events"
_EVALUATION_SCHEMA_HEADS = frozenset({_EVALUATION_SCHEMA_HEAD})
_EVALUATION_REQUIRED_SCOPE_COLUMN = "rag_library_selection_scope_digest"
_EVALUATION_POLICY_PATH_ENV = "RAVEN_EVALUATION_POLICY_PATH"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CALIBRATION_VERSION = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")


def write_signed_retrieval_rerank_capture(*, artifact_path: Path, execution: object) -> dict[str, object]:
    """Atomically create one opaque, structurally-verifiable capture artifact."""
    if getattr(execution, "capture_status", None) != "captured_pending_export":
        raise EvaluationContractError("retrieval capture provenance is unavailable")
    query_sha256 = getattr(execution, "capture_query_sha256", None)
    # v2 (M9.7) binds the exact reranker query beside the search query: raw
    # reranker scores depend on it, and it is the bare question, not the
    # labelled search text.
    rerank_query_sha256 = getattr(execution, "capture_rerank_query_sha256", None)
    embedding_revision = getattr(execution, "capture_embedding_revision", None)
    reranker_revision = getattr(execution, "capture_reranker_revision", None)
    candidates = getattr(execution, "capture_candidates", None)
    if (
        not all(isinstance(value, str) and _SHA256.fullmatch(value) for value in (query_sha256, rerank_query_sha256))
        or embedding_revision != HYBRID_MODEL_REVISION or reranker_revision != RERANKER_MODEL_REVISION
        or not isinstance(candidates, tuple) or not 1 <= len(candidates) <= 50
    ):
        raise EvaluationContractError("retrieval capture provenance is unavailable")
    rows: list[dict[str, object]] = []
    scores: list[dict[str, object]] = []
    for rank, candidate in enumerate(candidates, start=1):
        point_id = getattr(candidate, "point_id", None)
        resource_id = getattr(candidate, "resource_id", None)
        version_id = getattr(candidate, "version_id", None)
        chunk_index = getattr(candidate, "chunk_index", None)
        raw_score = getattr(candidate, "raw_reranker_score", None)
        digests = (getattr(candidate, "extraction_manifest_sha256", None), getattr(candidate, "chunk_policy_sha256", None), getattr(candidate, "text_sha256", None))
        try:
            finite_score = math.isfinite(float(raw_score))
        except (TypeError, ValueError, OverflowError):
            finite_score = False
        if (
            not all(isinstance(value, UUID) for value in (point_id, resource_id, version_id))
            or type(chunk_index) is not int or chunk_index < 0
            or type(getattr(candidate, "retrieval_rank", None)) is not int or candidate.retrieval_rank != rank
            or isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)) or not finite_score
            or not all(isinstance(value, str) and _SHA256.fullmatch(value) for value in digests)
        ):
            raise EvaluationContractError("retrieval capture candidate is invalid")
        rows.append({"point_id": str(point_id), "resource_id": str(resource_id), "version_id": str(version_id),
                     "chunk_index": chunk_index, "retrieval_rank": rank,
                     "extraction_manifest_sha256": digests[0], "chunk_policy_sha256": digests[1], "text_sha256": digests[2]})
        scores.append({"point_id": str(point_id), "raw_score": float(raw_score)})
    if len({row["point_id"] for row in rows}) != len(rows) or len({(row["resource_id"], row["version_id"], row["chunk_index"]) for row in rows}) != len(rows):
        raise EvaluationContractError("retrieval capture candidate is invalid")
    payload = {"format": "signed-retrieval-rerank-capture-v2", "query_mode": "runtime_parity",
               "query_sha256": query_sha256, "rerank_query_sha256": rerank_query_sha256,
               "embedding_revision": embedding_revision,
               "reranker_revision": reranker_revision, "candidates": rows, "reranker_scores": scores}
    artifact_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{artifact_path.name}.", suffix=".tmp", dir=artifact_path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, artifact_path)
        except FileExistsError as error:
            raise EvaluationContractError("retrieval capture artifact already exists") from error
        temporary.unlink()
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return payload


@dataclass(frozen=True, slots=True)
class IsolatedEvaluationMapping:
    """Non-secret mapping emitted after isolated fixture indexing succeeds.

    It intentionally stores only fixture identity and immutable catalog IDs.
    It contains neither service credentials nor source text, original paths,
    browser cookies, or an image payload.
    """

    owner_user_id: str
    site: str
    channel_id: str
    source_bindings_by_version: dict[UUID, FrozenSourceVersionBinding]
    default_selection: NativeLibrarySelection
    selections_by_case: dict[str, NativeLibrarySelection]
    collection_policy_version: str = "qdrant-v1"
    injected_controls_by_case: dict[str, InjectedControlBinding] | None = None

    @classmethod
    def from_path(cls, path: Path) -> "IsolatedEvaluationMapping":
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise EvaluationContractError("isolated evaluation mapping is invalid") from error
        if not isinstance(value, dict):
            raise EvaluationContractError("isolated evaluation mapping is invalid")
        owner, site, channel = value.get("owner_user_id"), value.get("site"), value.get("channel_id")
        if not all(isinstance(item, str) and item.strip() and len(item) <= 255 for item in (owner, site, channel)):
            raise EvaluationContractError("isolated evaluation mapping identity is invalid")
        source_bindings = _source_version_bindings(value.get("source_bindings_by_version"))
        default = _selection(value.get("default_selection"))
        per_case_raw = value.get("selections_by_case", {})
        if not isinstance(per_case_raw, dict):
            raise EvaluationContractError("isolated evaluation selections are invalid")
        per_case: dict[str, NativeLibrarySelection] = {}
        for case_id, selection in per_case_raw.items():
            if not isinstance(case_id, str) or not case_id or len(case_id) > 128:
                raise EvaluationContractError("isolated evaluation case selection is invalid")
            per_case[case_id] = _selection(selection)
        controls = _injected_control_bindings(value.get("injected_controls_by_case", {}))
        policy = value.get("collection_policy_version", "qdrant-v1")
        approved_collections = approved_evaluation_collections(policy)
        if any(binding.collection_name not in approved_collections for binding in controls.values()):
            raise EvaluationContractError("isolated evaluation control binding uses an unapproved collection")
        return cls(owner.strip(), site.strip(), channel.strip(), source_bindings, default, per_case, policy, controls)

    def selection_for_case(self, case: EvaluationCase) -> NativeLibrarySelection:
        return self.selections_by_case.get(case.case_id, self.default_selection)

    def require_runtime_policy(self, runtime_policy: dict[str, Any]) -> None:
        """Reject a paid mapping whose collection policy differs from the receipt."""
        policy = runtime_policy.get("policy") if isinstance(runtime_policy, dict) else None
        configured = policy.get("collection_policy_version") if isinstance(policy, dict) else None
        if configured != self.collection_policy_version:
            raise EvaluationContractError("evaluation mapping collection policy does not match runtime policy")

    def private_versions_for_case(self, case: EvaluationCase) -> dict[UUID, UUID]:
        """Return the one frozen active version required for each private ID.

        A private selection is not satisfied merely because another version
        happens to have matching page text.  The restricted UI ledger binds
        the selected resource to the exact reviewed version before Send.
        """
        selection = self.selection_for_case(case)
        result: dict[UUID, UUID] = {}
        for raw_resource_id in selection.private_resource_ids:
            try:
                resource_id = UUID(raw_resource_id)
            except (TypeError, ValueError) as error:
                raise EvaluationContractError("isolated evaluation private selection is invalid") from error
            versions = [
                version_id for version_id, binding in self.source_bindings_by_version.items()
                if binding.resource_id == resource_id
            ]
            if len(versions) != 1:
                raise EvaluationContractError("isolated evaluation private selection lacks one frozen version binding")
            result[resource_id] = versions[0]
        return result


def load_verified_evaluation_runtime_policy(*, require_image_prompt: bool = False) -> dict[str, Any]:
    """Bind a paid evaluator to its reviewed policy before any model call.

    The expected policy is a separate, read-only non-secret artifact.  The
    actual policy comes from the same environment resolvers used by native
    library composition; comparing the two prevents a compose overlay from
    silently falling back to defaults.  The returned value is safe to store in
    the restricted ledger: no path, endpoint, credential, or source text is
    retained.
    """

    raw_path = os.getenv(_EVALUATION_POLICY_PATH_ENV, "").strip()
    if not raw_path:
        raise EvaluationContractError("paid evaluation runtime policy is not configured")
    path = Path(raw_path)
    try:
        mode = path.stat().st_mode
        if not path.is_file() or mode & 0o077:
            raise EvaluationContractError("paid evaluation runtime policy is unavailable")
        receipt_bytes = path.read_bytes()
        expected_raw = json.loads(receipt_bytes)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EvaluationContractError("paid evaluation runtime policy is unavailable") from error
    if not isinstance(require_image_prompt, bool):
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    expected = _normalize_runtime_policy(expected_raw, require_image_prompt=require_image_prompt)
    try:
        from scr.integrations.raven_job_service import native_library_runtime_policy_evidence

        actual = _normalize_runtime_policy(
            native_library_runtime_policy_evidence(), require_image_prompt=require_image_prompt
        )
    except (TypeError, ValueError) as error:
        raise EvaluationContractError("paid evaluation runtime policy is unavailable") from error
    # Older text-only receipts predate the verified-image policy. Keep those
    # readable only when this run has no image selection; an image case must
    # carry an explicit matching prompt/processor contract.
    if not require_image_prompt and "image_prompt" not in expected:
        actual.pop("image_prompt", None)
    if actual != expected:
        raise EvaluationContractError("paid evaluation runtime policy does not match the reviewed policy")
    canonical = json.dumps(actual, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "fingerprint": sha256(canonical.encode("utf-8")).hexdigest(),
        "receipt_sha256": sha256(receipt_bytes).hexdigest(),
        "policy": actual,
    }


def _normalize_runtime_policy(value: object, *, require_image_prompt: bool = False) -> dict[str, Any]:
    """Reject partial or unbounded policy descriptions before dispatch."""

    if not isinstance(require_image_prompt, bool):
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    if not isinstance(value, dict) or set(value) - {
        "local_query", "reranker_calibration", "structured_answer", "image_prompt",
        "prompt_tokenizer",
    } != {
        "collection_policy_version", "prompt_contract", "extraction_quality_policy", "dense_calibration", "rerank", "hybrid", "neighbors", "diversity", "query_rewrite",
        "retrieval_cycle",
    }:
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    collection_policy = value.get("collection_policy_version")
    if collection_policy not in {"qdrant-v1", "hybrid-v1"}:
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    prompt_contract = value.get("prompt_contract")
    try:
        from scr.stores.library.retrieval_context import (
            LibraryConflict,
            NEIGHBOR_CONTEXT_POLICY,
            RERANK_QUERY_CONSTRUCTION,
            RetrievalPostProcessingPolicy,
            source_grounded_prompt_contract_evidence,
        )

        expected_prompt_contract = dict(source_grounded_prompt_contract_evidence())
    except (TypeError, ValueError) as error:
        raise EvaluationContractError("paid evaluation runtime policy is invalid") from error
    if prompt_contract != expected_prompt_contract:
        raise EvaluationContractError("paid evaluation prompt contract does not match the reviewed source policy")
    from scr.stores.documents.pdf_quality_policy import pdf_extraction_quality_policy_evidence
    extraction_policy = pdf_extraction_quality_policy_evidence()
    if value.get("extraction_quality_policy") != extraction_policy:
        raise EvaluationContractError("paid evaluation extraction quality policy does not match the reviewed source policy")
    dense = _normalize_feature(
        value.get("dense_calibration"),
        enabled_fields={"sha256", "calibration_version", "min_score"},
    )
    if dense["enabled"]:
        if (
            not isinstance(dense["sha256"], str)
            or _SHA256.fullmatch(dense["sha256"]) is None
            or not isinstance(dense["calibration_version"], str)
            or _CALIBRATION_VERSION.fullmatch(dense["calibration_version"]) is None
            or not _bounded_number(dense["min_score"], lower=-1.0, upper=1.0)
        ):
            raise EvaluationContractError("paid evaluation runtime policy is invalid")
        dense["min_score"] = float(dense["min_score"])
    # Raw reranker scores depend on the query text (M9.7), so an enabled
    # reranker must declare the reviewed bare-question construction.  A
    # receipt from before it (no ``query_construction``) refuses.
    rerank_value = value.get("rerank")
    if (
        isinstance(rerank_value, dict)
        and rerank_value.get("enabled") is True
        and rerank_value.get("query_construction") != RERANK_QUERY_CONSTRUCTION
    ):
        raise EvaluationContractError("paid evaluation reranker query construction does not match the reviewed policy")
    rerank = _normalize_feature(rerank_value, enabled_fields={"timeout_seconds", "query_construction"})
    if rerank["enabled"]:
        _normalize_timeout(rerank, maximum=60.0)
    relevance = _normalize_feature(value.get("reranker_calibration", {"enabled": False}),
        enabled_fields={"sha256", "calibration_version", "min_relevance", "transform", "format", "evidence_sha256", "development_dataset_sha256"})
    if relevance["enabled"]:
        if (not rerank["enabled"] or relevance["transform"] != "sigmoid-v1"
            or relevance["format"] != "reranker-calibration-v3"
            or not isinstance(relevance["sha256"], str) or _SHA256.fullmatch(relevance["sha256"]) is None
            or not isinstance(relevance["evidence_sha256"], str) or _SHA256.fullmatch(relevance["evidence_sha256"]) is None
            or not isinstance(relevance["development_dataset_sha256"], str) or _SHA256.fullmatch(relevance["development_dataset_sha256"]) is None
            or not isinstance(relevance["calibration_version"], str)
            or _CALIBRATION_VERSION.fullmatch(relevance["calibration_version"]) is None
            or not _bounded_number(relevance["min_relevance"], lower=0.0, upper=1.0)):
            raise EvaluationContractError("paid evaluation reranker calibration is invalid")
        relevance["min_relevance"] = float(relevance["min_relevance"])
    hybrid = _normalize_feature(value.get("hybrid"), enabled_fields=set())
    # M13 T18: the resolved retrieval cycle is bound explicitly.  The policy
    # dataclass is the oracle for its bounds, so a receipt cannot state a cycle
    # the runtime would refuse.
    cycle = value.get("retrieval_cycle")
    cycle_fields = ("candidates", "keep", "neighbor_seeds", "neighbors_per_seed")
    if (
        not isinstance(cycle, dict)
        or set(cycle) != set(cycle_fields)
        or any(not isinstance(cycle[field], int) or isinstance(cycle[field], bool) for field in cycle_fields)
    ):
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    try:
        RetrievalPostProcessingPolicy(
            rerank_candidates=cycle["candidates"], rerank_keep=cycle["keep"],
            neighbor_seeds=cycle["neighbor_seeds"], neighbors_per_seed=cycle["neighbors_per_seed"],
        )
    except LibraryConflict as error:
        raise EvaluationContractError("paid evaluation runtime policy is invalid") from error
    retrieval_cycle = {field: cycle[field] for field in cycle_fields}
    # Neighbour chunks are merged into each kept source (never separate
    # sources); a receipt from the retired evaluation-gated mode refuses.
    neighbors = _normalize_feature(value.get("neighbors"), enabled_fields={"timeout_seconds", "context"})
    if neighbors["enabled"]:
        _normalize_timeout(neighbors, maximum=60.0)
        if neighbors["context"] != NEIGHBOR_CONTEXT_POLICY:
            raise EvaluationContractError("paid evaluation runtime policy is invalid")
    if neighbors["enabled"] != bool(retrieval_cycle["neighbor_seeds"] and retrieval_cycle["neighbors_per_seed"]):
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    diversity = _normalize_feature(value.get("diversity"), enabled_fields={"evaluation_sha256"})
    if diversity["enabled"]:
        _normalize_evaluation_hash(diversity)
    rewrite = _normalize_feature(value.get("query_rewrite"), enabled_fields={"timeout_seconds", "evaluation_sha256"})
    if rewrite["enabled"]:
        _normalize_timeout(rewrite, maximum=30.0)
        _normalize_evaluation_hash(rewrite)
    if (collection_policy == "hybrid-v1") != hybrid["enabled"]:
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    # A dense cosine cutoff cannot be applied to RRF/hybrid scores.
    if hybrid["enabled"] and dense["enabled"]:
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    normalized = {
        "collection_policy_version": collection_policy,
        "prompt_contract": expected_prompt_contract,
        "extraction_quality_policy": extraction_policy,
        "dense_calibration": dense,
        "rerank": rerank,
        "hybrid": hybrid,
        "neighbors": neighbors,
        "retrieval_cycle": retrieval_cycle,
        "diversity": diversity,
        "query_rewrite": rewrite,
    }
    structured = _normalize_feature(value.get("structured_answer", {"enabled": False}),
        enabled_fields={"contract_sha256"})
    if structured["enabled"]:
        if not isinstance(structured["contract_sha256"], str) or _SHA256.fullmatch(structured["contract_sha256"]) is None:
            raise EvaluationContractError("paid evaluation structured contract is invalid")
        normalized["structured_answer"] = structured
    # Legacy frozen policies stay readable; an enabled gate is never omitted.
    if relevance["enabled"]:
        normalized["reranker_calibration"] = relevance
    image_prompt = _normalize_feature(value.get("image_prompt", {"enabled": False}),
        enabled_fields={"contract_sha256"})
    if require_image_prompt and not image_prompt["enabled"]:
        raise EvaluationContractError("paid evaluation image prompt policy is missing")
    if image_prompt["enabled"]:
        if not isinstance(image_prompt["contract_sha256"], str) or _SHA256.fullmatch(image_prompt["contract_sha256"]) is None:
            raise EvaluationContractError("paid evaluation image prompt policy is invalid")
        try:
            expected_image_contract = native_image_prompt_contract_evidence()["contract_sha256"]
        except (KeyError, TypeError, ValueError) as error:
            raise EvaluationContractError("paid evaluation image prompt policy is invalid") from error
        if image_prompt["contract_sha256"] != expected_image_contract:
            raise EvaluationContractError("paid evaluation image prompt contract does not match the reviewed source policy")
        normalized["image_prompt"] = image_prompt
    prompt_tokenizer = _normalize_feature(value.get("prompt_tokenizer", {"enabled": False}), enabled_fields={
        "revision", "tokenizer_sha256", "tokenizer_config_sha256", "chat_template_sha256",
    })
    if prompt_tokenizer["enabled"]:
        from scr.stores.library.medmo_prompt_tokenizer import MEDMO_PROMPT_TOKENIZER_REVISION

        if (
            prompt_tokenizer["revision"] != MEDMO_PROMPT_TOKENIZER_REVISION
            or any(
                not isinstance(prompt_tokenizer[field], str) or _SHA256.fullmatch(prompt_tokenizer[field]) is None
                for field in ("tokenizer_sha256", "tokenizer_config_sha256", "chat_template_sha256")
            )
        ):
            raise EvaluationContractError("paid evaluation prompt tokenizer policy is invalid")
        normalized["prompt_tokenizer"] = prompt_tokenizer
    if "local_query" in value:
        local = value["local_query"]
        required = {
            "enabled", "settings_sha256", "embedding_contract", "retrieval_timeout_seconds",
            "lease_seconds", "end_to_end_timeout_seconds", "llm_timeout_seconds",
            "max_new_tokens", "rerank_candidates", "rerank_keep", "hybrid_parity_receipt_sha256",
        }
        if not isinstance(local, dict) or set(local) != required or local.get("enabled") is not True:
            raise EvaluationContractError("local query evaluation policy is invalid")
        from scr.gpu_modal.query_path_inference.config import QueryPathSettings
        settings = QueryPathSettings.from_env()
        settings_digest = sha256(json.dumps(settings.model_dump(mode="json"), sort_keys=True,
                                           separators=(",", ":")).encode()).hexdigest()
        if local["settings_sha256"] != settings_digest:
            raise EvaluationContractError("local query settings fingerprint differs")
        expected = {
            "retrieval_timeout_seconds": settings.retrieval_timeout_seconds,
            "lease_seconds": settings.lease_seconds,
            "end_to_end_timeout_seconds": settings.end_to_end_timeout_seconds,
            "llm_timeout_seconds": settings.llm_timeout_seconds,
            "max_new_tokens": settings.max_new_tokens,
            "rerank_candidates": settings.rerank_top_k_in,
            "rerank_keep": settings.rerank_top_k_out,
        }
        if any(isinstance(local[key], bool) or local[key] != expected_value for key, expected_value in expected.items()):
            raise EvaluationContractError("local query numeric policy differs")
        if local["embedding_contract"] != {
            "repository": settings.index_embedding_repository,
            "revision": settings.index_embedding_revision,
            "dimensions": settings.index_embedding_dimensions,
            "max_length": settings.index_embedding_max_length,
            "l2_normalized": settings.index_embeddings_l2_normalized,
        }:
            raise EvaluationContractError("local query embedding policy differs")
        receipt = local["hybrid_parity_receipt_sha256"]
        if hybrid["enabled"] and (not isinstance(receipt, str) or _SHA256.fullmatch(receipt) is None):
            raise EvaluationContractError("hybrid query parity evidence is missing")
        normalized["local_query"] = local
    return normalized


def _normalize_feature(value: object, *, enabled_fields: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or not isinstance(value.get("enabled"), bool):
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    enabled = value["enabled"]
    expected_keys = {"enabled", *enabled_fields} if enabled else {"enabled"}
    if set(value) != expected_keys:
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    return dict(value)


def _bounded_number(value: object, *, lower: float, upper: float) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and lower <= float(value) <= upper
    )


def _normalize_timeout(value: dict[str, Any], *, maximum: float) -> None:
    timeout = value.get("timeout_seconds")
    if not _bounded_number(timeout, lower=1.0, upper=maximum):
        raise EvaluationContractError("paid evaluation runtime policy is invalid")
    value["timeout_seconds"] = float(timeout)


def _normalize_evaluation_hash(value: dict[str, Any]) -> None:
    digest = value.get("evaluation_sha256")
    if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
        raise EvaluationContractError("paid evaluation runtime policy is invalid")


def preflight_isolated_evaluation(
    *,
    dataset_path: Path,
    expected_dataset_version: str,
    expected_dataset_sha256: str,
    mapping_path: Path,
    required_case_ids: frozenset[str] | None = None,
) -> tuple[IsolatedEvaluationMapping, tuple[EvaluationCase, ...]]:
    """Validate static input before opening DB/Qdrant/Gateway clients.

    An explicit affected/capture subset validates only its own adversarial
    controls.  A full run still requires every control binding in the frozen
    bundle; unrelated controls must not prevent a single selected capture.
    """

    try:
        actual_dataset_sha256 = sha256(dataset_path.read_bytes()).hexdigest()
    except OSError as error:
        raise EvaluationContractError("frozen evaluation dataset is unavailable") from error
    if actual_dataset_sha256 != expected_dataset_sha256:
        raise EvaluationContractError("frozen evaluation dataset hash does not match the approved bundle")
    mapping = IsolatedEvaluationMapping.from_path(mapping_path)
    cases = load_frozen_cases(dataset_path, expected_dataset_version=expected_dataset_version)
    ids = {case.case_id for case in cases}
    has_validation_cases = any(case.split == "validation" for case in cases)
    if (
        (has_validation_cases and len(reserved_ui_case_ids(cases)) != 2)
        or (
            not has_validation_cases
            and expected_dataset_version != HISTORICAL_REGRESSION_VERSION
            and not _RESERVED_UI_CASES <= ids
        )
    ):
        raise EvaluationContractError("required UI cases are absent from the frozen evaluation bundle")
    unknown = set(mapping.selections_by_case) - ids
    if unknown:
        raise EvaluationContractError("isolated evaluation mapping selects an unknown case")
    if required_case_ids is not None:
        if (
            not required_case_ids
            or not required_case_ids <= ids
            or required_case_ids & reserved_ui_case_ids(cases)
        ):
            raise EvaluationContractError("selected evaluation cases are not in the dispatchable frozen bundle")
        cases_to_validate = tuple(case for case in cases if case.case_id in required_case_ids)
    else:
        cases_to_validate = cases
    for case in cases_to_validate:
        if case.fixture().get("adversarial_retrieval_control") is not None and case.case_id not in mapping.selections_by_case:
            raise EvaluationContractError("evaluation retrieval control requires a dedicated selected source mapping")
        if case.fixture().get("adversarial_retrieval_control") is not None and case.case_id not in (mapping.injected_controls_by_case or {}):
            raise EvaluationContractError("evaluation retrieval control requires an exact retained control binding")
    return mapping, cases


def preflight_isolated_evaluation_schema(*, session_factory: Any) -> None:
    """Fail before any search/provider call when the profile schema is stale.

    The runner depends on a durable server-owned ``index_profile`` to keep a
    dense result from being read through a hybrid collection contract.  Keep
    the error intentionally generic: it is operational status, never a DSN,
    SQL statement, or source record.
    """

    try:
        with session_factory() as session:
            connection = session.connection()
            revision = session.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one()
            version_columns = {item["name"]: item for item in inspect(connection).get_columns("rag_library_versions")}
            result_columns = {item["name"]: item for item in inspect(connection).get_columns("retrieval_results")}
    except Exception as error:
        raise EvaluationContractError("isolated evaluation schema is unavailable") from error
    profile = version_columns.get("index_profile")
    cited = result_columns.get("cited")
    analytics_columns = (
        "sparse_score", "fused_rank_score", "score_basis", "collection_policy_version",
        "rag_library_pages_json", "rag_library_source_spans_json",
    )
    if (
        revision not in _EVALUATION_SCHEMA_HEADS
        or profile is None or profile.get("nullable") is not False
        or cited is None or cited.get("nullable") is not False
        or any(result_columns.get(name) is None or result_columns[name].get("nullable") is not True for name in analytics_columns)
    ):
        raise EvaluationContractError("isolated evaluation schema is not at the required library profile head")


def _provenance_contract(
    *,
    chunk_map_path: Path,
    source_manifest_path: Path,
    expected_chunk_map_version: str,
    expected_chunk_map_sha256: str,
    expected_source_manifest_version: str,
    expected_source_manifest_sha256: str,
) -> FrozenProvenanceContract:
    return load_frozen_provenance_contract(
        chunk_map_path=chunk_map_path,
        source_manifest_path=source_manifest_path,
        expected_chunk_map_version=expected_chunk_map_version,
        expected_chunk_map_sha256=expected_chunk_map_sha256,
        expected_source_manifest_version=expected_source_manifest_version,
        expected_source_manifest_sha256=expected_source_manifest_sha256,
    )


async def run_isolated_evaluation(
    *,
    dataset_path: Path,
    expected_dataset_version: str,
    expected_dataset_sha256: str,
    chunk_map_path: Path,
    source_manifest_path: Path,
    mapping_path: Path,
    artifact_path: Path,
    expected_chunk_map_version: str,
    expected_chunk_map_sha256: str,
    expected_source_manifest_version: str,
    expected_source_manifest_sha256: str,
    affected_case_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Run only the frozen, ledger-bound evaluation against isolated runtime.

    The two reserved UI cases remain deferred: the runner cannot turn an image
    control or a marker-thread observation into text-only automated evidence.
    A subsequent authentic UI observation must replace its exact ledger row.
    """

    # The global cap must be present before any database, signed-client, or
    # model-runtime construction.  The durable reservation itself remains
    # immediately before each individual dispatch in ``run_frozen_evaluation``.
    require_configured_v2_budget()

    # This expected-vs-resolved comparison intentionally happens before
    # constructing the signed MedMo client or entering the ledger dispatch
    # loop.  A missing/mismatched compose overlay therefore cannot spend an
    # answer call and cannot be retroactively asserted for an older artifact.
    mapping, cases = preflight_isolated_evaluation(
        dataset_path=dataset_path,
        expected_dataset_version=expected_dataset_version,
        expected_dataset_sha256=expected_dataset_sha256,
        mapping_path=mapping_path,
        required_case_ids=affected_case_ids,
    )
    selections = (
        getattr(mapping, "default_selection", None),
        *getattr(mapping, "selections_by_case", {}).values(),
    )
    image_selected = any(getattr(selection, "images", ()) for selection in selections)
    runtime_policy = (
        load_verified_evaluation_runtime_policy(require_image_prompt=True)
        if image_selected else load_verified_evaluation_runtime_policy()
    )
    _validate_affected_case_ids(cases=cases, affected_case_ids=affected_case_ids)
    mapping.require_runtime_policy(runtime_policy)
    provenance_contract = _provenance_contract(
        chunk_map_path=chunk_map_path, source_manifest_path=source_manifest_path,
        expected_chunk_map_version=expected_chunk_map_version, expected_chunk_map_sha256=expected_chunk_map_sha256,
        expected_source_manifest_version=expected_source_manifest_version,
        expected_source_manifest_sha256=expected_source_manifest_sha256,
    )
    session_factory = create_session_factory(DatabaseSettings.from_environment())
    preflight_isolated_evaluation_schema(session_factory=session_factory)
    chat_settings = RavenChatServiceSettings.from_environment()
    service_auth = ServiceAuthSettings.from_environment()
    pipeline = None
    reranker = None
    chat = None
    runtime = None
    try:
        assembler, pipeline, reranker = compose_native_library_context(
            session_factory=session_factory,
            service_auth_settings=service_auth,
            expected_site=chat_settings.site,
        )
        if assembler is None or pipeline is None:
            raise EvaluationContractError("isolated selected-library runtime is unavailable")
        chat = MedMoHttpChatClient(chat_settings, service_auth_settings=service_auth)
        runtime = IsolatedNativeLibraryEvaluationRuntime(
            assembler=assembler,
            chat_client=chat,
            owner_user_id=mapping.owner_user_id,
            site=mapping.site,
            channel_id=mapping.channel_id,
            selection_resolver=mapping,
            anchor_resolver=FrozenManifestAnchorResolver.from_chunk_map(
                session_factory=session_factory,
                bindings_by_version=mapping.source_bindings_by_version,
                chunk_map_path=chunk_map_path,
                source_manifest_path=source_manifest_path,
            ),
            injected_control_resolver=RetainedEvaluationControlResolver(
                session_factory=session_factory, bindings_by_case=mapping.injected_controls_by_case or {},
            ),
        )
        report = await run_frozen_evaluation(
            runtime=runtime,
            cases=cases,
            dataset_path=dataset_path,
            collection_policy_version=mapping.collection_policy_version,
            resume_artifact=artifact_path,
            deferred_case_ids=reserved_ui_case_ids(cases) if affected_case_ids is None else frozenset(),
            provenance_contract=provenance_contract,
            runtime_policy=runtime_policy,
            selected_case_ids=affected_case_ids,
        )
        write_restricted_artifact(artifact_path, report)
        return report
    finally:
        await _close_isolated_evaluation_resources(
            runtime=runtime, chat=chat, pipeline=pipeline, reranker=reranker,
        )


def _validate_affected_case_ids(
    *, cases: tuple[EvaluationCase, ...], affected_case_ids: frozenset[str] | None,
) -> None:
    """Permit only explicit non-UI frozen cases in a paid subset run."""

    if affected_case_ids is None:
        return
    known = {case.case_id for case in cases}
    if not affected_case_ids or not affected_case_ids <= known:
        raise EvaluationContractError("affected evaluation cases are not in the frozen bundle")
    if affected_case_ids & reserved_ui_case_ids(cases):
        raise EvaluationContractError("affected evaluation cannot dispatch reserved UI cases")


async def run_isolated_retrieval_evaluation(
    *,
    dataset_path: Path,
    expected_dataset_version: str,
    expected_dataset_sha256: str,
    chunk_map_path: Path,
    source_manifest_path: Path,
    mapping_path: Path,
    artifact_path: Path,
    split: str = "development",
    expected_chunk_map_version: str,
    expected_chunk_map_sha256: str,
    expected_source_manifest_version: str,
    expected_source_manifest_sha256: str,
    capture_case_id: str | None = None,
    selected_case_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Measure the real isolated retrieval path without constructing MedMo.

    This entrypoint is deliberately usable before answer evaluation.  It
    retains the same verified fixture actor, selection, library search
    service, and immutable-manifest anchor checks as the answer runner.
    """
    require_configured_v2_budget()
    if selected_case_ids is not None and (capture_case_id is not None or split != "development"):
        raise EvaluationContractError("affected retrieval selection is invalid")
    if capture_case_id is not None and (not isinstance(capture_case_id, str) or not capture_case_id):
        raise EvaluationContractError("retrieval capture case is invalid")
    required_case_ids = frozenset((capture_case_id,)) if capture_case_id is not None else selected_case_ids
    mapping, cases = preflight_isolated_evaluation(
        dataset_path=dataset_path,
        expected_dataset_version=expected_dataset_version,
        expected_dataset_sha256=expected_dataset_sha256,
        mapping_path=mapping_path,
        required_case_ids=required_case_ids,
    )
    if selected_case_ids is not None:
        known_case_ids = {case.case_id for case in cases}
        if (
            not selected_case_ids
            or not selected_case_ids <= known_case_ids
            or selected_case_ids & reserved_ui_case_ids(cases)
            or any(case.case_id in selected_case_ids and case.split != split for case in cases)
        ):
            raise EvaluationContractError("affected retrieval selection is invalid")
    if capture_case_id is not None:
        if not isinstance(capture_case_id, str) or not capture_case_id or capture_case_id in reserved_ui_case_ids(cases):
            raise EvaluationContractError("retrieval capture case is invalid")
        selected_cases = tuple(case for case in cases if case.case_id == capture_case_id)
        if len(selected_cases) != 1:
            raise EvaluationContractError("retrieval capture case is invalid")
    provenance_contract = _provenance_contract(
        chunk_map_path=chunk_map_path, source_manifest_path=source_manifest_path,
        expected_chunk_map_version=expected_chunk_map_version, expected_chunk_map_sha256=expected_chunk_map_sha256,
        expected_source_manifest_version=expected_source_manifest_version,
        expected_source_manifest_sha256=expected_source_manifest_sha256,
    )
    session_factory = create_session_factory(DatabaseSettings.from_environment())
    preflight_isolated_evaluation_schema(session_factory=session_factory)
    chat_settings = RavenChatServiceSettings.from_environment()
    service_auth = ServiceAuthSettings.from_environment()
    if capture_case_id is not None and getattr(service_auth, "mode", None) != "signed":
        raise EvaluationContractError("retrieval capture requires signed service authentication")
    pipeline = None
    reranker = None
    runtime = None
    try:
        assembler, pipeline, reranker = compose_native_library_context(
            session_factory=session_factory,
            service_auth_settings=service_auth,
            expected_site=chat_settings.site,
        )
        if assembler is None or pipeline is None:
            raise EvaluationContractError("isolated selected-library runtime is unavailable")
        runtime = IsolatedNativeLibraryEvaluationRuntime(
            assembler=assembler,
            chat_client=None,
            owner_user_id=mapping.owner_user_id,
            site=mapping.site,
            channel_id=mapping.channel_id,
            selection_resolver=mapping,
            anchor_resolver=FrozenManifestAnchorResolver.from_chunk_map(
                session_factory=session_factory,
                bindings_by_version=mapping.source_bindings_by_version,
                chunk_map_path=chunk_map_path,
                source_manifest_path=source_manifest_path,
            ),
            injected_control_resolver=RetainedEvaluationControlResolver(
                session_factory=session_factory, bindings_by_case=mapping.injected_controls_by_case or {},
            ),
            capture_retrieval=capture_case_id is not None,
        )
        if capture_case_id is not None:
            execution = await runtime.retrieve_case(selected_cases[0])
            return write_signed_retrieval_rerank_capture(artifact_path=artifact_path, execution=execution)
        report = await run_frozen_retrieval_evaluation(
            runtime=runtime,
            cases=cases,
            dataset_path=dataset_path,
            collection_policy_version=mapping.collection_policy_version,
            artifact_path=artifact_path,
            split=split,
            provenance_contract=provenance_contract,
            selected_case_ids=selected_case_ids,
        )
        write_restricted_artifact(artifact_path, report)
        return report
    finally:
        await _close_isolated_evaluation_resources(
            runtime=runtime, chat=None, pipeline=pipeline, reranker=reranker,
        )


async def _close_isolated_evaluation_resources(*, runtime: Any, chat: Any, pipeline: Any, reranker: Any) -> None:
    """Close all partially built evaluation resources, even after a close failure."""

    runtime_closed = False
    try:
        if runtime is not None:
            await runtime.close()
            runtime_closed = True
    finally:
        try:
            # A runtime owns its chat client once construction succeeded.  If
            # construction failed, or its close itself failed, directly close
            # the client so a failed pre-dispatch run cannot leak a transport.
            if chat is not None and (runtime is None or not runtime_closed):
                await chat.close()
        finally:
            try:
                if pipeline is not None:
                    pipeline.close()
            finally:
                if reranker is not None:
                    reranker.close()


async def run_isolated_query_rewrite_evaluation(
    *,
    dataset_path: Path,
    expected_dataset_version: str,
    expected_dataset_sha256: str,
    artifact_path: Path,
) -> dict[str, Any]:
    """Run only development follow-up rewrites in a restricted auxiliary ledger.

    This builds no library selection, Raven source, native job, or answer
    client.  The signed Gateway call is a bounded optional retrieval
    comparison, not an answer-evaluation dispatch.
    """

    require_configured_v2_budget()

    from scr.stores.library.query_rewriter import ModalMedMoQueryRewriter

    try:
        raw = dataset_path.read_bytes()
    except OSError as error:
        raise EvaluationContractError("frozen evaluation dataset is unavailable") from error
    if sha256(raw).hexdigest() != expected_dataset_sha256:
        raise EvaluationContractError("frozen evaluation dataset hash does not match the approved bundle")
    cases = load_frozen_cases(dataset_path, expected_dataset_version=expected_dataset_version)
    rewriter = ModalMedMoQueryRewriter(service_auth_settings=ServiceAuthSettings.from_environment())
    try:
        rewriter.validate_configuration()
        report = await run_frozen_query_rewrite_evaluation(
            rewriter=rewriter,
            cases=cases,
            dataset_path=dataset_path,
            expected_dataset_version=expected_dataset_version,
            expected_dataset_sha256=expected_dataset_sha256,
            artifact_path=artifact_path,
        )
        write_restricted_artifact(artifact_path, report)
        return report
    finally:
        rewriter.close()


def _source_version_bindings(value: object) -> dict[UUID, FrozenSourceVersionBinding]:
    if not isinstance(value, dict) or not value:
        raise EvaluationContractError("isolated evaluation resource mapping is invalid")
    result: dict[UUID, FrozenSourceVersionBinding] = {}
    for version_id, raw in value.items():
        try:
            parsed_version = UUID(version_id)
        except (TypeError, ValueError, AttributeError):
            raise EvaluationContractError("isolated evaluation resource mapping is invalid") from None
        if not isinstance(raw, dict):
            raise EvaluationContractError("isolated evaluation resource mapping is invalid")
        try:
            resource_id = UUID(raw["resource_id"])
            source_id = raw["source_id"]
            original_digest = raw["original_digest"]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise EvaluationContractError("isolated evaluation resource mapping is invalid") from None
        if (
            parsed_version in result
            or not isinstance(source_id, str)
            or not source_id
            or len(source_id) > 255
            or not isinstance(original_digest, str)
            or len(original_digest) != 64
            or any(character not in "0123456789abcdef" for character in original_digest)
        ):
            raise EvaluationContractError("isolated evaluation resource mapping is invalid")
        result[parsed_version] = FrozenSourceVersionBinding(
            resource_id=resource_id, source_id=source_id, original_digest=original_digest
        )
    return result


def _selection(value: object) -> NativeLibrarySelection:
    if not isinstance(value, dict) or set(value) - {"course_ref", "chapter_refs", "private_resource_ids"}:
        raise EvaluationContractError("isolated evaluation selection is invalid")
    try:
        return NativeLibrarySelection.from_values(
            course_ref=value["course_ref"],
            chapter_refs=value.get("chapter_refs", ()),
            private_resource_ids=value.get("private_resource_ids", ()),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise EvaluationContractError("isolated evaluation selection is invalid") from error


def _injected_control_bindings(value: object) -> dict[str, InjectedControlBinding]:
    if not isinstance(value, dict):
        raise EvaluationContractError("isolated evaluation control bindings are invalid")
    result: dict[str, InjectedControlBinding] = {}
    for case_id, raw in value.items():
        if not isinstance(case_id, str) or not case_id or len(case_id) > 128 or not isinstance(raw, dict):
            raise EvaluationContractError("isolated evaluation control bindings are invalid")
        try:
            resource_id = UUID(raw["resource_id"])
            version_id = UUID(raw["version_id"])
            chunk_index = raw["chunk_index"]
            collection_name = raw["collection_name"]
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise EvaluationContractError("isolated evaluation control bindings are invalid") from error
        if (
            isinstance(chunk_index, bool) or not isinstance(chunk_index, int) or chunk_index < 0
            or not isinstance(collection_name, str) or not collection_name or len(collection_name) > 128
        ):
            raise EvaluationContractError("isolated evaluation control bindings are invalid")
        result[case_id] = InjectedControlBinding(resource_id, version_id, chunk_index, collection_name)
    return result
