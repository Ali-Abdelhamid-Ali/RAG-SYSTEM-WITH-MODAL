"""Operator-only, read-only runtime evidence for the A0 linkage verifier.

No native provisioning, arbitrary method execution, credentials or message text.
The installed Raven version and resolved hooks are evidence, never client claims.
"""
import importlib
import json
import os

import frappe

from . import config, provisioning


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _bot_inventory(name, label):
    fields = ['name', 'bot_name']
    if frappe.get_meta('Raven Bot').has_field('student_user'):
        fields.append('student_user')
    rows = frappe.get_all('Raven Bot', fields=fields, limit_page_length=1001)
    if len(rows) > 1000:
        raise frappe.PermissionError('Assistant linkage inventory unavailable')
    return sorted(row['name'] for row in rows if row['name'] == name or row.get('bot_name') == label or row.get('student_user'))


@frappe.whitelist(methods=['GET', 'POST'])
def linkage_status(bot_name=None):
    user = frappe.session.user
    if user != 'Administrator' and 'System Manager' not in frappe.get_roles(user):
        raise frappe.PermissionError('Assistant linkage is not authorized')
    name = frappe.conf.get('assistant_service_bot')
    bot = None
    if name:
        try:
            bot = provisioning.service_bot()
        except frappe.PermissionError:
            pass
    label = getattr(bot, 'bot_name', None) or name
    if bot_name is not None and bot_name not in (name, label):
        raise frappe.PermissionError('Assistant linkage is not authorized')
    flags = {key: config.enabled(key) for key in ('assistant_generation_enabled', 'assistant_view_enabled',
        'assistant_library_push_enabled', 'assistant_policy_lock_coverage')}
    hooks = {key: frappe.get_hooks(key, {}) or {} for key in ('override_whitelisted_methods', 'override_doctype_class', 'extend_doctype_class')}
    hooks['after_request'] = frappe.get_hooks('after_request', []) or []
    events = frappe.get_hooks('doc_events', {}) or {}
    required = [('Raven Message', 'before_insert', 'validate_message'), ('Raven Message', 'before_save', 'validate_message'),
                ('Raven Bot', 'before_save', 'validate_bot'), ('Raven Channel', 'validate', 'validate_private_assistant_channel')]
    guarded = all('raven_chat_bridge.raven_message_guard.' + target in set(_strings(events.get(doctype, {}).get(event)))
                  for doctype, event, target in required)
    try:
        version = getattr(importlib.import_module('raven'), '__version__', None)
    except ImportError:
        version = None  # Unknown installed version must fail the strict verifier.
    channels = frappe.get_all('Raven Channel', filters={'is_direct_message': 1, 'dm_user_2': bot.raven_user}, fields=['name'], limit_page_length=101) if bot else []
    reverse = frappe.get_all('Raven Channel', filters={'is_direct_message': 1, 'dm_user_1': bot.raven_user}, fields=['name'], limit_page_length=101) if bot else []
    blocked = bool(bot and not getattr(bot, 'bot_functions', None) and guarded)
    payload = {'schema_version': 1, 'profile': frappe.conf.get('assistant_profile'), 'raven_version': version,
        'service_bot': name, 'service_bot_names': _bot_inventory(name, label), 'bot_ready': bot is not None,
        'native_ai_dispatch_disabled': blocked, 'native_dispatch_blocked': blocked,
        'private_dm_count': len({r['name'] for r in channels + reverse}),
        'count_truncated': len(channels) > 100 or len(reverse) > 100, 'flags': flags,
        'control_queue': config.queue(), 'files_queue': config.queue(files=True), 'effective_hooks': hooks,
        # These capabilities were removed from the installed A0 implementation;
        # there is no configuration switch that restores a legacy execution path.
        'vault_mode': config.profile(), 'reference_card_format': 'assistant-reference-v1',
        'public_entry_enabled': False, 'fallback_enabled': False, 'stream_enabled': False,
        'shared_cache_enabled': False, 'facade_enabled': False,
        'tracing_enabled': any(os.environ.get(key, '').lower() not in ('', '0', 'false', 'off')
            for key in ('LANGCHAIN_TRACING', 'LANGCHAIN_TRACING_V2', 'LANGSMITH_TRACING'))}
    response_type = importlib.import_module('werkzeug.wrappers').Response
    return response_type(json.dumps({'message': payload}).encode('utf-8'), content_type='application/json',
                         headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache', 'X-Content-Type-Options': 'nosniff'})
