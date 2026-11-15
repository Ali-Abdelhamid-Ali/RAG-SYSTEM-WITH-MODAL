"""Resolve an uncached Frappe account epoch for a newly accepted job."""
from dataclasses import dataclass
from datetime import datetime
from scr.integrations.frappe_rest.identity import user_account_created
from scr.integrations.frappe_rest.parsing import frappe_bool, frappe_datetime
from scr.shared.account_identity_epoch import identity_epoch_digest


@dataclass(frozen=True, slots=True)
class AccountEpochEvidence:
    epoch: str
    created_at: datetime

    def __post_init__(self):
        if not isinstance(self.created_at, datetime) or self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("account creation time is invalid")


def job_account_evidence(client, owner_user_id: str) -> AccountEpochEvidence:
    """Read enabled exact User; preserve raw creation for digest, parse for ordering."""
    document = client.get_user(owner_user_id)
    if not isinstance(document, dict) or document.get("name") != owner_user_id:
        raise ValueError("job account identity is unavailable")
    created = user_account_created(document.get("creation"))
    if not frappe_bool(document.get("enabled")) or created is None:
        raise ValueError("job account epoch is unavailable")
    return AccountEpochEvidence(
        epoch=identity_epoch_digest(owner_user_id=owner_user_id, created=created),
        created_at=frappe_datetime(created, client.settings.zone),
    )


def job_identity_epoch(client, owner_user_id: str) -> str:
    """Convenience adapter for a caller that needs the current digest only."""
    return job_account_evidence(client, owner_user_id).epoch


def compose_job_account_resolver(integration):
    """Use REST identity evidence independently of optional memory features."""
    if integration.mode != "rest":
        return None
    from functools import partial
    return partial(job_account_evidence, integration.admission_identity_client())
