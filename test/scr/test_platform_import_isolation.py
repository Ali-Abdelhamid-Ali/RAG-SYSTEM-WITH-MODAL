"""Regression guard: the platform modules must import standalone.

Why a subprocess, and why its own file
--------------------------------------
``scr/prompt_budget.py`` used to import ``scr.stores.library.contracts``, and
``scr/stores/embeddings/batching.py`` imports the counters back out of
``scr.prompt_budget``.  That closed the cycle

    scr.prompt_budget
      -> scr.stores.library.contracts
        -> scr.stores.library.__init__   (eager ``from .core import ...``)
          -> scr.stores.library.core
            -> ... -> scr.stores.embeddings.batching
              -> scr.prompt_budget      (partially initialised)

so ``python -c 'import scr.prompt_budget'`` raised ``ImportError: cannot
import name 'CONSERVATIVE_TOKEN_COUNTER' from partially initialized module``.
It worked only when something imported ``scr.stores.library`` first.

A test running inside the parent pytest process **cannot** catch this class of
defect: collection has already imported ``scr.stores.library``, so by the time
any assertion runs the cycle has been entered from a point that completes and
``sys.modules`` is permanently warm.  The suite was green while the module was
unimportable on its own.  The only honest check is a *fresh interpreter* that
imports the module under test as its very first import, which means a
subprocess.

This lives in its own file rather than in ``test/scr/test_prompt_budget.py``
on purpose: the autouse guard below replaces ``httpx.Client.send`` outright,
which would break any test in the same module that drives a client through
``httpx.MockTransport``.

Nothing here reaches a network or a paid provider.  The parent is guarded by
the autouse fixture; each child installs a ``socket.socket.connect`` refusal
before the import under test, so a child that tried to open any connection at
all would fail rather than succeed quietly.  Importing these modules must be
pure computation, and that is itself part of what is asserted.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from test.inventory.non_rag_inventory import (
    MODULE_BY_PREFIX,
    PLATFORM_MODULE,
    module_for_path,
)

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

# The two modules the cycle ran through.  Each must be importable as the first
# first-party import in a fresh interpreter, from either end of the old cycle.
_STANDALONE_PLATFORM_MODULES = (
    "scr.prompt_budget",
    "scr.stores.embeddings.batching",
)

# Refuse every outbound connection in the child before the import runs.  An
# import that needs a socket is itself a defect, so this is an assertion and
# not merely a sandbox.
_CHILD_NETWORK_GUARD = """
import socket as _socket


def _refuse(*_args, **_kwargs):
    raise AssertionError("module import must not open a connection")


_socket.socket.connect = _refuse
_socket.socket.connect_ex = _refuse
_socket.create_connection = _refuse
"""


@pytest.fixture(autouse=True)
def forbid_provider_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """No paid provider call may happen while import order is under test."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("HTTP must not run")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


def _fresh_interpreter(body: str) -> subprocess.CompletedProcess[str]:
    """Run ``body`` in a fresh interpreter rooted at the repository.

    ``-S`` is deliberately NOT used: the virtualenv's ``site`` is what puts
    the third-party dependencies on the path.  ``-E`` ignores inherited
    ``PYTHON*`` variables so the child cannot be handed a warm path, and
    ``cwd`` is the repository root so ``scr`` resolves from the working tree.
    """
    return subprocess.run(
        [sys.executable, "-E", "-c", _CHILD_NETWORK_GUARD + body],
        cwd=_REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


@pytest.mark.parametrize("dotted", _STANDALONE_PLATFORM_MODULES)
def test_platform_module_imports_as_the_first_import(dotted: str) -> None:
    """A fresh interpreter can import the module with nothing imported first.

    This is the acceptance criterion for the ``scr.prompt_budget <->
    scr.stores`` cycle.  If it regresses, the failure here is the ``ImportError
    ... partially initialized module`` the parent process can never see.
    """
    result = _fresh_interpreter(
        f"import {dotted}\n"
        f"print('imported', {dotted}.__name__)\n"
    )
    assert result.returncode == 0, (
        f"`import {dotted}` failed as the first import in a fresh "
        f"interpreter -- the import cycle has returned.\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert f"imported {dotted}" in result.stdout


def test_prompt_budget_does_not_pull_in_the_library_slice() -> None:
    """Importing the platform module must not drag a business slice in.

    The cycle is only *latent* while ``scr.stores.library``'s eager imports
    happen not to reach ``batching``; re-adding that edge would make it fatal
    again.  Asserting that ``scr.prompt_budget`` leaves ``scr.stores``
    entirely unimported closes that door: with no edge into ``scr.stores`` at
    all, no amount of rearranging inside ``scr.stores`` can reach back.
    """
    result = _fresh_interpreter(
        "import sys\n"
        "import scr.prompt_budget\n"
        "leaked = sorted(n for n in sys.modules if n.startswith('scr.stores'))\n"
        "print('LEAKED=' + repr(leaked))\n"
    )
    assert result.returncode == 0, result.stderr
    assert "LEAKED=[]" in result.stdout, (
        "`scr.prompt_budget` imported part of `scr.stores`; technical "
        f"infrastructure must not depend on a business slice.\n{result.stdout}"
    )


def test_library_error_identity_survives_the_re_export() -> None:
    """The relocated exceptions are the SAME objects, from every path.

    The exception hierarchy is an API.  ``scr/library_errors.py`` now defines
    the taxonomy and ``scr.stores.library.contracts`` re-exports it, so this
    pins that no ``except LibraryConflict`` or ``isinstance`` check anywhere
    changed meaning: the classes were relocated, never redefined.  A duplicate
    definition would leave two distinct classes and silently stop existing
    catchers from matching -- which is exactly the failure this asserts away.
    """
    result = _fresh_interpreter(
        "import scr.prompt_budget as budget\n"
        "import scr.library_errors as leaf\n"
        "import scr.stores.library.contracts as contracts\n"
        "import scr.stores.library as package\n"
        "names = ('LibraryError', 'LibraryAccessDenied', 'LibraryConflict', 'LibraryNotFound')\n"
        "for name in names:\n"
        "    assert getattr(contracts, name) is getattr(leaf, name), name\n"
        "    assert getattr(package, name) is getattr(leaf, name), name\n"
        "assert issubclass(budget.PromptBudgetExceeded, contracts.LibraryConflict)\n"
        "assert budget.PromptBudgetExceeded.__mro__[1] is leaf.LibraryConflict\n"
        "print('IDENTITY_OK')\n"
    )
    assert result.returncode == 0, result.stderr
    assert "IDENTITY_OK" in result.stdout


def test_library_errors_is_a_leaf_with_no_first_party_imports() -> None:
    """``scr/library_errors.py`` may import nothing first-party, ever.

    Being a leaf is the load-bearing property of the fix, not a stylistic
    preference: the module is imported by both technical infrastructure and
    the ``library`` slice, so a single first-party import added here could
    recreate a cycle through either.
    """
    source = (_REPOSITORY_ROOT / "scr" / "library_errors.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level or (node.module or "").split(".")[0] in {"scr", "test", "tools"}:
                offenders.append(f"line {node.lineno}: from {node.module}")
        elif isinstance(node, ast.Import):
            offenders.extend(
                f"line {node.lineno}: import {alias.name}"
                for alias in node.names
                if alias.name.split(".")[0] in {"scr", "test", "tools"}
            )
    assert offenders == [], f"scr/library_errors.py is no longer a leaf: {offenders}"
    assert module_for_path("scr/library_errors.py") == PLATFORM_MODULE


@pytest.mark.parametrize(
    "path",
    [
        "scr/stores/documents/token_count.py",
        "scr/stores/embeddings/batching.py",
        "scr/library_errors.py",
    ],
)
def test_platform_modules_inside_quarantined_packages_stay_pure(path: str) -> None:
    """A ``PLATFORM_MODULE`` classification is honest only while it is pure.

    ``token_count.py`` and ``batching.py`` are declared technical
    infrastructure while sitting physically inside business packages, and the
    inventory justifies that by their having *zero* cross-slice imports.  This
    re-checks the justification rather than trusting the label: every
    first-party import must resolve to another platform module.
    """
    assert MODULE_BY_PREFIX.get(path) == PLATFORM_MODULE, (
        f"{path} is no longer declared technical infrastructure; "
        "this test's premise has moved."
    )
    source = (_REPOSITORY_ROOT / path).read_text(encoding="utf-8")
    tree = ast.parse(source)

    targets: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            if node.module.split(".")[0] == "scr":
                targets.append((node.lineno, node.module))
        elif isinstance(node, ast.Import):
            targets.extend(
                (node.lineno, alias.name)
                for alias in node.names
                if alias.name.split(".")[0] == "scr"
            )

    impure: list[str] = []
    for line, dotted in targets:
        candidate = dotted.replace(".", "/")
        slice_name = module_for_path(f"{candidate}.py")
        if slice_name == "unmapped":
            slice_name = module_for_path(f"{candidate}/")
        if slice_name != PLATFORM_MODULE:
            impure.append(f"line {line}: {dotted} -> {slice_name}")
    assert impure == [], (
        f"{path} is classified technical infrastructure but imports a "
        f"business slice; the violation has moved, not gone: {impure}"
    )
