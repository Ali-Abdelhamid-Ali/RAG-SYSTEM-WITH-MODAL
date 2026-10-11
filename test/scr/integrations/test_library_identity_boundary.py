"""Structural proof: no identity code path can issue SQL against a ``tab*`` table.

A behavioural test only proves that the paths it happens to exercise stay
clean.  This file reads the modules themselves, so the coupling cannot come
back quietly in a branch no test covers:

* every string literal in the Raven anti-corruption layer and the access ports
  is checked for a Frappe doctype table spelling, and
* every table name any SQL-looking literal names is checked against
  ``is_external_erp_table`` -- the single predicate that decides whether a
  table belongs to the university rather than to us -- and against the set of
  tables this layer is allowed to read at all.

Module, class and function docstrings are excluded on purpose: this file must
let the code *explain* the coupling it removed without that prose reading as a
regression.  Nothing else is excluded, including comments.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from scr.DB.external_user import is_external_erp_table

_REPOSITORY_ROOT = Path(__file__).resolve().parents[3]

# The identity path: the Raven anti-corruption layer and the access ports.
_SCANNED_DIRECTORIES = ("scr/integrations", "scr/stores/access")

# A Frappe doctype table is ``tab`` plus the doctype name, which is always
# capitalised: ``tabUser``, ``tabStudent``, ``tabHas Role``,
# ``tabProgram Enrollment``.
_DOCTYPE_TABLE = re.compile(r"tab[A-Z]")

# Statements whose next token is a table name.
_TABLE_CONTEXT = re.compile(
    r"(?is)\b(?:FROM|JOIN|UPDATE|INSERT\s+INTO|INTO)\s+`?([A-Za-z_][\w. ]*?)`?\s*(?:\(|\bAS\b|\bWHERE\b|\bON\b|\bSET\b|\bORDER\b|\bLIMIT\b|,|$)"
)

_SQL_MARKER = re.compile(r"(?i)\b(?:SELECT|INSERT|UPDATE|DELETE)\b")

# Everything this layer is allowed to read.  ``rag_library_nodes`` is ours;
# ``information_schema.COLUMNS`` is metadata about our own schema and names no
# ERP object.
_READABLE_TABLES = frozenset({"rag_library_nodes", "information_schema.columns"})


def _python_files() -> list[Path]:
    files: list[Path] = []
    for directory in _SCANNED_DIRECTORIES:
        files.extend(sorted((_REPOSITORY_ROOT / directory).rglob("*.py")))
    return [path for path in files if "__pycache__" not in path.parts]


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """Return ``id()`` of every node that is a docstring constant."""

    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            docstrings.add(id(first.value))
    return docstrings


def _code_string_literals(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    skip = _docstring_nodes(tree)
    literals: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            literals.append(node.value)
    return literals


def test_the_identity_layer_exists_and_is_actually_scanned() -> None:
    """A scan that silently matched nothing would prove nothing."""

    files = _python_files()

    assert len(files) > 10
    assert _REPOSITORY_ROOT / "scr/integrations/library_access.py" in files
    assert any(_code_string_literals(path) for path in files)


@pytest.mark.parametrize("path", _python_files(), ids=lambda path: path.name)
def test_no_identity_module_names_a_frappe_doctype_table_in_code(path: Path) -> None:
    offending = [
        literal for literal in _code_string_literals(path) if _DOCTYPE_TABLE.search(literal)
    ]

    assert offending == [], (
        f"{path.relative_to(_REPOSITORY_ROOT)} names a Frappe doctype table: {offending}. "
        "Identity comes from Raven through our API; nothing here reads the "
        "university's database."
    )


def _named_tables(path: Path) -> list[str]:
    tables: list[str] = []
    for literal in _code_string_literals(path):
        if not _SQL_MARKER.search(literal):
            continue
        tables.extend(match.group(1).strip() for match in _TABLE_CONTEXT.finditer(literal))
    return tables


@pytest.mark.parametrize("path", _python_files(), ids=lambda path: path.name)
def test_no_identity_sql_names_a_table_the_university_owns(path: Path) -> None:
    """The architectural rule, applied to the whole anti-corruption layer."""

    erp = [table for table in _named_tables(path) if is_external_erp_table(table)]

    assert erp == [], f"{path.relative_to(_REPOSITORY_ROOT)} reads ERP tables {erp}"


def test_the_identity_resolver_reads_nothing_but_our_own_catalogue() -> None:
    """Narrower still for the resolver: an allowlist, not just a denylist.

    A denylist on the ``tab`` prefix would miss a Frappe table that does not
    carry it (``__global_search``, a custom view).  The resolver names two
    things and nothing else.
    """

    path = _REPOSITORY_ROOT / "scr/integrations/library_access.py"
    tables = {table.lower() for table in _named_tables(path)}

    assert tables, "the resolver still reads our catalogue"
    assert tables <= _READABLE_TABLES, (
        f"the resolver reads {sorted(tables - _READABLE_TABLES)}, which is not in "
        f"its readable set {sorted(_READABLE_TABLES)}"
    )


def test_the_removed_coupling_is_only_described_never_executed() -> None:
    """``library_access`` may explain ``tabUser``; it may not mention it in code."""

    path = _REPOSITORY_ROOT / "scr/integrations/library_access.py"
    source = path.read_text(encoding="utf-8")
    module_docstring = ast.get_docstring(ast.parse(source), clean=False) or ""

    assert "tabUser" in module_docstring, "the removal should stay documented"
    assert source.count("tabUser") == module_docstring.count("tabUser")
    assert _DOCTYPE_TABLE.search(module_docstring) is not None
    assert [
        literal for literal in _code_string_literals(path) if _DOCTYPE_TABLE.search(literal)
    ] == []


def test_the_scan_would_actually_catch_a_returning_coupling(tmp_path: Path) -> None:
    """Negative control: the detector must fail on the exact removed query."""

    regression = tmp_path / "regression.py"
    regression.write_text(
        'QUERY = "SELECT name, enabled FROM `tabUser` WHERE name = :owner"\n',
        encoding="utf-8",
    )
    literals = _code_string_literals(regression)

    assert any(_DOCTYPE_TABLE.search(literal) for literal in literals)
    tables = [
        match.group(1).strip()
        for literal in literals
        for match in _TABLE_CONTEXT.finditer(literal)
    ]
    assert tables == ["tabUser"]
    assert is_external_erp_table(tables[0])
