"""Native current-user course tree and server-owned single-course selection."""
import frappe

from . import config, events, lms_access, policy, storage
from . import library_selection as general
from . import ui_actions as status


def session_owner(channel_id):
    user = frappe.session.user
    events.require_channel(user, channel_id)
    return user


@frappe.whitelist(methods=['POST'])
def library_tree(channel_id):
    config.reject_client_claims()
    storage.begin_fresh()
    user = session_owner(channel_id)
    courses = frappe.conf.get('assistant_pilot_courses', [])
    if not isinstance(courses, list) or len(courses) > 8:
        policy.deny()
    result = []
    for course in courses:
        if config.enabled('assistant_general_answer_enabled'):
            with policy.gate():
                try:
                    general.course_resources(user, course)
                except frappe.PermissionError:
                    continue
            result.append({'course_id': course, 'lesson_ids': []})
            continue
        lessons = frappe.get_all('Course Lesson', filters={'course': course}, fields=['name'], limit_page_length=101)
        if not 0 < len(lessons) <= 100:
            continue
        allowed = lms_access.allowed_lms_lessons(user, course, sorted(row['name'] for row in lessons))
        if allowed:
            result.append({'course_id': course, 'lesson_ids': allowed})
    name = frappe.db.get_value('User', user, 'full_name') or 'الطالب'
    return {'courses': result, 'channel_id': channel_id, 'display_label': 'مساعد ' + name,
            'statuses': status.snapshot(user, channel_id)}


@frappe.whitelist(methods=['POST'])
def save_library_selection(channel_id, course_id):
    config.reject_client_claims()
    storage.begin_fresh()
    user = session_owner(channel_id)
    config.allowed_course(course_id)
    policy.mutation(None)
    with policy.gate():
        if config.enabled('assistant_general_answer_enabled'):
            general.course_resources(user, course_id)
        else:
            policy.resources(user, course_id)
        with storage.trusted():
            frappe.db.set_value('Raven Channel', channel_id, 'assistant_course', course_id)
    return {'channel_id': channel_id, 'course_id': course_id}
