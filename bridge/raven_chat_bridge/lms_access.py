"""Fresh student lesson authorization, separate from service-principal indexing."""
from contextlib import contextmanager

import frappe

from . import lms_policy, pilot_scope, provisioning
from .lms_read import _is_name, _Tree

CONTRACT_VERSION = 'lms-access-v1'
_REQUIRED = 'raven_chat_bridge_lms_access_required'
MAX_LESSONS = 100
MAX_COURSES = 8


def access_required():
    value = pilot_scope.config_bool(_REQUIRED, True)
    if not value and pilot_scope.config_bool('raven_chat_bridge_enabled'):
        _deny()
    return value


def require_access_contract(value):
    if (access_required() or value is not None) and value != CONTRACT_VERSION:
        _deny()


def _deny():
    raise frappe.PermissionError('Raven LMS lesson access is not authorized')


def _checked_names(course, lessons):
    if not _is_name(course) or not isinstance(lessons, list) or not 1 <= len(lessons) <= MAX_LESSONS:
        _deny()
    if any(not _is_name(lesson) for lesson in lessons) or len(set(lessons)) != len(lessons):
        _deny()
    return sorted(lessons)


@contextmanager
def _student_context(owner):
    # Frappe's local/session are request-local proxies. Do not set_user(): it clears
    # request caches and roles; native LMS helpers only require session.user.
    original = frappe.session.user
    try:
        frappe.session.user = owner
        yield
    finally:
        frappe.session.user = original


def _eligible_student(owner):
    if not isinstance(owner, str) or not owner or owner in {'Guest', 'Administrator'}:
        _deny()
    if owner == frappe.conf.get('raven_chat_bridge_lms_sync_principal'):
        _deny()
    pilot_scope.require_identity(owner)
    provisioning.require_student_eligibility(owner)


def allowed_lms_lessons(owner, course, lessons):
    """Metadata-only native checks; errors deny without cached/course fallback."""
    requested = _checked_names(course, lessons)
    _eligible_student(owner)
    if not pilot_scope.course_allowed(course):
        _deny()
    try:
        from lms.lms.permissions import get_lesson_gate  # noqa: PLC0415 - native bench integration
        from lms.lms.utils import get_membership  # noqa: PLC0415 - native bench integration

        with _student_context(owner):
            if not lms_policy.visible('LMS Course', course):
                return []
            # Enrollment is required even if native previews/authors could read it.
            if not get_membership(course):
                return []
            courses = frappe.get_all('LMS Course', filters={'name': course}, fields=['name', 'published', 'upcoming'], limit=2)
            if len(courses) != 1 or courses[0].get('name') != course or courses[0].get('published') != 1 or courses[0].get('upcoming') not in (0, False, None):
                return []
            locked, _resume = get_lesson_gate(course)
            if not isinstance(locked, set) or any(not _is_name(name) for name in locked):
                _deny()
            rows = frappe.get_all('Course Lesson', filters={'name': ['in', requested], 'course': course},
                                  fields=['name', 'course', 'is_scorm_package'], limit=MAX_LESSONS + 1)
            if not isinstance(rows, list) or len(rows) > MAX_LESSONS:
                _deny()
            tree = _Tree()
            tree.prepare('lesson', rows)
            by_name = {}
            for row in rows:
                name = row.get('name')
                if name not in requested or name in by_name or row.get('course') != course:
                    _deny()
                by_name[name] = row
            allowed = []
            for name in requested:
                if name not in by_name or name in locked:
                    continue
                placed = tree.lesson_place(by_name[name])
                if (placed is not None and lms_policy.visible('Course Chapter', placed[0])
                        and lms_policy.visible('Course Lesson', name)):
                    allowed.append(name)
            return allowed
    except frappe.PermissionError:
        raise
    except Exception:  # noqa: BLE001 - native failure must deny
        _deny()




def require_delivery_access(owner, contract, source_lessons):
    """Revalidate every used LMS lesson immediately before a Raven reply write."""
    require_access_contract(contract)
    if not access_required() and source_lessons is None:
        return
    if not isinstance(source_lessons, list) or len(source_lessons) > MAX_COURSES:
        _deny()
    previous = None
    for group in source_lessons:
        if not isinstance(group, dict) or set(group) != {'course', 'lessons'}:
            _deny()
        course, lessons = group['course'], group['lessons']
        names = _checked_names(course, lessons)
        if names != lessons or (previous is not None and course <= previous):
            _deny()
        previous = course
        if allowed_lms_lessons(owner, course, names) != names:
            _deny()
