"""Single explicit session provisioning entry."""
import frappe

from . import config
from .provisioning import ensure_assistant, wake_intent


@frappe.whitelist(methods=['POST'])
def open_assistant():
    config.reject_client_claims()
    binding = ensure_assistant()
    wake_intent(frappe.session.user, binding['parent_channel_id'])
    return binding
