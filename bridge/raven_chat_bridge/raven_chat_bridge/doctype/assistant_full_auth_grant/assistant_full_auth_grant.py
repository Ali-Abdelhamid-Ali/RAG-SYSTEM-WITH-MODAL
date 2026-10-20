"""Private Full auth metadata; no generic reads or authority retargeting."""
import frappe
from raven_chat_bridge.doctype_guard import AssistantDocument


class AssistantFullAuthGrant(AssistantDocument):
    def validate(self):
        super().validate()
        before = self.get_doc_before_save()
        if before:
            for key in ['site', 'transaction_id', 'family_id', 'session_epoch', 'code_digest', 'authority_digest', 'authority_json', 'issued_at_ms', 'expires_at_ms']:
                if self.get(key) != before.get(key):
                    raise frappe.PermissionError('Full auth binding immutable')
            if before.state in ['refused', 'revoked', 'expired'] and self.state != before.state:
                raise frappe.PermissionError('Full auth fence irreversible')
        from raven_chat_bridge.v21_models import BrowserAuthAuthority
        from raven_chat_bridge.v21_rules import wire_digest
        value = BrowserAuthAuthority.model_validate_json(self.authority_json)
        if (value.owner.site, value.transaction_id, value.family_id, value.session_epoch, value.code_digest, value.issued_at_ms, value.expires_at_ms, wire_digest(value)) != (self.site, self.transaction_id, self.family_id, self.session_epoch, self.code_digest, self.issued_at_ms, self.expires_at_ms, self.authority_digest):
            raise frappe.PermissionError('Full grant binding invalid')
