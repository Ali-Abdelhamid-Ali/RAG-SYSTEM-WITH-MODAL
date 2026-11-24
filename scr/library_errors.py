"""Canonical home of the library failure taxonomy.

Why this module exists
----------------------
``scr/prompt_budget.py`` is technical infrastructure: it owns the proven
serving context window, the sanctioned token counters and the one truncation
function, and every run mode (``api``, ``job-dispatcher``, ``library-worker``,
``stream-relay``) plus the operational tooling reaches it.  It also *raises*
``LibraryConflict`` for an invalid prompt fragment, and publishes
``PromptBudgetExceeded`` as a subclass of it.

That made infrastructure import upward into the ``library`` business slice
(``scr.prompt_budget -> scr.stores.library.contracts``).  Two consequences, in
increasing order of seriousness:

* It closed a package cycle, ``scr.prompt_budget <-> scr.stores``, because
  ``scr/stores/embeddings/batching.py`` imports the counters back out of
  ``scr.prompt_budget``.  While any module on the eager import path of
  ``scr.stores.library.__init__`` also reached ``batching``, importing
  ``scr.prompt_budget`` first in a fresh interpreter raised
  ``ImportError: cannot import name 'CONSERVATIVE_TOKEN_COUNTER' from
  partially initialized module 'scr.prompt_budget'``.  The suite never saw it
  because pytest collection imports ``scr.stores.library`` early, so the
  module was unimportable on its own while the tests were green.
* Independently of whether that chain happens to be closed on any given day,
  it inverted the dependency rule: technical infrastructure must depend on
  nothing in the business domain.

The resolution is ownership, not import order.  A type that *infrastructure
raises* is owned by infrastructure, so the four-class taxonomy is published
here, in a module with **zero** first-party imports.  Being a true leaf is the
load-bearing property: nothing it imports can ever import back into it.

Compatibility
-------------
``scr/stores/library/contracts.py`` re-exports all four names, so every
existing ``from scr.stores.library.contracts import LibraryConflict`` and
every ``from scr.stores.library import ...`` keeps working and keeps resolving
to **the same class objects**.  The exception hierarchy is an API: no
``except`` clause and no ``isinstance`` check anywhere in the repository
changes meaning, because no class was redefined, re-parented or duplicated --
only relocated.  ``test/scr/test_platform_import_isolation.py`` pins that
identity in a fresh interpreter.
"""

from __future__ import annotations

__all__ = [
    "LibraryError",
    "LibraryAccessDenied",
    "LibraryConflict",
    "LibraryNotFound",
    "LibrarySearchDeadlineExceeded",
]


class LibraryError(RuntimeError):
    """Base storage error; transport adapters map it to their safe status."""


class LibraryAccessDenied(LibraryError):
    """The verified actor cannot access the requested library object."""


class LibraryConflict(LibraryError):
    """An immutable or fenced durable library invariant was violated.

    ``code`` (B4, release 2026-11-08) names the failure for the worker's
    ``failure_code`` and the student's notice; the closed vocabulary is
    ``scr.stores.library.contracts.LibraryConflictCode`` (this leaf module
    imports nothing first-party, so it only checks the shape).
    """

    #: The code of a conflict raised without one.
    DEFAULT_CODE = "library_contract"

    def __init__(self, *args: object, code: str = DEFAULT_CODE) -> None:
        super().__init__(*args)
        if (
            not isinstance(code, str) or not 1 <= len(code) <= 48
            or not code.isascii() or not all(ch.islower() or ch.isdigit() or ch == "_" for ch in code)
        ):
            raise ValueError("library conflict code is invalid")
        self.code = code


class LibrarySearchDeadlineExceeded(LibraryConflict):
    """The library search ran out of its own time budget (plan 2026-11-23, E16).

    A slow Qdrant or embedding call, not a broken invariant: the dispatcher
    retries it within the question's deadline instead of failing the question.
    Still a ``LibraryConflict`` for every other caller.
    """


class LibraryNotFound(LibraryError):
    """A resource/version/node is absent in the actor's allowed scope."""
