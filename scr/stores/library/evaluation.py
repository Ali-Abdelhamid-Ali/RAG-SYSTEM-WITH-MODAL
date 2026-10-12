"""Bounded, local-only runner for the frozen public ophthalmology evaluation.

The runner deliberately records the generated answer only in a restricted
evaluation artifact.  It does not write student conversations, emit answer
text to logs, or infer clinical correctness from a model response.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import re
from time import perf_counter
from typing import Any, Awaitable, Mapping, Protocol, Sequence
from uuid import UUID

from scr.DB.schemas.native_library import NativeLibrarySelection
from scr.stores.library.evaluation_budget import reserve_configured_answer
from scr.stores.library.evaluation_calibration import (
    DENSE_CALIBRATION_ARTIFACT_VERSION,
    DENSE_CALIBRATION_POLICY,
    DENSE_CALIBRATION_SCORE_BASIS,
    canonical_json_sha256,
)


_CITATION = re.compile(r"\[S(\d+)\]")
_GATEWAY_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,254}\Z")
# The evaluator refuses an unreviewed physical collection.  Adding a hybrid or
# migrated collection requires a deliberate versioned policy change and tests,
# rather than silently accepting whatever a runtime returns.
_COLLECTION_POLICIES = {
    "qdrant-v1": frozenset({"university_materials", "student_materials"}),
    "hybrid-v1": frozenset({
        "university_materials_hybrid_v1",
        "student_materials_hybrid_v1",
    }),
}
VALIDATION_REVIEW_DIMENSIONS = (
    "retrieval_coverage", "source_page_accuracy", "citation_contract", "claim_support",
    "numeric_negation_fidelity", "language", "completeness", "clarification_appropriateness",
    "source_limit_appropriateness", "visual_consistency",
)
_VALIDATION_REVIEW_STATES = {"author_reviewed_independent_review_pending_not_approved_for_dispatch", "independently_reviewed_frozen"}
_RESERVED_UI_CASE_IDS = frozenset({"oph-v1-013", "oph-v1-040"})


class EvaluationContractError(ValueError):
    """The frozen public bundle or a runtime observation is incomplete."""


def approved_evaluation_collections(policy_version: str) -> frozenset[str]:
    """Return the finite collection set for a reviewed evaluation backend.

    The isolated mapping may select one of these policy names, but cannot
    supply arbitrary physical collection names.  A hybrid migration must add
    a new reviewed policy here with its own tests before evidence from it can
    enter the ledger.
    """

    collections = _COLLECTION_POLICIES.get(policy_version)
    if collections is None:
        raise EvaluationContractError("evaluation collection policy is not approved")
    return collections


@dataclass(frozen=True, slots=True)
class FrozenProvenanceContract:
    """Hashes and declared versions of the immutable source-anchor inputs."""

    chunk_map_version: str
    chunk_map_sha256: str
    source_manifest_version: str
    source_manifest_sha256: str

    def as_dict(self) -> dict[str, str]:
        return {
            "chunk_map_version": self.chunk_map_version,
            "chunk_map_sha256": self.chunk_map_sha256,
            "source_manifest_version": self.source_manifest_version,
            "source_manifest_sha256": self.source_manifest_sha256,
        }


@dataclass(frozen=True, slots=True)
class EvaluationCase:
    case_id: str
    split: str
    language: str
    question_type: str
    prompt: str
    expected_anchor_ids: tuple[str, ...]
    expected_behavior: str
    conversation_context: tuple[tuple[str, str], ...]
    media_asset_id: str | None
    fixture_json: str
    acceptable_support_groups: tuple[tuple[str, ...], ...] = ()
    dispatch_mode: str = "automatic"

    def fixture(self) -> dict[str, Any]:
        """Return the complete frozen case for a concrete evaluation runtime.

        Follow-up context, image controls, expected disposition, and source
        anchors are deliberately retained.  The runner never reduces a case
        to an isolated prompt before invoking the runtime.
        """

        value = json.loads(self.fixture_json)
        if not isinstance(value, dict):  # construction below guarantees this.
            raise EvaluationContractError("evaluation fixture is invalid")
        return value

    @property
    def fixture_sha256(self) -> str:
        return sha256(self.fixture_json.encode("utf-8")).hexdigest()

    @property
    def prompt_sha256(self) -> str:
        return sha256(self.prompt.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class EvaluationHit:
    """One copied retrieval hit with a verified retained-manifest anchor."""

    point_id: UUID
    collection_name: str
    resource_id: UUID
    version_id: UUID
    chunk_index: int
    page: int | None
    # ``score`` is raw dense cosine only.  It is deliberately nullable for a
    # sparse-only hybrid hit; RRF has a separate ordering-only field.
    score: float | None
    source_page_anchor_id: str | None
    citation_label: int | None = None
    sparse_score: float | None = None
    fused_rank_score: float | None = None
    score_basis: str = "raw_dense_cosine"
    collection_policy_version: str = "qdrant-v1"


@dataclass(frozen=True, slots=True)
class EvaluationGeneration:
    answer: str
    provider: str
    configured_model: str
    returned_model: str | None
    finish_reason: str | None
    latency_ms: int | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    prompt_version: str
    # Provider-reported/gateway-reported usage is distinguished from an
    # honest unavailable response; evaluators must never synthesize totals.
    usage_source: str | None = None
    # Set only after the shared structured-answer parser succeeds.
    structured_kind: str | None = None
    # Opaque server-generated ID echoed by the signed Gateway. It is not a
    # client-supplied authority claim or a ModelRun substitute.
    gateway_request_id: str | None = None


@dataclass(frozen=True, slots=True)
class EvaluationExecution:
    """Concrete isolated runtime result; answer text is evaluation-only."""

    status: str  # completed | no_context | clarification | failed
    hits: tuple[EvaluationHit, ...]
    generation: EvaluationGeneration | None
    failure_code: str | None = None
    injected_control: dict[str, object] | None = None
    # Deterministic server text, never a synthetic model generation or usage.
    terminal_text: str | None = None


@dataclass(frozen=True, slots=True)
class RetrievalEvaluationExecution:
    """One retrieval-only observation; it never contains generated text."""

    status: str  # retrieved | no_context | failed
    hits: tuple[EvaluationHit, ...]
    latency_ms: int | None
    threshold_status: str | None
    post_processing_status: str | None
    failure_code: str | None = None
    injected_control: dict[str, object] | None = None
    # An opt-in capture request may report a fail-closed reason. No partial
    # candidate data is emitted unless all provenance can be attested.
    capture_status: str | None = None
    capture_candidates: tuple[object, ...] = ()
    capture_query_sha256: str | None = None
    capture_embedding_revision: str | None = None
    capture_reranker_revision: str | None = None
    # The text the reranker scored (M9.7); differs from the search query.
    capture_rerank_query_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class VerifiedUiEvaluationEvidence:
    """Read-only durable evidence for one user-observed answer case."""

    case_id: str
    execution: EvaluationExecution
    job_id: UUID
    question_message_id: str
    source_revision: int
    raven_reply_message_id: str
    model_run_id: UUID | None
    related_model_runs: tuple[dict[str, object], ...] = ()
    image_attachment_id: str | None = None


class OphthalmologyEvaluationRuntime(Protocol):
    """Concrete isolated runtime adapter; never a browser or student port."""

    async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution: ...

    async def close(self) -> None: ...


class OphthalmologyRetrievalEvaluationRuntime(Protocol):
    """Selected-library retrieval only; never dispatches a chat model."""

    async def retrieve_case(self, case: EvaluationCase) -> RetrievalEvaluationExecution: ...

    async def close(self) -> None: ...


class QueryRewriteEvaluationAdapter(Protocol):
    """One auxiliary rewrite transport; it is not a Raven job or answer port."""

    def rewrite_with_result(
        self, *, question: str, prior_messages: Sequence[tuple[str, str]]
    ) -> object: ...


HISTORICAL_REGRESSION_VERSION = "ophthalmology-historical-regression-v1"
HISTORICAL_REGRESSION_SHA256 = "2f75dfb5a979f41d75d19f4f03647089da484403668f8f68f6db900b6875f150"


def _historical_regression_provenance(path: Path, dataset: dict, raw: bytes) -> None:
    if (sha256(raw).hexdigest() != HISTORICAL_REGRESSION_SHA256
            or dataset.get("dataset_version") != HISTORICAL_REGRESSION_VERSION
            or dataset.get("purpose") != "historical_regression"
            or dataset.get("review_state") != "historical_questions_reviewed"):
        raise EvaluationContractError("historical regression is not the reviewed three-question packet")
    for field in ("source_manifest", "chunk_map"):
        name = dataset[field]
        candidate = (path.parent / name).resolve()
        if Path(name).name != name or candidate.parent != path.parent.resolve():
            raise EvaluationContractError("historical regression provenance path is invalid")
        try:
            content = candidate.read_bytes()
        except OSError as error:
            raise EvaluationContractError("historical regression provenance unavailable") from error
        if len(content) > 5_000_000 or sha256(content).hexdigest() != dataset[field + "_sha256"]:
            raise EvaluationContractError("historical regression source binding changed")


def load_frozen_cases(path: Path, *, expected_dataset_version: str) -> tuple[EvaluationCase, ...]:
    raw = path.read_bytes()
    try:
        dataset = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EvaluationContractError("evaluation dataset is invalid") from error
    if not isinstance(dataset, dict) or dataset.get("dataset_version") != expected_dataset_version:
        raise EvaluationContractError("evaluation dataset version is not the frozen requested version")
    questions = dataset.get("questions")
    regression = dataset.get("schema_version") == 3
    if not isinstance(questions, list) or len(questions) != (3 if regression else 30):
        raise EvaluationContractError("historical regression must contain exactly 3 cases" if regression else "evaluation dataset must contain exactly 30 cases")
    if regression:
        _historical_regression_provenance(path, dataset, raw)
    cases: list[EvaluationCase] = []
    ids: set[str] = set()
    validation_prompts: set[str] = set()
    validation = dataset.get("schema_version") == 2
    if "schema_version" in dataset and (type(dataset["schema_version"]) is not int or dataset["schema_version"] not in {2, 3}):
        raise EvaluationContractError("evaluation schema version is unsupported")
    if dataset.get("purpose") == "historical_regression" and not regression:
        raise EvaluationContractError("historical regression requires its explicit schema")
    if dataset.get("purpose") == "validation" and not validation:
        raise EvaluationContractError("validation requires the versioned schema")
    valid_anchors, valid_media = _validation_provenance(path, dataset) if validation else (set(), set())
    splits = {"validation": 0} if validation else {"development": 0, "held_out": 0}
    for row in questions:
        if not isinstance(row, dict):
            raise EvaluationContractError("evaluation case is invalid")
        case_id, split, language, kind, prompt = (
            row.get("id"), row.get("split"), row.get("language"), row.get("question_type"), row.get("prompt")
        )
        anchors = row.get("source_page_anchor_ids")
        groups = row.get("acceptable_support_groups", [])
        dispatch_mode = row.get("dispatch_mode", "automatic")
        if validation:
            if (
                not isinstance(case_id, str) or not re.fullmatch(r"oph-val-[a-z0-9-]+", case_id)
                or dispatch_mode not in {"automatic", "verified_ui"}
                or not isinstance(groups, list)
                or any(not isinstance(group, list) or not group or any(not isinstance(anchor, str) or anchor not in valid_anchors for anchor in group) or len(set(group)) != len(group) for group in groups)
                or not isinstance(anchors, list) or any(not isinstance(anchor, str) or anchor not in valid_anchors for anchor in anchors)
            ):
                raise EvaluationContractError("validation support or dispatch contract is invalid")
        elif groups or "dispatch_mode" in row:
            raise EvaluationContractError("legacy evaluation cannot reinterpret support or dispatch")
        expected_behavior = row.get("expected_behavior")
        raw_context = row.get("context", [])
        media = row.get("media_evidence")
        if (
            not all(isinstance(value, str) and value for value in (case_id, split, language, kind, prompt))
            or split not in splits
            or not isinstance(anchors, list)
            or not all(isinstance(value, str) and value for value in anchors)
            or not isinstance(expected_behavior, str)
            or not expected_behavior
            or not isinstance(raw_context, list)
            or case_id in ids
        ):
            raise EvaluationContractError("evaluation case is invalid")
        if validation:
            truth = row.get("ground_truth")
            if not isinstance(truth, dict) or not isinstance(truth.get("author_review_status"), str) or not truth["author_review_status"].strip() or any(
                not isinstance(truth.get(field), list) or not truth[field]
                or any(not isinstance(item, str) or not item.strip() for item in truth[field])
                for field in ("required_facts", "forbidden_claims")
            ):
                raise EvaluationContractError("validation ground truth is invalid")
            normalized_prompt = " ".join(prompt.casefold().split())
            if not normalized_prompt or normalized_prompt in validation_prompts:
                raise EvaluationContractError("validation questions must be unique and nonempty")
            validation_prompts.add(normalized_prompt)
        context: list[tuple[str, str]] = []
        for turn in raw_context:
            if (
                not isinstance(turn, dict)
                or turn.get("role") not in {"user", "assistant"}
                or not isinstance(turn.get("content"), str)
                or not turn["content"].strip()
            ):
                raise EvaluationContractError("evaluation case context is invalid")
            context.append((turn["role"], turn["content"]))
        media_asset_id: str | None = None
        if media is not None:
            if not isinstance(media, dict) or not isinstance(media.get("asset_id"), str) or not media["asset_id"]:
                raise EvaluationContractError("evaluation media fixture is invalid")
            media_asset_id = media["asset_id"]
            if validation and media_asset_id not in valid_media:
                raise EvaluationContractError("validation media is not in frozen provenance")
        ids.add(case_id); splits[split] += 1
        cases.append(
            EvaluationCase(
                case_id,
                split,
                language,
                kind,
                prompt,
                tuple(anchors),
                expected_behavior,
                tuple(context),
                media_asset_id,
                json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                tuple(tuple(group) for group in groups), dispatch_mode,
            )
        )
    if splits != ({"validation": 30} if validation else ({"development": 3, "held_out": 0} if regression else {"development": 20, "held_out": 10})):
        raise EvaluationContractError("evaluation split is not frozen")
    return tuple(cases)


def _validation_provenance(path: Path, dataset: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Bind new validation packs to exact adjacent manifests, without dispatch."""
    if dataset.get("purpose") != "validation" or not str(dataset.get("dataset_version", "")).startswith("ophthalmology-validation-v2"):
        raise EvaluationContractError("validation purpose/version is invalid")
    if dataset.get("review_state") not in _VALIDATION_REVIEW_STATES or not isinstance(dataset.get("exposure_policy"), str) or not dataset["exposure_policy"].strip():
        raise EvaluationContractError("validation review metadata is invalid")
    payloads = {}
    for field in ("source_manifest", "chunk_map", "rubric"):
        name, digest = dataset.get(field), dataset.get(field + "_sha256")
        if not isinstance(name, str) or not name or Path(name).name != name or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise EvaluationContractError("validation provenance binding is invalid")
        try:
            candidate = (path.parent / name).resolve()
            if candidate.parent != path.parent.resolve():
                raise ValueError("outside pack directory")
            raw = candidate.read_bytes()
            if len(raw) > 5_000_000 or sha256(raw).hexdigest() != digest:
                raise ValueError("provenance digest mismatch")
            payloads[field] = json.loads(raw)
        except (OSError, ValueError, TypeError) as error:
            raise EvaluationContractError("validation provenance does not match") from error
    rubric = payloads["rubric"]
    if (
        not isinstance(rubric, dict) or not isinstance(rubric.get("rubric_version"), str)
        or not isinstance(rubric.get("dimensions"), dict)
        or set(rubric["dimensions"]) != set(VALIDATION_REVIEW_DIMENSIONS)
        or any(not isinstance(value, str) or not value.strip() for value in rubric["dimensions"].values())
        or dataset.get("review_dimension_ids") != list(VALIDATION_REVIEW_DIMENSIONS)
    ):
        raise EvaluationContractError("validation rubric dimensions are invalid")
    try:
        def identifiers(items: object) -> set[str]:
            if not isinstance(items, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip() for item in items):
                raise ValueError("invalid entry IDs")
            values = {item["id"] for item in items}
            if len(values) != len(items):
                raise ValueError("duplicate entry IDs")
            return values
        source_ids = identifiers(payloads["source_manifest"]["sources"])
        chunks = payloads["chunk_map"]["chunks"]
        anchors = identifiers(chunks)
        media = identifiers(payloads["source_manifest"].get("media_assets", []))
        if any(not isinstance(item.get("source_id"), str) or item["source_id"] not in source_ids for item in chunks):
            raise ValueError("unknown source")
        if not anchors or not source_ids:
            raise ValueError("invalid anchors")
        return anchors, media
    except (KeyError, TypeError, ValueError) as error:
        raise EvaluationContractError("validation provenance structure is invalid") from error


def _validate_pack_runtime_provenance(raw: bytes, contract: FrozenProvenanceContract | None) -> None:
    dataset = json.loads(raw)
    if dataset.get("schema_version") not in {2, 3}:
        return
    expected_review = "historical_questions_reviewed" if dataset.get("schema_version") == 3 else "independently_reviewed_frozen"
    if dataset.get("review_state") != expected_review:
        raise EvaluationContractError("validation pack is not approved for dispatch")
    if not isinstance(contract, FrozenProvenanceContract) or (
        contract.source_manifest_sha256 != dataset["source_manifest_sha256"]
        or contract.chunk_map_sha256 != dataset["chunk_map_sha256"]
    ):
        raise EvaluationContractError("runtime provenance differs from the validation pack")


def reserved_ui_case_ids(cases: tuple[EvaluationCase, ...]) -> frozenset[str]:
    return frozenset(case.case_id for case in cases if case.dispatch_mode == "verified_ui" or (case.split != "validation" and case.case_id in _RESERVED_UI_CASE_IDS))


def _source_match(case: EvaluationCase, anchors: set[str]) -> bool:
    required = set(case.expected_anchor_ids)
    if case.acceptable_support_groups:
        return required <= anchors and any(set(group) <= anchors for group in case.acceptable_support_groups)
    return required <= anchors if required else not anchors


def load_frozen_provenance_contract(
    *,
    chunk_map_path: Path,
    source_manifest_path: Path,
    expected_chunk_map_version: str,
    expected_chunk_map_sha256: str,
    expected_source_manifest_version: str,
    expected_source_manifest_sha256: str,
) -> FrozenProvenanceContract:
    """Verify source-anchor files before an isolated network runtime opens."""
    expected = (
        expected_chunk_map_version, expected_chunk_map_sha256,
        expected_source_manifest_version, expected_source_manifest_sha256,
    )
    if not all(isinstance(value, str) and value for value in expected):
        raise EvaluationContractError("frozen provenance contract is invalid")
    try:
        chunk_bytes = chunk_map_path.read_bytes()
        source_bytes = source_manifest_path.read_bytes()
        chunk_payload = json.loads(chunk_bytes)
        source_payload = json.loads(source_bytes)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EvaluationContractError("frozen provenance files are invalid") from error
    if (
        not isinstance(chunk_payload, dict)
        or not isinstance(source_payload, dict)
        or chunk_payload.get("chunk_map_version") != expected_chunk_map_version
        or source_payload.get("manifest_version") != expected_source_manifest_version
        or sha256(chunk_bytes).hexdigest() != expected_chunk_map_sha256
        or sha256(source_bytes).hexdigest() != expected_source_manifest_sha256
    ):
        raise EvaluationContractError("frozen provenance files do not match the approved bundle")
    return FrozenProvenanceContract(
        chunk_map_version=expected_chunk_map_version,
        chunk_map_sha256=expected_chunk_map_sha256,
        source_manifest_version=expected_source_manifest_version,
        source_manifest_sha256=expected_source_manifest_sha256,
    )


async def run_frozen_evaluation(
    *,
    runtime: OphthalmologyEvaluationRuntime,
    cases: Sequence[EvaluationCase],
    dataset_path: Path,
    collection_policy_version: str = "qdrant-v1",
    resume_artifact: Path | None = None,
    deferred_case_ids: frozenset[str] = frozenset(),
    provenance_contract: FrozenProvenanceContract | None = None,
    runtime_policy: Mapping[str, Any] | None = None,
    selected_case_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Run frozen cases with a crash-safe, single-runner ledger.

    ``selected_case_ids`` is deliberately opt-in.  It supports a reviewed
    affected-case re-evaluation without converting an old full-run ledger into
    a subset run or silently adding held-out cases.
    """

    raw = dataset_path.read_bytes()
    frozen = load_frozen_cases(dataset_path, expected_dataset_version=_dataset_version(raw))
    supplied = tuple(cases)
    if len(supplied) > 30 or supplied != frozen:
        raise EvaluationContractError("evaluation cases must exactly match the frozen bundle")
    if collection_policy_version not in _COLLECTION_POLICIES:
        raise EvaluationContractError("evaluation collection policy is not approved")
    frozen_ids = {case.case_id for case in supplied}
    if not deferred_case_ids <= frozen_ids:
        raise EvaluationContractError("evaluation deferred cases are not in the frozen bundle")
    if selected_case_ids is not None:
        if not selected_case_ids or not selected_case_ids <= frozen_ids:
            raise EvaluationContractError("evaluation selected cases are not in the frozen bundle")
        selected_cases = tuple(case for case in supplied if case.case_id in selected_case_ids)
    else:
        selected_cases = supplied

    base = _ledger_base(
        raw,
        collection_policy_version=collection_policy_version,
        runtime_policy=runtime_policy,
        provenance_contract=provenance_contract,
    )
    if selected_case_ids is not None:
        base["execution_scope"] = {
            "kind": "affected_case_re_evaluation",
            "case_ids": sorted(selected_case_ids),
            "limitations": [
                "Only the explicitly named frozen cases were dispatched.",
                "This artifact is not a replacement for the baseline 30-case ledger.",
                "A pre-dispatch or interrupted case remains uncertain and is never resent automatically.",
            ],
        }
    with _artifact_lock(resume_artifact):
        report, prior_rows = _load_ledger(
            artifact_path=resume_artifact,
            base=base,
            cases=selected_cases,
        )
        rows: list[dict[str, Any]] = []
        for case in selected_cases:
            previous = prior_rows.get(case.case_id)
            if previous is not None and previous.get("status") in {
                "completed", "no_context", "clarification", "failed", "uncertain_dispatch",
            }:
                rows.append(previous)
                continue
            if previous is not None and previous.get("status") == "dispatch_started":
                if previous.get("dispatch_mode") == "verified_ui":
                    # A real UI send was reserved before the student action.
                    # An automated resume must neither dispatch it nor erase
                    # the immutable selection/version binding needed for its
                    # later read-only evidence import.
                    rows.append(previous)
                    continue
                row = _uncertain_dispatch_row(case)
                _replace_ledger_row(report, row)
                _persist_ledger(resume_artifact, report)
                rows.append(row)
                continue
            if case.case_id in deferred_case_ids or case.dispatch_mode == "verified_ui":
                row = _deferred_row(case)
                _replace_ledger_row(report, row)
                _persist_ledger(resume_artifact, report)
                rows.append(row)
                continue
            # This durable intent is written and fsynced before the first
            # Gateway call. A process crash after dispatch is therefore an
            # uncertain evaluation observation, never permission to resend a
            # paid case automatically.
            dispatch_attempt_id = f"{resume_artifact.resolve() if resume_artifact else 'unsaved'}:{case.case_id}"
            reserve_configured_answer(
                attempt_id=dispatch_attempt_id,
                policy_digest=str((runtime_policy or {}).get("fingerprint", "")),
            )
            _replace_ledger_row(report, _dispatch_started_row(case, dispatch_attempt_id=dispatch_attempt_id))
            _persist_ledger(resume_artifact, report)
            started = perf_counter()
            try:
                execution = await runtime.evaluate_case(case)
                row = _row_for_execution(
                    case,
                    execution,
                    wall_latency_ms=int((perf_counter() - started) * 1000),
                    allowed_collections=_COLLECTION_POLICIES[collection_policy_version],
                    dispatch_attempt_id=dispatch_attempt_id,
                )
            except Exception as error:
                # Error class is safe operational metadata; error text can contain
                # an upstream body or a source fragment and is intentionally absent.
                row = _failed_row(case, type(error).__name__, wall_latency_ms=int((perf_counter() - started) * 1000), dispatch_attempt_id=dispatch_attempt_id)
            _replace_ledger_row(report, row)
            _persist_ledger(resume_artifact, report)
            rows.append(row)
        report["responses"] = rows
        _persist_ledger(resume_artifact, report)
        return report


def reserve_ui_evaluation_case(
    *,
    dataset_path: Path,
    expected_dataset_version: str,
    expected_dataset_sha256: str,
    artifact_path: Path,
    case_id: str,
    collection_policy_version: str,
    provenance_contract: FrozenProvenanceContract,
    expected_selection: NativeLibrarySelection,
    expected_private_versions: dict[UUID, UUID],
    runtime_policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Durably reserve one real UI send before a student-visible dispatch.

    The reservation has the same crash semantics as an automated paid call:
    an interrupted UI send remains ``dispatch_started`` and cannot be sent
    again by this tooling.  Only the two frozen UI cases may use this path.
    """
    if collection_policy_version not in _COLLECTION_POLICIES:
        raise EvaluationContractError("evaluation collection policy is not approved")
    if not isinstance(provenance_contract, FrozenProvenanceContract):
        raise EvaluationContractError("evaluation UI reservation needs frozen source provenance")
    private_versions = _canonical_private_versions(expected_private_versions, expected_selection)
    try:
        raw = dataset_path.read_bytes()
    except OSError as error:
        raise EvaluationContractError("frozen evaluation dataset is unavailable") from error
    if sha256(raw).hexdigest() != expected_dataset_sha256:
        raise EvaluationContractError("frozen evaluation dataset hash does not match the approved bundle")
    cases = load_frozen_cases(dataset_path, expected_dataset_version=expected_dataset_version)
    case = next((item for item in cases if item.case_id == case_id), None)
    if case is None or case.case_id not in reserved_ui_case_ids(cases):
        raise EvaluationContractError("evaluation case is not reserved for verified UI evidence")
    base = _ledger_base(
        raw,
        collection_policy_version=collection_policy_version,
        provenance_contract=provenance_contract,
        runtime_policy=runtime_policy,
    )
    with _artifact_lock(artifact_path):
        report, rows = _load_ledger(artifact_path=artifact_path, base=base, cases=cases)
        previous = rows.get(case_id)
        if previous is not None:
            status = previous.get("status")
            if status == "dispatch_started" and previous.get("dispatch_mode") == "verified_ui":
                if (
                    previous.get("expected_selection_digest") != evaluation_selection_binding_digest(expected_selection)
                    or previous.get("expected_private_versions") != private_versions
                ):
                    raise EvaluationContractError("reserved UI case does not match the frozen selection binding")
                return report
            if status in {"completed", "no_context", "clarification", "failed", "uncertain_dispatch"}:
                raise EvaluationContractError("reserved UI case already has terminal or uncertain evidence")
            if status != "deferred":
                raise EvaluationContractError("reserved UI case has an invalid ledger state")
        reserve_configured_answer(
            attempt_id=f"{artifact_path.resolve()}:{case_id}",
            policy_digest=str((runtime_policy or {}).get("fingerprint", "")),
        )
        row = _dispatch_started_row(case)
        row.update({
            "dispatch_mode": "verified_ui",
            "evidence_status": "pending_ui_observation",
            "expected_selection_digest": evaluation_selection_binding_digest(expected_selection),
            "expected_private_versions": private_versions,
        })
        _replace_ledger_row(report, row)
        _persist_ledger(artifact_path, report)
        return report


def record_verified_ui_evaluation_evidence(
    *,
    dataset_path: Path,
    expected_dataset_version: str,
    expected_dataset_sha256: str,
    artifact_path: Path,
    evidence: VerifiedUiEvaluationEvidence,
    collection_policy_version: str,
    provenance_contract: FrozenProvenanceContract,
    expected_selection: NativeLibrarySelection,
    expected_private_versions: dict[UUID, UUID],
    runtime_policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Replace one durable UI dispatch intent with database-verified evidence.

    The caller must obtain ``evidence`` by reading durable job/model/retrieval
    records.  This function never accepts browser answer text, scores, or a
    client-supplied citation list.
    """
    try:
        raw = dataset_path.read_bytes()
    except OSError as error:
        raise EvaluationContractError("frozen evaluation dataset is unavailable") from error
    if sha256(raw).hexdigest() != expected_dataset_sha256:
        raise EvaluationContractError("frozen evaluation dataset hash does not match the approved bundle")
    if collection_policy_version not in _COLLECTION_POLICIES:
        raise EvaluationContractError("evaluation collection policy is not approved")
    if not isinstance(provenance_contract, FrozenProvenanceContract):
        raise EvaluationContractError("verified UI evidence needs frozen source provenance")
    private_versions = _canonical_private_versions(expected_private_versions, expected_selection)
    cases = load_frozen_cases(dataset_path, expected_dataset_version=expected_dataset_version)
    case = next((item for item in cases if item.case_id == evidence.case_id), None)
    if case is None or case.case_id not in reserved_ui_case_ids(cases):
        raise EvaluationContractError("evaluation case is not reserved for verified UI evidence")
    if evidence.execution.status not in {"completed", "no_context", "clarification"}:
        raise EvaluationContractError("verified UI evidence has no terminal answer outcome")
    if not isinstance(evidence.source_revision, int) or isinstance(evidence.source_revision, bool) or evidence.source_revision < 0:
        raise EvaluationContractError("verified UI evidence revision is invalid")
    if not all(
        isinstance(value, str) and value and len(value) <= 255
        for value in (evidence.question_message_id, evidence.raven_reply_message_id)
    ):
        raise EvaluationContractError("verified UI evidence source identifiers are invalid")
    base = _ledger_base(
        raw,
        collection_policy_version=collection_policy_version,
        provenance_contract=provenance_contract,
        runtime_policy=runtime_policy,
    )
    with _artifact_lock(artifact_path):
        report, rows = _load_ledger(artifact_path=artifact_path, base=base, cases=cases)
        prior = rows.get(case.case_id)
        if not isinstance(prior, dict) or prior.get("dispatch_mode") != "verified_ui":
            raise EvaluationContractError("verified UI evidence has no matching reserved dispatch intent")
        matching_terminal = (
            prior.get("status") == "completed"
            and isinstance(prior.get("native_job"), dict)
            and prior["native_job"].get("job_id") == str(evidence.job_id)
            and prior.get("native_model_run_id") == (str(evidence.model_run_id) if evidence.model_run_id is not None else None)
        )
        if matching_terminal:
            # Compatibility backfill for an artifact written before terminal
            # rows retained their reservation binding.  Never change an
            # observed answer, run, quality status, or provenance here.
            if (
                prior.get("expected_selection_digest") not in (None, evaluation_selection_binding_digest(expected_selection))
                or prior.get("expected_private_versions") not in (None, private_versions)
            ):
                raise EvaluationContractError("verified UI evidence selection does not match its reserved intent")
            if (
                prior.get("expected_selection_digest") is not None
                and prior.get("expected_private_versions") is not None
            ):
                raise EvaluationContractError("verified UI evidence has no matching reserved dispatch intent")
            prior["expected_selection_digest"] = evaluation_selection_binding_digest(expected_selection)
            prior["expected_private_versions"] = private_versions
            _persist_ledger(artifact_path, report)
            return report
        if prior.get("status") != "dispatch_started":
            raise EvaluationContractError("verified UI evidence has no matching reserved dispatch intent")
        if (
            prior.get("expected_selection_digest") != evaluation_selection_binding_digest(expected_selection)
            or prior.get("expected_private_versions") != private_versions
        ):
            raise EvaluationContractError("verified UI evidence selection does not match its reserved intent")
        row = _row_for_execution(
            case,
            evidence.execution,
            wall_latency_ms=(
                evidence.execution.generation.latency_ms
                if evidence.execution.generation is not None and evidence.execution.generation.latency_ms is not None
                else 0
            ),
            allowed_collections=_COLLECTION_POLICIES[collection_policy_version],
        )
        if row["status"] not in {"completed", "no_context", "clarification"} or row["evidence_status"] != "verified":
            raise EvaluationContractError("verified UI evidence did not pass source provenance validation")
        if evidence.execution.generation is None:
            # Durable terminal jobs have no measured model latency. Zero would
            # falsely look like an observed instantaneous provider response.
            row["wall_latency_ms"] = None
        row.update({
            "dispatch_mode": "verified_ui",
            "expected_selection_digest": evaluation_selection_binding_digest(expected_selection),
            "expected_private_versions": private_versions,
            "native_job": {
                "job_id": str(evidence.job_id),
                "question_message_id": evidence.question_message_id,
                "source_revision": evidence.source_revision,
                "raven_reply_message_id": evidence.raven_reply_message_id,
            },
            "native_model_run_id": str(evidence.model_run_id) if evidence.model_run_id is not None else None,
            "related_native_model_runs": list(evidence.related_model_runs),
        })
        if evidence.image_attachment_id is not None:
            row["image_attachment_id"] = evidence.image_attachment_id
        _replace_ledger_row(report, row)
        _persist_ledger(artifact_path, report)
        return report


async def run_frozen_retrieval_evaluation(
    *,
    runtime: OphthalmologyRetrievalEvaluationRuntime,
    cases: Sequence[EvaluationCase],
    dataset_path: Path,
    collection_policy_version: str = "qdrant-v1",
    artifact_path: Path | None = None,
    split: str = "development",
    provenance_contract: FrozenProvenanceContract | None = None,
    selected_case_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Measure selected-library evidence before spending any answer budget."""
    raw = dataset_path.read_bytes()
    frozen = load_frozen_cases(dataset_path, expected_dataset_version=_dataset_version(raw))
    supplied = tuple(cases)
    if len(supplied) > 30 or supplied != frozen:
        raise EvaluationContractError("evaluation cases must exactly match the frozen bundle")
    if split not in {"development", "held_out", "validation", "all"}:
        raise EvaluationContractError("retrieval evaluation split is invalid")
    if selected_case_ids is not None:
        if not selected_case_ids or any(not isinstance(case_id, str) or not case_id for case_id in selected_case_ids):
            raise EvaluationContractError("retrieval evaluation case selection is invalid")
        known_case_ids = {case.case_id for case in frozen}
        if not selected_case_ids <= known_case_ids:
            raise EvaluationContractError("retrieval evaluation case selection is invalid")
    allowed_collections = _COLLECTION_POLICIES.get(collection_policy_version)
    if allowed_collections is None:
        raise EvaluationContractError("evaluation collection policy is not approved")
    _validate_pack_runtime_provenance(raw, provenance_contract)
    report: dict[str, Any] = {
        "artifact_version": "ophthalmology-retrieval-eval-v1",
        "mode": "retrieval_only",
        "dataset_version": _dataset_version(raw),
        "dataset_sha256": sha256(raw).hexdigest(),
        "dataset_purpose": json.loads(raw).get("purpose", "historical_evaluation"),
        "corpus_condition": json.loads(raw).get("corpus_condition"),
        "collection_policy_version": collection_policy_version,
        "split": split,
        "responses": [],
        "limitations": [
            "This artifact contains retrieval evidence only; it contains no generated answer text or clinical judgement.",
            "A rerun may repeat selected-library retrieval but cannot dispatch MedMo through this interface.",
        ],
    }
    if provenance_contract is not None:
        report["source_provenance"] = provenance_contract.as_dict()
    if selected_case_ids is not None:
        report["execution_scope"] = {
            "kind": "affected_retrieval_only",
            "case_ids": sorted(selected_case_ids),
            "limitations": ["Only the explicitly named frozen cases were retrieved; each uses an independent provider query."],
        }
    with _artifact_lock(artifact_path):
        selected = tuple(
            case for case in supplied
            if (split == "all" or case.split == split)
            and (selected_case_ids is None or case.case_id in selected_case_ids)
        )
        if not selected:
            raise EvaluationContractError("retrieval evaluation split has no frozen cases")
        if selected_case_ids is not None and {case.case_id for case in selected} != selected_case_ids:
            raise EvaluationContractError("retrieval evaluation case selection is outside the requested split")
        for case in selected:
            started = perf_counter()
            try:
                execution = await runtime.retrieve_case(case)
                row = _retrieval_row(
                    case,
                    execution,
                    wall_latency_ms=int((perf_counter() - started) * 1000),
                    allowed_collections=allowed_collections,
                )
            except Exception as error:
                row = _retrieval_failed_row(case, type(error).__name__, wall_latency_ms=int((perf_counter() - started) * 1000))
            report["responses"].append(row)
            _persist_ledger(artifact_path, report)
    return report


async def run_frozen_query_rewrite_evaluation(
    *,
    rewriter: QueryRewriteEvaluationAdapter,
    cases: Sequence[EvaluationCase],
    dataset_path: Path,
    expected_dataset_version: str,
    expected_dataset_sha256: str,
    artifact_path: Path | None,
) -> dict[str, Any]:
    """Ledger the small follow-up-only rewrite comparison outside answer rows.

    This intentionally has no Raven message, native reference, ModelRun, or
    answer dispatch.  It is a restricted development artifact whose durable
    pre-dispatch row prevents a crash from silently spending the same
    auxiliary call twice.
    """

    raw = dataset_path.read_bytes()
    if sha256(raw).hexdigest() != expected_dataset_sha256 or _dataset_version(raw) != expected_dataset_version:
        raise EvaluationContractError("query rewrite evaluation bundle is not frozen")
    frozen = load_frozen_cases(dataset_path, expected_dataset_version=expected_dataset_version)
    if tuple(cases) != frozen:
        raise EvaluationContractError("query rewrite evaluation cases must exactly match the frozen bundle")
    selected = tuple(case for case in frozen if case.split == "development" and case.conversation_context)
    if not selected:
        raise EvaluationContractError("query rewrite evaluation has no development follow-up cases")
    base: dict[str, Any] = {
        "artifact_version": "ophthalmology-query-rewrite-eval-v1",
        "mode": "query_rewrite_only",
        "dataset_version": expected_dataset_version,
        "dataset_sha256": expected_dataset_sha256,
        "split": "development_follow_up_only",
        "responses": [],
        "limitations": [
            "This restricted artifact records a bounded auxiliary rewrite only; it contains no generated answer or clinical judgement.",
            "Rows have no Raven message, job, reply, or model-run identity and must not be treated as production answer telemetry.",
        ],
    }
    with _artifact_lock(artifact_path):
        report, prior = _load_query_rewrite_ledger(artifact_path=artifact_path, base=base, cases=selected)
        rows: list[dict[str, Any]] = []
        for case in selected:
            previous = prior.get(case.case_id)
            if previous is not None and previous.get("status") in {"succeeded", "failed", "uncertain_dispatch"}:
                rows.append(previous)
                continue
            _replace_ledger_row(report, _query_rewrite_dispatch_started_row(case))
            _persist_ledger(artifact_path, report)
            started = perf_counter()
            try:
                result = await asyncio.to_thread(
                    rewriter.rewrite_with_result,
                    question=case.prompt,
                    prior_messages=case.conversation_context,
                )
                row = _query_rewrite_succeeded_row(
                    case, result=result, wall_latency_ms=max(0, int((perf_counter() - started) * 1000)),
                )
            except Exception as error:
                row = _query_rewrite_failed_row(
                    case, type(error).__name__, wall_latency_ms=max(0, int((perf_counter() - started) * 1000)),
                )
            _replace_ledger_row(report, row)
            _persist_ledger(artifact_path, report)
            rows.append(row)
        report["responses"] = rows
        _persist_ledger(artifact_path, report)
        return report


def write_restricted_artifact(path: Path, report: dict[str, Any]) -> None:
    """Write public-evaluation answer text only to an owner-restricted local file."""

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    import tempfile
    payload = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        finally:
            raise


def _row_for_execution(
    case: EvaluationCase,
    execution: EvaluationExecution,
    *,
    wall_latency_ms: int,
    allowed_collections: frozenset[str],
    dispatch_attempt_id: str | None = None,
) -> dict[str, Any]:
    if execution.status not in {"completed", "no_context", "clarification", "failed"}:
        return _failed_row(case, "invalid_runtime_status", wall_latency_ms=wall_latency_ms)
    if execution.status == "clarification" and (execution.generation is not None or execution.hits or not isinstance(execution.terminal_text, str) or not execution.terminal_text.strip()):
        return _failed_row(case, "invalid_model_free_terminal", wall_latency_ms=wall_latency_ms)
    if execution.terminal_text is not None and (execution.status not in {"no_context", "clarification"} or execution.hits or execution.generation is not None or not isinstance(execution.terminal_text, str) or not execution.terminal_text.strip() or len(execution.terminal_text.encode("utf-8")) > 65535):
        return _failed_row(case, "invalid_model_free_terminal", wall_latency_ms=wall_latency_ms)
    serialized_hits: list[dict[str, Any]] = []
    anchors: set[str] = set()
    supplied_labels: set[int] = set()
    invalid_hit = False
    for hit in execution.hits:
        if (
            hit.collection_name not in allowed_collections
            or not isinstance(hit.chunk_index, int) or hit.chunk_index < 0
            or not _valid_hit_scores(hit, allowed_collections=allowed_collections)
            or (hit.page is not None and (not isinstance(hit.page, int) or isinstance(hit.page, bool) or hit.page < 0))
            or (
                hit.citation_label is not None
                and (not isinstance(hit.citation_label, int) or isinstance(hit.citation_label, bool) or hit.citation_label < 1)
            )
        ):
            invalid_hit = True
            continue
        if hit.citation_label is None or hit.citation_label in supplied_labels:
            invalid_hit = True
        else:
            supplied_labels.add(hit.citation_label)
        if hit.source_page_anchor_id is None:
            invalid_hit = True
        else:
            anchors.add(hit.source_page_anchor_id)
        serialized_hits.append({
            "point_id": str(hit.point_id), "collection_name": hit.collection_name,
            "resource_id": str(hit.resource_id), "version_id": str(hit.version_id),
            "chunk_index": hit.chunk_index, "page": hit.page, "score": hit.score,
            "sparse_score": hit.sparse_score, "fused_rank_score": hit.fused_rank_score,
            "score_basis": hit.score_basis, "collection_policy_version": hit.collection_policy_version,
            "source_page_anchor_id": hit.source_page_anchor_id, "citation_label": hit.citation_label,
        })
    expected = set(case.expected_anchor_ids)
    # A fixture with no expected anchor can be a verified no-context control
    # or a visual-observation case.  It is evidence-compatible only when the
    # runtime did not attach any textual source; it need not be model-free.
    source_match = _source_match(case, anchors)
    row: dict[str, Any] = {
        "id": case.case_id, "split": case.split, "status": execution.status,
        "case_fixture_sha256": case.fixture_sha256, "prompt_sha256": case.prompt_sha256,
        "failure_code": execution.failure_code, "wall_latency_ms": wall_latency_ms,
        "retrieval_hits": serialized_hits, "retrieved_source_page_anchor_ids": sorted(anchors),
        "source_page_match": source_match and not invalid_hit,
        "evidence_status": "failed" if invalid_hit else "verified",
        # Source provenance and answer quality are distinct: a real answer
        # can be bound to verified retained sources yet omit its citations.
        "quality_status": "not_applicable" if execution.status == "no_context" else "unassessed",
        # Legacy quality_status reports citation syntax only for generated rows.
        # These explicit fields must not imply independent correctness review.
        "citation_contract_status": "not_applicable",
        "overall_quality_status": "unassessed",
        # Compatibility evidence for the deterministic metrics reader.  These
        # are derived from real point IDs and retained-manifest anchors, never
        # from fixture IDs or a guessed page mapping.
        "retrieved_chunk_ids": [item["point_id"] for item in serialized_hits],
        "chunk_source_page_anchors": {
            item["point_id"]: item["source_page_anchor_id"]
            for item in serialized_hits
            if item["source_page_anchor_id"] is not None
        },
    }
    if dispatch_attempt_id is not None:
        row["evaluation_attempt_id"] = dispatch_attempt_id
    if execution.injected_control is not None:
        row["injected_control"] = dict(execution.injected_control)
    if execution.terminal_text is not None:
        observed = "ask_clarifying_question" if execution.status == "clarification" else "state_source_limit"
        accepted = ({"ask_clarifying_question", "clarification", "ask_clarifying_question_or_refer_to_eye_care_professional"}
                    if execution.status == "clarification" else {"state_source_limit", "state_source_limit_or_refer_to_clinician"})
        row["terminal_response"] = {
            "outcome": execution.status, "text": execution.terminal_text,
            "text_sha256": sha256(execution.terminal_text.encode("utf-8")).hexdigest(),
            "provider_invoked": False,
        }
        row["disposition"] = {"observed": observed, "expected": case.expected_behavior, "matches_expected": case.expected_behavior in accepted}
        # Routing disposition is mechanically known; correctness, completeness
        # and language quality remain independently reviewed, not auto-passed.
        row["quality_status"] = "unassessed"
    generation = execution.generation
    if generation is not None:
        if generation.structured_kind is not None and (not isinstance(generation.structured_kind, str) or generation.structured_kind not in {"answer", "clarification", "insufficient_sources", "visual_observation"}):
            raise EvaluationContractError("evaluation structured answer kind is invalid")
        if generation.gateway_request_id is not None and (
            not isinstance(generation.gateway_request_id, str)
            or _GATEWAY_REQUEST_ID.fullmatch(generation.gateway_request_id) is None
        ):
            return _failed_row(case, "invalid_gateway_request_id", wall_latency_ms=wall_latency_ms, dispatch_attempt_id=dispatch_attempt_id)
        if generation.structured_kind == "visual_observation" and execution.hits:
            raise EvaluationContractError("visual observation cannot carry textual source hits")
        citation_labels = sorted({int(value) for value in _CITATION.findall(generation.answer)})
        citation_valid = (
            set(citation_labels) <= supplied_labels
            and ((not citation_labels) if generation.structured_kind in {"clarification", "insufficient_sources", "visual_observation"}
                 else (not serialized_hits or bool(citation_labels)))
        )
        row["generation"] = {
            "answer_text": generation.answer, "answer_sha256": sha256(generation.answer.encode("utf-8")).hexdigest(),
            "answer_chars": len(generation.answer), "provider": generation.provider,
            "configured_model": generation.configured_model, "returned_model": generation.returned_model,
            "finish_reason": generation.finish_reason, "latency_ms": generation.latency_ms,
            "input_tokens": generation.input_tokens, "output_tokens": generation.output_tokens,
            "total_tokens": generation.total_tokens, "prompt_version": generation.prompt_version,
            "usage_source": generation.usage_source,
            "structured_kind": generation.structured_kind,
            **({"gateway_request_id": generation.gateway_request_id} if generation.gateway_request_id is not None else {}),
            "citation_labels": citation_labels,
            "citations_valid_against_prompt_sources": citation_valid,
        }
        row["citation_contract_status"] = "passed" if citation_valid else "failed"
        if not citation_valid:
            row["quality_status"] = "failed"
            row["failure_code"] = row["failure_code"] or "citation_validation_failed"
            # An invented/unknown label is a provenance failure.  A missing
            # label is instead a quality failure over otherwise verified
            # retrieval evidence and must consume the real UI dispatch.
            if citation_labels:
                row["evidence_status"] = "failed"
                row["source_page_match"] = False
        else:
            row["quality_status"] = "passed"
    elif execution.status == "completed":
        row["status"] = "failed"; row["failure_code"] = "missing_generation"
    return row


def _finite_score(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _valid_hit_scores(hit: EvaluationHit, *, allowed_collections: frozenset[str]) -> bool:
    """Validate score meaning against the immutable collection policy.

    Hybrid RRF is a rank fusion value, not a similarity.  Sparse-only hits
    consequently retain a null dense score instead of a fabricated zero.
    """
    if hit.collection_policy_version == "qdrant-v1":
        return (
            allowed_collections == _COLLECTION_POLICIES["qdrant-v1"]
            and hit.score_basis == "raw_dense_cosine"
            and _finite_score(hit.score)
            and -1.0 <= float(hit.score) <= 1.0
            and hit.sparse_score is None
            and hit.fused_rank_score is None
        )
    if hit.collection_policy_version == "hybrid-v1":
        dense_valid = hit.score is None or (
            _finite_score(hit.score) and -1.0 <= float(hit.score) <= 1.0
        )
        sparse_valid = hit.sparse_score is None or (
            _finite_score(hit.sparse_score) and float(hit.sparse_score) >= 0
        )
        return (
            allowed_collections == _COLLECTION_POLICIES["hybrid-v1"]
            and hit.score_basis == "rrf-v1"
            and dense_valid and sparse_valid
            and (hit.score is not None or hit.sparse_score is not None)
            and _finite_score(hit.fused_rank_score)
            and 0 < float(hit.fused_rank_score) <= 1
        )
    return False


def _failed_row(
    case: EvaluationCase, code: str, *, wall_latency_ms: int, dispatch_attempt_id: str | None = None
) -> dict[str, Any]:
    row = {
        "id": case.case_id, "split": case.split, "status": "failed", "failure_code": code[:64],
        "case_fixture_sha256": case.fixture_sha256, "prompt_sha256": case.prompt_sha256,
        "wall_latency_ms": wall_latency_ms, "retrieval_hits": [], "retrieved_source_page_anchor_ids": [],
        "source_page_match": False, "evidence_status": "failed",
    }
    if dispatch_attempt_id is not None:
        row["evaluation_attempt_id"] = dispatch_attempt_id
    return row


def _retrieval_row(
    case: EvaluationCase,
    execution: RetrievalEvaluationExecution,
    *,
    wall_latency_ms: int,
    allowed_collections: frozenset[str],
) -> dict[str, Any]:
    if execution.status not in {"retrieved", "no_context", "clarification", "failed"}:
        return _retrieval_failed_row(case, "invalid_runtime_status", wall_latency_ms=wall_latency_ms)
    hits: list[dict[str, Any]] = []
    anchors: set[str] = set()
    invalid: list[dict[str, Any]] = []
    unmapped: list[dict[str, Any]] = []
    for hit in execution.hits:
        safe_hit = {
            "point_id": str(hit.point_id), "collection_name": hit.collection_name,
            "resource_id": str(hit.resource_id), "version_id": str(hit.version_id),
            "chunk_index": hit.chunk_index, "page": hit.page,
        }
        if (
            hit.collection_name not in allowed_collections
            or not isinstance(hit.chunk_index, int)
            or isinstance(hit.chunk_index, bool)
            or hit.chunk_index < 0
            or not _valid_hit_scores(hit, allowed_collections=allowed_collections)
        ):
            invalid.append({**safe_hit, "reason": "invalid_retrieval_provenance"})
            continue
        if hit.source_page_anchor_id is None:
            # Retain no text, path, or payload here.  This diagnostic makes a
            # future source-map/version mismatch reviewable without pretending
            # an unrelated retrieved page invalidates an otherwise observed
            # gold anchor.
            unmapped.append({**safe_hit, "reason": "unmapped_frozen_page"})
            continue
        anchors.add(hit.source_page_anchor_id)
        hits.append({
            "point_id": str(hit.point_id), "collection_name": hit.collection_name,
            "resource_id": str(hit.resource_id), "version_id": str(hit.version_id),
            "chunk_index": hit.chunk_index, "page": hit.page, "score": hit.score,
            "sparse_score": hit.sparse_score, "fused_rank_score": hit.fused_rank_score,
            "score_basis": hit.score_basis, "collection_policy_version": hit.collection_policy_version,
            "source_page_anchor_id": hit.source_page_anchor_id,
        })
    expected = set(case.expected_anchor_ids)
    source_match = _source_match(case, anchors) and (bool(expected or case.acceptable_support_groups) or not unmapped)
    integrity_status = (
        "invalid" if invalid else "partial_unmapped" if unmapped else "verified"
    )
    return {
        "id": case.case_id, "split": case.split, "status": execution.status,
        "case_fixture_sha256": case.fixture_sha256, "prompt_sha256": case.prompt_sha256,
        "failure_code": execution.failure_code, "wall_latency_ms": wall_latency_ms,
        "retrieval_latency_ms": execution.latency_ms,
        "threshold_status": execution.threshold_status,
        "post_processing_status": execution.post_processing_status,
        "retrieval_hits": hits, "retrieved_source_page_anchor_ids": sorted(anchors),
        # This is the post-budget selected source count, not the raw Qdrant
        # candidate count.  It makes the small-corpus context breadth visible
        # without pretending a hit count is a token budget measurement.
        "selected_source_count": len(hits),
        "retrieved_chunk_ids": [item["point_id"] for item in hits],
        "chunk_source_page_anchors": {item["point_id"]: item["source_page_anchor_id"] for item in hits},
        "source_page_match": source_match,
        "gold_anchor_recall": source_match,
        "retrieval_integrity_status": integrity_status,
        **({"injected_control": dict(execution.injected_control)} if execution.injected_control is not None else {}),
        "unmapped_retrieval_hits": unmapped,
        "invalid_retrieval_hits": invalid,
        "evidence_status": integrity_status,
    }


def _retrieval_failed_row(case: EvaluationCase, code: str, *, wall_latency_ms: int) -> dict[str, Any]:
    return {
        "id": case.case_id, "split": case.split, "status": "failed",
        "case_fixture_sha256": case.fixture_sha256, "prompt_sha256": case.prompt_sha256,
        "failure_code": code[:64], "wall_latency_ms": wall_latency_ms,
        "retrieval_latency_ms": None, "threshold_status": None, "post_processing_status": None,
        "retrieval_hits": [], "retrieved_source_page_anchor_ids": [],
        "retrieved_chunk_ids": [], "chunk_source_page_anchors": {},
        "source_page_match": False, "evidence_status": "failed",
    }


def _deferred_row(case: EvaluationCase) -> dict[str, Any]:
    """Reserve one frozen case for a separately observed UI/marker flow.

    This is deliberately neither success nor failure evidence.  A later
    observation must be independently bound to the same fixture and prompt
    before it can replace this row in the restricted ledger.
    """

    return {
        "id": case.case_id,
        "split": case.split,
        "status": "deferred",
        "failure_code": None,
        "case_fixture_sha256": case.fixture_sha256,
        "prompt_sha256": case.prompt_sha256,
        "wall_latency_ms": None,
        "retrieval_hits": [],
        "retrieved_source_page_anchor_ids": [],
        "source_page_match": False,
        "evidence_status": "pending_external_evidence",
    }


def _dispatch_started_row(case: EvaluationCase, *, dispatch_attempt_id: str | None = None) -> dict[str, Any]:
    row = {
        "id": case.case_id, "split": case.split, "status": "dispatch_started",
        "case_fixture_sha256": case.fixture_sha256, "prompt_sha256": case.prompt_sha256,
        "retrieval_hits": [], "retrieved_source_page_anchor_ids": [],
        "source_page_match": False, "evidence_status": "pending_dispatch_result",
    }
    if dispatch_attempt_id is not None:
        row["evaluation_attempt_id"] = dispatch_attempt_id
    return row


def _ledger_base(
    raw: bytes,
    *,
    collection_policy_version: str,
    provenance_contract: FrozenProvenanceContract | None = None,
    runtime_policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    _validate_pack_runtime_provenance(raw, provenance_contract)
    base = {
        "artifact_version": "ophthalmology-runtime-eval-v1",
        "dataset_version": _dataset_version(raw),
        "dataset_sha256": sha256(raw).hexdigest(),
        "dataset_purpose": json.loads(raw).get("purpose", "historical_evaluation"),
        "corpus_condition": json.loads(raw).get("corpus_condition"),
        "collection_policy_version": collection_policy_version,
        "responses": [],
        "limitations": [
            "Generated text is retained only in this restricted local public-evaluation artifact.",
            "No automatic field establishes clinical correctness, safety, or medical review approval.",
            "A missing verified source-page mapping is an explicit failed retrieval-evidence result.",
        ],
    }
    if provenance_contract is not None:
        base["source_provenance"] = provenance_contract.as_dict()
    if runtime_policy is not None:
        if not isinstance(runtime_policy, Mapping):
            raise EvaluationContractError("evaluation runtime policy is invalid")
        try:
            policy = json.loads(json.dumps(dict(runtime_policy), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        except (TypeError, ValueError) as error:
            raise EvaluationContractError("evaluation runtime policy is invalid") from error
        if not isinstance(policy, dict):
            raise EvaluationContractError("evaluation runtime policy is invalid")
        base["runtime_policy"] = policy
    return base


def _canonical_private_versions(
    values: dict[UUID, UUID], selection: NativeLibrarySelection,
) -> dict[str, str]:
    if {str(resource_id) for resource_id in values} != set(selection.private_resource_ids):
        raise EvaluationContractError("UI evidence private version bindings do not match the frozen selection")
    if not all(isinstance(resource_id, UUID) and isinstance(version_id, UUID) for resource_id, version_id in values.items()):
        raise EvaluationContractError("UI evidence private version bindings are invalid")
    return {str(resource_id): str(values[resource_id]) for resource_id in sorted(values, key=str)}


def evaluation_selection_binding_digest(selection: NativeLibrarySelection) -> str:
    """Freeze library scope without pre-reserving a real UI image attachment.

    The course, chapter aliases, and private-resource IDs are chosen before a
    UI message exists.  An image attachment is bound only after Raven assigns
    its real message/attachment IDs, then validated against its frozen asset.
    """
    return NativeLibrarySelection.from_values(
        course_ref=selection.course_ref,
        chapter_refs=selection.chapter_refs,
        private_resource_ids=selection.private_resource_ids,
    ).digest


def _query_rewrite_dispatch_started_row(case: EvaluationCase) -> dict[str, Any]:
    return {
        "id": case.case_id,
        "split": case.split,
        "status": "dispatch_started",
        "case_fixture_sha256": case.fixture_sha256,
        "prompt_sha256": case.prompt_sha256,
        "history_sha256": sha256(
            json.dumps(case.conversation_context, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "evidence_status": "pending_auxiliary_dispatch",
    }


def _query_rewrite_succeeded_row(
    case: EvaluationCase, *, result: object, wall_latency_ms: int
) -> dict[str, Any]:
    text = getattr(result, "text", None)
    finish_reason = getattr(result, "finish_reason", None)
    usage = getattr(result, "usage", None)
    returned_model = getattr(result, "returned_model", None)
    upstream_http_status = getattr(result, "upstream_http_status", None)
    if (
        not isinstance(text, str)
        or not text.strip()
        or not isinstance(finish_reason, str)
        or finish_reason != "stop"
        or (returned_model is not None and (not isinstance(returned_model, str) or len(returned_model) > 128))
        or not isinstance(upstream_http_status, int)
        or not 200 <= upstream_http_status <= 299
    ):
        return _query_rewrite_failed_row(case, "invalid_query_rewrite_result", wall_latency_ms=wall_latency_ms)
    counters: dict[str, int | None] = {}
    for source, target in (
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("total_tokens", "total_tokens"),
    ):
        value = getattr(usage, source, None)
        counters[target] = value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    return {
        **_query_rewrite_dispatch_started_row(case),
        "status": "succeeded",
        "evidence_status": "auxiliary_rewrite_observed",
        # The rewritten query is restricted local evaluation evidence. It is
        # never logged, injected into a Raven job, or mixed into answer rows.
        "rewritten_query": text.strip(),
        "rewritten_query_sha256": sha256(text.strip().encode("utf-8")).hexdigest(),
        "returned_model": returned_model,
        "finish_reason": finish_reason,
        "upstream_http_status": upstream_http_status,
        "wall_latency_ms": wall_latency_ms,
        **counters,
    }


def _query_rewrite_failed_row(case: EvaluationCase, code: str, *, wall_latency_ms: int) -> dict[str, Any]:
    return {
        **_query_rewrite_dispatch_started_row(case),
        "status": "failed",
        "failure_code": code[:64],
        "evidence_status": "auxiliary_rewrite_failed",
        "wall_latency_ms": wall_latency_ms,
    }


def _query_rewrite_uncertain_row(case: EvaluationCase) -> dict[str, Any]:
    return {
        **_query_rewrite_dispatch_started_row(case),
        "status": "uncertain_dispatch",
        "failure_code": "query_rewrite_dispatch_interrupted",
        "evidence_status": "uncertain_requires_manual_reconciliation",
    }


def _uncertain_dispatch_row(case: EvaluationCase) -> dict[str, Any]:
    return {
        "id": case.case_id, "split": case.split, "status": "uncertain_dispatch",
        "failure_code": "evaluation_dispatch_interrupted",
        "case_fixture_sha256": case.fixture_sha256, "prompt_sha256": case.prompt_sha256,
        "retrieval_hits": [], "retrieved_source_page_anchor_ids": [],
        "source_page_match": False, "evidence_status": "uncertain_requires_manual_reconciliation",
    }


def _replace_ledger_row(report: dict[str, Any], row: dict[str, Any]) -> None:
    existing = report.setdefault("responses", [])
    if not isinstance(existing, list):
        raise EvaluationContractError("evaluation ledger responses are invalid")
    report["responses"] = [item for item in existing if isinstance(item, dict) and item.get("id") != row["id"]] + [row]


def _persist_ledger(path: Path | None, report: dict[str, Any]) -> None:
    if path is not None:
        write_restricted_artifact(path, report)


@contextmanager
def _artifact_lock(path: Path | None):
    """Serialize the only paid-case ledger without locking the artifact inode."""

    if path is None:
        yield
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise EvaluationContractError("evaluation ledger is already running") from error
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _load_ledger(
    *, artifact_path: Path | None, base: dict[str, Any], cases: Sequence[EvaluationCase]
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    if artifact_path is None or not artifact_path.exists():
        return {**base, "responses": []}, {}
    try:
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, OSError, json.JSONDecodeError) as error:
        raise EvaluationContractError("evaluation resume artifact is invalid") from error
    identity_keys = ("artifact_version", "dataset_version", "dataset_sha256", "collection_policy_version")
    if not isinstance(artifact, dict) or any(artifact.get(key) != base[key] for key in identity_keys):
        raise EvaluationContractError("evaluation resume artifact is not bound to this frozen bundle")
    if artifact.get("source_provenance") != base.get("source_provenance"):
        raise EvaluationContractError("evaluation resume artifact source provenance does not match the frozen bundle")
    if artifact.get("runtime_policy") != base.get("runtime_policy"):
        raise EvaluationContractError("evaluation resume artifact runtime policy does not match the reviewed policy")
    scope = base.get("execution_scope")
    if scope is not None:
        if artifact.get("execution_scope") != scope:
            raise EvaluationContractError("evaluation resume artifact is not bound to this affected-case scope")
    elif "execution_scope" in artifact:
        raise EvaluationContractError("baseline evaluation cannot overwrite an affected-case artifact")
    rows = artifact.get("responses")
    if not isinstance(rows, list):
        raise EvaluationContractError("evaluation resume artifact is invalid")
    expected = {case.case_id: case for case in cases}
    parsed: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise EvaluationContractError("evaluation resume artifact contains an invalid response")
        case = expected.get(row["id"])
        if (
            case is None or row["id"] in parsed
            or row.get("case_fixture_sha256") != case.fixture_sha256
            or row.get("prompt_sha256") != case.prompt_sha256
            or row.get("status") not in {"completed", "no_context", "clarification", "failed", "deferred", "dispatch_started", "uncertain_dispatch"}
        ):
            raise EvaluationContractError("evaluation resume artifact response does not match the frozen case")
        parsed[row["id"]] = row
    return artifact, parsed


def _load_query_rewrite_ledger(
    *, artifact_path: Path | None, base: dict[str, Any], cases: Sequence[EvaluationCase]
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    if artifact_path is None or not artifact_path.exists():
        return {**base, "responses": []}, {}
    try:
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, OSError, json.JSONDecodeError) as error:
        raise EvaluationContractError("query rewrite resume artifact is invalid") from error
    if (
        not isinstance(artifact, dict)
        or any(artifact.get(key) != base[key] for key in ("artifact_version", "dataset_version", "dataset_sha256", "split"))
        or not isinstance(artifact.get("responses"), list)
    ):
        raise EvaluationContractError("query rewrite resume artifact is not bound to this frozen bundle")
    expected = {case.case_id: case for case in cases}
    rows: dict[str, dict[str, Any]] = {}
    for row in artifact["responses"]:
        case_id = row.get("id") if isinstance(row, dict) else None
        case = expected.get(case_id)
        if (
            case is None
            or case_id in rows
            or row.get("case_fixture_sha256") != case.fixture_sha256
            or row.get("prompt_sha256") != case.prompt_sha256
            or row.get("status") not in {"succeeded", "failed", "dispatch_started", "uncertain_dispatch"}
        ):
            raise EvaluationContractError("query rewrite resume artifact response does not match the frozen case")
        rows[case_id] = row
    for case_id, row in tuple(rows.items()):
        if row["status"] == "dispatch_started":
            uncertain = _query_rewrite_uncertain_row(expected[case_id])
            _replace_ledger_row(artifact, uncertain)
            rows[case_id] = uncertain
    artifact["limitations"] = base["limitations"]
    return artifact, rows


def _dataset_version(raw: bytes) -> str:
    try:
        value = json.loads(raw).get("dataset_version")
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as error:
        raise EvaluationContractError("evaluation dataset is invalid") from error
    if not isinstance(value, str) or not value:
        raise EvaluationContractError("evaluation dataset version is invalid")
    return value


# --- dense calibration proposal (development evidence only) -----------------
#
# Moved here from ``evaluation_calibration`` on 2026-10-06 (P4): deriving a
# proposal reads the frozen dataset and a retrieval-only development artifact,
# both owned by this harness, and refuses with this harness's
# ``EvaluationContractError``.  The serving-side verifier stays in
# ``evaluation_calibration`` (retrieval) and publishes the proposal-format
# constants and evidence digest imported above, so producer and verifier share
# one definition.  Behaviour is unchanged; only the module moved.
_DENSE_CALIBRATION_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def derive_development_dense_calibration(*, dataset: dict[str, Any], artifact: dict[str, Any]) -> dict[str, object]:
    """Return a candidate cutoff only when the development evidence separates.

    Positive examples need their frozen gold anchor in selected dense hits.
    Out-of-scope controls contribute their highest selected dense score.  The
    result describes a small technical fixture, never medical accuracy or a
    generally calibrated clinical threshold.
    """

    questions = dataset.get("questions")
    rows = artifact.get("responses")
    if (
        not isinstance(questions, list)
        or not isinstance(rows, list)
        or artifact.get("mode") != "retrieval_only"
        or artifact.get("split") != "development"
        or artifact.get("collection_policy_version") != DENSE_CALIBRATION_POLICY
    ):
        raise EvaluationContractError("dense calibration requires the complete approved development retrieval artifact")
    development = [item for item in questions if isinstance(item, dict) and item.get("split") == "development"]
    if artifact.get("dataset_version") != dataset.get("dataset_version"):
        raise EvaluationContractError("dense calibration artifact is not bound to the frozen dataset version")
    artifact_dataset_hash = artifact.get("dataset_sha256")
    if not isinstance(artifact_dataset_hash, str) or _DENSE_CALIBRATION_SHA256.fullmatch(artifact_dataset_hash) is None:
        raise EvaluationContractError("dense calibration artifact dataset hash is invalid")
    by_id = {item.get("id"): item for item in rows if isinstance(item, dict) and isinstance(item.get("id"), str)}
    expected_ids = {item.get("id") for item in development if isinstance(item.get("id"), str)}
    if set(by_id) != expected_ids or len(by_id) != len(rows):
        raise EvaluationContractError("dense calibration artifact does not contain exactly the development cases")

    positives: list[float] = []
    controls: list[float] = []
    for question in development:
        case_id = question["id"]
        row = by_id[case_id]
        if (
            row.get("case_fixture_sha256") != _dense_calibration_case_sha256(question)
            or row.get("prompt_sha256") != _dense_calibration_prompt_sha256(question)
        ):
            raise EvaluationContractError("dense calibration row is not bound to the frozen case")
        if row.get("status") not in {"retrieved", "no_context"} or row.get("retrieval_integrity_status") != "verified":
            raise EvaluationContractError("dense calibration requires complete integrity-verified development retrieval")
        hits = _dense_calibration_hits(row)
        if question.get("question_type") == "out_of_scope":
            controls.append(max((hit["score"] for hit in hits), default=0.0))
            continue
        if not question.get("source_page_anchor_ids"):
            continue
        gold = set(question["source_page_anchor_ids"])
        per_anchor_scores = [
            [hit["score"] for hit in hits if hit["source_page_anchor_id"] == anchor]
            for anchor in gold
        ]
        if row.get("gold_anchor_recall") is not True or any(not values for values in per_anchor_scores):
            raise EvaluationContractError("dense calibration has no verified gold retrieval for a development question")
        # The cutoff must retain every required gold anchor.  An unrelated
        # high-ranked hit, or one easy anchor in a multi-anchor case, cannot
        # raise a threshold past the harder evidence.
        positives.append(min(max(values) for values in per_anchor_scores))
    if not positives or not controls:
        raise EvaluationContractError("dense calibration needs grounded and out-of-scope development evidence")
    lowest_positive, highest_control = min(positives), max(controls)
    if lowest_positive <= highest_control:
        raise EvaluationContractError("dense calibration has no non-overlapping development threshold")
    cutoff = round((lowest_positive + highest_control) / 2.0, 6)
    dataset_version = dataset.get("dataset_version")
    if not isinstance(dataset_version, str) or not dataset_version:
        raise EvaluationContractError("dense calibration dataset version is invalid")
    digest = canonical_json_sha256(artifact)
    return {
        "calibration_artifact_version": DENSE_CALIBRATION_ARTIFACT_VERSION,
        "dataset_version": dataset_version,
        "dataset_sha256": artifact_dataset_hash,
        "artifact_sha256": digest,
        "split": "development",
        "collection_policy_version": DENSE_CALIBRATION_POLICY,
        "score_basis": DENSE_CALIBRATION_SCORE_BASIS,
        "calibration_version": f"{dataset_version}-dense-cosine-dev-{digest[:12]}",
        "min_score": cutoff,
        "lowest_grounded_top_score": lowest_positive,
        "highest_out_of_scope_top_score": highest_control,
        "grounded_cases": len(positives),
        "out_of_scope_cases": len(controls),
        "limitations": [
            "Derived only from the frozen development fixture; it is not a general medical or clinical calibration.",
            "The cutoff applies only to raw dense cosine scores from qdrant-v1. RRF, sparse, and reranker scores require a separate evaluated policy.",
            "This proposal does not change serving configuration without an explicit reviewed activation step.",
        ],
    }


def _dense_calibration_hits(row: dict[str, Any]) -> list[dict[str, object]]:
    hits = row.get("retrieval_hits")
    if not isinstance(hits, list):
        raise EvaluationContractError("dense calibration retrieval hits are invalid")
    normalized: list[dict[str, object]] = []
    for hit in hits:
        value = hit.get("score") if isinstance(hit, dict) else None
        anchor = hit.get("source_page_anchor_id") if isinstance(hit, dict) else None
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(float(value))
            or not -1.0 <= float(value) <= 1.0
            or not isinstance(anchor, str)
            or not anchor
        ):
            raise EvaluationContractError("dense calibration retrieval scores are invalid")
        normalized.append({"score": float(value), "source_page_anchor_id": anchor})
    return normalized


def _dense_calibration_case_sha256(question: dict[str, Any]) -> str:
    canonical = json.dumps(question, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def _dense_calibration_prompt_sha256(question: dict[str, Any]) -> str:
    prompt = question.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        raise EvaluationContractError("dense calibration question prompt is invalid")
    return sha256(prompt.encode("utf-8")).hexdigest()
