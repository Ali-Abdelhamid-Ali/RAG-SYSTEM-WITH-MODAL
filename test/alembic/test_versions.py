"""Mirrors migration ordering and destructive-cutover guards in ``alembic``."""
from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "alembic" / "versions"


def _assignment(path: Path, name: str):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for item in tree.body:
        if isinstance(item, ast.Assign) and any(isinstance(target, ast.Name) and target.id == name for target in item.targets):
            return ast.literal_eval(item.value)
    raise AssertionError(f"{name} missing from {path.name}")


def test_migration_chain_has_one_contiguous_native_head() -> None:
    revisions = { _assignment(path, "revision"): _assignment(path, "down_revision") for path in VERSIONS.glob("*.py") }
    assert revisions["20261004_job_correlation"] == "20261003_pre_dispatch_retry"
    assert revisions["20261005_rag_library_core"] == "20261004_job_correlation"
    assert revisions["20261006_library_select"] == "20261005_rag_library_core"
    assert revisions["20261007_answer_decision"] == "20261006_library_select"
    assert revisions["20261008_library_index_profile"] == "20261007_answer_decision"
    assert revisions["20261009_hybrid_provenance"] == "20261008_library_index_profile"
    assert revisions["20261010_retrieval_doc_text"] == "20261009_hybrid_provenance"
    assert revisions["20261011_library_spans"] == "20261010_retrieval_doc_text"
    assert revisions["20261012_library_multicourse"] == "20261011_library_spans"
    assert revisions["20261013_library_utc_default"] == "20261012_library_multicourse"
    # One linear head: exactly one revision is nobody's ``down_revision``.
    heads = set(revisions) - {down for down in revisions.values() if down is not None}
    assert revisions["20261014_local_identity_boundary"] == "20261013_library_utc_default"
    assert revisions["20261015_retrieval_cited"] == "20261014_local_identity_boundary"
    assert revisions["20261016_drop_trace_tables"] == "20261015_retrieval_cited"
    assert revisions["20261017_library_lms_content"] == "20261016_drop_trace_tables"
    assert revisions["20261018_course_selection"] == "20261017_library_lms_content"
    assert revisions["20261019_library_lms_sync_job"] == "20261018_course_selection"
    assert revisions["20261019_browser_sessions"] == "20261019_library_lms_sync_job"
    assert revisions["20261020_student_feedback_events"] == "20261019_browser_sessions"
    assert revisions["20261021_native_feedback_cursor"] == "20261020_student_feedback_events"
    assert revisions["20261022_raven_inbox_cursor"] == "20261021_native_feedback_cursor"
    assert revisions["20261023_mobile_assistant_turns"] == "20261022_raven_inbox_cursor"
    assert revisions["20261024_mobile_conversations"] == "20261023_mobile_assistant_turns"
    assert revisions["20261109_lms_sync_options"] == "20261024_mobile_conversations"
    assert revisions["20261109_lease_holder"] == "20261109_lms_sync_options"
    assert revisions["20261109_private_content_key"] == "20261109_lease_holder"
    assert revisions["20261109_pdf_component"] == "20261109_private_content_key"
    assert revisions["20261109_pending_file_keys"] == "20261109_pdf_component"
    assert revisions["20261109_owner_epoch"] == "20261109_pending_file_keys"
    assert revisions["20261115_checkpoint_owner"] == "20261109_owner_epoch"
    assert revisions["20261115_job_owner_epoch"] == "20261115_checkpoint_owner"
    assert revisions["20261115_retire_operation"] == "20261115_job_owner_epoch"
    assert revisions["20261115_semantic_receipt"] == "20261115_retire_operation"
    assert revisions["20261115_upload_reserve"] == "20261115_semantic_receipt"
    assert revisions["20261115_image_reserve"] == "20261115_upload_reserve"
    assert revisions["20261115_checkpoint_receipt"] == "20261115_image_reserve"
    assert revisions["20261115_cache_drain"] == "20261115_checkpoint_receipt"
    assert revisions["20261115_sql_receipt"] == "20261115_cache_drain"
    assert revisions["20261115_memory_epoch"] == "20261115_sql_receipt"
    assert revisions["20261115_raven_manifest"] == "20261115_memory_epoch"
    assert revisions["20261115_trace_evidence"] == "20261115_raven_manifest"
    assert revisions["20261115_retire_completion"] == "20261115_trace_evidence"
    assert heads == {"20261115_retire_completion"}
    assert revisions["20261003_pre_dispatch_retry"] == "20261002_retire_legacy_chat"
    assert revisions["20261002_retire_legacy_chat"] == "20261001_raven_source_revision"
    assert revisions["20261001_raven_source_revision"] == "20260930_raven_native_refs"
    assert len(revisions) == len(set(revisions))


def test_migration_revision_identifiers_fit_the_existing_alembic_version_column() -> None:
    revisions = [_assignment(path, "revision") for path in VERSIONS.glob("*.py")]
    # ``rag_alembic_version.version_num`` is the existing 32-character
    # project contract.  A new revision must fit it rather than changing an
    # operational metadata table solely for a longer descriptive name.
    assert all(isinstance(revision, str) and len(revision) <= 32 for revision in revisions)


def test_projection_retirement_is_explicitly_opt_in_and_irreversible() -> None:
    source = (VERSIONS / "20261002_retire_legacy_chat_projection.py").read_text(encoding="utf-8")
    assert "RAVEN_NATIVE_PERSISTENCE_ENABLED" in source
    assert "RAVEN_LEGACY_PROJECTION_RETIRE" in source
    assert "rows remain" in source
    assert "intentionally not recreated" in source
