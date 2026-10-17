"""Metadata-only hooks and automation guard; no scripts or controller invocation."""
import hashlib
import json
import re

DOCTYPES = ('App Source', 'App Release', 'Release Group', 'Deploy Candidate', 'Deploy Candidate Build', 'Agent Job')
QUERIES = (
    ('Workflow', 'document_type', {'is_active': 1}),
    ('Assignment Rule', 'document_type', {'disabled': 0}),
    ('Milestone Tracker', 'document_type', {'disabled': 0}),
    ('User Type', 'apply_user_permission_on', {'is_standard': 0}),
    ('Notification', 'document_type', {'enabled': 1}),
    ('Webhook', 'webhook_doctype', {'enabled': 1}),
    ('Server Script', 'reference_doctype', {'disabled': 0, 'script_type': 'DocType Event'}),
)
IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_.]{0,254}\Z')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def collect(frappe, require):
    selected = {}
    for key in ('doc_events', 'override_doctype_class', 'extend_doctype_class'):
        hooks = frappe.get_hooks(key, {})
        require(isinstance(hooks, dict) and len(hooks) <= 2048, 'hook_shape')
        selected[key] = {}
        for doctype in DOCTYPES + (('*',) if key == 'doc_events' else ()):
            value = hooks.get(doctype, {} if key == 'doc_events' else [])
            if key == 'doc_events':
                require(isinstance(value, dict) and len(value) <= 32, 'hook_events')
                value = dict(value)
                for event, handlers in value.items():
                    require(isinstance(event, str) and IDENTIFIER.fullmatch(event), 'hook_event')
                    handlers = [handlers] if isinstance(handlers, str) else handlers
                    require(isinstance(handlers, (list, tuple)) and len(handlers) <= 16, 'hook_handlers')
                    require(all(isinstance(h, str) and IDENTIFIER.fullmatch(h) for h in handlers), 'hook_handler')
                    value[event] = list(handlers)
            else:
                value = [value] if isinstance(value, str) else value
                require(isinstance(value, (list, tuple)) and len(value) <= 16, 'hook_classes')
                require(all(isinstance(h, str) and IDENTIFIER.fullmatch(h) for h in value), 'hook_class')
                value = list(value)
            selected[key][doctype] = value
    counts = {}
    for doctype, field, filters in QUERIES:
        rows = frappe.get_all(doctype, filters={**filters, field: ['in', list(DOCTYPES)]},
                              fields=['name', field], limit_page_length=21, order_by='name')
        require(isinstance(rows, list) and len(rows) <= 20, 'automation_overflow')
        require(all(isinstance(r, dict) and set(r) == {'name', field} and
                    isinstance(r['name'], str) and len(r['name']) <= 140 and
                    r[field] in DOCTYPES for r in rows), 'automation_shape')
        counts[doctype] = len(rows)
    return {'hooks': selected, 'hooks_sha256': digest(selected), 'automation_counts': counts,
            'zero_automations': not any(counts.values())}


def verify(frappe, require, expected):
    value = collect(frappe, require)
    require(value['zero_automations'] and value['hooks_sha256'] == expected, 'automation_or_hooks_changed')
    return value
