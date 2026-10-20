"""Fresh primary native reads; optional attested policy locks; exact tuple gates."""
import base64
import hashlib
import hmac
from contextlib import contextmanager

import frappe

from . import commissioning as acceptance
from . import config, events, lms_access, lms_policy, storage
from .v2_models import AcademicTuple
from .v2_rules import canonical_json


def opaque(kind, native):
    ring = config.keyring('assistant_identity_keyring_file')
    key = base64.b64decode(ring['key_b64'], validate=True)
    if len(key) != 32:
        deny()
    return hmac.new(key, canonical_json([config.site(), kind, native]), hashlib.sha256).hexdigest()


def deny():
    raise frappe.PermissionError('Assistant is not authorized')


def policy_name(kind='site', scope=None):
    return storage.identity(config.site(), kind, scope or config.site())


def course_policy_name(course):
    return policy_name('course', storage.identity(course))


def provision_site_lock():
    scopes = [('site', storage.identity(config.site()), policy_name())]
    courses = frappe.conf.get('assistant_pilot_courses', [])
    if not isinstance(courses, list) or len(courses) > 8:
        deny()
    scopes.extend(('course', storage.identity(course), course_policy_name(course)) for course in courses)
    for kind, scope_id, name in scopes:
        if not frappe.db.exists(storage.POLICY, name):
            storage.insert(storage.POLICY, name, site=config.site(), scope_kind=kind, scope_id=scope_id,
                           policy_version='1', mutation_revision=1, changed_at=storage.utc(storage.now_ms()))


def mutation(doc, method=None):  # noqa: ARG001 - native hook signature
    """Before native writes, including enrollment/progress/role/placement/file."""
    # Installed rows survive kill switches. Missing rows cannot grant later.
    row = storage.row(storage.POLICY, policy_name(), lock=True)
    if not row:
        if config.authorization_mode() == 'policy_locks' and (config.dispatch_enabled() or config.enabled('assistant_view_enabled')):
            deny()
        return
    storage.update(storage.POLICY, row['name'], {'mutation_revision': row['mutation_revision'] + 1,
                   'changed_at': storage.utc(storage.now_ms())})
    acceptance.mutation(doc, method)
    if getattr(doc, 'doctype', None) == 'LMS Course':
        course_row = storage.row(storage.POLICY, course_policy_name(doc.name), lock=True)
        if course_row:
            before = doc.get_doc_before_save() if hasattr(doc, 'get_doc_before_save') else None
            changed = before is None or method == 'on_trash' or any(
                getattr(before, field, None) != getattr(doc, field, None) for field in ('published', 'upcoming'))
            if changed:
                storage.update(storage.POLICY, course_row['name'], {'mutation_revision': course_row['mutation_revision'] + 1,
                    'changed_at': storage.utc(storage.now_ms())})



@contextmanager
def gate():
    if not config.profile():
        deny()
    if config.authorization_mode() == 'fresh_reads':
        # Native RPC/pump/transport boundaries establish READ COMMITTED. Never
        # rollback here: the caller also owns atomic inbox/outbox/Vault writes.
        # Locking reads below bypass snapshots; no allow decision is cached.
        current = storage.row(storage.POLICY, policy_name())
        yield str(current['policy_version']) if current else '1'
        return
    if not config.enabled('assistant_policy_lock_coverage'):
        deny()
    rows = frappe.db.sql('SELECT * FROM `tabAssistant Policy Lock` WHERE name=%s LOCK IN SHARE MODE', (policy_name(),), as_dict=True)
    if len(rows) != 1:
        deny()
    yield str(rows[0]['policy_version'])


def source(binding, native_owner):
    if binding.site != config.site() or binding.owner_pseudonym != opaque('owner', native_owner):
        deny()
    events.require_channel(native_owner, binding.channel_id)
    row = storage.row('Raven Message', binding.source_id, lock=True)
    if not row or row['owner'] != native_owner or row['channel_id'] != binding.channel_id or row.get('is_bot_message') or events.revision(row) != binding.source_revision:
        deny()
    return row, events.text(row)


def _metadata(doctype, *, filters, fields, limit):
    if config.authorization_mode() == 'fresh_reads':
        # Database.get_values supports FOR UPDATE; DatabaseQuery/get_all does
        # not on the deployed Frappe version. Never silently drop the lock.
        return frappe.db.get_values(doctype, filters, fields, as_dict=True, limit=limit,
                                    for_update=True, cache=False)
    return frappe.get_all(doctype, filters=filters, fields=fields, limit_page_length=limit)


def resources(owner, native_course, *, allow_empty=False):
    """Bounded metadata only; no body/chunk read, private uploads or Cartesian list."""
    config.allowed_course(native_course)
    fresh = config.authorization_mode() == 'fresh_reads'
    course_policy = storage.row(storage.POLICY, course_policy_name(native_course))
    if not course_policy and not fresh:
        deny()
    publication_revision = course_policy['mutation_revision'] if course_policy else 1
    # Publication and enrollment are native current reads, even if no raw-write
    # policy-lock coverage can be attested. Keep locks until the local operation
    # commits; never hold them over HTTP or inference.
    if fresh:
        if not storage.row('LMS Course', native_course, lock=True):
            if owner is None:
                return []  # A positively deleted course withdraws its catalog.
            deny()
        if owner is not None and not frappe.db.get_value('LMS Enrollment', {'course': native_course, 'member': owner},
                                                       'name', for_update=True, cache=False):
            deny()
    if owner is not None:
        config.allowed_principal(owner)
    else:
        principal = frappe.conf.get('raven_chat_bridge_lms_sync_principal')
        if not principal or frappe.db.get_value('User', principal, 'enabled') != 1:
            deny()
        roles = frappe.db.get_all('Has Role', filters={'parent': principal, 'role': ['in', ['Instructor', 'System Manager']]}, pluck='role', limit_page_length=2)
        if not roles:
            deny()
    if not lms_policy.visible('LMS Course', native_course):
        return []
    semesters = frappe.conf.get('assistant_course_semesters', {})
    semester = semesters.get(native_course) if isinstance(semesters, dict) else None
    if not isinstance(semester, str) or not semester:
        deny()
    lessons = _metadata('Course Lesson', filters={'course': native_course}, fields=['name'], limit=101)
    if not lessons or len(lessons) > 100:
        if (owner is None or allow_empty) and not lessons:
            return []
        deny()
    names = sorted(row['name'] for row in lessons)
    if owner is not None:
        allowed = lms_access.allowed_lms_lessons(owner, native_course, names)
    else:
        course = frappe.db.get_value('LMS Course', native_course, ['published', 'upcoming'], as_dict=True)
        if not course or course['published'] != 1 or course.get('upcoming'):
            return []
        allowed = names
    result, incomplete = [], False
    for lesson in allowed:
        if not lms_policy.visible('Course Lesson', lesson):
            continue
        refs = _metadata('Lesson Reference', filters={'lesson': lesson, 'parenttype': 'Course Chapter'}, fields=['name', 'parent', 'idx'], limit=3)
        if len(refs) != 1:
            incomplete = True
            continue
        if not lms_policy.visible('Course Chapter', refs[0]['parent']):
            continue
        chapters = _metadata('Chapter Reference', filters={'chapter': refs[0]['parent'], 'parent': native_course, 'parenttype': 'LMS Course'}, fields=['name', 'idx'], limit=3)
        if len(chapters) != 1:
            incomplete = True
            continue
        files = _metadata('File', filters={'attached_to_doctype': 'Course Lesson', 'attached_to_name': lesson},
                          fields=['name', 'modified', 'file_url', 'file_name', 'attached_to_field'], limit=101)
        if len(files) > 100:
            deny()
        for file in files:
            if not isinstance(file.get('file_url'), str) or not file['file_url'].lower().endswith('.pdf') or file.get('attached_to_field') not in ('content', 'body'):
                continue
            stamp = storage.microseconds(file['modified'])
            resource = AcademicTuple(site=config.site(), resource_id=opaque('file', [file['name'], stamp, refs[0]['name'], refs[0]['idx'], chapters[0]['name'], chapters[0]['idx'], semester, publication_revision]), resource_version=max(1, stamp),
                course_id=opaque('course', native_course), lesson_id=opaque('lesson', lesson),
                placement_id=opaque('placement', [refs[0]['name'], refs[0]['idx'], chapters[0]['name'], chapters[0]['idx']]),
                semester_id=opaque('semester', semester))
            result.append((resource, file['name'], lesson))
            if len(result) > 100:
                deny()
    if not result and owner is not None and (not allow_empty or incomplete or set(allowed) != set(names)):
        deny()
    return result


def authorize(binding, owner, dependencies, *, course=None):
    """Validate complete dependency set, question and current full tuple values."""
    native, question = source(binding, owner)
    channel = frappe.get_doc('Raven Channel', binding.channel_id)
    native_course = getattr(channel, 'assistant_course', None)
    if course is not None and course != native_course:
        deny()
    current = {canonical_json(t.model_dump(mode='json')) for t, _, _ in resources(owner, native_course)}
    seen, questions = set(), 0
    for dependency in dependencies:
        if dependency.dependency_id in seen or dependency.kind not in ('question', 'chunk', 'neighbor') or dependency.derived_from:
            deny()
        seen.add(dependency.dependency_id)
        if dependency.kind == 'question':
            questions += 1
            if dependency.dependency_id != binding.source_id or dependency.version != binding.source_revision or dependency.digest != hashlib.sha256(events.text(native).encode()).hexdigest() or dependency.resource is not None:
                deny()
        elif dependency.resource is None or canonical_json(dependency.resource.model_dump(mode='json')) not in current:
            deny()
        if dependency.resource is not None:
            tombstones = frappe.get_all(storage.TOMBSTONE, filters={'site': config.site(), 'scope_id': dependency.resource.resource_id}, fields=['name'], limit_page_length=1)
            if tombstones:
                deny()
    if not dependencies or questions > 1:
        deny()
    return question
