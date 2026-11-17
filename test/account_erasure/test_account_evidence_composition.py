"""Shared evidence preserves its class identity and resolves current clients lazily."""
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import pytest
from scr.shared.account_epoch_evidence import AccountEpochEvidence
from scr.integrations.frappe_rest.job_identity_epoch import AccountEpochEvidence as CompatibilityEvidence
from scr.integrations.frappe_rest.account_epoch_composition import configure_account_epoch_evidence
from scr.shared.account_identity_epoch import identity_epoch_digest


def test_shared_class_is_the_compatibility_export_and_stays_immutable():
    assert CompatibilityEvidence is AccountEpochEvidence
    evidence = CompatibilityEvidence('a' * 64, datetime(2026, 1, 1, tzinfo=timezone.utc))
    with pytest.raises(FrozenInstanceError):
        evidence.epoch = 'b' * 64
    for invalid in (None, '2026-01-01', datetime(2026, 1, 1)):
        with pytest.raises(ValueError, match='account creation time is invalid'):
            AccountEpochEvidence('a' * 64, invalid)


def test_injected_resolver_is_lazy_and_observes_each_current_account_read():
    owner = 'student@example.invalid'
    calls = []
    creations = iter(('2026-01-02 03:04:05', '2026-02-03 04:05:06'))
    def get_user(actual_owner):
        assert actual_owner == owner
        return dict(name=owner, enabled=1, creation=next(creations))
    client = SimpleNamespace(settings=SimpleNamespace(zone=ZoneInfo('UTC')), get_user=get_user)
    app = SimpleNamespace(state=SimpleNamespace())
    def integration_for(actual_app):
        assert actual_app is app
        calls.append(actual_app)
        return SimpleNamespace(admission_identity_client=lambda: client)
    configure_account_epoch_evidence(app, integration_for=integration_for)
    assert calls == []
    first = app.state.account_epoch_evidence.account_evidence(owner)
    second = app.state.account_epoch_evidence.account_evidence(owner)
    assert len(calls) == 2
    assert first.epoch == identity_epoch_digest(owner_user_id=owner, created='2026-01-02 03:04:05')
    assert second.epoch == identity_epoch_digest(owner_user_id=owner, created='2026-02-03 04:05:06')
    assert first.created_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
