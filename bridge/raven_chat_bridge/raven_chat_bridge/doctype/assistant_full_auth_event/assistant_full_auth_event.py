"""Private Full auth metadata; no generic reads or authority retargeting."""
import frappe
from raven_chat_bridge.doctype_guard import AssistantDocument


class AssistantFullAuthEvent(AssistantDocument):
    def validate(self):
        super().validate()
        before = self.get_doc_before_save()
        if before:
            for key in ['site', 'family_id', 'owner_json', 'event_id', 'event_digest', 'event_json', 'expires_at_ms']:
                if self.get(key) != before.get(key):
                    raise frappe.PermissionError('Full auth binding immutable')
            if before.state in ['acked', 'refused', 'cancelled', 'dead-letter'] and self.state != before.state:
                raise frappe.PermissionError('Full auth fence irreversible')
        from raven_chat_bridge.v21_models import ControlEvent, Owner
        from raven_chat_bridge.v21_rules import wire_digest, event_key
        value = ControlEvent.model_validate_json(self.event_json)
        owner = Owner.model_validate_json(self.owner_json)
        if value.payload.domain not in {'browser.bootstrap', 'browser.renew', 'session.revoke'} or value.payload.owner != owner or owner.site != self.site or (value.event_id, wire_digest(value), value.idempotency_key, value.payload.family_id) != (self.event_id, self.event_digest, event_key(value.payload), self.family_id):
            raise frappe.PermissionError('Full event binding invalid')
        if not 0 <= self.attempts <= 3 or self.fence < 0:
            raise frappe.PermissionError('Full event limit invalid')
