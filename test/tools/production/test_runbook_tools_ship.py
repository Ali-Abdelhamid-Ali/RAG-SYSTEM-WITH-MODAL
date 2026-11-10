"""Every ``python -m tools.<pkg>`` the run book tells an operator to run inside a container ships in the image.

2026-11-10: RUNBOOK §13 said ``dc exec -T api python -m tools.ops.request_timeline`` while the
image copied an explicit list of tools that lacked ``tools/ops`` and ``tools/load``, so the
command failed on the server.  This ties the run book to the Dockerfile and its build context.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_RUNBOOK = _REPO / "infrastructure/production/RUNBOOK.md"
_DOCKERFILE = _REPO / "infrastructure/raven_isolated/api.Dockerfile"
_IGNORE = _REPO / "infrastructure/raven_isolated/api.Dockerfile.dockerignore"
# A container command: ``dc exec``/``dc run``/``dcr ... run`` followed on the same line by ``python -m tools.x``.
_CONTAINER_TOOL = re.compile(r"\bdcr?\b[^\n`]*?\b(?:exec|run)\b[^\n`]*?python -m (tools\.[a-z_]+)")


def _container_tools() -> set[str]:
    return {match.group(1).split(".")[1] for match in _CONTAINER_TOOL.finditer(_RUNBOOK.read_text(encoding="utf-8"))}


def test_the_run_book_names_container_tools() -> None:
    assert {"ops", "load", "lms_sync", "chat_jobs"} <= _container_tools()


def test_every_run_book_container_tool_is_copied_and_admitted() -> None:
    dockerfile = _DOCKERFILE.read_text(encoding="utf-8").splitlines()
    ignore = _IGNORE.read_text(encoding="utf-8").splitlines()
    for package in sorted(_container_tools()):
        copied = f"COPY --chown=appuser:appuser tools/{package} /app/tools/{package}" in dockerfile or (
            f"COPY --chown=appuser:appuser tools/{package}.py /app/tools/{package}.py" in dockerfile)
        admitted = f"!tools/{package}/**" in ignore or f"!tools/{package}.py" in ignore
        assert copied and admitted, package


def test_the_new_tools_import_only_what_the_image_has() -> None:
    for package in ("ops", "load"):
        for module in sorted((_REPO / "tools" / package).glob("*.py")):
            for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"), filename=str(module))):
                names = [node.module or ""] if isinstance(node, ast.ImportFrom) else (
                    [alias.name for alias in node.names] if isinstance(node, ast.Import) else [])
                for name in names:
                    if name.split(".")[0] == "tools":
                        assert name.startswith(f"tools.{package}"), (module.name, name)
