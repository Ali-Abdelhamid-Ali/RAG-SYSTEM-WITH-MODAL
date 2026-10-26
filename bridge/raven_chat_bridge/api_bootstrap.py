"""Read-only assistant discovery for the current student's native session."""
import importlib
import json

import frappe

from . import config, provisioning


def _in_pilot(user):
    try:
        config.allowed_principal(user)
    except frappe.PermissionError:
        return False
    courses = frappe.conf.get('assistant_pilot_courses', [])
    if not isinstance(courses, list):
        return False
    for course in courses:
        config.allowed_course(course)
        enrollments = frappe.get_all('LMS Enrollment', filters={'member': user, 'course': course},
                                    fields=['member', 'course'], limit_page_length=1)
        if any(row.get('member') == user and row.get('course') == course for row in enrollments):
            return True
    return False


@frappe.whitelist(methods=['POST'])
def get_assistant_bootstrap():
    """Return only public contract metadata; never provision a bot or channel."""
    try:
        user = frappe.session.user
        provisioning.require_student_eligibility(user)
        bot = frappe.conf.get('assistant_service_bot')
        payload = {
            'service_bot': bot if isinstance(bot, str) and bot else None,
            'enabled': {
                'generation': config.enabled('assistant_generation_enabled'),
                'general_answer': config.enabled('assistant_general_answer_enabled'),
                'view': config.enabled('assistant_view_enabled'),
                'wake': config.enabled('assistant_wake_enabled'),
            },
            'pilot': {'in_scope': _in_pilot(user)},
            'status_protocol': 'question-card-v1',
            'reference_card_fields': ['text', 'content'],
            'viewer_method': 'raven_chat_bridge.vault.view_answer',
            'contract_version': 'assistant-bootstrap-v1',
        }
        response_type = importlib.import_module('werkzeug.wrappers').Response
        return response_type(json.dumps({'message': payload}).encode('utf-8'), content_type='application/json',
                             headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache', 'X-Content-Type-Options': 'nosniff'})
    except Exception:  # noqa: BLE001 - one generic public denial, like the session viewer
        raise frappe.PermissionError('Assistant is not authorized') from None
