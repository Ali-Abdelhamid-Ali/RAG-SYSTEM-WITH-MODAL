"""Run the frozen 30-case public ophthalmology evaluation only when armed."""
from __future__ import annotations

import argparse
import asyncio
import json
from hashlib import sha256
import os
from pathlib import Path
import stat

_ROOT = Path(__file__).resolve().parents[1]
from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.stores.library.evaluation_budget import BudgetRefused, require_configured_v2_budget
from scr.stores.library.evaluation import (
    EvaluationContractError,
    load_frozen_cases,
    reserved_ui_case_ids,
    load_frozen_provenance_contract,
    record_verified_ui_evaluation_evidence,
    reserve_ui_evaluation_case,
)
from scr.stores.library.evaluation_entrypoint import (
    load_verified_evaluation_runtime_policy,
    preflight_isolated_evaluation,
    run_isolated_evaluation,
    run_isolated_query_rewrite_evaluation,
    run_isolated_retrieval_evaluation,
)
from scr.stores.library.evaluation_runtime import FrozenManifestAnchorResolver
from scr.stores.library.evaluation_ui_evidence import (
    UiEvaluationEvidenceRequest,
    load_frozen_media_assets,
    read_verified_ui_evaluation_evidence,
)


_DATASET = _ROOT / "test" / "evaluation" / "ophthalmology_questions.v1.json"
_CHUNKS = _ROOT / "test" / "evaluation" / "ophthalmology_chunks.v2.json"
_SOURCES = _ROOT / "test" / "evaluation" / "ophthalmology_sources_manifest.v2.json"
_VERSION = "ophthalmology-eval-v1.7"
_SHA256 = "29e70bf47eed98d3da1a723a7d6942977897cbec883f87c1ecc7df363e584a4c"
_CHUNK_MAP_VERSION = "ophthalmology-page-anchor-v2"
_CHUNK_MAP_SHA256 = "78837a68faa993746ee280d5e0b5b66a02166ce3fd89610fd80be65766cf30d5"
_SOURCE_MANIFEST_VERSION = "ophthalmology-sources-v2"
_SOURCE_MANIFEST_SHA256 = "b8a0564560686211506085694ee26512db06e27bd3a2cbf7664cf1264278a801"
_RETRIEVAL_RUNTIME_FAILURE_STATUSES = frozenset({"failed", "uncertain_dispatch"})


def _retrieval_has_runtime_failure(report: dict[str, object]) -> bool:
    """Keep a persisted retrieval ledger distinct from a successful runtime run."""
    responses = report.get("responses")
    if not isinstance(responses, list):
        return True
    return any(
        not isinstance(row, dict)
        or row.get("status") in _RETRIEVAL_RUNTIME_FAILURE_STATUSES
        for row in responses
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the frozen isolated public ophthalmology evaluation")
    parser.add_argument("--dataset", type=Path, help="explicit reviewed validation pack; never auto-select latest")
    parser.add_argument("--expected-dataset-sha256", help="required with --dataset")
    parser.add_argument("--validate-dataset", action="store_true", help="local pack/hash validation only; no clients, mapping or ledger")
    parser.add_argument("--mapping", type=Path, help="0600 isolated fixture mapping JSON")
    parser.add_argument("--artifact", type=Path, help="0600 restricted output ledger JSON")
    parser.add_argument("--execute", action="store_true", help="perform the paid, ledger-bound 28 automated cases")
    parser.add_argument(
        "--case-id", action="append", default=[], metavar="ID",
        help="repeatable explicit affected automated case ID; valid only with --execute",
    )
    parser.add_argument(
        "--retrieve-only",
        action="store_true",
        help="measure selected-library retrieval only; never dispatch MedMo answers",
    )
    parser.add_argument("--capture-retrieval", action="store_true",
                        help="write one opaque pre-rerank capture; requires --retrieve-only and one --case-id")
    parser.add_argument(
        "--rewrite-only",
        action="store_true",
        help="run only development follow-up query rewrites into a separate restricted ledger; never dispatch answers",
    )
    parser.add_argument(
        "--split",
        choices=("development", "held_out", "validation", "all"),
        default="development",
        help="frozen retrieval subset; defaults to development to keep held-out evidence sealed",
    )
    parser.add_argument(
        "--reserve-ui-case", metavar="ID",
        help="durably reserve one verified UI send before the user presses Send",
    )
    parser.add_argument(
        "--import-ui-evidence", type=Path,
        help="0600 JSON with exact already-delivered UI job/run identifiers; never dispatches a model",
    )
    return parser



def _selected_bundle(args: argparse.Namespace) -> tuple:
    """Read only explicit local, pinned artifacts; this grants no paid permission."""
    if bool(args.dataset) != bool(args.expected_dataset_sha256):
        raise EvaluationContractError("dataset and expected SHA must be paired")
    if args.dataset is None:
        return (_DATASET, _VERSION, _SHA256, _CHUNKS, _SOURCES,
                _CHUNK_MAP_VERSION, _CHUNK_MAP_SHA256, _SOURCE_MANIFEST_VERSION, _SOURCE_MANIFEST_SHA256)
    path = args.dataset.resolve()
    if path.stat().st_size > 5_000_000:
        raise EvaluationContractError("dataset exceeds bound")
    raw = path.read_bytes()
    # Reviewed packet readiness is pinned independently of caller-supplied hash.
    pinned = "b31cd3c94b5da427626425461a0e0319234b5d94ac25cd1276f9e5601247b59a"
    from scr.stores.library.evaluation import HISTORICAL_REGRESSION_SHA256, HISTORICAL_REGRESSION_VERSION
    if sha256(raw).hexdigest() != args.expected_dataset_sha256 or args.expected_dataset_sha256 not in {pinned, HISTORICAL_REGRESSION_SHA256}:
        raise EvaluationContractError("dataset is not the reviewed packet")
    data = json.loads(raw)
    historical = args.expected_dataset_sha256 == HISTORICAL_REGRESSION_SHA256
    version = HISTORICAL_REGRESSION_VERSION if historical else "ophthalmology-validation-v2.1-agent-reviewed-frozen"
    expected_review = "historical_questions_reviewed" if historical else "independently_reviewed_frozen"
    if data.get("review_state") != expected_review:
        raise EvaluationContractError("dataset is still a draft")
    load_frozen_cases(path, expected_dataset_version=version)
    chunks, sources = path.parent / data["chunk_map"], path.parent / data["source_manifest"]
    cm, sm = json.loads(chunks.read_text()), json.loads(sources.read_text())
    load_frozen_provenance_contract(
        chunk_map_path=chunks, source_manifest_path=sources,
        expected_chunk_map_version=cm["chunk_map_version"], expected_chunk_map_sha256=data["chunk_map_sha256"],
        expected_source_manifest_version=sm["manifest_version"], expected_source_manifest_sha256=data["source_manifest_sha256"],
    )
    catalog = (_ROOT / "test/evaluation/sources").resolve()
    for asset in sm["sources"] + sm.get("media_assets", []):
        source = (_ROOT / asset["local_path"]).resolve()
        if not source.is_relative_to(catalog) or source.stat().st_size > 50 * 1024 * 1024:
            raise EvaluationContractError("source outside bounded local catalog")
        if sha256(source.read_bytes()).hexdigest() != asset["sha256"]:
            raise EvaluationContractError("source bytes changed")
    return (path, version, args.expected_dataset_sha256, chunks, sources,
            cm["chunk_map_version"], data["chunk_map_sha256"], sm["manifest_version"], data["source_manifest_sha256"])


def _validate_historical_regression_mapping(mapping, dataset_path, source_manifest_path):
    data = json.loads(dataset_path.read_text())
    if data.get("purpose") != "historical_regression":
        return
    sources = json.loads(source_manifest_path.read_text())["sources"]
    expected = {(row["id"], row["sha256"]) for row in sources}
    bindings = tuple(mapping.source_bindings_by_version.values())
    if len(bindings) != 3 or {(row.source_id, row.original_digest) for row in bindings} != expected:
        raise EvaluationContractError("historical regression requires exactly the three bound sources")
    scope = data["selection_scope"]
    selections = (mapping.default_selection, *mapping.selections_by_case.values())
    if mapping.injected_controls_by_case or any(
        selection.course_ref != scope["course_ref"]
        or tuple(selection.chapter_refs) != tuple(scope["chapter_refs"])
        or selection.private_resource_ids or selection.images or selection.course_selections
        for selection in selections
    ):
        raise EvaluationContractError("historical regression selection differs from the reviewed chapter")

def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        (_dataset, _version, _sha256, _chunks, _sources, _chunk_map_version,
         _chunk_map_sha256, _source_manifest_version, _source_manifest_sha256) = _selected_bundle(args)
    except (EvaluationContractError, OSError, ValueError, KeyError, TypeError):
        print(json.dumps({"status": "dataset_validation_failed"}))
        return 2
    if args.validate_dataset:
        if any((args.execute, args.retrieve_only, args.capture_retrieval, args.rewrite_only, args.reserve_ui_case, args.import_ui_evidence, args.case_id, args.mapping, args.artifact)):
            _parser().error("--validate-dataset is standalone")
        cases = load_frozen_cases(_dataset, expected_dataset_version=_version)
        print(json.dumps({"status": "dataset_validated", "dataset_version": _version, "cases": len(cases), "paid_approval": False}))
        return 0
    if args.artifact is None:
        _parser().error("--artifact is required except with --validate-dataset")
    if args.dataset and args.rewrite_only:
        _parser().error("validation packs are not development rewrite datasets")
    if sum(bool(value) for value in (args.execute, args.retrieve_only, args.rewrite_only, args.reserve_ui_case, args.import_ui_evidence)) > 1:
        _parser().error("--execute, --retrieve-only, --rewrite-only, --reserve-ui-case, and --import-ui-evidence cannot be combined")
    if args.split != "development" and not args.retrieve_only:
        _parser().error("--split is available only with --retrieve-only")
    if args.case_id and not args.execute and not args.retrieve_only:
        _parser().error("--case-id is available only with --execute or --retrieve-only")
    if args.capture_retrieval and (not args.retrieve_only or len(args.case_id) != 1):
        _parser().error("--capture-retrieval requires --retrieve-only and exactly one --case-id")
    if args.retrieve_only and args.case_id and not args.capture_retrieval and args.split != "development":
        _parser().error("ordinary affected retrieval is limited to the development split")
    if len(set(args.case_id)) != len(args.case_id):
        _parser().error("--case-id may not be repeated")
    if args.mapping is None and not args.rewrite_only:
        _parser().error("--mapping is required unless --rewrite-only is used")
    if args.execute or args.reserve_ui_case or (args.retrieve_only and (args.capture_retrieval or os.getenv("RAVEN_EVALUATION_RETRIEVAL") == "1")) or (args.rewrite_only and os.getenv("RAVEN_EVALUATION_QUERY_REWRITE") == "1"):
        try:
            require_configured_v2_budget()
        except BudgetRefused:
            print(json.dumps({"status": "answer_budget_required"}))
            return 2
    if args.rewrite_only:
        if os.getenv("RAVEN_EVALUATION_QUERY_REWRITE") != "1":
            print(json.dumps({"status": "query_rewrite_not_armed"}))
            return 2
        try:
            report = asyncio.run(
                run_isolated_query_rewrite_evaluation(
                    dataset_path=_dataset,
                    expected_dataset_version=_version,
                    expected_dataset_sha256=_sha256,
                    artifact_path=args.artifact,
                )
            )
        except EvaluationContractError as error:
            print(json.dumps({"status": "query_rewrite_failed", "error_class": type(error).__name__}))
            return 2
        counts: dict[str, int] = {}
        for row in report["responses"]:
            status = row["status"]
            counts[status] = counts.get(status, 0) + 1
        print(json.dumps({"status": "query_rewrite_finished", "dataset_version": report["dataset_version"], "counts": counts}, sort_keys=True))
        return 0
    # An explicitly selected retrieval/capture/answer case validates only the
    # control bound to that case.  Full runs deliberately retain validation of
    # every frozen adversarial control.
    preflight_case_ids = frozenset(args.case_id) if args.case_id else None
    try:
        mapping, cases = preflight_isolated_evaluation(
            dataset_path=_dataset,
            expected_dataset_version=_version,
            expected_dataset_sha256=_sha256,
            mapping_path=args.mapping,
            required_case_ids=preflight_case_ids,
        )
    except EvaluationContractError as error:
        print(json.dumps({"status": "preflight_failed", "error_class": type(error).__name__}))
        return 2
    if args.dataset:
        try:
            _validate_historical_regression_mapping(mapping, _dataset, _sources)
        except EvaluationContractError:
            print(json.dumps({"status": "historical_regression_mapping_invalid"}))
            return 2
        required_sources = {item["id"]: item["sha256"] for item in json.loads(_sources.read_text())["sources"]}
        bindings = mapping.source_bindings_by_version.values()
        provided = {(item.source_id, item.original_digest) for item in bindings}
        if not set(required_sources.items()) <= provided:
            print(json.dumps({"status": "source_version_mapping_incomplete"}))
            return 2
    ui_ids = reserved_ui_case_ids(cases)
    if (args.reserve_ui_case and args.reserve_ui_case not in ui_ids) or set(args.case_id) & ui_ids:
        print(json.dumps({"status": "invalid_dispatch_case"}))
        return 2
    ordinary_retrieval_case_ids = (
        frozenset(args.case_id)
        if args.retrieve_only and args.case_id and not args.capture_retrieval
        else None
    )
    if ordinary_retrieval_case_ids is not None:
        cases_by_id = {case.case_id: case for case in cases}
        if (
            not ordinary_retrieval_case_ids <= set(cases_by_id)
            or any(cases_by_id[case_id].split != "development" for case_id in ordinary_retrieval_case_ids)
        ):
            print(json.dumps({"status": "invalid_retrieval_case"}))
            return 2
    if args.reserve_ui_case:
        try:
            runtime_policy = load_verified_evaluation_runtime_policy()
            mapping.require_runtime_policy(runtime_policy)
            case = next(item for item in cases if item.case_id == args.reserve_ui_case)
            provenance = load_frozen_provenance_contract(
                chunk_map_path=_chunks, source_manifest_path=_sources,
                expected_chunk_map_version=_chunk_map_version, expected_chunk_map_sha256=_chunk_map_sha256,
                expected_source_manifest_version=_source_manifest_version,
                expected_source_manifest_sha256=_source_manifest_sha256,
            )
            report = reserve_ui_evaluation_case(
                dataset_path=_dataset, expected_dataset_version=_version, expected_dataset_sha256=_sha256,
                artifact_path=args.artifact, case_id=args.reserve_ui_case,
                collection_policy_version=mapping.collection_policy_version,
                provenance_contract=provenance, expected_selection=mapping.selection_for_case(case),
                expected_private_versions=mapping.private_versions_for_case(case),
                runtime_policy=runtime_policy,
            )
        except (EvaluationContractError, StopIteration):
            print(json.dumps({"status": "ui_reservation_failed"}))
            return 2
        print(json.dumps({"status": "ui_dispatch_reserved", "case_id": args.reserve_ui_case, "dataset_version": report["dataset_version"]}))
        return 0
    if args.import_ui_evidence is not None:
        try:
            runtime_policy = load_verified_evaluation_runtime_policy()
            mapping.require_runtime_policy(runtime_policy)
            request = UiEvaluationEvidenceRequest.from_json(_restricted_json(args.import_ui_evidence))
            case = next(item for item in cases if item.case_id == request.case_id)
            provenance = load_frozen_provenance_contract(
                chunk_map_path=_chunks, source_manifest_path=_sources,
                expected_chunk_map_version=_chunk_map_version, expected_chunk_map_sha256=_chunk_map_sha256,
                expected_source_manifest_version=_source_manifest_version,
                expected_source_manifest_sha256=_source_manifest_sha256,
            )
            session_factory = create_session_factory(DatabaseSettings.from_environment())
            evidence = read_verified_ui_evaluation_evidence(
                session_factory=session_factory, request=request, case=case,
                media_assets=load_frozen_media_assets(_sources),
                collection_policy_version=mapping.collection_policy_version,
                expected_selection=mapping.selection_for_case(case),
                expected_private_versions=mapping.private_versions_for_case(case),
                allowed_version_ids=frozenset(mapping.source_bindings_by_version),
                anchor_resolver=FrozenManifestAnchorResolver.from_chunk_map(
                    session_factory=session_factory, bindings_by_version=mapping.source_bindings_by_version,
                    chunk_map_path=_chunks, source_manifest_path=_sources,
                ),
            )
            report = record_verified_ui_evaluation_evidence(
                dataset_path=_dataset, expected_dataset_version=_version, expected_dataset_sha256=_sha256,
                artifact_path=args.artifact, evidence=evidence,
                collection_policy_version=mapping.collection_policy_version,
                provenance_contract=provenance, expected_selection=mapping.selection_for_case(case),
                expected_private_versions=mapping.private_versions_for_case(case),
                runtime_policy=runtime_policy,
            )
        except (EvaluationContractError, OSError, KeyError, StopIteration):
            print(json.dumps({"status": "ui_evidence_import_failed"}))
            return 2
        print(json.dumps({"status": "ui_evidence_imported", "case_id": request.case_id, "dataset_version": report["dataset_version"]}))
        return 0
    if not args.execute:
        if args.retrieve_only:
            if not args.capture_retrieval and os.getenv("RAVEN_EVALUATION_RETRIEVAL") != "1":
                print(json.dumps({"status": "retrieval_not_armed"}))
                return 2
            try:
                report = asyncio.run(
                    run_isolated_retrieval_evaluation(
                    dataset_path=_dataset,
                    expected_dataset_version=_version,
                    expected_dataset_sha256=_sha256,
                    chunk_map_path=_chunks,
                    source_manifest_path=_sources,
                    mapping_path=args.mapping,
                    artifact_path=args.artifact,
                    split=args.split,
                    expected_chunk_map_version=_chunk_map_version,
                    expected_chunk_map_sha256=_chunk_map_sha256,
                    expected_source_manifest_version=_source_manifest_version,
                    expected_source_manifest_sha256=_source_manifest_sha256,
                    capture_case_id=args.case_id[0] if args.capture_retrieval else None,
                    selected_case_ids=ordinary_retrieval_case_ids,
                    )
                )
            except EvaluationContractError:
                print(json.dumps({"status": "retrieval_capture_failed" if args.capture_retrieval else "retrieval_runtime_failed"}))
                return 2
            if args.capture_retrieval:
                print(json.dumps({"status": "retrieval_capture_finished", "case_id": args.case_id[0]}, sort_keys=True))
                return 0
            counts: dict[str, int] = {}
            for row in report["responses"]:
                status = row["status"]
                counts[status] = counts.get(status, 0) + 1
            runtime_failed = _retrieval_has_runtime_failure(report)
            print(json.dumps({
                "status": "retrieval_runtime_failed" if runtime_failed else "retrieval_finished",
                "dataset_version": report["dataset_version"],
                "split": report["split"],
                "counts": counts,
                **({"selected_case_ids": sorted(ordinary_retrieval_case_ids)} if ordinary_retrieval_case_ids is not None else {}),
            }, sort_keys=True))
            return 2 if runtime_failed else 0
        print(json.dumps({"status": "ready", "dataset_version": _version, "cases": len(cases), "automated_cases": len(cases) - len(ui_ids), "reserved_ui_cases": len(ui_ids)}))
        return 0
    if os.getenv("RAVEN_EVALUATION_EXECUTE") != "1":
        print(json.dumps({"status": "not_armed"}))
        return 2
    affected_case_ids = frozenset(args.case_id) if args.case_id else None
    report = asyncio.run(
        run_isolated_evaluation(
            dataset_path=_dataset,
            expected_dataset_version=_version,
            expected_dataset_sha256=_sha256,
            chunk_map_path=_chunks,
            source_manifest_path=_sources,
            mapping_path=args.mapping,
            artifact_path=args.artifact,
            expected_chunk_map_version=_chunk_map_version,
            expected_chunk_map_sha256=_chunk_map_sha256,
            expected_source_manifest_version=_source_manifest_version,
            expected_source_manifest_sha256=_source_manifest_sha256,
            affected_case_ids=affected_case_ids,
        )
    )
    counts: dict[str, int] = {}
    for row in report["responses"]:
        status = row["status"]
        counts[status] = counts.get(status, 0) + 1
    payload: dict[str, object] = {
        "status": "affected_cases_finished" if affected_case_ids is not None else "finished",
        "dataset_version": report["dataset_version"],
        "counts": counts,
    }
    if affected_case_ids is not None:
        payload["selected_case_ids"] = sorted(affected_case_ids)
        scope = report.get("execution_scope")
        payload["limitations"] = scope.get("limitations") if isinstance(scope, dict) else []
    print(json.dumps(payload, sort_keys=True))
    return 0


def _restricted_json(path: Path) -> object:
    """Read exact opaque evidence IDs without accepting a world-readable file."""
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise EvaluationContractError("UI evidence input must be owner-restricted")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EvaluationContractError("UI evidence input is invalid") from error


if __name__ == "__main__":  # pragma: no cover - exercised through main.
    raise SystemExit(main())
