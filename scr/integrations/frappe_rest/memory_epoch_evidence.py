"""Bind existing Raven message time to the current account before state access."""
from datetime import datetime
from scr.integrations.frappe_rest.composition import raven_integration_for
from scr.integrations.frappe_rest.job_identity_epoch import job_account_evidence


def message_account_epoch(app, *, owner_user_id, message_created_at):
    if getattr(app.state, 'retirement_http_barrier', None) is None:
        return None
    if (not isinstance(message_created_at, datetime) or message_created_at.tzinfo is None
            or message_created_at.utcoffset() is None):
        raise ValueError('Raven message creation is unavailable')
    integration = raven_integration_for(app)
    evidence = job_account_evidence(integration.admission_identity_client(), owner_user_id)
    if message_created_at < evidence.created_at:
        raise ValueError('Raven message predates the current account')
    return evidence.epoch
