"""Installation prerequisites; fail before bridge-owned schema mutations."""
import inspect
from importlib.metadata import version

import frappe

from . import pilot_scope

_REQUIRED_FIELDS = {
    'User': ('enabled', 'user_type'), 'Has Role': ('role',),
    'LMS Course Progress': ('course', 'member', 'status', 'lesson'),
    'Course Instructor': ('instructor',),
    'Raven User': ('user', 'type', 'bot', 'enabled'),
    'Raven Channel': ('channel_name', 'is_thread', 'is_direct_message', 'type'),
    'File': ('file_name', 'file_url', 'is_private', 'is_folder', 'attached_to_doctype', 'attached_to_name', 'attached_to_field'),
    'LMS Course': ('published', 'upcoming', 'enforce_lesson_completion', 'chapters'),
    'Course Chapter': ('course', 'is_scorm_package', 'lessons'),
    'Course Lesson': ('course', 'chapter', 'is_scorm_package', 'content', 'body'),
    'Chapter Reference': ('chapter',), 'Lesson Reference': ('lesson',),
    'LMS Enrollment': ('course', 'member', 'current_lesson', 'progress'),
    'Raven Bot': ('raven_user', 'model_provider', 'is_ai_bot'),
    'Raven Message': ('channel_id', 'is_bot_message', 'bot', 'text', 'message_batch_id'),
}


_REQUIRED_LINKS = {
    ('LMS Course', 'chapters'): ('Table', 'Chapter Reference'),
    ('Course Chapter', 'lessons'): ('Table', 'Lesson Reference'),
    ('Course Chapter', 'course'): ('Link', 'LMS Course'),
    ('Course Lesson', 'course'): ('Link', 'LMS Course'),
    ('Course Lesson', 'chapter'): ('Link', 'Course Chapter'),
    ('Chapter Reference', 'chapter'): ('Link', 'Course Chapter'),
    ('Lesson Reference', 'lesson'): ('Link', 'Course Lesson'),
}


def assert_native_compatibility(*, installing=False):
    """Validate actual installed APIs/schema, never upgrade dependencies or apps."""
    if (pilot_scope.config_bool('raven_chat_bridge_enabled')
            and not pilot_scope.config_bool('raven_chat_bridge_lms_access_required', True)):
        raise frappe.ValidationError('Active LMS assistant requires lesson authorization')
    # Validate the policy even while disabled; malformed config cannot be armed.
    pilot_scope.config_bool('raven_chat_bridge_lms_access_required', True)
    from lms.lms.permissions import get_lesson_gate  # noqa: PLC0415 - preflight only
    from lms.lms.utils import get_membership  # noqa: PLC0415 - preflight only
    from raven.api.raven_message import send_message_with_attachments  # noqa: PLC0415 - preflight only

    for distribution, major in [('frappe', '16'), ('lms', '2'), ('raven', '3')]:
        if version(distribution).split('.')[0] != major:
            raise frappe.ValidationError('Unsupported native application version')
    for doctype, fields in _REQUIRED_FIELDS.items():
        meta = frappe.get_meta(doctype)
        if not all(meta.has_field(field) for field in fields):
            raise frappe.ValidationError('Required native LMS/Raven schema is unavailable')
    for (doctype, field), (fieldtype, target) in _REQUIRED_LINKS.items():
        definition = frappe.get_meta(doctype).get_field(field)
        if not definition or definition.fieldtype != fieldtype or definition.options != target:
            raise frappe.ValidationError('Required native LMS references are incompatible')
    if list(inspect.signature(get_lesson_gate).parameters) != ['course']:
        raise frappe.ValidationError('Native LMS lesson gate is incompatible')
    if list(inspect.signature(get_membership).parameters) != ['course', 'member']:
        raise frappe.ValidationError('Native LMS membership is incompatible')
    expected = ['channel_id', 'content', 'files', 'client_id', 'is_reply', 'linked_message', 'send_silently', 'link_doctype', 'link_document']
    if list(inspect.signature(send_message_with_attachments).parameters) != expected:
        raise frappe.ValidationError('Native Raven message API is incompatible')
    if installing:
        switches = ('raven_chat_bridge_enabled', 'raven_chat_bridge_browser_auth_enabled',
                    'raven_chat_bridge_identity_retirement_enabled', 'raven_chat_bridge_patch_features')
        if any(pilot_scope.config_bool(key) for key in switches):
            raise frappe.ValidationError('Install bridge with runtime features disabled')
