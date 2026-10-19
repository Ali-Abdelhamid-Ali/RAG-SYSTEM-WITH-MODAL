"""Private native ledger: no generic reads/writes or identity retargeting."""
from raven_chat_bridge.doctype_guard import AssistantDocument,permission
import frappe
from raven_chat_bridge import personal_ownership as ownership


class AssistantPersonalOwnership(AssistantDocument):
    def has_permission(self,permtype='read',*,debug=False,user=None):
        permission(self,permtype,user)
        return super().has_permission(permtype,debug=debug,user=user)

    def validate(self):
        super().validate()
        before=self.get_doc_before_save()
        if before:
            for key in ['assistant_id', 'site', 'native_owner', 'student_raven_user', 'bot_id', 'bot_raven_user', 'ownership_version', 'owner_pseudonym']:
                if self.get(key)!=before.get(key):
                    raise frappe.PermissionError('Personal binding is immutable')
            if before.state in ('active','revoked') and self.state=='pending':
                raise frappe.PermissionError('Personal binding cannot be reopened')
        if before and before.parent_channel_id and self.parent_channel_id!=before.parent_channel_id:
            raise frappe.PermissionError('Personal parent is immutable')
        if self.state=='active':
            ownership.checked(self,self.native_owner,self.student_raven_user)
