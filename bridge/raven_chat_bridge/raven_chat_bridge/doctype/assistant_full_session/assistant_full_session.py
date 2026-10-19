"""Private Full auth metadata; no generic reads or authority retargeting."""
import frappe
from raven_chat_bridge.doctype_guard import AssistantDocument


class AssistantFullSession(AssistantDocument):
    def validate(self):
        super().validate()
        before = self.get_doc_before_save()
        if before:
            for key in ['site', 'native_owner', 'owner_digest', 'owner_json', 'sid_digest', 'family_id', 'session_epoch', 'issued_at_ms', 'expires_at_ms']:
                if self.get(key) != before.get(key):
                    raise frappe.PermissionError('Full auth binding immutable')
            if before.state in ['revoked', 'expired'] and self.state != before.state:
                raise frappe.PermissionError('Full auth fence irreversible')
        from raven_chat_bridge.v21_models import Owner
        from raven_chat_bridge.full_sessions import owner_digest
        owner = Owner.model_validate_json(self.owner_json)
        if owner.site != self.site or owner_digest(owner) != self.owner_digest or self.session_epoch < 1 or self.expires_at_ms <= self.issued_at_ms or self.expires_at_ms - self.issued_at_ms > 900000:
            raise frappe.PermissionError('Full session binding invalid')
