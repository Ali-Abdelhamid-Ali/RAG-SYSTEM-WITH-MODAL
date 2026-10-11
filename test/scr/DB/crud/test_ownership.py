"""Owner-scope primitives relocated from the retired ``crud/chat.py`` and ``crud/dev_session.py``.

``DevSessionOwner``'s digest boundary moved here unchanged from
``test/scr/DB/crud/test_dev_session.py``; that file went with the
development-session repositories it sat beside.
"""
from __future__ import annotations

import pytest

from scr.DB.crud.ownership import ChatNotFound, DevSessionOwner


def test_dev_session_owner_normalizes_only_a_sha256_digest() -> None:
    owner = DevSessionOwner("A" * 64)
    assert owner.digest == "a" * 64
    with pytest.raises(ValueError, match="SHA-256"):
        DevSessionOwner("browser-cookie-value")


def test_chat_not_found_is_still_the_permission_error_routes_map_to_404() -> None:
    """Every route that maps ``PermissionError`` to 404 must keep doing so.

    The class object is shared: the memory and job repositories both import
    this one definition, so ``except ChatNotFound`` in one catches a raise in
    the other.  (The analytics repository raised it only from its projection
    arms, retired on 2026-10-06; it no longer imports it.)
    """

    from scr.DB.crud import analytics, jobs, memory

    assert issubclass(ChatNotFound, PermissionError)
    assert jobs.ChatNotFound is memory.ChatNotFound is ChatNotFound
    assert analytics.DevSessionOwner is DevSessionOwner
