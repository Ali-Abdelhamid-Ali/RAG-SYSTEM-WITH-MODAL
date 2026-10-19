"""Single explicit session provisioning entry."""
import frappe

from . import config,personal_entry
from .provisioning import ensure_assistant


@frappe.whitelist(methods=['POST'])
def open_assistant():
    config.reject_client_claims()
    if config.personal_configured():
        return personal_entry.open_assistant()
    return ensure_assistant()
