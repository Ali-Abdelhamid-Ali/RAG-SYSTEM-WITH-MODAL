"""Explicit course/question authorization; an empty tuple set is never a grant."""
import hashlib

import frappe

from . import config, events, lms_access, lms_policy, policy, storage
from .v2_models import GENERAL_TEMPLATE_DIGEST, GENERAL_TEMPLATE_VERSION

WARNING = 'إجابة عامة غير مستندة إلى مواد الجامعة'


def course_resources(owner, course):
    """Positive course checks also work for a genuinely empty native course.

    Native helper failures propagate as denial. No exception becomes evidence
    that a course has no resources. resources retains its strict default.
    """
    if not config.enabled('assistant_general_answer_enabled'):
        policy.deny()
    config.allowed_course(course)
    config.allowed_principal(owner)
    events.provisioning.require_student_eligibility(owner)
    # A deny-only course/parent policy is distinct from an empty catalog.
    # Check before any no-lessons return; helper failures remain denials.
    if not lms_policy.visible('LMS Course', course):
        policy.deny()
    # Same native course policy as lesson authorization, without weakening the
    # lesson helper's nonempty input contract.
    from lms.lms.permissions import get_lesson_gate  # noqa: PLC0415
    from lms.lms.utils import get_membership  # noqa: PLC0415

    with lms_access._student_context(owner):
        native = storage.row('LMS Course', course, lock=True)
        enrollment = frappe.db.get_value('LMS Enrollment', {'course': course, 'member': owner}, 'name',
                                        for_update=True, cache=False)
        if not native or native.get('published') != 1 or native.get('upcoming') or not enrollment or not get_membership(course):
            policy.deny()
        locked, _resume = get_lesson_gate(course)
        if not isinstance(locked, set):
            policy.deny()
    return policy.resources(owner, course, allow_empty=True)


def authorize(binding, owner, dependencies, *, course_id, reason=None):
    native, question = policy.source(binding, owner)
    channel = frappe.get_doc('Raven Channel', binding.channel_id)
    course = getattr(channel, 'assistant_course', None)
    if course_id != policy.opaque('course', course):
        policy.deny()
    current = course_resources(owner, course)
    if reason == 'course_no_resources' and current:
        policy.deny()
    if reason == 'search_no_evidence' and not current:
        policy.deny()
    if len(dependencies) != 1:
        policy.deny()
    dep = dependencies[0]
    if (dep.kind != 'question' or dep.resource is not None or dep.derived_from
            or dep.dependency_id != binding.source_id or dep.version != binding.source_revision
            or dep.digest != hashlib.sha256(events.text(native).encode()).hexdigest()):
        policy.deny()
    return question


def authorize_manifest(manifest, owner):
    if manifest.answer_mode == 'general':
        if (manifest.pins.template_version != GENERAL_TEMPLATE_VERSION
                or manifest.pins.template_digest != GENERAL_TEMPLATE_DIGEST):
            policy.deny()
        return authorize(manifest.binding, owner, manifest.dependencies, course_id=manifest.course_id,
                         reason=manifest.no_evidence_reason)
    return policy.authorize(manifest.binding, owner, manifest.dependencies)
