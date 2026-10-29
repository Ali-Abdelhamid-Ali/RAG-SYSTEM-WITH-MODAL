"""Every docs/ file the code reads by path is tracked; the rest of docs/ stays ignored.

``docs/`` is local working notes and is gitignored as a whole (``.gitignore``,
section ``docs/``).  A handful of files under it are *inputs*: a test, a
workflow, the Makefile or ``.github/scripts/check_workflows.py`` opens them by
path, so a clean clone without them fails ``make check-workflows`` and two
tests (plan item M3.2).  ``.gitignore`` re-includes exactly those files.

The five explicitly published integration contracts are separately enumerated
in ``PUBLISHED_CONTRACT_DOCS``; they do not pretend to be machine inputs.
This module pins machine inputs in both directions and all exceptions exactly:

* every repo-root ``docs`` reference the scanner below resolves is in
  ``TRACKED_DOC_INPUTS`` -- a new reader of an ignored doc fails here, not on a
  clean clone weeks later.  A reference to a docs *directory*, or one with a
  dynamic part, resolves to that directory (``docs/``, ``docs/process``,
  ``docs/process/<dynamic>``) and fails too, because a clean clone holds only
  the tracked inputs under it;
* every entry of ``TRACKED_DOC_INPUTS`` is still named by some reader, exists,
  and is not ignored -- a stale exception fails here;
* the ``.gitignore`` docs/ section re-includes exactly the inputs and their
  parent directories, each re-included directory is excluded again on the
  next line, and no unanchored negation can reach into docs/ (a static check
  that also holds on a clean clone); every other docs/ file on this machine,
  the personal attachment (by its own line, placed after every exception, not
  only by the ``/docs/*`` above it), copies of runtime env files and agent
  worktrees stay ignored -- the exceptions are narrow.

What the scanner sees (each form is planted in
``test_the_scanner_sees_code_and_skips_prose``):

* Python under ``PYTHON_ROOTS`` (tracked and untracked, non-ASCII names
  included): every string literal and f-string outside a docstring -- a
  ``docs/`` at the start, after a non-path character, after ``./`` or
  ``../``, or after a root: a ``}`` (an f-string or ``str.format`` field,
  ``${VAR}``), a ``)`` (``$(VAR)``, ``$(cmd)``), ``$VAR``, ``%s`` or
  ``%(name)s``, each optionally closed by a quote (``"$ROOT"/docs``); after a
  root the bare ``docs`` counts too (``{}/docs``).  ``+`` chains are read as
  one string with every non-literal piece as a root (``str(ROOT) + "/docs/x"``,
  ``dirname(__file__) + "/../docs/x"``).  Path expressions built with ``/``,
  ``Path(...)``/``PurePath(...)``, ``os.path.join(...)`` and ``.joinpath(...)``
  from literals and unknown roots, where a literal may hold several segments
  (``"docs/process"``); a name bound to such an expression
  (``DOCS = ROOT / "docs"``), or to a literal that is wholly a docs path
  (``SEG = "docs"``), used later in the same module.
* Text: the Makefile, every workflow (``*.yml`` and ``*.yaml``, as
  ``check_workflows.load_workflows`` loads them) and every shell script, with
  the same rules, outside ``#`` comments (a ``#`` at the start of a line or
  after whitespace, and not inside quotes) -- plus whatever
  ``check_workflows.py``'s own ``collect_references`` reports under ``docs``, so
  the enforcement code is the oracle for the workflow and Makefile half.

Known blind spots, by name: a path assembled at run time from non-literal
strings or across ``/`` (``ROOT / ("do" + "cs")``, a value read from a file or
the environment); the bare word ``docs`` with no root before it and no slash
after it (``cd docs`` in a script, ``os.chdir("docs")``), because prose says
"docs" too; an attribute alias (``self.docs``) and a name bound in another
module; ``..`` chains that start below the repo root (a ``../docs`` after a
root is reported, which over-reports rather than hides); and readers outside
the scanned roots and file kinds (for instance a Dockerfile ``COPY``;
``api.Dockerfile`` copies no ``docs/``).  The clean-clone fork check is the
backstop for those.

``git check-ignore --no-index`` is the oracle for ignore rules, run in a
throwaway repository that holds only copies of this repository's
``.gitignore`` files, with every inherited ``GIT_*`` variable (``GIT_DIR``,
``GIT_INDEX_FILE``, ... as a hook exports them), the system and global git
config, ``core.excludesFile`` and ``.git/info/exclude`` cut off -- so the
answer is the patterns themselves, the same before and after the files are
committed and on every developer machine.  A missing ``git`` fails the
module; it is never skipped.
"""
from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
THIS_FILE = Path(__file__).resolve()

#: The docs files the code reads by path, and therefore the only docs files
#: that are machine-read inputs. Change it only together with ``.gitignore``.
TRACKED_DOC_INPUTS = frozenset({
    "docs/implementation/local-rag-acceptance.manifest.json",  # Makefile, test_run_rag_acceptance.py
    "docs/implementation/unified-rag-plan.md",                 # test_prepare2.py (price source)
    "docs/modal-warm-floor-tradeoff.md",                       # test_prepare2.py (price source)
    "docs/process/branch-protection.md",                       # check_workflows.py (required checks)
})

# Explicitly published source contracts, distinct from machine-read inputs.
# Keep exact filenames; this does not permit other docs/integration notes.
PUBLISHED_CONTRACT_DOCS = frozenset({
    "docs/integration/BACKEND_FASTAPI_CONTRACTS_20261016.ar.md",
    "docs/integration/NATIVE_DEPLOYMENT_PREREQUISITES_20261016.ar.md",
    "docs/integration/STUDENT_FEEDBACK_LANGSMITH_DELIVERY_20261016.ar.md",
    "docs/integration/RC2_IMAGE_POLICY.ar.md",
    "docs/integration/RC2_PRESS_EXECUTION.ar.md",
})
PUBLISHED_RELEASE_DOCS = frozenset({
    "docs/releases/mvp-0.0.2/REPORT.ar.md",
    "docs/releases/mvp-0.0.2/ENDPOINT-ACCEPTANCE.json",
    "docs/releases/mvp-0.0.2/DEPLOYMENT-GATE.ar.md",
    "docs/releases/mvp-0.0.2/NATIVE-SOURCE-PINS.json",
    "docs/releases/mvp-0.0.2/DEPLOYMENT-PREFLIGHT-20261020.json",
    "docs/releases/mvp-0.0.2/DEPLOYMENT-REFRESH-20261020.ar.md",
    "docs/releases/mvp-0.0.2/MANAGED-PREPARSER.ar.md",
})
TRACKED_DOC_FILES = TRACKED_DOC_INPUTS | PUBLISHED_CONTRACT_DOCS | PUBLISHED_RELEASE_DOCS

#: The personal medical image: its own .gitignore line must keep it out.
ATTACHMENT = "docs/attachments/whatsapp-image-2026-09-21-15-10-21.jpeg"

#: Python roots whose string literals and path joins are scanned.
PYTHON_ROOTS = ("test", "tools", "scr", ".github/scripts", "infrastructure", "alembic")

_PATH_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./-")
_DOCS_TOKEN = re.compile(r"(?<![\w-])docs(?![\w-])(/[\w./-]*)?")
_LEADING_RELATIVE = re.compile(r"(?:\.{1,2}/)+\Z")
#: What may stand right before ``/docs`` and still mean "some root", so the
#: reference is the repo-root ``docs/``: an f-string or ``str.format`` field or a
#: rendered non-literal (``}``), ``$(VAR)`` / ``$(cmd)`` (``)``), ``$VAR``, ``%s`` and
#: ``%(name)s``, each optionally closed by a quote (``"$ROOT"/docs``).
_ROOT_PREFIX = re.compile(r"""(?:[})]|\$[A-Za-z_]\w*|%(?:\([^)]*\))?s)["']*\Z""")
#: A string literal that is wholly a repo-root docs path (``"docs"``, ``"./docs/x"``).
_LITERAL_DOCS = re.compile(r"(?:\.{1,2}/)*docs(?:/[\w./-]*)?\Z")
_PATH_CALLS = frozenset({"Path", "PurePath", "PurePosixPath", "PosixPath", "WindowsPath"})
_DYNAMIC = "<dynamic>"

#: A scrubbed environment for every git call: no system or global config.  Every
#: inherited ``GIT_*`` variable is dropped first (see ``_git_env``).
_GIT_ENV_OVERRIDES = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


# ------------------------------------------------------------------ git oracle

def _git_env() -> dict[str, str]:
    """The caller's environment without any ``GIT_*`` variable, plus the overrides.

    A git hook, ``git rebase --exec`` or any git-spawned command exports
    ``GIT_DIR``, ``GIT_INDEX_FILE``, ``GIT_WORK_TREE`` and the like; inherited,
    they would point every call below at another repository and index (a
    ``git init`` would re-initialise it, a ``git add`` would write to it, and the
    checks would answer for the wrong tree).  ``GIT_CONFIG_PARAMETERS`` and
    ``GIT_CONFIG_COUNT`` could inject config.  All of them go.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return {**env, **_GIT_ENV_OVERRIDES}


def _git(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    """git with no inherited ``GIT_*``, no system/global config and no ``core.excludesFile``."""
    assert shutil.which("git"), "git is required: this guard must fail, never skip, without it"
    env = _git_env()
    return subprocess.run(
        ["git", "-c", f"core.excludesFile={os.devnull}", "-c", "core.quotePath=false", *args],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=60, env=env,
    )


def _gitignore_files() -> list[str]:
    listed = _git("ls-files", "-z", "--cached", "--others", "--exclude-per-directory=.gitignore",
                  "--", ":(glob)**/.gitignore")
    assert listed.returncode == 0, listed.stderr
    files = sorted(rel for rel in listed.stdout.split("\0") if rel)
    assert ".gitignore" in files, files
    return files


def _init_repo(target: Path) -> None:
    """``git init`` *target* itself, never an inherited ``GIT_DIR``."""
    target.mkdir(parents=True, exist_ok=True)
    created = _git("-c", "init.defaultBranch=main", "init", "-q", "--template=", str(target),
                   cwd=target)
    assert created.returncode == 0, created.stderr
    assert (target / ".git").is_dir(), f"git init did not create {target / '.git'}"
    top = _git("rev-parse", "--show-toplevel", cwd=target)
    assert top.returncode == 0 and Path(top.stdout.strip()).resolve() == target.resolve(), top


def _make_oracle_repo(target: Path, edit_root_gitignore=None) -> Path:
    """A repository holding only copies of the .gitignore files (no info/exclude)."""
    _init_repo(target)
    assert not (target / ".git" / "info" / "exclude").exists()
    for rel in _gitignore_files():
        text = (ROOT / rel).read_text(encoding="utf-8")
        if rel == ".gitignore" and edit_root_gitignore is not None:
            text = edit_root_gitignore(text)
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        (target / rel).write_text(text, encoding="utf-8")
    return target


def _check_ignore(repo: Path, path: str) -> str | None:
    """The ``.gitignore``-relative ``source:line:pattern`` that ignores *path*, or None."""
    result = _git("check-ignore", "-v", "--no-index", "--", path, cwd=repo)
    assert result.returncode in (0, 1), result.stderr
    if result.returncode == 1:
        return None
    source = result.stdout.split("\t", 1)[0]
    origin, _line, pattern = source.split(":", 2)
    # A negation that matched last is reported too; it means "not ignored".  And
    # .gitignore outranks .git/info/exclude, so a match reported from anywhere
    # else means no .gitignore pattern matched: not ignored by the patterns.
    if pattern.startswith("!") or Path(origin).name != ".gitignore":
        return None
    return source


@pytest.fixture(scope="module")
def oracle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _make_oracle_repo(tmp_path_factory.mktemp("ignore-oracle"))


# ------------------------------------------------------------------ the scanner

def _doc_refs_in_text(text: str) -> set[str]:
    """Repo-root ``docs`` references in a piece of text (see the module docstring)."""
    found: set[str] = set()
    for match in _DOCS_TOKEN.finditer(text):
        before = _LEADING_RELATIVE.sub("", text[:match.start()])
        rooted = before.endswith("/") and _ROOT_PREFIX.search(before[:-1]) is not None
        if match.group(1) is None and not rooted:
            continue  # the bare word "docs" is a path only right after a root
        if before.endswith("/") and not rooted:
            continue  # nested under some other directory, a URL, or an absolute path
        if not before.endswith("/") and before[-1:] in _PATH_CHARS:
            continue  # ".docs/", "x.docs/" and the like
        tail = (match.group(1) or "").rstrip(".").strip("/")
        tail = "/".join(seg for seg in tail.split("/") if seg not in ("", "."))
        found.add(f"docs/{tail}" if tail else "docs/")
    return found


def _render_fstring(node: ast.JoinedStr) -> str:
    return "".join(
        value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else "{}"
        for value in node.values
    )


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def _path_call_args(node: ast.Call) -> list[ast.expr] | None:
    """The segments of a path-building call, or None when it is not one."""
    func = node.func
    if isinstance(func, ast.Name) and func.id in _PATH_CALLS:
        return list(node.args)
    if isinstance(func, ast.Attribute):
        if func.attr in _PATH_CALLS:
            return list(node.args)
        if func.attr == "join" and isinstance(func.value, ast.Attribute) and func.value.attr == "path":
            return list(node.args)  # os.path.join
        if func.attr == "join" and isinstance(func.value, ast.Name) and func.value.id == "posixpath":
            return list(node.args)
        if func.attr == "joinpath":
            return [func.value, *node.args]
    return None


def _render_concat(node: ast.AST, consumed: set[int]) -> str:
    """A ``+`` chain as text: literal pieces as written, anything else as ``{}``."""
    consumed.add(id(node))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _render_concat(node.left, consumed) + _render_concat(node.right, consumed)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        for value in node.values:
            consumed.add(id(value))
        return _render_fstring(node)
    return "{}"


def _has_string_leaf(node: ast.AST) -> bool:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _has_string_leaf(node.left) or _has_string_leaf(node.right)
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str))


def _is_docs_literal(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) \
        and _LITERAL_DOCS.match(node.value) is not None


def _is_path_expr(node: ast.AST, aliases: dict[str, list[str | None]]) -> bool:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return True
    if isinstance(node, ast.Call) and _path_call_args(node) is not None:
        return True
    return isinstance(node, ast.Name) and node.id in aliases


def _parts(node: ast.AST, aliases: dict[str, list[str | None]], consumed: set[int]) -> list[str | None]:
    """Path segments of an expression: literal segments as strings, anything else None."""
    consumed.add(id(node))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _parts(node.left, aliases, consumed) + _parts(node.right, aliases, consumed)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [None if seg == ".." else seg for seg in node.value.split("/") if seg not in ("", ".")]
    if isinstance(node, ast.JoinedStr):
        for value in node.values:
            consumed.add(id(value))
        segments = _render_fstring(node).split("/")
        return [None if "{}" in seg or seg == ".." else seg for seg in segments if seg not in ("", ".")]
    if isinstance(node, ast.Name) and node.id in aliases:
        return list(aliases[node.id])
    if isinstance(node, ast.Call):
        args = _path_call_args(node)
        if args is not None:
            parts: list[str | None] = []
            for arg in args:
                parts += _parts(arg, aliases, consumed)
            return parts
    return [None]


def _resolve(parts: list[str | None]) -> str | None:
    """The repo-root docs path a segment list names, or None when it names none."""
    for index, segment in enumerate(parts):
        if segment == "docs":
            if any(seg is not None for seg in parts[:index]):
                return None  # a literal directory precedes it: not the repo-root docs/
            tail: list[str] = []
            for seg in parts[index + 1:]:
                if seg is None:
                    tail.append(_DYNAMIC)
                    break
                tail.append(seg)
            return "docs/" + "/".join(tail) if tail else "docs/"
    return None


def doc_paths_in_python(source: str) -> set[str]:
    """Repo-root ``docs`` references a module names in code (not in docstrings or comments)."""
    tree = ast.parse(source)
    docstrings = _docstring_ids(tree)
    found: set[str] = set()
    aliases: dict[str, list[str | None]] = {}
    consumed: set[int] = set()
    alias_values: set[int] = set()

    # Names bound to a path expression that reaches docs/, in source order.
    assignments = [node for node in ast.walk(tree) if isinstance(node, (ast.Assign, ast.AnnAssign))]
    for node in sorted(assignments, key=lambda n: (n.lineno, n.col_offset)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if node.value is None or len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        if not (_is_path_expr(node.value, aliases) or _is_docs_literal(node.value)):
            continue  # a name bound to "docs" or "docs/x" is a docs segment wherever it is used
        parts = _parts(node.value, aliases, set())
        if _resolve(parts) is not None:
            aliases[targets[0].id] = parts
            alias_values.add(id(node.value))

    # Maximal path expressions: every path expression that is not a segment of a larger one.
    for node in ast.walk(tree):
        if id(node) in consumed or not _is_path_expr(node, aliases):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            continue
        parts = _parts(node, aliases, consumed)
        resolved = _resolve(parts)
        if resolved is not None and id(node) not in alias_values:
            found.add(resolved)
    # Alias definitions are resolved where they are used.  A name the module never
    # loads may be imported by another module, so its definition counts on its own.
    loaded = {node.id for node in ast.walk(tree)
              if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    for name, parts in aliases.items():
        if name not in loaded:
            found.add(_resolve(parts))  # type: ignore[arg-type]
    for node in ast.walk(tree):
        if id(node) in alias_values:
            _parts(node, aliases, consumed)

    # String concatenation: ``str(ROOT) + "/docs/x"`` reads as ``{}/docs/x``.
    for node in ast.walk(tree):
        if id(node) in consumed or not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)):
            continue
        if _has_string_leaf(node):
            found |= _doc_refs_in_text(_render_concat(node, consumed))

    for node in ast.walk(tree):
        if id(node) in consumed or id(node) in docstrings:
            continue
        if isinstance(node, ast.JoinedStr):
            for value in node.values:
                consumed.add(id(value))
            found |= _doc_refs_in_text(_render_fstring(node))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found |= _doc_refs_in_text(node.value)
    return found


def _strip_comment(line: str) -> str:
    """*line* up to the ``#`` that starts a comment: at the start or after whitespace,
    outside quotes.  A quote that never closes keeps the rest of the line (over-reporting
    fails loudly; cutting too early would hide a reader)."""
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def doc_paths_in_text(text: str) -> set[str]:
    """Repo-root ``docs`` references outside ``#`` comments of a Makefile, workflow or script."""
    found: set[str] = set()
    for line in text.splitlines():
        found |= _doc_refs_in_text(_strip_comment(line))
    return found


# ------------------------------------------------------------------ the readers

def _listed_files(*pathspecs: str, cwd: Path = ROOT) -> list[str]:
    """Tracked and untracked, not-ignored files: NUL-separated, so no name is quoted away.

    A listed file that is not on disk fails, unless git itself reports it as a
    working-tree deletion: nothing is dropped silently.
    """
    listed = _git("ls-files", "-z", "--cached", "--others", "--exclude-per-directory=.gitignore",
                  "--", *pathspecs, cwd=cwd)
    assert listed.returncode == 0, listed.stderr
    deleted = _git("ls-files", "-z", "--deleted", "--", *pathspecs, cwd=cwd)
    assert deleted.returncode == 0, deleted.stderr
    gone = {rel for rel in deleted.stdout.split("\0") if rel}
    files = {rel for rel in listed.stdout.split("\0") if rel} - gone
    alias = 'infrastructure/frappe_raven_chat_bridge'
    if alias in files:
        # A single reviewed directory alias replaced the legacy tracked tree.
        # Scan its canonical tracked files once; no other directory symlink is
        # silently ignored or traversed, and a changed target must fail closed.
        link = cwd / alias
        canonical = cwd / 'bridge'
        assert link.is_symlink() and os.readlink(link) == '../bridge', 'canonical bridge alias changed'
        assert canonical.is_dir() and not canonical.is_symlink() and link.resolve() == canonical.resolve(), 'canonical bridge alias target is invalid'
        files.remove(alias)
        files.update(_listed_files('bridge', cwd=cwd))
    files = sorted(files)
    missing = [rel for rel in files if not (cwd / rel).is_file()]
    assert missing == [], f"git lists files that are not on disk: {missing}"
    return files


def _load_check_workflows() -> ModuleType:
    path = ROOT / ".github" / "scripts" / "check_workflows.py"
    spec = importlib.util.spec_from_file_location("_check_workflows_oracle", path)
    assert spec is not None and spec.loader is not None, path
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def _check_workflows_docs_refs() -> dict[str, str]:
    """``docs`` paths that check_workflows.py itself collects from the workflows and Makefile."""
    module = _load_check_workflows()
    workflows, load_errors = module.load_workflows()
    assert load_errors == [], load_errors
    errors, referenced = module.collect_references(workflows)
    paths = set(referenced)
    paths |= {m.group(1) for error in errors for m in [re.search(r"references '([^']+)'", error)] if m}
    return {path: "check_workflows.collect_references" for path in paths
            if path == "docs" or path.startswith("docs/")}


def _readers() -> dict[str, set[str]]:
    readers: dict[str, set[str]] = {}
    python_files = [rel for rel in _listed_files(*PYTHON_ROOTS)
                    if rel.endswith(".py") and "__pycache__" not in rel
                    and (ROOT / rel).resolve() != THIS_FILE]
    assert len(python_files) >= 400, f"scanned only {len(python_files)} Python files"
    for rel in python_files:
        for doc in doc_paths_in_python((ROOT / rel).read_text(encoding="utf-8")):
            readers.setdefault(doc, set()).add(rel)
    workflows = [rel for rel in _listed_files(".github/workflows")
                 if rel.endswith((".yml", ".yaml"))]
    assert workflows, "no workflow files found"
    scripts = [rel for rel in _listed_files(":(glob)**/*.sh") if not rel.startswith("docs/")]
    for rel in ["Makefile", *workflows, *scripts]:
        for doc in doc_paths_in_text((ROOT / rel).read_text(encoding="utf-8")):
            readers.setdefault(doc, set()).add(rel)
    for doc, origin in _check_workflows_docs_refs().items():
        readers.setdefault(doc, set()).add(origin)
    return readers


# ------------------------------------------------------------------ the tests

def test_the_docs_paths_the_code_names_are_exactly_the_tracked_inputs() -> None:
    readers = _readers()
    assert set(readers) == TRACKED_DOC_INPUTS, {
        "named by code but not a tracked input": {
            doc: sorted(readers[doc]) for doc in sorted(set(readers) - TRACKED_DOC_INPUTS)},
        "tracked input no code names any more": sorted(TRACKED_DOC_INPUTS - set(readers)),
    }


@pytest.mark.parametrize("path", sorted(TRACKED_DOC_FILES))
def test_each_tracked_docs_input_exists_and_is_not_ignored(oracle: Path, path: str) -> None:
    assert (ROOT / path).is_file(), f"{path} is missing: a clean clone would fail its readers"
    assert _check_ignore(oracle, path) is None, f"{path} is gitignored: a clean clone would not have it"


@pytest.mark.parametrize("path", [
    "docs/env-contract.md",
    "docs/new-note.md",
    "docs/integration/new-note.md",
    "docs/integration/BACKEND_FASTAPI_CONTRACTS_20261016.ar.md.bak",
    "docs/integration/OTHER_CONTRACT.ar.md",
    "docs/releases/mvp-0.0.2/OTHER.md",
    "docs/releases/mvp-0.0.2/REPORT.ar.md.bak",
    "docs/releases/mvp-0.0.3/REPORT.ar.md",
    "docs/adr/0001-anything.md",
    "docs/implementation/verification-status.md",
    "docs/implementation/sub/nested.md",
    "docs/process/commit-plan-20261011.md",
    ATTACHMENT,
])
def test_the_rest_of_docs_stays_ignored(oracle: Path, path: str) -> None:
    assert _check_ignore(oracle, path) is not None, \
        f"{path} is not ignored: the docs/ exceptions are wider than the inputs"


def _expected_docs_negations() -> set[str]:
    """``!/`` + every input, and ``!/<dir>/`` for every directory between docs/ and an input."""
    expected = {f"!/{path}" for path in TRACKED_DOC_FILES}
    for path in TRACKED_DOC_FILES:
        parts = path.split("/")
        for depth in range(2, len(parts)):
            expected.add("!/" + "/".join(parts[:depth]) + "/")
    return expected


def _reaches_docs(pattern: str) -> bool:
    """Whether a root ``.gitignore`` pattern (``!`` stripped) can match a path under docs/.

    Anchored to docs/ (``/docs/...``, ``docs/...``), or unanchored -- no slash
    except a trailing one, or a leading ``**`` -- so it matches at any depth.
    """
    body = pattern.lstrip("/")
    if body == "docs" or body.startswith(("docs/", "docs*", "**")) or pattern.startswith("*"):
        return True
    return "/" not in pattern.rstrip("/")


def test_the_gitignore_docs_exceptions_are_exactly_the_inputs() -> None:
    """Static, so it also holds on a clean clone where docs/ has nothing else to walk."""
    lines = [line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
    assert lines.count("/docs/*") == 1, "the docs/ section must exclude /docs/* exactly once"
    docs_star = lines.index("/docs/*")
    negations = [(index, line) for index, line in enumerate(lines) if line.startswith("!")]
    reaching = {line for _index, line in negations if _reaches_docs(line[1:])}
    expected = _expected_docs_negations()
    assert reaching == expected, {
        "re-includes under docs/ (or unanchored) that are not an input or its parent":
            sorted(reaching - expected),
        "inputs or parents the .gitignore does not re-include": sorted(expected - reaching),
    }
    position = {line: index for index, line in negations}
    for line in expected:
        assert position[line] > docs_star, f"{line} precedes /docs/*, so /docs/* undoes it"
        if line.endswith("/"):
            directory = line[1:]
            following = [nxt for nxt in lines[position[line] + 1:] if nxt and not nxt.startswith("#")]
            assert following[:1] == [directory + "*"], \
                f"{line} must be followed at once by {directory}* or all of {directory} is re-included"
            for child in expected:
                if child != line and child[1:].startswith(directory):
                    assert position[child] > position[line] + 1, f"{child} precedes {directory}*"
    attachment_line = lines.index("/" + ATTACHMENT)
    assert attachment_line > max(position.values()), \
        "the attachment's own line must follow every exception, or a later one can re-include it"


def test_every_other_docs_file_on_this_machine_stays_ignored(oracle: Path) -> None:
    """Every real docs/ file but the inputs is ignored (local: a clean clone holds only the inputs)."""
    docs = ROOT / "docs"
    on_disk = sorted(
        (Path(directory) / name).relative_to(ROOT).as_posix()
        for directory, _dirs, names in os.walk(docs) for name in names
    ) if docs.is_dir() else []
    not_ignored = [rel for rel in on_disk
                   if rel not in TRACKED_DOC_FILES and _check_ignore(oracle, rel) is None]
    assert not_ignored == [], f"docs/ files a `git add docs/` would commit: {not_ignored}"


def _reinclude_attachments(text: str) -> str:
    lines = text.splitlines()
    assert lines.count("/docs/*") == 1, "the .gitignore docs/ section moved: update this test"
    at = lines.index("/docs/*") + 1
    return "\n".join([*lines[:at], "!/docs/attachments/", "!/docs/attachments/*", *lines[at:]]) + "\n"


def test_the_attachment_is_ignored_by_its_own_line(tmp_path: Path) -> None:
    """The image's own line, not ``/docs/*``, keeps it out once docs/attachments/ and every
    file in it are re-included -- which also pins that line *after* the re-includes."""
    repo = _make_oracle_repo(tmp_path / "reincluded", _reinclude_attachments)
    assert _check_ignore(repo, "docs/attachments/another-file.png") is None, \
        "the re-inclusion did not take effect, so this test proves nothing"
    source = _check_ignore(repo, ATTACHMENT)
    assert source is not None, f"{ATTACHMENT} is committable once docs/attachments/ is re-included"
    assert source.endswith(":/" + ATTACHMENT), source


@pytest.mark.parametrize("path", [
    "infrastructure/raven_isolated/.api.runtime.env",
    "infrastructure/raven_isolated/.api.runtime.env.bak",
    "infrastructure/raven_isolated/.modal-endpoints.runtime.env.tmp",
    ".claude/settings.local.json",
    ".claude/worktrees/wf_example-1/scr/main.py",
])
def test_runtime_env_copies_and_agent_worktrees_are_ignored(oracle: Path, path: str) -> None:
    assert _check_ignore(oracle, path) is not None, f"{path} must never be committable"


def _tracked_but_ignored(repo: Path) -> list[str]:
    result = _git("ls-files", "-z", "--cached", "--ignored", "--exclude-per-directory=.gitignore",
                  cwd=repo)
    assert result.returncode == 0, result.stderr
    return [rel for rel in result.stdout.split("\0") if rel]


def test_no_tracked_file_matches_an_ignore_pattern() -> None:
    assert _tracked_but_ignored(ROOT) == [], "tracked files that .gitignore would hide on re-add"


def test_the_oracle_ignores_global_and_local_excludes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's excludesFile, global config or info/exclude cannot answer for .gitignore."""
    home = tmp_path / "home"
    (home / ".config" / "git").mkdir(parents=True)
    planted = ".claude/\n*.runtime.env*\ndocs/\ntracked.txt\n"
    (home / ".config" / "git" / "ignore").write_text(planted, encoding="utf-8")
    # Named .gitignore, as a common ``core.excludesFile = ~/.gitignore`` setup is: a
    # leak would then be reported from a file the oracle cannot tell from the repo's.
    (home / ".gitignore").write_text(planted, encoding="utf-8")
    (home / ".gitconfig").write_text(f"[core]\n\texcludesFile = {home / '.gitignore'}\n",
                                     encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))

    def without_worktrees_or_runtime_copies(text: str) -> str:
        dropped = {"/.claude/worktrees/", "*.runtime.env.*"}
        return "\n".join(line for line in text.splitlines() if line.strip() not in dropped) + "\n"

    repo = _make_oracle_repo(tmp_path / "mutated", without_worktrees_or_runtime_copies)
    excludes = _git("config", "--get", "core.excludesFile", cwd=repo)
    assert excludes.stdout.strip() == os.devnull, excludes
    (repo / ".git" / "info").mkdir()
    (repo / ".git" / "info" / "exclude").write_text(planted, encoding="utf-8")
    assert _check_ignore(repo, ".claude/worktrees/wf_x/scr/main.py") is None
    assert _check_ignore(repo, "infrastructure/raven_isolated/.api.runtime.env.bak") is None

    (repo / "tracked.txt").write_text("x\n", encoding="utf-8")
    added = _git("add", "-f", "--", "tracked.txt", cwd=repo)
    assert added.returncode == 0, added.stderr
    assert _tracked_but_ignored(repo) == []


def test_the_git_calls_ignore_an_inherited_git_dir_and_index(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run from a hook, ``GIT_DIR``/``GIT_INDEX_FILE`` must not redirect a single call."""
    foreign = tmp_path / "foreign"
    _init_repo(foreign)
    (foreign / "f.txt").write_text("x\n", encoding="utf-8")
    assert _git("add", "--", "f.txt", cwd=foreign).returncode == 0

    def snapshot() -> dict[str, bytes]:
        git_dir = foreign / ".git"
        return {p.relative_to(git_dir).as_posix(): p.read_bytes()
                for p in sorted(git_dir.rglob("*")) if p.is_file()}

    before = snapshot()
    monkeypatch.setenv("GIT_DIR", str(foreign / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(foreign))
    monkeypatch.setenv("GIT_INDEX_FILE", str(foreign / ".git" / "index"))

    repo = _make_oracle_repo(tmp_path / "oracle")
    assert (repo / ".git" / "HEAD").is_file()
    assert _check_ignore(repo, "docs/env-contract.md") is not None
    (repo / "tracked.txt").write_text("x\n", encoding="utf-8")
    assert _git("add", "-f", "--", "tracked.txt", cwd=repo).returncode == 0
    listed = _git("ls-files", "-z", cwd=repo)
    assert listed.stdout.split("\0")[:-1] == ["tracked.txt"], listed
    assert _tracked_but_ignored(repo) == []
    assert "test/boundaries/test_tracked_inputs.py" in _listed_files("test/boundaries")
    assert snapshot() == before, "a git call wrote to the repository named by GIT_DIR"


def test_the_scanner_sees_code_and_skips_prose() -> None:
    planted = (
        '"""Module docstring citing docs/in-a-docstring.md."""\n'
        "import os\n"
        "from pathlib import Path\n"
        "ROOT = Path('.')\n"
        "# a comment citing docs/in-a-comment.md\n"
        "A = ROOT / 'docs' / 'process' / 'joined.md'\n"
        "B = (ROOT / 'docs/implementation/literal.json').read_text()\n"
        "C = f'see docs/in-an-fstring.md'\n"
        "D = open(f'{ROOT}/docs/fstring-root.md')\n"
        "E = Path('docs') / 'path-call.md'\n"
        "F = Path('.', 'docs', 'path-args.md')\n"
        "G = os.path.join(ROOT, 'docs', 'os-join.md')\n"
        "H = ROOT.joinpath('docs', 'process', 'joinpath.md')\n"
        "I = './docs/dot-slash.md'\n"
        "J = ROOT / 'docs/process' / 'multi-segment.md'\n"
        "DOCS = ROOT / 'docs'\n"
        "K = DOCS / 'process' / 'via-alias.md'\n"
        "L = sorted((ROOT / 'docs' / 'globbed').glob('*.md'))\n"
        "M = ROOT / 'docs' / 'README'\n"
        "N = ROOT / 'docs' / name\n"
        "O = 'https://modal.com/docs/guide/gpu'\n"
        "P = ROOT / 'infrastructure' / 'docs' / 'not-ours.md'\n"
        "Q = '.cache/run/docs/not-ours.md'\n"
        "R = open(str(ROOT) + '/docs/concat.md')\n"
        "S = os.path.dirname(__file__) + '/../docs/concat-up.md'\n"
        "T = '%s/docs/percent.md' % ROOT\n"
        "U = '%(root)s/docs/percent-named.md' % {'root': ROOT}\n"
        "SEG = 'docs'\n"
        "V = ROOT / SEG / 'literal-alias.md'\n"
        "W = '/docs'\n"
        "X = 'read the docs' + suffix\n"
        "Y = 'https://example.com' + '/docs/not-ours'\n"
        "def f():\n"
        "    '''Function docstring citing docs/in-a-function-docstring.md.'''\n"
        "    return ROOT / name / 'docs'\n"
    )
    assert doc_paths_in_python(planted) == {
        "docs/process/joined.md", "docs/implementation/literal.json", "docs/in-an-fstring.md",
        "docs/fstring-root.md", "docs/path-call.md", "docs/path-args.md", "docs/os-join.md",
        "docs/process/joinpath.md", "docs/dot-slash.md", "docs/process/multi-segment.md",
        "docs/process/via-alias.md", "docs/globbed", "docs/README", f"docs/{_DYNAMIC}",
        "docs/", "docs/concat.md", "docs/concat-up.md", "docs/percent.md",
        "docs/percent-named.md", "docs/literal-alias.md",
    }
    used_alias = "ROOT = Path('.')\nPROC = ROOT / 'docs' / 'process'\nX = PROC / 'a.md'\n"
    assert doc_paths_in_python(used_alias) == {"docs/process/a.md"}
    unused_alias = "ROOT = Path('.')\nINPUT = ROOT / 'docs' / 'in.json'\n"
    assert doc_paths_in_python(unused_alias) == {"docs/in.json"}
    makefile = (
        "# docs/commented.md\n"
        "MANIFEST ?= docs/implementation/m.json  # docs/trailing.md\n"
        "X = $(ROOT)/docs/make-var.md\n"
        "Y = $(CURDIR)/docs/curdir.md\n"
    )
    assert doc_paths_in_text(makefile) == {
        "docs/implementation/m.json", "docs/make-var.md", "docs/curdir.md",
    }
    script = "#!/bin/sh\n# cat docs/commented.md\ncat docs/env-contract.md\nls docs/integration\n"
    assert doc_paths_in_text(script) == {"docs/env-contract.md", "docs/integration"}
    assert doc_paths_in_text("run: cat ${GITHUB_WORKSPACE}/docs/ws.md\n") == {"docs/ws.md"}
    shell = (
        'cat "$ROOT/docs/shell-var.md"\n'
        'cat "$ROOT"/docs/shell-quoted.md\n'
        'run: cat "$GITHUB_WORKSPACE/docs/ws-var.md"\n'
        'run: echo "a #b" && cat docs/after-quoted-hash.md\n'
        'cd "$(dirname "$0")/../docs"\n'
        'cat x  # docs/trailing-comment.md\n'
        'curl https://example.com/docs/not-ours\n'
        'echo "build the docs"\n'
    )
    assert doc_paths_in_text(shell) == {
        "docs/shell-var.md", "docs/shell-quoted.md", "docs/ws-var.md",
        "docs/after-quoted-hash.md", "docs/",
    }


def test_the_reader_listing_keeps_non_ascii_file_names(tmp_path: Path) -> None:
    """``-z`` listing: a non-ASCII name is not quoted into a name that matches nothing."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "test").mkdir()
    (repo / "test" / "قراءة.py").write_text("X = 'docs/env-contract.md'\n", encoding="utf-8")
    names = _listed_files("test", cwd=repo)
    assert names == ["test/قراءة.py"], names
    assert doc_paths_in_python((repo / names[0]).read_text(encoding="utf-8")) == {"docs/env-contract.md"}


def test_reader_listing_expands_only_the_exact_canonical_bridge_alias(tmp_path):
    repo=tmp_path/'repo';_init_repo(repo)
    (repo/'infrastructure').mkdir();(repo/'bridge').mkdir()
    (repo/'bridge'/'reader.py').write_text("INPUT='docs/env-contract.md'\n")
    (repo/'infrastructure'/'frappe_raven_chat_bridge').symlink_to('../bridge',target_is_directory=True)
    assert _listed_files('infrastructure',cwd=repo)==['bridge/reader.py']
    (repo/'infrastructure'/'unknown').symlink_to('../bridge',target_is_directory=True)
    with pytest.raises(AssertionError,match='not on disk'):_listed_files('infrastructure',cwd=repo)


def test_reader_listing_rejects_a_changed_canonical_bridge_alias(tmp_path):
    repo=tmp_path/'repo';_init_repo(repo)
    (repo/'infrastructure').mkdir();(repo/'bridge').mkdir();(repo/'other').mkdir()
    (repo/'infrastructure'/'frappe_raven_chat_bridge').symlink_to('../other',target_is_directory=True)
    with pytest.raises(AssertionError,match='alias changed'):_listed_files('infrastructure',cwd=repo)
