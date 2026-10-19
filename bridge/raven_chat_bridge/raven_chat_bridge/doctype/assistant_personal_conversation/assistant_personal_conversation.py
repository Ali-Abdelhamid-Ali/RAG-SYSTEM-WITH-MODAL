"""Private native ledger: no generic reads/writes or identity retargeting."""
from raven_chat_bridge.doctype_guard import AssistantDocument,permission
import frappe
from raven_chat_bridge import personal_ownership as ownership,personal_conversations as conversations


class AssistantPersonalConversation(AssistantDocument):
    def has_permission(self,permtype='read',*,debug=False,user=None):
        permission(self,permtype,user)
        return super().has_permission(permtype,debug=debug,user=user)

    def validate(self):
        super().validate()
        before=self.get_doc_before_save()
        if before:
            for key in ['conversation_id', 'site', 'native_owner', 'ownership_id', 'ownership_version', 'conversation_version', 'parent_channel_id', 'root_message_id', 'channel_id', 'creation_key']:
                if self.get(key)!=before.get(key):
                    raise frappe.PermissionError('Personal binding is immutable')
            if before.state in ('active','revoked') and self.state=='pending':
                raise frappe.PermissionError('Personal binding cannot be reopened')
        if self.state=='active':
            binding=frappe.get_doc(ownership.OWNERSHIP,self.ownership_id,for_update=True)
            conversations.validate(self,binding)
