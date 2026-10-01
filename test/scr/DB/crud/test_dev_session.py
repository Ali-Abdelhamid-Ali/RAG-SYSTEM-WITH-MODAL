"""Active digest-boundary coverage from ``scr/DB/crud/dev_session.py``.

The remaining repository facades depend on retired ``chats``/``messages``
projection tables and are explicitly classified as such in the inventory.
"""
from __future__ import annotations

import pytest

from scr.DB.crud.dev_session import DevSessionOwner


def test_dev_session_owner_normalizes_only_a_sha256_digest() -> None:
    owner = DevSessionOwner("A" * 64)
    assert owner.digest == "a" * 64
    with pytest.raises(ValueError, match="SHA-256"):
        DevSessionOwner("browser-cookie-value")
