"""All generic reads/writes are refused, including DocShare and exports."""
import frappe
from frappe.model.document import Document

from .storage import TRUSTED


# Exact Bridge-owned private ledgers. C3B consumes this additive interface.
PRIVATE_DOCTYPES = frozenset({
    'Assistant Outbox', 'Assistant Inbox Receipt', 'Assistant Policy Lock',
    'Assistant Answer Vault', 'Assistant Tombstone', 'Assistant Personal Ownership',
    'Assistant Personal Conversation', 'Assistant Full Session', 'Assistant Full Auth Grant',
    'Assistant Full Auth Event',
})


def is_private_doctype(doctype):
    return type(doctype) is str and doctype in PRIVATE_DOCTYPES


def permission(doc=None, ptype=None, user=None, **kwargs):  # noqa: ARG001 - native hook signature
    if not TRUSTED.get():
        raise frappe.PermissionError('Assistant records require the session viewer')
    return True


def query_conditions(user=None):  # noqa: ARG001 - native hook signature
    return '1=0'


class AssistantDocument(Document):
    def validate(self):
        permission()

    def on_trash(self):
        permission()
