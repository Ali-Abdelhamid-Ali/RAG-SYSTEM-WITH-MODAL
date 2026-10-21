"""All generic reads/writes are refused, including DocShare and exports."""
import frappe
from frappe.model.document import Document

from .storage import TRUSTED


def permission(doc=None, ptype=None, user=None, **kwargs):  # noqa: ARG001 - native hook signature
    if not TRUSTED.get():
        raise frappe.PermissionError('Assistant records require the session viewer')
    return True


def query_conditions(user=None):  # noqa: ARG001 - native hook signature
    return '1=0'


class AssistantDocument(Document):
    def validate(self):
        permission()
        if getattr(self, 'record_kind', None) in ('card-creation', 'acceptance-cleanup', 'acceptance-delete', 'acceptance-cleaned') and not self.is_new():
            raise frappe.PermissionError('Assistant creation evidence is immutable')

    def on_trash(self):
        permission()
