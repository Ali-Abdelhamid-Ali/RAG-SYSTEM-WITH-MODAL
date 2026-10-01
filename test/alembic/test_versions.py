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
    assert revisions["20261003_pre_dispatch_retry"] == "20261002_retire_legacy_chat"
    assert revisions["20261002_retire_legacy_chat"] == "20261001_raven_source_revision"
    assert revisions["20261001_raven_source_revision"] == "20260930_raven_native_refs"
    assert len(revisions) == len(set(revisions))


def test_projection_retirement_is_explicitly_opt_in_and_irreversible() -> None:
    source = (VERSIONS / "20261002_retire_legacy_chat_projection.py").read_text(encoding="utf-8")
    assert "RAVEN_NATIVE_PERSISTENCE_ENABLED" in source
    assert "RAVEN_LEGACY_PROJECTION_RETIRE" in source
    assert "rows remain" in source
    assert "intentionally not recreated" in source
