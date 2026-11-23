"""Mirrors deterministic provenance-key generation without a database."""
from __future__ import annotations

import pytest

from scr.DB.crud.raven_provenance import RavenProvenanceError, canonical_raven_provenance_key


def test_provenance_key_is_order_sensitive_and_rejects_empty_identity() -> None:
    first = canonical_raven_provenance_key(record_type="feedback", values=("owner", "site", "channel", "message"))
    second = canonical_raven_provenance_key(record_type="feedback", values=("owner", "site", "message", "channel"))
    assert len(first) == 64
    assert first != second
    with pytest.raises(RavenProvenanceError):
        canonical_raven_provenance_key(record_type="feedback", values=("owner", ""))
