"""Compose current account evidence from the existing Frappe identity client."""
from dataclasses import dataclass
from typing import Callable
from scr.integrations.frappe_rest.job_identity_epoch import job_account_evidence


@dataclass(frozen=True, slots=True)
class FrappeAccountEpochEvidence:
    app: object
    integration_for: Callable

    def account_evidence(self, owner_user_id):
        client = self.integration_for(self.app).admission_identity_client()
        return job_account_evidence(client, owner_user_id)


def configure_account_epoch_evidence(app, *, integration_for):
    app.state.account_epoch_evidence = FrappeAccountEpochEvidence(app, integration_for)
