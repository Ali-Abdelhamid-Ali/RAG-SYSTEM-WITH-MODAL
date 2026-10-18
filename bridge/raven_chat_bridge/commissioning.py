"""Read-only linkage probe consumed by WP9. Never provisions or exposes secrets.

WP9 must configure ONE Raven Bot with is_ai_bot=0 (no agent/provider dispatch,
no bot_functions), one private native DM per student; disable legacy entry,
OpenAI fallback, streaming and SDK tracing. No per-student Raven Bot is created.
"""
import frappe

from . import config, provisioning


@frappe.whitelist(methods=['POST'])
def linkage_status():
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
    flags = {key: config.enabled(key) for key in ('assistant_generation_enabled', 'assistant_view_enabled',
        'assistant_library_push_enabled', 'assistant_policy_lock_coverage')}
    channels = frappe.get_all('Raven Channel', filters={'is_direct_message': 1, 'dm_user_2': bot.raven_user}, fields=['name'], limit_page_length=101) if bot else []
    reverse = frappe.get_all('Raven Channel', filters={'is_direct_message': 1, 'dm_user_1': bot.raven_user}, fields=['name'], limit_page_length=101) if bot else []
    return {'profile': frappe.conf.get('assistant_profile'), 'service_bot': name, 'bot_ready': bot is not None,
            'native_ai_dispatch_disabled': bool(bot), 'private_dm_count': len({r['name'] for r in channels + reverse}),
            'count_truncated': len(channels) > 100 or len(reverse) > 100, 'flags': flags,
            'control_queue': config.queue(), 'files_queue': config.queue(files=True)}
