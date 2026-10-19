"""Single explicit session provisioning entry."""
import frappe

from . import config
from .provisioning import ensure_assistant


@frappe.whitelist(methods=['POST'])
def open_assistant():
    config.reject_client_claims()
    return ensure_assistant()
