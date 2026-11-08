"""The API image ships the content upload and the private re-stage tools (release 2026-11-08).

The 2026-11-08 deploy had to mount both from the release because the image lacked them.
"""
from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_DOCKERFILE = _REPO / "infrastructure/raven_isolated/api.Dockerfile"
_IGNORE = _REPO / "infrastructure/raven_isolated/api.Dockerfile.dockerignore"


def test_the_api_image_copies_both_tools() -> None:
    lines = _DOCKERFILE.read_text().splitlines()
    assert "COPY --chown=appuser:appuser tools/lms_content /app/tools/lms_content" in lines
    assert "COPY --chown=appuser:appuser tools/library_restage_private.py /app/tools/library_restage_private.py" in lines


def test_the_build_context_admits_exactly_these_tools() -> None:
    ignore = _IGNORE.read_text().splitlines()
    allowed = ignore[ignore.index("*") + 1:]
    for entry in ("!tools/lms_content/", "!tools/lms_content/**", "!tools/library_restage_private.py"):
        assert allowed.count(entry) == 1, entry
    assert "!tools/" not in ignore and "!tools/**" not in ignore


def test_the_shipped_tools_import_only_what_the_image_has() -> None:
    modules = [*sorted((_REPO / "tools/lms_content").glob("*.py")), _REPO / "tools/library_restage_private.py"]
    first_party = set()
    for module in modules:
        for node in ast.walk(ast.parse(module.read_text(), filename=str(module))):
            names = [node.module or ""] if isinstance(node, ast.ImportFrom) else (
                [alias.name for alias in node.names] if isinstance(node, ast.Import) else [])
            first_party.update(name for name in names if name.split(".")[0] in {"scr", "tools"})
    assert all(name.startswith(("scr", "tools.lms_content")) for name in first_party), sorted(first_party)
