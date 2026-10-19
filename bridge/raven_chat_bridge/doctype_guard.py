"""All generic reads/writes are refused, including DocShare and exports."""
import frappe
from frappe.model.document import Document

from .storage import TRUSTED


from .private_doctypes import PRIVATE_DOCTYPES, is_private_doctype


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
