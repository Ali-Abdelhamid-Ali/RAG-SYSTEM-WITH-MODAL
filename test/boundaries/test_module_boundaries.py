"""Proof that the boundary detector actually detects, on a planted tree.

The repository's own violations are recorded in ``import_baseline.json`` and
are never fixed here. These tests instead plant deliberate violations in a
synthetic source tree under ``tmp_path`` and assert the detector reports them,
including the case a runtime-only or top-level-only import tool cannot see: an
import written inside a function body.

Nothing in this module imports, executes or configures application code.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test.inventory.non_rag_inventory import (
    ALLOWED_MODULE_EDGES,
    BUSINESS_MODULES,
    GPU_PLATFORM_EXEMPTION,
    MODULE_BY_PREFIX,
    PLATFORM_MODULE,
    RULE_IN_FUNCTION_IMPORT,
    RULE_MODULE_INDEPENDENCE,
    RULE_PRIVATE_NAME_IMPORT,
    RULE_UNMAPPED_PATH,
    boundary_violations,
    collect_import_edges,
    iter_import_edges,
    module_for_path,
)

PLANTED_ALLOWED = {
    "library": frozenset({"library", "platform"}),
    "conversation": frozenset({"conversation", "platform"}),
    "platform": frozenset({"platform"}),
}
PLANTED_MAP = {
    "library/__init__.py": "library",
    "library/catalogue.py": "library",
    "library/worker.py": "library",
    "library/_internal/__init__.py": "library",
    "library/_internal/secrets.py": "library",
    "conversation/__init__.py": "conversation",
    "conversation/chats.py": "conversation",
    "shared_platform.py": "platform",
}


def _plant(root: Path, *, include_violations: bool = True) -> list[Path]:
    """Write a small synthetic package tree and return its Python files."""
    (root / "library" / "_internal").mkdir(parents=True)
    (root / "conversation").mkdir(parents=True)
    (root / "library" / "__init__.py").write_text("", encoding="utf-8")
    (root / "library" / "_internal" / "__init__.py").write_text("", encoding="utf-8")
    (root / "library" / "_internal" / "secrets.py").write_text("TOKEN = 'x'\n", encoding="utf-8")
    (root / "conversation" / "__init__.py").write_text("", encoding="utf-8")
    (root / "shared_platform.py").write_text("def clock():\n    return 0\n", encoding="utf-8")

    # Allowed: a slice may import technical infrastructure.
    (root / "conversation" / "chats.py").write_text(
        "from shared_platform import clock\n\n\ndef newest():\n    return clock()\n",
        encoding="utf-8",
    )

    module_level = (
        "from conversation.chats import newest\n" if include_violations else ""
    )
    (root / "library" / "catalogue.py").write_text(
        f"{module_level}from shared_platform import clock\n\n\ndef listing():\n    return clock()\n",
        encoding="utf-8",
    )

    # The one a runtime-only tool cannot see: a cross-slice import written
    # inside a function body, and a second one nested two scopes deeper -- a
    # method of a class that is itself declared inside that function. A
    # top-level-only import walker sees neither.
    if include_violations:
        worker = (
            "def build():\n"
            "    from conversation import chats\n"
            "\n"
            "    class Runner:\n"
            "        def run(self):\n"
            "            from conversation.chats import newest\n"
            "            return newest()\n"
            "\n"
            "    return Runner(), chats\n"
        )
    else:
        worker = (
            "def build():\n"
            "\n"
            "    class Runner:\n"
            "        def run(self):\n"
            "            return None\n"
            "\n"
            "    return Runner(), None\n"
        )
    (root / "library" / "worker.py").write_text(worker, encoding="utf-8")
    return sorted(p for p in root.rglob("*.py"))


def _planted_violations(root: Path, **kwargs: bool) -> list[dict[str, object]]:
    paths = _plant(root, **kwargs)
    edges = iter_import_edges(paths, root=root, module_map=PLANTED_MAP)
    return boundary_violations(edges, allowed=PLANTED_ALLOWED)


def test_detector_catches_a_planted_cross_module_violation_at_module_level(tmp_path: Path) -> None:
    records = _planted_violations(tmp_path)
    independence = [row for row in records if row["rule"] == RULE_MODULE_INDEPENDENCE]
    assert [row["location"] for row in independence if row["location"].startswith("library/catalogue.py")] == [
        "library/catalogue.py:1"
    ]
    assert all(row["module_pair"] == "library -> conversation" for row in independence)


def test_detector_catches_a_planted_cross_module_violation_inside_a_function_body(tmp_path: Path) -> None:
    """A runtime import graph and a top-level-only walker both miss these."""
    records = _planted_violations(tmp_path)
    in_function = [
        row for row in records
        if row["rule"] == RULE_MODULE_INDEPENDENCE and row["in_function"]
    ]
    assert len(in_function) == 2, in_function
    locations = sorted(str(row["location"]) for row in in_function)
    assert locations == ["library/worker.py:2", "library/worker.py:6"]
    # The second one is nested two scopes deep: a method of a class declared
    # inside a function. A `walk_toplevel`-style visitor would not see it.
    assert {str(row["module_pair"]) for row in in_function} == {"library -> conversation"}
    assert any(row["rule"] == RULE_IN_FUNCTION_IMPORT for row in records)


def test_detector_reports_nothing_when_the_planted_violations_are_removed(tmp_path: Path) -> None:
    records = _planted_violations(tmp_path, include_violations=False)
    assert [row for row in records if row["rule"] == RULE_MODULE_INDEPENDENCE] == []


def test_detector_flags_an_import_through_a_private_internal_module(tmp_path: Path) -> None:
    paths = _plant(tmp_path)
    (tmp_path / "conversation" / "chats.py").write_text(
        "from library._internal.secrets import TOKEN\n\n\ndef newest():\n    return TOKEN\n",
        encoding="utf-8",
    )
    edges = iter_import_edges(paths, root=tmp_path, module_map=PLANTED_MAP)
    records = boundary_violations(edges, allowed=PLANTED_ALLOWED)
    private = [row for row in records if row["rule"] == RULE_PRIVATE_NAME_IMPORT]
    assert private and all(row["imports"] == "library._internal.secrets" for row in private)


def test_an_unmapped_path_can_import_nothing(tmp_path: Path) -> None:
    """A missing module-map entry must be a failure, never a free pass."""
    paths = _plant(tmp_path)
    unmapped = dict(PLANTED_MAP, **{"library/catalogue.py": "unmapped"})
    edges = iter_import_edges(paths, root=tmp_path, module_map=unmapped)
    records = boundary_violations(edges, allowed=PLANTED_ALLOWED)
    assert any(
        row["rule"] == RULE_UNMAPPED_PATH and str(row["location"]).startswith("library/catalogue.py")
        for row in records
    )


def test_every_inventoried_source_path_maps_to_a_declared_target_module() -> None:
    """P5 is a path rename only if every current path already has a slice."""
    edges = collect_import_edges()
    assert edges, "the import walker found no first-party imports at all"
    paths = {edge.path for edge in edges} | {edge.target_dotted for edge in edges}
    assert paths
    unmapped = sorted({edge.path for edge in edges if edge.source_module == "unmapped"})
    assert unmapped == [], f"paths with no MODULE_BY_PREFIX entry: {unmapped}"


def test_the_module_map_declares_every_business_slice_and_exempts_infrastructure() -> None:
    declared = set(MODULE_BY_PREFIX.values())
    assert BUSINESS_MODULES <= declared
    # The slice set is pinned exactly.  ``analytics`` was retired in M8.2
    # (2026-10-12) with its routes and tables; no path may map to it again
    # without a reviewed decision that re-declares it here.
    assert BUSINESS_MODULES == frozenset({"library", "retrieval", "conversation", "answering", "raven"})
    assert "analytics" not in declared
    assert PLATFORM_MODULE in declared
    # Technical infrastructure is exempt from independence by construction: it
    # is reachable from every slice and may itself reach nothing else.
    for slice_name in sorted(BUSINESS_MODULES):
        assert PLATFORM_MODULE in ALLOWED_MODULE_EDGES[slice_name]
    assert ALLOWED_MODULE_EDGES[PLATFORM_MODULE] == frozenset({PLATFORM_MODULE})
    # The GPU exemption is an explicit, auditable allowlist (the cost ledger
    # it once also named was deleted on 2026-11-01).
    assert GPU_PLATFORM_EXEMPTION == frozenset({
        "scr/observability.py",
    })
    assert all(module_for_path(path) == PLATFORM_MODULE for path in GPU_PLATFORM_EXEMPTION)


# ---------------------------------------------------------------------------
# pytest-archon: the same rules, inside the ordinary `pytest` invocation.
#
# These are REPORTING ONLY in P1. They are declared ``xfail(strict=False)`` so
# the ordinary test run prints them as XFAIL today and flips to XPASS the
# moment P4/P6 actually fixes one -- a visible, zero-maintenance progress
# signal that never fails the build during the measurement phase.
# ---------------------------------------------------------------------------

archon = pytest.importorskip("pytest_archon", reason="pytest-archon is a lint-only dependency")
archrule = archon.archrule

_REPORT_ONLY = pytest.mark.xfail(
    reason="P1 measures boundaries; the fixes land in P4 and P6",
    strict=False,
)


@_REPORT_ONLY
def test_archon_persistence_does_not_import_the_application_layer() -> None:
    (
        archrule("persistence is below the application layer")
        .match("scr.DB*")
        .should_not_import("scr.integrations*")
        .check("scr.DB")
    )


@_REPORT_ONLY
def test_archon_persistence_does_not_import_domain_stores() -> None:
    (
        archrule("persistence does not reach sideways into domain stores")
        .match("scr.DB*")
        .should_not_import("scr.stores*")
        .check("scr.DB")
    )


@_REPORT_ONLY
def test_archon_domain_stores_do_not_import_the_application_layer() -> None:
    (
        archrule("domain stores are below the application layer")
        .match("scr.stores.library*")
        .should_not_import("scr.integrations*", "scr.routes*", "scr.controllers*")
        .check("scr.stores.library")
    )


@_REPORT_ONLY
def test_archon_the_separately_deployed_gpu_services_do_not_reach_into_the_monolith() -> None:
    (
        archrule("the gateway is the only boundary into the GPU services")
        .match("scr.gpu_modal*")
        .should_not_import("scr.integrations*", "scr.DB*", "scr.stores*", "scr.routes*")
        .check("scr.gpu_modal")
    )
