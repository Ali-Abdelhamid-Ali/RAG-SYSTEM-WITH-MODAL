"""One row-size recovery, shared by the four revisions that drop a column.

``20261007``, ``20261008``, ``20261009`` and ``20261011`` each carried a
byte-identical copy of the ``1118 ER_TOO_BIG_ROWSIZE`` recovery: a constant, a
narrow predicate, and a ``drop_column``-with-``FORCE``-retry wrapper.  Two
agents chose that duplication for a stated reason, and the reason has to be
answered rather than overruled:

    the helper's natural home is beside ``owned_table_name`` in the ownership
    module, and a helper living in one revision and imported by its siblings
    would make applied history depend on a revision-to-revision import path
    Alembic does not guarantee.

The second half of that is **correct**, and this module proves it still is:
``alembic.util.pyfiles.load_module_py`` loads every revision with
``importlib.util.spec_from_file_location``, which is the *same call* the test
mirrors under ``test/alembic/versions/`` make, so a revision module's
``__package__`` is ``''`` and no sibling-revision import can resolve under
either loader.

It does not reach an absolute ``scr.DB`` import, which resolves through
``sys.path`` under both loaders -- the path ``alembic.ini``'s
``prepend_sys_path = .`` establishes for a migration run, and the one all 21
applied revisions already depend on for ``owned_table_name``.  So the helper
moved to ``scr/DB/alembic_ownership.py`` and the four revisions bind it,
under their former private spellings, through the import statement they
already had.

What this file guards, and why each assertion is here
-----------------------------------------------------
* The loader claim is measured, not quoted: both loaders are exercised.
* The four revisions must bind the *same objects* as the implementation, not
  merely equal ones -- the practice ``test/scr/DB/test_migration.py`` applies
  to the ownership shim.  Four copies that provably agree would have been an
  acceptable outcome; one copy that cannot disagree is a better one.
* No revision may re-introduce a local definition.  That is an ``ast`` scan
  over the revision sources, because a re-introduced copy would still *pass*
  an object-identity test for the name it shadows in only one file.
"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "alembic" / "versions"

# The four revisions whose downgrade issues an instant ``DROP COLUMN``.
RECOVERING_REVISIONS = (
    "20261007_native_answer_decision.py",
    "20261008_library_index_profile.py",
    "20261009_hybrid_retrieval_provenance.py",
    "20261011_library_source_spans.py",
)

# The names each of them binds, and the implementation each must resolve to.
SHARED_NAMES = {
    "_ER_TOO_BIG_ROWSIZE": "ER_TOO_BIG_ROWSIZE",
    "_is_row_size_error": "is_row_size_error",
    "_drop_column_reclaiming_row_size": "drop_column_reclaiming_row_size",
}


def _load_with_alembics_own_loader(filename: str):
    """Load a revision exactly as a real ``alembic upgrade``/``downgrade`` does."""

    from alembic.util.pyfiles import load_python_file

    return load_python_file(VERSIONS, filename)


def _load_with_the_harness_loader(filename: str):
    """Load a revision exactly as the mirrors in ``versions/`` do.

    The module id carries no dot, like every mirror's id and like Alembic's
    own ``re.sub(r"\\W", "_", filename)``.  A dotted id would make
    ``__package__`` the text before the last dot and so invent a package that
    does not exist -- which would quietly change what the next assertion
    measures.
    """

    spec = importlib.util.spec_from_file_location(
        f"row_size_consolidation_{filename.removesuffix('.py')}", VERSIONS / filename
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


LOADERS = {
    "alembic": _load_with_alembics_own_loader,
    "harness": _load_with_the_harness_loader,
}


def test_both_loaders_are_the_same_file_path_mechanism() -> None:
    """The objection's premise, measured: Alembic loads by file path too.

    This is why no sibling-revision import can work, and equally why there is
    only *one* loader behaviour to satisfy rather than two.
    """

    import alembic.util.pyfiles as pyfiles

    source = __import__("inspect").getsource(pyfiles.load_module_py)
    assert "spec_from_file_location" in source
    assert "exec_module" in source


@pytest.mark.parametrize("loader_name", sorted(LOADERS))
@pytest.mark.parametrize("filename", RECOVERING_REVISIONS)
def test_a_loaded_revision_is_not_in_a_package(loader_name: str, filename: str) -> None:
    """``__package__`` is empty, so a relative or sibling import cannot resolve.

    The duplication's stated reason stands on this fact and it is still true;
    consolidating into ``scr/DB`` does not weaken it, it sidesteps it.
    """

    module = LOADERS[loader_name](filename)
    assert module.__package__ == ""
    assert module.__spec__ is not None and module.__spec__.parent == ""


@pytest.mark.parametrize("loader_name", sorted(LOADERS))
@pytest.mark.parametrize("filename", RECOVERING_REVISIONS)
def test_the_revision_binds_the_one_shared_implementation(
    loader_name: str, filename: str
) -> None:
    """Same object, not merely equal behaviour, under both loaders."""

    from scr.DB import alembic_ownership, migration

    module = LOADERS[loader_name](filename)
    for private, public in SHARED_NAMES.items():
        bound = getattr(module, private)
        assert bound is getattr(alembic_ownership, public), (private, loader_name)
        # The shim re-exports; it never redefines.
        assert bound is getattr(migration, public), (private, loader_name)
    assert module._ER_TOO_BIG_ROWSIZE == 1118


@pytest.mark.parametrize("filename", RECOVERING_REVISIONS)
def test_no_revision_redefines_the_recovery_locally(filename: str) -> None:
    """An ``ast`` scan, so a re-introduced copy fails here instead of drifting.

    A local ``def _is_row_size_error`` would shadow the import in that one
    file and keep every other assertion in this module green, which is
    precisely the silent divergence consolidation exists to make impossible.
    """

    tree = ast.parse((VERSIONS / filename).read_text(encoding="utf-8"))
    defined: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Assign):
            defined.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
    assert not (defined & set(SHARED_NAMES)), sorted(defined & set(SHARED_NAMES))

    # And the binding really is an import from the ownership module's path.
    imported = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("scr.DB.")
        for alias in node.names
    }
    assert set(SHARED_NAMES) <= imported, sorted(set(SHARED_NAMES) - imported)


@pytest.mark.parametrize("filename", RECOVERING_REVISIONS)
def test_every_drop_column_in_a_downgrade_goes_through_the_recovery(
    filename: str,
) -> None:
    """The routing claim: no bare ``op.drop_column`` survives in a downgrade.

    Only the ``drop_column`` call was meant to change.  A direct
    ``op.drop_column`` left behind in a ``downgrade`` would abort the
    migration on the one cycle the recovery exists for.
    """

    tree = ast.parse((VERSIONS / filename).read_text(encoding="utf-8"))
    downgrade = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "downgrade"
    )
    bare = [
        node for node in ast.walk(downgrade)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "drop_column"
    ]
    assert bare == [], f"{filename} downgrade still calls drop_column directly"
    routed = [
        node for node in ast.walk(downgrade)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_drop_column_reclaiming_row_size"
    ]
    assert routed, f"{filename} downgrade never calls the recovery"


def test_the_predicate_stays_narrow() -> None:
    """``1118`` only.  Anything else must propagate so no rebuild is paid for it.

    This is the behaviour the four local copies had, asserted once against the
    one implementation they now share.
    """

    from scr.DB.alembic_ownership import is_row_size_error

    class Orig(Exception):
        def __init__(self, *args: object) -> None:
            self.args = args

    def wrapped(orig: object) -> Exception:
        return type("E", (Exception,), {"orig": orig})()

    assert is_row_size_error(wrapped(Orig(1118, "Row size too large")))
    # Some drivers surface the code only in the message text.
    assert is_row_size_error(wrapped(Orig(0, "ERROR 1118: Row size too large")))
    assert not is_row_size_error(wrapped(Orig(1062, "Duplicate entry")))
    assert not is_row_size_error(wrapped(Orig(1114, "The table is full")))
    # A failure with no driver original is not this condition either.
    assert not is_row_size_error(RuntimeError("row size too large"))


def test_the_recovery_refuses_a_table_this_package_does_not_own() -> None:
    """The ``FORCE`` can only ever name a RAG-owned table.

    Each local copy *documented* this ("``table`` must come from
    ``owned_table_name``") without enforcing it.  Consolidation made it
    structural, and it refuses nothing any of the four revisions does: all
    four pass a name that came from ``owned_table_name``.
    """

    from scr.DB.alembic_ownership import drop_column_reclaiming_row_size

    with pytest.raises(RuntimeError, match="do not own table 'tabUser'"):
        drop_column_reclaiming_row_size(None, "tabUser", "name")

    for owned in ("rag_chat_jobs", "rag_library_versions", "retrieval_results"):
        # Owned names pass the check and fail later, on the Alembic operation,
        # which is what proves the refusal above was the ownership check and
        # not an unrelated error.
        with pytest.raises(Exception) as raised:
            drop_column_reclaiming_row_size(None, owned, "whatever")
        assert "do not own table" not in str(raised.value)


def test_no_sibling_revision_import_is_expressible() -> None:
    """The original objection, demonstrated rather than quoted.

    A revision filename starts with a digit, so it is not even a legal module
    name; and the loader puts nothing in ``sys.modules`` under a name a
    sibling could reach.  This is the condition that makes
    ``scr/DB/alembic_ownership.py`` the only safe home for the helper.
    """

    import sys

    with pytest.raises(SyntaxError):
        compile(
            "from .20261008_library_index_profile import _is_row_size_error",
            "<probe>", "exec",
        )
    _load_with_alembics_own_loader("20261008_library_index_profile.py")
    assert "20261008_library_index_profile" not in sys.modules
