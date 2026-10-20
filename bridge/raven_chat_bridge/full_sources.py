"""Bounded native LMS observations, not LMS grants or checkpoint certificates.

No request cache, impersonation, RPC, paid call or global writer-fence claim.
C4b must establish primary/range semantics before issuing business authority.
"""
import json
import re
import time
from dataclasses import dataclass, field

import frappe
from eye_college.demo.isolation import is_demo
from lms.lms.permissions import can_access_lesson, get_lesson_gate
from lms.lms.utils import get_membership

from . import config, full_sessions, policy, storage
from . import v21_models as models, v21_rules as rules

SOURCE = 'Assistant Full Source'
MAX_CHAPTERS = 128
MAX_LESSONS = 500
MAX_EDUCATION_LINKS = 64
KINDS = frozenset({'course', 'chapter', 'lesson', 'file', 'text', 'pdf'})
NATIVE_FIELDS = {
    'LMS Course': {'name', 'title', 'published', 'upcoming', 'enforce_lesson_completion', 'modified'},
    'Course Chapter': {'name', 'title', 'course', 'is_scorm_package', 'modified'},
    'Course Lesson': {'name', 'title', 'course', 'chapter', 'is_scorm_package', 'modified'},
    'Chapter Reference': {'name', 'parent', 'parenttype', 'parentfield', 'chapter', 'idx'},
    'Lesson Reference': {'name', 'parent', 'parenttype', 'parentfield', 'lesson', 'idx'},
    'Course': {'name', 'course_name', 'lms_course', 'modified'},
    'LMS Enrollment': {'name', 'course', 'member'},
    'LMS Course Progress': {'name', 'course', 'member', 'lesson', 'status'},
    SOURCE: {'name', 'site', 'alias', 'kind', 'native_name', 'parent_alias', 'native_course',
             'native_lesson', 'resource_json', 'taxonomy_json', 'pending_json', 'source_digest',
             'resource_version', 'catalog_generation', 'indexed_version', 'state', 'withdrawal_ack'},
}


class SourceDenied(frappe.PermissionError):
    def __init__(self, code='ambiguous'):
        if code not in {'missing', 'unpublished', 'cross-course', 'ambiguous', 'placement-changed', 'not-authorized', 'overflow', 'source-changed'}:
            code = 'ambiguous'
        self.code = code
        super().__init__('Full academic source unavailable')


def need(value, code='ambiguous'):
    if not value:
        raise SourceDenied(code)


def enabled():
    need(config.full_sources_enabled(), 'not-authorized')


def native_name(value):
    need(type(value) is str and 1 <= len(value) <= 140 and value == value.strip())
    need(not any(ord(c) < 32 or 127 <= ord(c) <= 159 or c in '\u00ad\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2066\u2067\u2068\u2069\ufeff' for c in value))
    return value


def alias(kind, name, parent_alias=''):
    need(kind in KINDS)
    native_name(name)
    need(parent_alias == '' or (type(parent_alias) is str and re.fullmatch('[0-9a-f]{64}', parent_alias)))
    # Full Unicode is authenticated verbatim, without truncation, case-fold or NFC.
    return policy.opaque('full-source-alias-v1', rules.canonical_json([kind, parent_alias, name]).decode('utf-8'))


def rows(doctype, filters, fields, cap):
    need(doctype in NATIVE_FIELDS and type(cap) is int and 1 <= cap <= MAX_LESSONS)
    need(set(fields) <= NATIVE_FIELDS[doctype] and len(fields) == len(set(fields)))
    found = frappe.db.get_values(doctype, filters=filters, fieldname=fields, as_dict=True,
        for_update=True, cache=False, limit=cap + 1, order_by=None)
    need(type(found) is list and len(found) <= cap, 'overflow')
    return [dict(row) for row in found]


def one(doctype, filters, fields, *, optional=False):
    found = rows(doctype, filters, fields, 1)
    if not found and optional:
        return None
    need(len(found) == 1, 'missing')
    return found[0]


def source_row(value, *, optional=False):
    need(type(value) is str and re.fullmatch('[0-9a-f]{64}', value))
    row = one(SOURCE, {'site': config.site(), 'alias': value}, sorted(NATIVE_FIELDS[SOURCE]), optional=optional)
    if row:
        need(row['site'] == config.site() and row['name'] == value and row['alias'] == value)
        need(alias(row['kind'], row['native_name'], row['parent_alias'] or '') == value)
    return row


def reverse(value, kind):
    row = source_row(value)
    need(row['kind'] == kind)
    return native_name(row['native_name'])


def register(kind, name, parent_alias='', *, course='', lesson=''):
    value = alias(kind, name, parent_alias)
    old = source_row(value, optional=True)
    binding = dict(site=config.site(), alias=value, kind=kind, native_name=name,
        parent_alias=parent_alias, native_course=course, native_lesson=lesson)
    if old:
        need(all((old.get(key) or '') == val for key, val in binding.items()))
        return old
    frappe.db.savepoint('assistant_full_source_insert')
    try:
        storage.insert(SOURCE, value, **binding, source_digest=rules.digest(binding), resource_version=1,
            catalog_generation=1, indexed_version=0, state='observed', resource_json='',
            taxonomy_json='', pending_json='', withdrawal_ack='')
    except frappe.DuplicateEntryError:
        frappe.db.rollback(save_point='assistant_full_source_insert')
    current = source_row(value)
    need(all((current.get(key) or '') == val for key, val in binding.items()))
    return current



def save(row, **values):
    doc = frappe.get_doc(SOURCE, row['name'], for_update=True)
    for key, value in values.items():
        setattr(doc, key, value)
    with storage.trusted():
        doc.save(ignore_permissions=True)


def _names_unique(found, key):
    values = [native_name(row[key]) for row in found]
    need(len(values) == len(set(values)))
    return values


def _demo(*values):
    need(not any(is_demo(value) for value in values if value is not None), 'not-authorized')


def _idx(rows_, parent):
    seen = set()
    for row in rows_:
        need(row['parent'] == parent and type(row['idx']) is int and 1 <= row['idx'] <= 1_000_000)
        need(row['idx'] not in seen)
        seen.add(row['idx'])


@dataclass(frozen=True)
class NativeGraphSnapshot:
    course: str
    lesson: str
    chapter: str
    snapshot_json: str
    snapshot_digest: str
    observed_at_ms: int
    authority: bool = field(default=False, init=False)

    def values(self):
        return json.loads(self.snapshot_json)


@dataclass(frozen=True)
class StudentScopeSnapshot:
    graph: NativeGraphSnapshot
    owner: models.Owner
    session: models.SessionAuthority
    native_user: str
    content_grant: bool = field(default=False, init=False)


def graph(course, lesson, *, student=None):
    """Current bounded projected reads; row locks are not a phantom-proof grant."""
    enabled()
    course, lesson = native_name(course), native_name(lesson)
    if student is not None:
        full_sessions.current(create=False)
        need(student == frappe.session.user, 'not-authorized')
    started = time.monotonic()
    c = one('LMS Course', {'name': course}, sorted(NATIVE_FIELDS['LMS Course']))
    need(c['name'] == course)
    need(c['published'] == 1 and c['upcoming'] in (0, False, None), 'unpublished')
    _demo(c['name'], c['title'])
    cr = rows('Chapter Reference', {'parent': course, 'parenttype': 'LMS Course', 'parentfield': 'chapters'}, sorted(NATIVE_FIELDS['Chapter Reference']), MAX_CHAPTERS)
    need(all(row['parenttype']=='LMS Course' and row['parentfield']=='chapters' for row in cr))
    _idx(cr, course)
    chapter_names = _names_unique(cr, 'chapter')
    need(bool(chapter_names), 'missing')
    chapters = rows('Course Chapter', {'name': ['in', sorted(chapter_names)]}, sorted(NATIVE_FIELDS['Course Chapter']), MAX_CHAPTERS)
    need(set(_names_unique(chapters, 'name')) == set(chapter_names), 'missing')
    lr = rows('Lesson Reference', {'parent': ['in', sorted(chapter_names)], 'parenttype': 'Course Chapter', 'parentfield': 'lessons'}, sorted(NATIVE_FIELDS['Lesson Reference']), MAX_LESSONS)
    need(all(row['parenttype']=='Course Chapter' and row['parentfield']=='lessons' and row['parent'] in chapter_names for row in lr))
    for chapter in sorted(chapter_names):
        _idx([row for row in lr if row['parent'] == chapter], chapter)
    lesson_names = _names_unique(lr, 'lesson')
    need(lesson in lesson_names, 'missing')
    lessons = rows('Course Lesson', {'name': ['in', sorted(lesson_names)]}, sorted(NATIVE_FIELDS['Course Lesson']), MAX_LESSONS)
    need(set(_names_unique(lessons, 'name')) == set(lesson_names), 'missing')
    # Reject references duplicated outside the chosen course as well.
    global_refs = rows('Lesson Reference', {'lesson': lesson}, sorted(NATIVE_FIELDS['Lesson Reference']), 1)
    need(len(global_refs) == 1 and global_refs[0] in lr)
    selected = next(row for row in lessons if row['name'] == lesson)
    parent = next(row['parent'] for row in lr if row['lesson'] == lesson)
    chapter = next(row for row in chapters if row['name'] == parent)
    parent_refs = rows('Chapter Reference', {'chapter': parent}, sorted(NATIVE_FIELDS['Chapter Reference']), 1)
    need(len(parent_refs) == 1 and parent_refs[0] in cr)
    need(not chapter['is_scorm_package'] and not selected['is_scorm_package'], 'not-authorized')
    education = rows('Course', {'lms_course': course}, sorted(NATIVE_FIELDS['Course']), MAX_EDUCATION_LINKS)
    _names_unique(education, 'name')
    # All linked Education courses participate in the deny, not just the first.
    for row in education:
        need(row['lms_course'] == course)
        _demo(row['name'], row['course_name'])
    edu_by_name = {row['name']: row for row in education}
    old_parent = None
    if selected['chapter']:
        old_parent = one('Course Chapter', {'name': native_name(selected['chapter'])}, sorted(NATIVE_FIELDS['Course Chapter']))
        _demo(old_parent['name'], old_parent['title'])
    child_rows = chapters + lessons + ([old_parent] if old_parent else [])
    raw_courses = sorted({native_name(row['course']) for row in child_rows})
    need(len(raw_courses) <= MAX_EDUCATION_LINKS + 1, 'overflow')
    exact_education = rows('Course', {'name': ['in', raw_courses]}, sorted(NATIVE_FIELDS['Course']), MAX_EDUCATION_LINKS + 1)
    exact_by_name = {row['name']: row for row in exact_education}
    need(len(exact_by_name) == len(exact_education) and set(exact_by_name) <= set(raw_courses))
    for row in exact_education:
        _demo(row['name'], row['course_name'])
        need(row['lms_course'] == course, 'cross-course')
    for raw_course in raw_courses:
        exact = exact_by_name.get(raw_course)
        if exact:
            _demo(exact['name'], exact['course_name'])
            need(exact['lms_course'] == course, 'cross-course')
        if raw_course != course:
            need(exact is not None and exact == edu_by_name.get(raw_course), 'cross-course')
    _demo(chapter['name'], chapter['title'], selected['name'], selected['title'])
    membership = []
    progress = []
    locked = []
    if student is not None:
        need(student == frappe.session.user and student not in {'Guest', 'Administrator'}, 'not-authorized')
        membership = rows('LMS Enrollment', {'course': course, 'member': student}, sorted(NATIVE_FIELDS['LMS Enrollment']), 1)
        need(len(membership) == 1 and membership[0]['member'] == student and membership[0]['course'] == course, 'not-authorized')
        need(bool(get_membership(course, student)), 'not-authorized')
        need(bool(can_access_lesson(lesson, user=student)), 'not-authorized')
        progress = rows('LMS Course Progress', {'course': course, 'member': student, 'status': 'Complete', 'lesson': ['in', sorted(lesson_names)]}, sorted(NATIVE_FIELDS['LMS Course Progress']), MAX_LESSONS)
        need(all(row['course']==course and row['member']==student and row['status']=='Complete'
            and row['lesson'] in lesson_names for row in progress))
        need(len({row['lesson'] for row in progress}) == len(progress))
        gate, _ = get_lesson_gate(course)
        need(type(gate) is set and all(type(name) is str and name in lesson_names for name in gate))
        locked = sorted(gate)
        need(lesson not in gate, 'not-authorized')
    need(time.monotonic() - started <= 5, 'source-changed')
    payload = dict(course=c, chapter=chapter, lesson=selected, chapter_refs=cr, chapters=chapters,
        lesson_refs=lr, lessons=lessons, education=education, exact_education=exact_education, stored_chapter=old_parent, membership=membership, progress=progress, locked=locked)
    # Sorting row sets makes DB ordering irrelevant; idx remains part of every digest.
    for key, value in payload.items():
        if isinstance(value, list) and value and isinstance(value[0], dict):
            payload[key] = sorted(value, key=lambda row: row['name'])
    # Datetimes are represented without losing microseconds, only in this internal observation.
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    return NativeGraphSnapshot(course, lesson, parent, raw, rules.digest(json.loads(raw)), storage.now_ms())


def student_scope(course_alias, lesson_alias):
    _, session = full_sessions.current(create=False)
    native_user = frappe.session.user
    snapshot = graph(reverse(course_alias, 'course'), reverse(lesson_alias, 'lesson'), student=native_user)
    return StudentScopeSnapshot(snapshot, session.owner, session, native_user)


def revalidate(snapshot, *, student=None):
    need(type(snapshot) is NativeGraphSnapshot and snapshot.authority is False)
    values = snapshot.values()
    need(rules.digest(values) == snapshot.snapshot_digest, 'source-changed')
    need(values['course']['name'] == snapshot.course and values['lesson']['name'] == snapshot.lesson
        and values['chapter']['name'] == snapshot.chapter, 'source-changed')
    current = graph(snapshot.course, snapshot.lesson, student=student)
    need(current.snapshot_digest == snapshot.snapshot_digest, 'source-changed')
    return current


def graph_aliases(snapshot):
    values = snapshot.values()
    course = register('course', snapshot.course)['alias']
    chapter = register('chapter', snapshot.chapter)['alias']
    lesson = register('lesson', snapshot.lesson)['alias']
    placement = rules.digest(['full-placement-v1', course, chapter, lesson,
        [[r['name'], r['idx']] for r in values['chapter_refs'] if r['chapter'] == snapshot.chapter],
        [[r['name'], r['idx']] for r in values['lesson_refs'] if r['lesson'] == snapshot.lesson]])
    return course, chapter, lesson, placement


def _catalog(row):
    resource = models.AcademicResource.model_validate_json(row['resource_json'])
    taxonomy = models.Taxonomy.model_validate_json(row['taxonomy_json'])
    return models.AcademicCatalog(contract='assistant-v2.1', profile='full-r1', domain='academic.catalog',
        site=config.site(), resource=resource, taxonomy=taxonomy,
        catalog_event_id=rules.digest(['academic-catalog-v1', resource.model_dump(mode='json'), taxonomy.model_dump(mode='json')]),
        original_authority='native-lms-public-lesson-body' if resource.source_kind == 'native-lesson-text' else 'native-lms-private-file',
        content_grant=False)


def _tombstone(row, reason):
    if reason not in {'missing', 'unpublished', 'cross-course', 'ambiguous', 'placement-changed'}:
        reason = 'ambiguous'
    resource = models.AcademicResource.model_validate_json(row['resource_json'])
    return models.AcademicTombstone(contract='assistant-v2.1', profile='full-r1', domain='academic.tombstone',
        site=config.site(), resource=resource, generation=row['catalog_generation'], reason=reason,
        tombstone_id=rules.digest(['academic-withdraw-v1', resource.model_dump(mode='json'), row['catalog_generation'], reason]),
        effect='deny-and-withdraw-before-restage')


def observe(snapshot, resource, taxonomy):
    """Catalog bookkeeping only. A change returns ONLY the old-source withdrawal.

    No Qdrant transaction, embedding, native ACK or delivery grant is claimed.
    Native/CPU preparation precedes taking the own source-row lock.
    """
    enabled()
    need(not snapshot.values()['membership'], 'not-authorized')
    revalidate(snapshot)
    kind = 'text' if resource.source_kind == 'native-lesson-text' else 'pdf'
    values = snapshot.values()
    course_alias, chapter_alias, lesson_alias, placement = graph_aliases(snapshot)
    need((resource.course_id,resource.chapter_id,resource.lesson_id,resource.placement_id) == (course_alias,chapter_alias,lesson_alias,placement))
    native = snapshot.lesson if kind == 'text' else reverse(resource.native_file_id, 'file')
    row = register(kind, native, lesson_alias, course=snapshot.course, lesson=snapshot.lesson)
    need(resource.resource_id == row['alias'] and resource.site == config.site())
    public_graph = {k:v for k,v in values.items() if k not in {'membership','progress','locked'}}
    public_digest = rules.digest(public_graph)
    descriptor = {'resource': resource.model_dump(mode='json'), 'taxonomy': taxonomy.model_dump(mode='json'),
        'graph_digest': public_digest}
    # Candidate versions are assigned here, never by a caller or a file part.
    descriptor['resource']['resource_version'] = 1
    descriptor['resource']['catalog_generation'] = 1
    fingerprint = rules.digest([public_digest,
        {k:v for k,v in descriptor['resource'].items() if k not in {'resource_version','catalog_generation'}},
        descriptor['taxonomy']])
    if not row['resource_json']:
        need(row['state'] == 'observed')
        save(row, resource_json=rules.canonical_json(descriptor['resource']).decode(),
            taxonomy_json=rules.canonical_json(descriptor['taxonomy']).decode(), source_digest=fingerprint, state='pending')
        return _catalog(source_row(row['alias']))
    if row['state'] == 'withdrawn':
        pending = rules.canonical_json({'fingerprint': fingerprint, 'descriptor': descriptor}).decode()
        if row['pending_json'] != pending:
            save(row, pending_json=pending, catalog_generation=row['catalog_generation'] + 1, withdrawal_ack='')
        return _tombstone(source_row(row['alias']), 'placement-changed')
    need(row['state'] in {'pending', 'ready'})
    if row['source_digest'] == fingerprint:
        return _catalog(row)
    # Keep the old resource/version/placement intact until its withdrawal is acked.
    save(row, state='withdrawn', catalog_generation=row['catalog_generation'] + 1,
        pending_json=rules.canonical_json({'fingerprint': fingerprint, 'descriptor': descriptor}).decode(), withdrawal_ack='')
    return _tombstone(source_row(row['alias']), 'placement-changed')


def withdraw(value, *, reason):
    enabled()
    row = source_row(value)
    need(bool(row['resource_json']))
    if row['state'] != 'withdrawn' or row['pending_json'] or row['withdrawal_ack']:
        save(row, state='withdrawn', catalog_generation=row['catalog_generation'] + 1,
            pending_json='', withdrawal_ack='')
    return _tombstone(source_row(value), reason)


def acknowledge_withdrawal(value, *, expected_version, expected_generation, receipt_id):
    """Internal future trusted-writer port; not an RPC or a proof of Qdrant cleanup.

    C4b/c must authenticate a real cleanup receipt before calling this core port.
    A browser-supplied receipt string must never be used as such evidence.
    """
    enabled()
    need(type(receipt_id) is str and re.fullmatch('[A-Za-z0-9_.:-]{1,128}', receipt_id))
    row = source_row(value)
    need(row['state'] == 'withdrawn' and (row['resource_version'], row['catalog_generation']) == (expected_version, expected_generation))
    need(row['withdrawal_ack'] in ('', receipt_id))
    save(row, withdrawal_ack=receipt_id)


def restage(value, *, expected_version, expected_generation, fresh_snapshot, fresh_resource, fresh_taxonomy):
    """Re-observation plus CAS; no index-ready transition or embedding here."""
    revalidate(fresh_snapshot)
    # Observe first: changed pending content advances the generation and invalidates ACK.
    tombstone = observe(fresh_snapshot, fresh_resource, fresh_taxonomy)
    need(isinstance(tombstone, models.AcademicTombstone))
    row = source_row(value)
    need(fresh_resource.resource_id == value and row['state'] == 'withdrawn')
    need((row['resource_version'], row['catalog_generation']) == (expected_version, expected_generation))
    need(bool(row['withdrawal_ack']) and bool(row['pending_json']))
    pending = json.loads(row['pending_json'])
    resource = models.AcademicResource.model_validate(pending['descriptor']['resource']).model_copy(update={
        'resource_version': row['resource_version'] + 1, 'catalog_generation': row['catalog_generation']})
    taxonomy = models.Taxonomy.model_validate(pending['descriptor']['taxonomy'])
    save(row, resource_version=resource.resource_version, resource_json=resource.model_dump_json(),
        taxonomy_json=taxonomy.model_dump_json(), source_digest=pending['fingerprint'], indexed_version=0,
        state='pending', pending_json='', withdrawal_ack='')
    return _catalog(source_row(value))


def record_index_ready(value, *, expected_version, expected_generation, expected_sha256):
    """Own bookkeeping CAS only; caller must prove real index readiness elsewhere."""
    enabled()
    row = source_row(value)
    need(row['state'] in {'pending', 'ready'} and (row['resource_version'], row['catalog_generation']) == (expected_version, expected_generation))
    resource = models.AcademicResource.model_validate_json(row['resource_json'])
    need(resource.original_sha256 == expected_sha256)
    save(row, state='ready', indexed_version=expected_version)
