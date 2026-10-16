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
import hashlib
import json
from pathlib import Path
from stat import S_IMODE


EXPECTED_REVISION = "20261020_student_feedback_events"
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
    required_revision = f'"{EXPECTED_REVISION}"'
    if required_revision not in persistence or required_revision not in evaluation:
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
