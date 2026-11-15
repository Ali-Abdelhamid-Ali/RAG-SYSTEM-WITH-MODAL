"""Neutral contract for current verified account-creation evidence."""
from datetime import datetime
from dataclasses import dataclass
from typing import Protocol
from scr.shared.retirement_http_admission import retirement_http_enabled


@dataclass(frozen=True, slots=True)
class AccountEpochEvidence:
    epoch: str
    created_at: datetime

    def __post_init__(self):
        if not isinstance(self.created_at, datetime) or self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("account creation time is invalid")


class AccountEpochEvidencePort(Protocol):
    def account_evidence(self, owner_user_id: str) -> object: ...


def account_evidence(app, owner_user_id):
    provider = getattr(getattr(app, 'state', None), 'account_epoch_evidence', None)
    if not callable(getattr(provider, 'account_evidence', None)):
        raise RuntimeError('account identity evidence unavailable')
    return provider.account_evidence(owner_user_id)


def message_account_epoch(app, *, owner_user_id, message_created_at):
    if not retirement_http_enabled({'app': app}):
        return None
    if getattr(getattr(app, 'state', None), 'retirement_http_barrier', None) is None:
        raise RuntimeError('account identity admission unavailable')
    if (not isinstance(message_created_at, datetime) or message_created_at.tzinfo is None
            or message_created_at.utcoffset() is None):
        raise ValueError('Raven message creation is unavailable')
    evidence = account_evidence(app, owner_user_id)
    if message_created_at < evidence.created_at:
        raise ValueError('Raven message predates the current account')
    return evidence.epoch
