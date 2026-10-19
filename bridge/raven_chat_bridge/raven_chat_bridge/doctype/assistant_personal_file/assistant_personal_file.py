"""Private immutable logical File origin, never a URL ownership assertion."""
import frappe
from raven_chat_bridge.doctype_guard import AssistantDocument
from raven_chat_bridge import personal_subjects as subjects


class AssistantPersonalFile(AssistantDocument):
    def validate(self):
        super().validate()
        before=self.get_doc_before_save()
        if before and any(self.get(field.fieldname)!=before.get(field.fieldname) for field in self.meta.fields):
            raise frappe.PermissionError('Personal File provenance is immutable')
        subjects.no_shares([(self.doctype,self.name),('File',self.native_file)])
