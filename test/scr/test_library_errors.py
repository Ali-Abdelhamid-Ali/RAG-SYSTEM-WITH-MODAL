"""``scr/library_errors.py``: the four-class library failure taxonomy.

Mirror of the leaf module (``test/inventory/non_rag_inventory.py``'s 1:1 rule).
Its two structural properties -- it imports nothing first-party, and the
re-exports are the same class objects in a fresh interpreter -- are pinned in
``test/scr/test_platform_import_isolation.py``, which needs a subprocess and an
autouse network guard of its own.  This file pins the hierarchy itself, which
every ``except`` clause and transport mapping in the repository relies on.
"""
from __future__ import annotations

import pytest

import scr.library_errors as errors
from scr.stores.library import contracts

_LEAVES = ("LibraryAccessDenied", "LibraryConflict", "LibraryNotFound")


def test_the_public_names_are_exactly_the_base_its_three_leaves_and_the_search_deadline() -> None:
    assert errors.__all__ == [
        "LibraryError", "LibraryAccessDenied", "LibraryConflict", "LibraryNotFound", "LibrarySearchDeadlineExceeded",
    ]
    assert {name for name in vars(errors) if name.startswith("Library")} == set(errors.__all__)


def test_a_search_deadline_is_a_conflict_to_every_existing_caller() -> None:
    """Plan 2026-11-23, E16: only the dispatcher treats it apart (a retry, not a failure)."""
    assert errors.LibrarySearchDeadlineExceeded.__mro__[1] is errors.LibraryConflict


def test_every_leaf_is_a_library_error_and_a_runtime_error_but_not_another_leaf() -> None:
    assert errors.LibraryError.__mro__[1] is RuntimeError
    for name in _LEAVES:
        leaf = getattr(errors, name)
        assert leaf.__mro__[1] is errors.LibraryError, name
        for other in _LEAVES:
            if other != name:
                assert not issubclass(leaf, getattr(errors, other)), (name, other)


@pytest.mark.parametrize("name", _LEAVES)
def test_a_leaf_is_caught_by_the_base_handler_and_keeps_its_message(name: str) -> None:
    leaf = getattr(errors, name)
    with pytest.raises(errors.LibraryError) as caught:
        raise leaf("the verified actor cannot access this object")
    assert type(caught.value) is leaf
    assert str(caught.value) == "the verified actor cannot access this object"


def test_access_denied_is_not_swallowed_by_a_not_found_or_conflict_handler() -> None:
    """Transport adapters map each leaf to a different status; none may absorb another."""

    with pytest.raises(errors.LibraryAccessDenied):
        try:
            raise errors.LibraryAccessDenied("denied")
        except (errors.LibraryNotFound, errors.LibraryConflict):
            pytest.fail("an access denial was handled as not-found or conflict")


def test_the_library_contracts_module_re_exports_the_same_objects() -> None:
    for name in errors.__all__:
        assert getattr(contracts, name) is getattr(errors, name), name
