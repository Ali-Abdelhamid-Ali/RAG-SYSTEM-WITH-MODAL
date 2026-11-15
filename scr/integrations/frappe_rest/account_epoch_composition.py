"""Compose current account evidence from the existing Frappe identity client."""
from dataclasses import dataclass
from scr.integrations.frappe_rest.composition import raven_integration_for
from scr.integrations.frappe_rest.job_identity_epoch import job_account_evidence


@dataclass(frozen=True, slots=True)
class FrappeAccountEpochEvidence:
    app: object

    def account_evidence(self, owner_user_id):
        client = raven_integration_for(self.app).admission_identity_client()
        return job_account_evidence(client, owner_user_id)


def configure_account_epoch_evidence(app):
    app.state.account_epoch_evidence = FrappeAccountEpochEvidence(app)
