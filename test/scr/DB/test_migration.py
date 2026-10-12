"""The contract of the re-export shim at ``scr/DB/migration.py``.

The module was renamed to ``scr/DB/alembic_ownership.py``, which says what it
is: not a competing migrator, but the ownership guard Alembic runs through.
The old path stays behind as a re-export shim because
``from scr.DB.migration import owned_table_name`` appears in 21 Alembic
revision files, all of them applied history that must not be rewritten, ten of
which are untracked and exist only on one disk.

These tests are the reason the shim is safe to rely on.  They assert it
re-exports rather than redefines, so there is exactly one implementation and
the two paths can never drift into two sources of truth, and they assert the
exact import statement the applied revisions use still resolves.
"""

from __future__ import annotations

import ast
from pathlib import Path

import scr.DB.alembic_ownership as alembic_ownership
import scr.DB.migration as shim

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def test_the_shim_re_exports_every_public_name_as_the_same_object() -> None:
    """Re-export, never redefine: one implementation, reachable by two names.

    Identity (``is``) rather than equality, because equality would still pass
    if the shim grew its own copy of a frozenset or a registry.  A second copy
    is the failure mode worth preventing: the ownership sets and
    ``IDENTITY_COLUMNS`` are asserted complete against ``Base.metadata``
    elsewhere, and a divergent duplicate would escape that check.
    """

    assert shim.__all__ == alembic_ownership.__all__
    for name in alembic_ownership.__all__:
        assert hasattr(shim, name), name
        assert getattr(shim, name) is getattr(alembic_ownership, name), name


def test_the_shim_defines_no_implementation_of_its_own() -> None:
    """The shim is imports and ``__all__``; it holds no logic to drift."""

    tree = ast.parse((PROJECT_ROOT / "scr/DB/migration.py").read_text(encoding="utf-8"))
    defined = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    assert defined == []
    assigned = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert assigned == {"__all__"}


def test_the_import_statement_the_applied_revisions_use_still_resolves() -> None:
    """The exact form in 21 applied revisions, asserted rather than assumed."""

    from scr.DB.migration import IDENTITY_COLUMNS, owned_table_name

    assert owned_table_name is alembic_ownership.owned_table_name
    assert IDENTITY_COLUMNS is alembic_ownership.IDENTITY_COLUMNS
    # The replacement for the 14 removed foreign keys into the university's
    # ``tabUser`` table reaches the revisions through this path too.  Five of
    # the 14 rules were on the trace tables dropped in M8.2, leaving 9.
    assert len(IDENTITY_COLUMNS) == 9


def test_every_alembic_revision_importing_the_old_path_still_imports_successfully() -> None:
    """No applied revision was edited, and none of them broke.

    The revision files are read, not imported: importing one executes module
    level Alembic ``revision``/``down_revision`` bookkeeping. What matters here
    is that each file's import statement still names a resolvable module and
    attribute, which is checked against the live module objects.
    """

    versions = PROJECT_ROOT / "alembic" / "versions"
    importers: dict[str, list[str]] = {}
    for path in sorted(versions.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "scr.DB.migration":
                importers[path.name] = [alias.name for alias in node.names]

    # Every revision that still uses the old path, and every name it wants,
    # resolves through the shim to the single implementation.
    assert importers, "expected applied revisions to import the shim path"
    for name, imported in sorted(importers.items()):
        for attribute in imported:
            assert hasattr(shim, attribute), (name, attribute)
            assert getattr(shim, attribute) is getattr(alembic_ownership, attribute), (name, attribute)
    # 21 at the time of the rename.  Asserted as a floor, not an equality: a
    # new revision may legitimately be added, but an existing one disappearing
    # or being edited away from this import is exactly what must not happen
    # silently.
    assert len(importers) >= 21
    assert all("owned_table_name" in imported for imported in importers.values())
