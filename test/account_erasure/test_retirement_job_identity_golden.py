"""Persisted job identity remains compatible after sharing its pure key helper."""
import pytest
from scr.integrations.raven_job_contract import deterministic_job_id
from scr.integrations.raven_persistence import RAVEN_PERSISTENCE_NAMESPACE as old_namespace
from scr.shared.raven_job_identity import RAVEN_PERSISTENCE_NAMESPACE as shared_namespace


def test_legacy_and_revision_ids_remain_stable():
    expected = ('1b7f4bf3-3c17-5178-acd9-797a7bd84214',
                '3f91aa16-9ecd-544b-9966-6e8e501c8d76',
                '8d41cd21-5071-5579-aee2-4134da774631')
    assert tuple(str(deterministic_job_id('site', 'قناة', 'message', rev)) for rev in (0, 1, 23)) == expected
    assert old_namespace is shared_namespace


def test_invalid_revision_keeps_existing_error():
    with pytest.raises(ValueError, match='source_revision must be a non-negative 32-bit integer'):
        deterministic_job_id('site', 'channel', 'message', True)
