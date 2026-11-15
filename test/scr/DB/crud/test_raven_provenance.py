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


def test_persisted_keys_and_compatibility_exports_are_unchanged():
    from scr.shared.provenance_key import canonical_raven_provenance_key as shared_key
    from scr.shared.provenance_key import RavenProvenanceError as shared_error
    from scr.DB.crud.memory_epoch import state_provenance_key
    from scr.shared.conversation_epoch_key import state_provenance_key as shared_state_key

    assert canonical_raven_provenance_key is shared_key
    assert RavenProvenanceError is shared_error
    assert state_provenance_key is shared_state_key
    assert shared_key(record_type='feedback', values=('طالب', 'college.invalid', 'channel:1', 'message|1')) == (
        'affbffb332997da8d4031b80ae7da25558d020872505f1ae4b236ed9cf2e754d')
    for epoch, expected in (
        (None, 'f2a2d25ae9307eeccaf1bd843d7f3e154f972d4d7747b00e276f8dc66199379e'),
        ('a'*64, '1b3d92db86e5fb910048558b287f5ab571a71757194e1092d0c436b50f5207ba'),
    ):
        assert shared_state_key(owner='student@example.invalid', site='college.invalid',
                                channel='thread', epoch=epoch) == expected
