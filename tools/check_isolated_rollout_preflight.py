"""Read-only gates for the isolated rollout to the reviewed migration head.

The head is ``EXPECTED_REVISION`` below; the tool is not tied to one migration
number.

This tool never opens a database connection, starts a container, or changes a
file.  It verifies that a current, private backup and the reviewed local
runtime/source contracts exist before an operator runs the explicit migration
commands in the rollout runbook.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path
from stat import S_IMODE
import sys

# Support the documented direct invocation from any checkout and working directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scr.schema_revision import CURRENT_SCHEMA_REVISION


EXPECTED_REVISION = CURRENT_SCHEMA_REVISION
RUNTIME_FILES = (
    ".runtime.env",
    ".api.runtime.env",
    ".gateway.runtime.env",
    ".auth.runtime.env",
    ".library.runtime.env",
)
REQUIRED_SPAN_COLUMNS = ("rag_library_pages_json", "rag_library_source_spans_json")
REQUIRED_SCOPE_COLUMNS = ("rag_library_selection_scope_digest",)
# ``retrieval_results.cited``: the column ``20261015_retrieval_cited`` adds so
# only the sources an answer cites are displayed.
REQUIRED_CITATION_COLUMNS = ("cited",)


def _requires_current_revision(source: str, binding: str) -> bool:
    """Inspect the snapshot's binding without importing its application code."""
    nodes = ast.parse(source).body
    imports_revision = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "scr.schema_revision"
        and any(alias.name == "CURRENT_SCHEMA_REVISION" and alias.asname is None for alias in node.names)
        for node in nodes
    )
    binds_revision = any(
        isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == binding for target in node.targets)
        and isinstance(node.value, ast.Name)
        and node.value.id == "CURRENT_SCHEMA_REVISION"
        for node in nodes
    )
    return imports_revision and binds_revision


def _private_regular_file(path: Path, *, description: str) -> None:
    try:
        status = path.stat()
    except OSError as error:
        raise ValueError(f"{description} is unavailable") from error
    if not path.is_file() or S_IMODE(status.st_mode) & 0o077:
        raise ValueError(f"{description} must be a mode-0600 regular file")


def _backup_digest(path: Path) -> str:
    _private_regular_file(path, description="isolated database backup")
    digest_path = path.with_name(path.name + ".sha256")
    _private_regular_file(digest_path, description="isolated database backup digest")
    if path.stat().st_size == 0:
        raise ValueError("isolated database backup is empty")
    try:
        declared = digest_path.read_text(encoding="ascii").strip().split(maxsplit=1)[0]
    except (OSError, UnicodeDecodeError, IndexError) as error:
        raise ValueError("isolated database backup digest is invalid") from error
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if declared != actual:
        raise ValueError("isolated database backup digest does not match")
    return actual


def validate_preflight(*, runtime_dir: Path, backup: Path, root: Path) -> dict[str, object]:
    for name in RUNTIME_FILES:
        _private_regular_file(runtime_dir / name, description=f"runtime file {name}")
    digest = _backup_digest(backup)

    persistence = (root / "scr/integrations/raven_persistence.py").read_text(encoding="utf-8")
    evaluation = (root / "scr/stores/library/evaluation_entrypoint.py").read_text(encoding="utf-8")
    compose = (root / "infrastructure/raven_isolated/api.compose.yml").read_text(encoding="utf-8")
    postflight = (root / "tools/verify_chat_schema_postflight.py").read_text(encoding="utf-8")
    revision_source = ast.parse((root / "scr/schema_revision.py").read_text(encoding="utf-8"))
    declared = [
        node.value.value for node in revision_source.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
        and node.target.id == "CURRENT_SCHEMA_REVISION" and isinstance(node.value, ast.Constant)
    ]
    if (declared != [EXPECTED_REVISION]
            or not _requires_current_revision(persistence, "_REQUIRED_NATIVE_SCHEMA_REVISION")
            or not _requires_current_revision(evaluation, "_EVALUATION_SCHEMA_HEAD")):
        raise ValueError("runtime and evaluation do not require the reviewed migration head")
    if any(column not in persistence or column not in evaluation for column in REQUIRED_SPAN_COLUMNS):
        raise ValueError("runtime and evaluation do not require both source-span columns")
    if any(column not in persistence or column not in evaluation for column in REQUIRED_SCOPE_COLUMNS):
        raise ValueError("runtime and evaluation do not require the native selection scope column")
    if any(f'"{column}"' not in persistence or f'"{column}"' not in evaluation for column in REQUIRED_CITATION_COLUMNS):
        raise ValueError("runtime and evaluation do not require the retrieval cited column")
    if 'command: ["alembic", "upgrade", "head"]' not in compose:
        raise ValueError("isolated migration profile no longer uses explicit Alembic head")
    if "EXPECTED_REVISION = _REQUIRED_NATIVE_SCHEMA_REVISION" not in postflight:
        raise ValueError("postflight verifier is not bound to runtime readiness")
    return {
        "status": "preflight_passed",
        "expected_revision": EXPECTED_REVISION,
        "backup_sha256": digest,
        "required_span_columns": list(REQUIRED_SPAN_COLUMNS),
        "required_scope_columns": list(REQUIRED_SCOPE_COLUMNS),
        "required_citation_columns": list(REQUIRED_CITATION_COLUMNS),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", required=True, type=Path)
    parser.add_argument("--runtime-dir", type=Path, default=Path("infrastructure/raven_isolated"))
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    try:
        result = validate_preflight(runtime_dir=args.runtime_dir, backup=args.backup, root=args.root)
    except (OSError, ValueError) as error:
        print(json.dumps({"status": "preflight_failed", "error": str(error)}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
