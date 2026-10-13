"""Synthetic LMS courses for the isolated bridge bench (development only, M13 T17a).

This module writes **synthetic data only** -- never the university's.  It
builds a small LMS tree shaped like the real one (published courses, mostly
short Markdown lessons, one lesson with a PDF under an Arabic body) so the
end-to-end check (T17) can drive ``lms_read`` -> ``lms_sync`` -> retrieval on
a bench that holds nothing else.

What ``install_lms_fixture()`` creates
--------------------------------------
* Four ``LMS Course`` rows, each tagged ``FIXTURE_TAG`` (``tags`` field):

  - ``c1`` Arabic, published; ``c2`` English, published.  Each has two
    chapters (``Chapter Reference`` rows in order) of two or three lessons
    (``Lesson Reference`` rows in order).  Lesson bodies are Markdown in
    Arabic and English, one body is very short, and one lesson per course
    carries EditorJS ``content`` when ``Course Lesson`` has that field.
  - ``c3`` published but ``upcoming`` and ``c4`` unpublished: one chapter
    and one lesson each.  ``lms_read`` must report both as not live.

* ``File`` rows on lessons, each with distinct bytes (Frappe dedupes equal
  content into one URL): a small text PDF, a small PPTX (both built here
  from the standard library, no new dependency), a PNG image (must be
  excluded: images are deferred, decision ق-J) and a Desk sidebar PDF with no
  ``attached_to_field`` that the body links (must be excluded: it is the
  instructor's).  ``expected_indexable`` in the result says which is which.
* Two Website users with the ``LMS Student`` role: A holds an
  ``LMS Enrollment`` in ``c1``, B one in ``c2``.
* When Education is installed: a ``Course`` linked to ``c1`` through
  ``lms_course``/``custom_lms_course`` (whichever the site has; with neither
  the link is skipped and ``education.link_field`` is ``None``), a
  ``Program`` holding that course, an ``Academic Year``, a ``Student`` for B
  and B's submitted ``Program Enrollment`` in the program.

Every run is idempotent: each record is looked up by its fixture key first,
and an existing record that does not carry the fixture marker is a hard
failure, never adopted (the ``Academic Year`` marker is its exact fixture
dates).  ``uninstall_lms_fixture()`` removes only what the markers identify,
and keeps (and reports) anything another record still depends on: a course
with a non-fixture enrollment, progress row, file, chapter or lesson, a
record Frappe's link check still finds (nothing is deleted with ``force``),
or a user Raven or Frappe still links (run the bridge's identity retirement
first).

Gate
----
Both functions refuse unless all three hold:

* the site is ``raven.localhost`` (the isolated bench's site);
* the process environment has ``RAVEN_LMS_BENCH_FIXTURE=isolated-marker``;
* the site's **own** ``site_config.json`` (read from the file, so a value in
  ``common_site_config.json``, which ``frappe.conf`` merges in, never counts)
  sets ``raven_chat_bridge_lms_fixture_enabled`` to the JSON boolean
  ``true`` or the number ``1``.

Neither function is whitelisted, so no HTTP request can reach them.

Running it on the isolated bench
--------------------------------
``set-config --parse`` evaluates the value as a Python literal, so it is
``True``/``False`` (``true`` is a parse error there)::

    bench --site raven.localhost set-config --parse raven_chat_bridge_lms_fixture_enabled True
    RAVEN_LMS_BENCH_FIXTURE=isolated-marker bench --site raven.localhost execute raven_chat_bridge.lms_fixture.install_lms_fixture
    # ... T17 checks ...
    RAVEN_LMS_BENCH_FIXTURE=isolated-marker bench --site raven.localhost execute raven_chat_bridge.lms_fixture.uninstall_lms_fixture
    bench --site raven.localhost set-config --parse raven_chat_bridge_lms_fixture_enabled False

``bench execute`` prints the returned summary as JSON.  The students get no
password from here; set one on the isolated bench's Desk when a browser
login is needed.  Never enable the flag on the university's site.
"""

from __future__ import annotations

import io
import json
import os
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

try:  # Imported by Frappe in the isolated Bench only.
    import frappe
except ModuleNotFoundError:  # pragma: no cover - exercised with a facade in unit tests
    frappe = None  # type: ignore[assignment]


FIXTURE_ENABLED_CONF = "raven_chat_bridge_lms_fixture_enabled"
FIXTURE_SITE = "raven.localhost"
FIXTURE_OPT_IN = "RAVEN_LMS_BENCH_FIXTURE"
FIXTURE_OPT_IN_VALUE = "isolated-marker"
FIXTURE_TAG = "rag-lms-fixture-20261012"
FIXTURE_FILE_PREFIX = "rag-lms-fixture-"
FIXTURE_FIRST_NAME = "RAG LMS Fixture"
FIXTURE_INSTRUCTOR = "Administrator"
STUDENT_ROLE = "LMS Student"
STUDENT_A = "rag-lms-fixture-student-a@example.invalid"
STUDENT_B = "rag-lms-fixture-student-b@example.invalid"
FIXTURE_USERS = (STUDENT_A, STUDENT_B)
EDUCATION_COURSE = "RAG LMS Fixture Course 1"
EDUCATION_PROGRAM = "RAG LMS Fixture Program"
EDUCATION_PROGRAM_MARKER = "RAG-LMS-FIXTURE"
ACADEMIC_YEAR = "RAG LMS Fixture 2026-2027"
ACADEMIC_YEAR_START = "2026-09-01"
ACADEMIC_YEAR_END = "2027-08-31"
EDUCATION_LINK_FIELDS = ("lms_course", "custom_lms_course")
ENROLLMENT_DATE = "2026-09-01"

# The reader's rules (``lms_read``), restated so the result can say which
# files T17 must see indexed; the test pins them to the reader's source.
INDEXABLE_EXTENSIONS = frozenset({"pdf", "pptx", "docx", "txt"})
STUDENT_ATTACHMENT_FIELDS = frozenset({"content", "body"})

_LMS_DOCTYPES = ("LMS Course", "Course Chapter", "Course Lesson", "LMS Enrollment", "File", "User", "Role")
_EDUCATION_DOCTYPES = ("Course", "Program", "Academic Year", "Student", "Program Enrollment")


class LmsFixtureError(RuntimeError):
    """The fixture's preconditions are not met, or a record is not the fixture's."""


# --- the synthetic tree -----------------------------------------------------


@dataclass(frozen=True, slots=True)
class FileSpec:
    file_name: str
    kind: str  # "pdf" | "pptx" | "png"
    field: str | None  # ``attached_to_field``; ``None`` is a Desk sidebar attachment
    is_private: bool
    text: tuple[tuple[str, ...], ...] = ()  # PDF pages or PPTX slides, one tuple of lines each

    @property
    def expected_indexable(self) -> bool:
        extension = self.file_name.rsplit(".", 1)[-1].lower()
        return extension in INDEXABLE_EXTENSIONS and self.field in STUDENT_ATTACHMENT_FIELDS


@dataclass(frozen=True, slots=True)
class LessonSpec:
    title: str
    body: str  # Markdown; ``{{file:<file_name>}}`` becomes that file's URL
    editorjs: tuple[dict, ...] = ()  # blocks for ``content``; same placeholders
    files: tuple[FileSpec, ...] = ()


@dataclass(frozen=True, slots=True)
class ChapterSpec:
    title: str
    lessons: tuple[LessonSpec, ...]


@dataclass(frozen=True, slots=True)
class CourseSpec:
    key: str
    title: str
    short_introduction: str
    published: bool
    upcoming: bool
    chapters: tuple[ChapterSpec, ...]

    @property
    def status(self) -> str:
        return "Approved" if self.published else "In Progress"


def _f(name: str) -> str:
    return "{{file:" + FIXTURE_FILE_PREFIX + name + "}}"


COURSES: tuple[CourseSpec, ...] = (
    CourseSpec(
        key="c1",
        title="طب العيون التجريبي (بيانات تركيبية)",
        short_introduction="كورس تجريبي للتحقق من مكتبة المساعد، وليس محتوى حقيقيًا.",
        published=True,
        upcoming=False,
        chapters=(
            ChapterSpec(
                title="الفصل الأول: الجلوكوما",
                lessons=(
                    LessonSpec(
                        title="الدرس الأول: أساسيات الجلوكوما",
                        body=(
                            "# الجلوكوما\n\n"
                            "الجلوكوما مجموعة من أمراض العصب البصري يرتبط أغلبها بارتفاع ضغط العين "
                            "(نص تجريبي تركيبي).\n\n"
                            "- قياس ضغط العين\n- فحص مجال الرؤية\n- فحص رأس العصب البصري\n\n"
                            f"[ملف المحاضرة]({_f('glaucoma-lecture.pdf')})\n"
                        ),
                        files=(
                            FileSpec(
                                FIXTURE_FILE_PREFIX + "glaucoma-lecture.pdf", "pdf", "body", False,
                                (
                                    (
                                        "Synthetic lecture: Glaucoma basics (fixture data).",
                                        "Glaucoma is a group of optic neuropathies.",
                                        "Raised intraocular pressure is the main modifiable risk factor.",
                                    ),
                                    (
                                        "Page 2: Examination.",
                                        "Tonometry measures the intraocular pressure.",
                                        "Perimetry maps the visual field loss.",
                                    ),
                                ),
                            ),
                        ),
                    ),
                    LessonSpec(title="الدرس الثاني: مراجعة سريعة", body="مراجعة."),
                    LessonSpec(
                        title="الدرس الثالث: قياس ضغط العين",
                        body="نص قديم مخفي: المحتوى المعروض هو content (legacy body).",
                        editorjs=(
                            {"type": "header", "data": {"text": "قياس ضغط العين", "level": 2}},
                            {"type": "paragraph", "data": {"text": "يقاس ضغط العين بجهاز <b>التونومتر</b> (نص تجريبي)."}},
                            {"type": "list", "data": {"style": "unordered", "items": ["تونومتر جولدمان", "تونومتر النفخ الهوائي"]}},
                            {"type": "upload", "data": {"file_url": _f("tonometry-slides.pptx"), "file_type": "pptx"}},
                        ),
                        files=(
                            FileSpec(
                                FIXTURE_FILE_PREFIX + "tonometry-slides.pptx", "pptx", "content", True,
                                (
                                    ("قياس ضغط العين", "شريحة تجريبية: التونومتر يقيس الضغط داخل العين."),
                                    ("المعدل الطبيعي", "من 10 إلى 21 ملم زئبق (بيانات تركيبية)."),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            ChapterSpec(
                title="الفصل الثاني: الشبكية",
                lessons=(
                    LessonSpec(
                        title="الدرس الرابع: انفصال الشبكية",
                        body=(
                            "# انفصال الشبكية\n\n"
                            "انفصال الشبكية حالة طارئة تظهر بومضات ضوئية وعوائم (نص تجريبي).\n\n"
                            f"![صورة توضيحية]({_f('retina-diagram.png')})\n\n"
                            f"[ملاحظات المحاضر]({_f('instructor-handout.pdf')})\n"
                        ),
                        files=(
                            FileSpec(FIXTURE_FILE_PREFIX + "retina-diagram.png", "png", "body", False),
                            FileSpec(
                                FIXTURE_FILE_PREFIX + "instructor-handout.pdf", "pdf", None, False,
                                (("Instructor-only handout (fixture). Must never be indexed.",),),
                            ),
                        ),
                    ),
                    LessonSpec(
                        title="Lesson 5: Diabetic retinopathy",
                        body=(
                            "# Diabetic retinopathy\n\n"
                            "Diabetic retinopathy is graded as non-proliferative or proliferative "
                            "(synthetic fixture text).\n"
                        ),
                    ),
                ),
            ),
        ),
    ),
    CourseSpec(
        key="c2",
        title="Synthetic Cardiology Basics (fixture data)",
        short_introduction="A synthetic course for the assistant library check; not real content.",
        published=True,
        upcoming=False,
        chapters=(
            ChapterSpec(
                title="Chapter 1: Heart sounds",
                lessons=(
                    LessonSpec(
                        title="Lesson 1: Normal heart sounds",
                        body=(
                            "# Normal heart sounds\n\n"
                            "S1 is the closure of the mitral and tricuspid valves; S2 is the closure "
                            "of the aortic and pulmonary valves (synthetic fixture text).\n\n"
                            f"[Slides]({_f('heart-sounds.pptx')})\n"
                        ),
                        files=(
                            FileSpec(
                                FIXTURE_FILE_PREFIX + "heart-sounds.pptx", "pptx", "body", False,
                                (
                                    ("Heart sounds", "S1 marks the start of systole (fixture)."),
                                    ("Splitting", "Physiological splitting of S2 widens on inspiration."),
                                ),
                            ),
                        ),
                    ),
                    LessonSpec(
                        title="Lesson 2: Murmurs",
                        body=(
                            "# Murmurs\n\n"
                            "A systolic murmur at the apex suggests mitral regurgitation.\n\n"
                            "النفخة الانقباضية عند القمة تشير إلى ارتجاع الصمام الميترالي (نص تجريبي).\n\n"
                            f"[Murmur notes]({_f('murmurs-notes.pdf')})\n"
                        ),
                        files=(
                            FileSpec(
                                FIXTURE_FILE_PREFIX + "murmurs-notes.pdf", "pdf", "body", True,
                                (
                                    (
                                        "Synthetic notes: Murmurs (fixture data).",
                                        "Grade murmurs from 1 to 6 by intensity.",
                                        "Aortic stenosis radiates to the carotids.",
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            ChapterSpec(
                title="Chapter 2: ECG",
                lessons=(
                    LessonSpec(
                        title="Lesson 3: ECG leads",
                        body="Legacy body hidden by content.",
                        editorjs=(
                            {"type": "header", "data": {"text": "ECG leads", "level": 2}},
                            {"type": "paragraph", "data": {"text": "A standard ECG records <i>twelve</i> leads (fixture)."}},
                            {"type": "table", "data": {"content": [["Group", "Leads"], ["Limb", "I, II, III"], ["Chest", "V1-V6"]]}},
                            {"type": "list", "data": {"style": "ordered", "items": ["Rate", "Rhythm", "Axis"]}},
                        ),
                    ),
                    LessonSpec(title="Lesson 4: Summary", body="Rate, rhythm, axis."),
                ),
            ),
        ),
    ),
    CourseSpec(
        key="c3",
        title="Synthetic Dermatology (upcoming, fixture data)",
        short_introduction="An upcoming synthetic course; no student can open it yet.",
        published=True,
        upcoming=True,
        chapters=(
            ChapterSpec(
                title="Chapter 1: Skin lesions",
                lessons=(LessonSpec(title="Lesson 1: Macules and papules", body="A macule is flat; a papule is raised."),),
            ),
        ),
    ),
    CourseSpec(
        key="c4",
        title="Synthetic Neurology (draft, fixture data)",
        short_introduction="An unpublished synthetic draft course.",
        published=False,
        upcoming=False,
        chapters=(
            ChapterSpec(
                title="Chapter 1: Cranial nerves",
                lessons=(LessonSpec(title="Lesson 1: The twelve nerves", body="There are twelve cranial nerves."),),
            ),
        ),
    ),
)

ENROLLMENTS: tuple[tuple[str, str], ...] = ((STUDENT_A, "c1"), (STUDENT_B, "c2"))


# --- gate -------------------------------------------------------------------


def _require_enabled() -> Any:
    if frappe is None:
        raise LmsFixtureError("Frappe is unavailable")
    site = getattr(getattr(frappe, "local", None), "site", None)
    if site != FIXTURE_SITE:
        raise LmsFixtureError(f"the LMS fixture is limited to the isolated site {FIXTURE_SITE}")
    if os.environ.get(FIXTURE_OPT_IN) != FIXTURE_OPT_IN_VALUE:
        raise LmsFixtureError(f"the LMS fixture needs {FIXTURE_OPT_IN}={FIXTURE_OPT_IN_VALUE} in the environment")
    # The site's own file, never ``frappe.conf``: that merges
    # ``common_site_config.json``, so a bench-wide value would open every site.
    try:
        with open(frappe.get_site_path("site_config.json"), encoding="utf-8") as handle:
            site_config = json.load(handle)
    except (OSError, ValueError) as error:
        raise LmsFixtureError("the LMS fixture is disabled; the site's site_config.json is unreadable") from error
    value = site_config.get(FIXTURE_ENABLED_CONF) if isinstance(site_config, dict) else None
    # JSON ``true`` (``set-config --parse ... True``) or ``1``; the string "true" is refused.
    if not (value is True or (type(value) is int and value == 1)):
        raise LmsFixtureError(
            f"the LMS fixture is disabled; set {FIXTURE_ENABLED_CONF} to true in this site's site_config.json"
        )
    return frappe


def _installed(api: Any, doctype: str) -> bool:
    return bool(api.db.exists("DocType", doctype))


# --- install ----------------------------------------------------------------


def install_lms_fixture() -> dict:
    """Create (or confirm) the synthetic LMS tree; idempotent, returns a JSON summary."""

    api = _require_enabled()
    missing = [doctype for doctype in _LMS_DOCTYPES if not _installed(api, doctype)]
    if missing:
        raise LmsFixtureError(f"LMS is not installed on this site (missing {', '.join(missing)})")
    if not api.db.exists("Role", STUDENT_ROLE):
        raise LmsFixtureError(f"role {STUDENT_ROLE!r} is missing; install the LMS app first")
    has_content = _has_field(api, "Course Lesson", "content")

    students = {
        STUDENT_A: _ensure_student_user(api, STUDENT_A, "Student A"),
        STUDENT_B: _ensure_student_user(api, STUDENT_B, "Student B"),
    }
    courses = [_ensure_course(api, spec, has_content=has_content) for spec in COURSES]
    names = {course["key"]: course["name"] for course in courses}
    enrollments = [_ensure_lms_enrollment(api, user, names[key]) for user, key in ENROLLMENTS]
    education = _ensure_education(api, lms_course=names["c1"], student_user=STUDENT_B)
    api.db.commit()
    return {
        "fixture": FIXTURE_TAG,
        "editorjs_content": has_content,
        "students": students,
        "courses": courses,
        "lms_enrollments": enrollments,
        "education": education,
    }


def _has_field(api: Any, doctype: str, field: str) -> bool:
    try:
        return bool(api.get_meta(doctype).has_field(field))
    except Exception:  # noqa: BLE001 - a missing meta means no such field
        return False


def _ensure_student_user(api: Any, user_id: str, last_name: str) -> dict:
    if api.db.exists("User", user_id):
        user = api.get_doc("User", user_id)
        if getattr(user, "first_name", None) != FIXTURE_FIRST_NAME:
            raise LmsFixtureError(f"refusing an existing non-fixture user: {user_id}")
    else:
        user = api.get_doc(
            {
                "doctype": "User",
                "email": user_id,
                "first_name": FIXTURE_FIRST_NAME,
                "last_name": last_name,
                "enabled": 1,
                "send_welcome_email": 0,
                "user_type": "Website User",
            }
        ).insert(ignore_permissions=True)
    roles = {getattr(row, "role", None) for row in (user.get("roles") or ())}
    if STUDENT_ROLE not in roles:
        user.add_roles(STUDENT_ROLE)
    if getattr(user, "user_type", None) != "Website User":
        raise LmsFixtureError(f"fixture student {user_id} is not a Website User")
    return {"user": user_id, "role": STUDENT_ROLE, "user_type": "Website User"}


def _ensure_course(api: Any, spec: CourseSpec, *, has_content: bool) -> dict:
    name = api.db.get_value("LMS Course", {"title": spec.title, "tags": FIXTURE_TAG}, "name")
    wanted = {
        "published": 1 if spec.published else 0,
        "upcoming": 1 if spec.upcoming else 0,
        "status": spec.status,
    }
    if not name:
        course = api.get_doc(
            {
                "doctype": "LMS Course",
                "title": spec.title,
                "tags": FIXTURE_TAG,
                "short_introduction": spec.short_introduction,
                "description": f"<p>{_xml_escape(spec.short_introduction)}</p>",
                "instructors": [{"instructor": FIXTURE_INSTRUCTOR}],
                **wanted,
            }
        ).insert(ignore_permissions=True)
        name = course.name
    course = api.get_doc("LMS Course", name)
    if getattr(course, "tags", None) != FIXTURE_TAG:
        raise LmsFixtureError(f"refusing a non-fixture LMS Course: {name}")
    chapters = [_ensure_chapter(api, name, chapter, has_content=has_content) for chapter in spec.chapters]
    # Inserting a chapter or lesson makes the LMS write this course itself (its
    # chapter references), so the copy read above is stale: saving it raised
    # TimestampMismatchError on a real bench (T17).  Read it again before editing.
    course = api.get_doc("LMS Course", name)
    changed = False
    for field, value in wanted.items():
        current = course.get(field)
        if (current != value) if field == "status" else (_int(current) != value):
            course.set(field, value)
            changed = True
    changed |= _ensure_references(course, "chapters", "chapter", [chapter["name"] for chapter in chapters])
    if changed:
        course.save(ignore_permissions=True)
    return {
        "key": spec.key,
        "name": name,
        "title": spec.title,
        "published": spec.published,
        "upcoming": spec.upcoming,
        "expected_live": spec.published and not spec.upcoming,
        "chapters": chapters,
    }


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return -1


def _ensure_references(document: Any, table: str, field: str, wanted: list[str]) -> bool:
    """Put ``wanted`` first in ``document.<table>``, in order (``idx`` 1..n).

    A reference someone else added (not in ``wanted``) is kept, after the
    fixture's own, in its existing order: the fixture never drops it.
    """

    existing = [getattr(row, field, None) for row in (document.get(table) or ())]
    target = list(wanted) + [value for value in existing if value not in wanted]
    if existing == target:
        return False
    document.set(table, [])
    for value in target:
        document.append(table, {field: value})
    return True


def _ensure_chapter(api: Any, course: str, spec: ChapterSpec, *, has_content: bool) -> dict:
    name = api.db.get_value("Course Chapter", {"course": course, "title": spec.title}, "name")
    if not name:
        name = api.get_doc({"doctype": "Course Chapter", "title": spec.title, "course": course}).insert(
            ignore_permissions=True
        ).name
    lessons = [_ensure_lesson(api, course, name, lesson, has_content=has_content) for lesson in spec.lessons]
    chapter = api.get_doc("Course Chapter", name)
    if _ensure_references(chapter, "lessons", "lesson", [lesson["name"] for lesson in lessons]):
        chapter.save(ignore_permissions=True)
    return {"name": name, "title": spec.title, "lessons": lessons}


def _ensure_lesson(api: Any, course: str, chapter: str, spec: LessonSpec, *, has_content: bool) -> dict:
    name = api.db.get_value("Course Lesson", {"chapter": chapter, "title": spec.title}, "name")
    if not name:
        name = api.get_doc(
            {"doctype": "Course Lesson", "title": spec.title, "chapter": chapter, "course": course, "include_in_preview": 0}
        ).insert(ignore_permissions=True).name
    files = [_ensure_file(api, name, file_spec) for file_spec in spec.files]
    urls = {item["file_name"]: item["file_url"] for item in files}
    body = _resolve(spec.body, urls)
    blocks = json.loads(_resolve(json.dumps(list(spec.editorjs), ensure_ascii=False), urls)) if spec.editorjs else None
    content = (
        json.dumps({"time": 0, "blocks": blocks, "version": "2.29.0"}, ensure_ascii=False)
        if blocks is not None and has_content
        else None
    )
    lesson = api.get_doc("Course Lesson", name)
    changed = False
    if lesson.get("body") != body:
        lesson.set("body", body)
        changed = True
    if has_content and not _same_editorjs(lesson.get("content") or None, blocks if content else None):
        lesson.set("content", content)
        changed = True
    if changed:
        lesson.save(ignore_permissions=True)
    return {
        "name": name,
        "title": spec.title,
        "body_field": "content" if content else "body",
        "files": files,
    }


def _same_editorjs(stored: Any, blocks: list | None) -> bool:
    """Compare EditorJS ``content`` by its blocks, not its serialisation.

    The LMS re-serialises ``content`` on save (``sanitize_editorjs``), so the
    stored string need not equal the one written; ``time`` and ``version``
    are not content either.  Unparseable text is never equal to blocks.
    """

    if blocks is None:
        return stored is None
    if not isinstance(stored, str):
        return False
    try:
        parsed = json.loads(stored)
    except ValueError:
        return False
    return isinstance(parsed, dict) and parsed.get("blocks") == blocks


def _resolve(text: str, urls: dict[str, str]) -> str:
    def replace(match: re.Match) -> str:
        file_name = match.group(1)
        if file_name not in urls:
            raise LmsFixtureError(f"fixture lesson links an unknown file: {file_name}")
        return urls[file_name]

    return re.sub(r"\{\{file:([^}]+)\}\}", replace, text)


def _ensure_file(api: Any, lesson: str, spec: FileSpec) -> dict:
    filters = {"attached_to_doctype": "Course Lesson", "attached_to_name": lesson, "file_name": spec.file_name}
    rows = api.get_all("File", filters=filters, fields=["name", "file_url", "attached_to_field"], limit_page_length=2)
    if len(rows) > 1:
        raise LmsFixtureError(f"fixture file is ambiguous: {spec.file_name}")
    if rows:
        row = rows[0]
        if (row.get("attached_to_field") or None) != spec.field:
            raise LmsFixtureError(f"fixture file has a different attachment field: {spec.file_name}")
        name, url = row.get("name"), row.get("file_url")
    else:
        document = api.get_doc(
            {
                "doctype": "File",
                "file_name": spec.file_name,
                "content": file_bytes(spec),
                "attached_to_doctype": "Course Lesson",
                "attached_to_name": lesson,
                "attached_to_field": spec.field,
                "is_private": 1 if spec.is_private else 0,
            }
        ).insert(ignore_permissions=True)
        name, url = document.name, document.file_url
    return {
        "name": name,
        "file_name": spec.file_name,
        "file_url": url,
        "attached_to_field": spec.field,
        "is_private": spec.is_private,
        "expected_indexable": spec.expected_indexable,
    }


def _ensure_lms_enrollment(api: Any, user: str, course: str) -> dict:
    if not api.db.exists("LMS Enrollment", {"course": course, "member": user}):
        api.get_doc(
            {"doctype": "LMS Enrollment", "course": course, "member": user, "member_type": "Student", "role": "Member"}
        ).insert(ignore_permissions=True)
    return {"member": user, "course": course}


def _ensure_education(api: Any, *, lms_course: str, student_user: str) -> dict:
    if not all(_installed(api, doctype) for doctype in _EDUCATION_DOCTYPES):
        return {"installed": False}
    link_field = next((field for field in EDUCATION_LINK_FIELDS if _has_field(api, "Course", field)), None)

    if api.db.exists("Course", EDUCATION_COURSE):
        course = api.get_doc("Course", EDUCATION_COURSE)
        if course.get("description") != FIXTURE_TAG:
            raise LmsFixtureError(f"refusing a non-fixture Education Course: {EDUCATION_COURSE}")
        if link_field and course.get(link_field) != lms_course:
            course.set(link_field, lms_course)
            course.save(ignore_permissions=True)
    else:
        values = {"doctype": "Course", "course_name": EDUCATION_COURSE, "description": FIXTURE_TAG}
        if link_field:
            values[link_field] = lms_course
        api.get_doc(values).insert(ignore_permissions=True)

    if api.db.exists("Program", EDUCATION_PROGRAM):
        program = api.get_doc("Program", EDUCATION_PROGRAM)
        if program.get("program_abbreviation") != EDUCATION_PROGRAM_MARKER:
            raise LmsFixtureError(f"refusing a non-fixture Program: {EDUCATION_PROGRAM}")
        if EDUCATION_COURSE not in {getattr(row, "course", None) for row in (program.get("courses") or ())}:
            program.append("courses", {"course": EDUCATION_COURSE, "course_name": EDUCATION_COURSE, "required": 1})
            program.save(ignore_permissions=True)
    else:
        api.get_doc(
            {
                "doctype": "Program",
                "program_name": EDUCATION_PROGRAM,
                "program_abbreviation": EDUCATION_PROGRAM_MARKER,
                "courses": [{"course": EDUCATION_COURSE, "course_name": EDUCATION_COURSE, "required": 1}],
            }
        ).insert(ignore_permissions=True)

    if api.db.exists("Academic Year", ACADEMIC_YEAR):
        if not _is_fixture_academic_year(api.get_doc("Academic Year", ACADEMIC_YEAR)):
            raise LmsFixtureError(f"refusing a non-fixture Academic Year: {ACADEMIC_YEAR}")
    else:
        api.get_doc(
            {
                "doctype": "Academic Year",
                "academic_year_name": ACADEMIC_YEAR,
                "year_start_date": ACADEMIC_YEAR_START,
                "year_end_date": ACADEMIC_YEAR_END,
            }
        ).insert(ignore_permissions=True)

    student = _ensure_education_student(api, student_user)
    enrollments = api.get_all(
        "Program Enrollment",
        filters={"student": student, "program": EDUCATION_PROGRAM, "docstatus": ["<", 2]},
        fields=["name", "docstatus"],
        limit_page_length=2,
    )
    if len(enrollments) > 1:
        raise LmsFixtureError("fixture program enrollment is ambiguous")
    if enrollments:
        enrollment_name = enrollments[0].get("name")
        if _int(enrollments[0].get("docstatus")) == 0:
            api.get_doc("Program Enrollment", enrollment_name).submit()
    else:
        enrollment = api.get_doc(
            {
                "doctype": "Program Enrollment",
                "student": student,
                "program": EDUCATION_PROGRAM,
                "academic_year": ACADEMIC_YEAR,
                "enrollment_date": ENROLLMENT_DATE,
                "courses": [{"course": EDUCATION_COURSE, "course_name": EDUCATION_COURSE}],
            }
        )
        enrollment.insert(ignore_permissions=True)
        enrollment.submit()
        enrollment_name = enrollment.name
    return {
        "installed": True,
        "course": EDUCATION_COURSE,
        "link_field": link_field,
        "linked_lms_course": lms_course if link_field else None,
        "program": EDUCATION_PROGRAM,
        "academic_year": ACADEMIC_YEAR,
        "student": student,
        "program_enrollment": enrollment_name,
    }


def _is_fixture_academic_year(document: Any) -> bool:
    """The Academic Year has no free-text field: its marker is name + exact dates."""

    # Frappe returns ``datetime.date``; ``str()`` of one is ISO, as written.
    return (
        str(document.get("year_start_date") or "") == ACADEMIC_YEAR_START
        and str(document.get("year_end_date") or "") == ACADEMIC_YEAR_END
    )


def _ensure_education_student(api: Any, user: str) -> str:
    rows = api.get_all("Student", filters={"user": user}, fields=["name", "first_name"], limit_page_length=2)
    if len(rows) > 1:
        raise LmsFixtureError("fixture Education student is ambiguous")
    if rows:
        if rows[0].get("first_name") != FIXTURE_FIRST_NAME:
            raise LmsFixtureError("refusing a non-fixture Education student")
        return rows[0]["name"]
    return api.get_doc(
        {
            "doctype": "Student",
            "first_name": FIXTURE_FIRST_NAME,
            "last_name": "Student B",
            "student_email_id": user,
            "user": user,
        }
    ).insert(ignore_permissions=True).name


# --- uninstall --------------------------------------------------------------


_DELETE_SAVEPOINT = "rag_lms_fixture_delete"


def uninstall_lms_fixture() -> dict:
    """Delete only the fixture's own records; keep and report anything still depended on."""

    api = _require_enabled()
    removed: dict[str, list[str]] = {}
    kept: list[dict[str, str]] = []

    def delete(doctype: str, name: str, *, force: bool = False) -> bool:
        # Frappe runs a document's on_trash hooks before its link check, so a
        # delete refused for a link has already done their work: Raven's User
        # on_trash drops the user's channel memberships, which left the kept
        # students unable to post in their own DM (P5 rehearsal).  Undo it.
        api.db.savepoint(_DELETE_SAVEPOINT)
        try:
            api.delete_doc(doctype, name, force=force, ignore_permissions=True, delete_permanently=True)
        except getattr(api, "LinkExistsError", ()) as error:  # noqa: PERF203
            api.db.rollback(save_point=_DELETE_SAVEPOINT)
            kept.append({"doctype": doctype, "name": name, "reason": type(error).__name__})
            return False
        removed.setdefault(doctype, []).append(name)
        return True

    if all(_installed(api, doctype) for doctype in _EDUCATION_DOCTYPES):
        _uninstall_education(api, delete, kept)
    if _installed(api, "LMS Course"):
        for course in api.get_all("LMS Course", filters={"tags": FIXTURE_TAG}, pluck="name"):
            _uninstall_course(api, course, delete, kept)
    for user in FIXTURE_USERS:
        if api.db.exists("User", user):
            if getattr(api.get_doc("User", user), "first_name", None) != FIXTURE_FIRST_NAME:
                kept.append({"doctype": "User", "name": user, "reason": "not a fixture user"})
                continue
            delete("User", user)
    api.db.commit()
    return {"fixture": FIXTURE_TAG, "removed": removed, "kept": kept}


def _uninstall_education(api: Any, delete, kept: list) -> None:
    for student in api.get_all("Student", filters={"user": ["in", list(FIXTURE_USERS)]}, fields=["name", "first_name"]):
        if student.get("first_name") != FIXTURE_FIRST_NAME:
            continue
        foreign = api.get_all(
            "Program Enrollment",
            filters={"student": student["name"], "program": ["!=", EDUCATION_PROGRAM]},
            pluck="name",
        )
        for name in api.get_all(
            "Program Enrollment", filters={"student": student["name"], "program": EDUCATION_PROGRAM}, pluck="name"
        ):
            enrollment = api.get_doc("Program Enrollment", name)
            if _int(enrollment.get("docstatus")) == 1:
                enrollment.cancel()
            if _installed(api, "Course Enrollment"):
                for course_enrollment in api.get_all(
                    "Course Enrollment", filters={"program_enrollment": name}, pluck="name"
                ):
                    delete("Course Enrollment", course_enrollment)
            delete("Program Enrollment", name)
        if foreign:
            kept.append({"doctype": "Student", "name": student["name"], "reason": "non-fixture program enrollment"})
            continue
        delete("Student", student["name"])
    if api.db.exists("Program", EDUCATION_PROGRAM):
        if api.get_doc("Program", EDUCATION_PROGRAM).get("program_abbreviation") == EDUCATION_PROGRAM_MARKER:
            delete("Program", EDUCATION_PROGRAM)
    if api.db.exists("Course", EDUCATION_COURSE):
        if api.get_doc("Course", EDUCATION_COURSE).get("description") == FIXTURE_TAG:
            delete("Course", EDUCATION_COURSE)
    if api.db.exists("Academic Year", ACADEMIC_YEAR):
        if _is_fixture_academic_year(api.get_doc("Academic Year", ACADEMIC_YEAR)):
            delete("Academic Year", ACADEMIC_YEAR)
        else:
            kept.append({"doctype": "Academic Year", "name": ACADEMIC_YEAR, "reason": "not a fixture academic year"})


def _uninstall_course(api: Any, course: str, delete, kept: list) -> None:
    document = api.get_doc("LMS Course", course)
    spec = next((item for item in COURSES if item.title == document.get("title")), None)
    if spec is None:
        kept.append({"doctype": "LMS Course", "name": course, "reason": "tagged, but not a fixture course title"})
        return
    chapter_titles = {chapter.title: {lesson.title for lesson in chapter.lessons} for chapter in spec.chapters}

    # The fixture's own chapters and lessons are named by (course, title) and
    # (chapter, title); anything else under the course is someone else's.
    chapter_rows = api.get_all("Course Chapter", filters={"course": course}, fields=["name", "title"])
    chapters = [row["name"] for row in chapter_rows if row.get("title") in chapter_titles]
    foreign = [row["name"] for row in chapter_rows if row.get("title") not in chapter_titles]
    lesson_rows = {row["name"]: row for row in api.get_all("Course Lesson", filters={"course": course}, fields=["name", "title", "chapter"])}
    if chapters:
        for row in api.get_all("Course Lesson", filters={"chapter": ["in", chapters]}, fields=["name", "title", "chapter"]):
            lesson_rows.setdefault(row["name"], row)
    titles_by_chapter = {row["name"]: chapter_titles[row["title"]] for row in chapter_rows if row["name"] in chapters}
    lessons = [
        name for name, row in lesson_rows.items()
        if row.get("title") in titles_by_chapter.get(row.get("chapter"), ())
    ]
    foreign += [name for name in lesson_rows if name not in lessons]
    # A reference row pointing outside the fixture's records is foreign too.
    foreign += [
        row.chapter for row in (document.get("chapters") or ()) if getattr(row, "chapter", None) not in chapters
    ]
    chapter_documents = {name: api.get_doc("Course Chapter", name) for name in chapters}
    foreign += [
        row.lesson
        for chapter in chapter_documents.values()
        for row in (chapter.get("lessons") or ())
        if getattr(row, "lesson", None) not in lessons
    ]

    enrollments = api.get_all("LMS Enrollment", filters={"course": course}, fields=["name", "member"])
    progress = (
        api.get_all("LMS Course Progress", filters={"course": course}, fields=["name", "member"])
        if _installed(api, "LMS Course Progress")
        else []
    )
    files = (
        api.get_all(
            "File",
            filters={"attached_to_doctype": "Course Lesson", "attached_to_name": ["in", list(lesson_rows)]},
            fields=["name", "file_name"],
        )
        if lesson_rows
        else []
    )
    foreign += (
        [row["name"] for row in enrollments if row.get("member") not in FIXTURE_USERS]
        + [row["name"] for row in progress if row.get("member") not in FIXTURE_USERS]
        + [row["name"] for row in files if not str(row.get("file_name") or "").startswith(FIXTURE_FILE_PREFIX)]
    )
    if foreign:
        kept.append({"doctype": "LMS Course", "name": course, "reason": "non-fixture records depend on it"})
        return
    for row in progress:
        delete("LMS Course Progress", row["name"])
    for row in enrollments:
        delete("LMS Enrollment", row["name"])
    for row in files:
        delete("File", row["name"])
    # Chapter and Lesson References are child rows that link the documents
    # both ways.  Empty them first so nothing is deleted with ``force``: a
    # record the fixture does not know (a batch, a certificate, a quiz
    # submission) still stops the delete, and is reported in ``kept``.
    for chapter in chapter_documents.values():
        if chapter.get("lessons"):
            chapter.set("lessons", [])
            chapter.save(ignore_permissions=True)
    # Saving a chapter touches its course, so the copy read above is stale:
    # read the course again before emptying its own references, or its save
    # raises TimestampMismatchError (found by the P5 production rehearsal).
    document = api.get_doc("LMS Course", course)
    if document.get("chapters"):
        document.set("chapters", [])
        document.save(ignore_permissions=True)
    for lesson in lessons:
        delete("Course Lesson", lesson)
    for chapter in chapters:
        delete("Course Chapter", chapter)
    delete("LMS Course", course)


# --- synthetic file bytes (standard library only) ---------------------------


def file_bytes(spec: FileSpec) -> bytes:
    if spec.kind == "pdf":
        return pdf_bytes(spec.text)
    if spec.kind == "pptx":
        return pptx_bytes(spec.text)
    if spec.kind == "png":
        return png_bytes()
    raise LmsFixtureError(f"unknown fixture file kind: {spec.kind}")


def _pdf_text(line: str) -> str:
    if not line.isascii():
        raise LmsFixtureError("fixture PDF text is ASCII only (Helvetica, no embedded font)")
    return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def pdf_bytes(pages: tuple[tuple[str, ...], ...]) -> bytes:
    """A valid text PDF: one Helvetica text block per page, exact xref offsets."""

    if not pages:
        raise LmsFixtureError("fixture PDF needs at least one page")
    objects: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    }
    kids = []
    for index, lines in enumerate(pages):
        page_id, content_id = 4 + 2 * index, 5 + 2 * index
        kids.append(f"{page_id} 0 R")
        stream = ("BT /F1 12 Tf 16 TL 72 740 Td " + " ".join(f"({_pdf_text(line)}) '" for line in lines) + " ET").encode("ascii")
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
        ).encode("ascii")
        objects[content_id] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
    objects[2] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode("ascii")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for number in sorted(objects):
        offsets[number] = out.tell()
        out.write(b"%d 0 obj\n" % number + objects[number] + b"\nendobj\n")
    xref = out.tell()
    size = max(objects) + 1
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % size)
    for number in range(1, size):
        out.write(b"%010d 00000 n \n" % offsets[number])
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref))
    return out.getvalue()


def png_bytes() -> bytes:
    """A 2x2 RGB PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\xc0\x30\x30" * 2 for _ in range(2))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


_NS = (
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
)
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_PML = "application/vnd.openxmlformats-officedocument.presentationml"
_XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_EMPTY_TREE = (
    '<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
    '<p:grpSpPr/>{shapes}</p:spTree>'
)


def _rels(entries: list[tuple[str, str, str]]) -> str:
    body = "".join(f'<Relationship Id="{rid}" Type="{_REL}/{kind}" Target="{target}"/>' for rid, kind, target in entries)
    return f'{_XML_DECL}<Relationships xmlns="{_PKG_REL}">{body}</Relationships>'


def _text_shape(shape_id: int, name: str, y: int, height: int, lines: tuple[str, ...]) -> str:
    paragraphs = "".join(f'<a:p><a:r><a:rPr lang="ar-EG"/><a:t>{_xml_escape(line)}</a:t></a:r></a:p>' for line in lines)
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{name}"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
        f'<p:spPr><a:xfrm><a:off x="457200" y="{y}"/><a:ext cx="8229600" cy="{height}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
        f'<p:txBody><a:bodyPr/><a:lstStyle/>{paragraphs}</p:txBody></p:sp>'
    )


_THEME = (
    f'{_XML_DECL}<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Fixture">'
    '<a:themeElements><a:clrScheme name="Fixture">'
    '<a:dk1><a:srgbClr val="000000"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
    '<a:dk2><a:srgbClr val="1F497D"/></a:dk2><a:lt2><a:srgbClr val="EEECE1"/></a:lt2>'
    '<a:accent1><a:srgbClr val="4F81BD"/></a:accent1><a:accent2><a:srgbClr val="C0504D"/></a:accent2>'
    '<a:accent3><a:srgbClr val="9BBB59"/></a:accent3><a:accent4><a:srgbClr val="8064A2"/></a:accent4>'
    '<a:accent5><a:srgbClr val="4BACC6"/></a:accent5><a:accent6><a:srgbClr val="F79646"/></a:accent6>'
    '<a:hlink><a:srgbClr val="0000FF"/></a:hlink><a:folHlink><a:srgbClr val="800080"/></a:folHlink>'
    '</a:clrScheme><a:fontScheme name="Fixture">'
    '<a:majorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont>'
    '</a:fontScheme><a:fmtScheme name="Fixture">'
    '<a:fillStyleLst>' + '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>' * 3 + '</a:fillStyleLst>'
    '<a:lnStyleLst>' + '<a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>' * 3 + '</a:lnStyleLst>'
    '<a:effectStyleLst>' + '<a:effectStyle><a:effectLst/></a:effectStyle>' * 3 + '</a:effectStyleLst>'
    '<a:bgFillStyleLst>' + '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>' * 3 + '</a:bgFillStyleLst>'
    '</a:fmtScheme></a:themeElements></a:theme>'
)


def pptx_bytes(slides: tuple[tuple[str, ...], ...]) -> bytes:
    """A minimal valid PPTX (master, layout, theme, one text box per slide)."""

    if not slides:
        raise LmsFixtureError("fixture PPTX needs at least one slide")
    parts: dict[str, str] = {}
    overrides = [
        ("/ppt/presentation.xml", f"{_PML}.presentation.main+xml"),
        ("/ppt/slideMasters/slideMaster1.xml", f"{_PML}.slideMaster+xml"),
        ("/ppt/slideLayouts/slideLayout1.xml", f"{_PML}.slideLayout+xml"),
        ("/ppt/theme/theme1.xml", "application/vnd.openxmlformats-officedocument.theme+xml"),
    ]
    presentation_rels = [("rId1", "slideMaster", "slideMasters/slideMaster1.xml"), ("rId2", "theme", "theme/theme1.xml")]
    slide_ids = []
    for index, lines in enumerate(slides, start=1):
        title, *body = lines
        shapes = _text_shape(2, "Title 1", 274638, 1143000, (title,))
        if body:
            shapes += _text_shape(3, "Body 2", 1600200, 4525963, tuple(body))
        parts[f"ppt/slides/slide{index}.xml"] = (
            f'{_XML_DECL}<p:sld {_NS}><p:cSld>{_EMPTY_TREE.format(shapes=shapes)}</p:cSld>'
            '<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>'
        )
        parts[f"ppt/slides/_rels/slide{index}.xml.rels"] = _rels([("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml")])
        overrides.append((f"/ppt/slides/slide{index}.xml", f"{_PML}.slide+xml"))
        rid = f"rId{index + 2}"
        presentation_rels.append((rid, "slide", f"slides/slide{index}.xml"))
        slide_ids.append(f'<p:sldId id="{255 + index}" r:id="{rid}"/>')
    content_types = "".join(f'<Override PartName="{part}" ContentType="{kind}"/>' for part, kind in overrides)
    parts["[Content_Types].xml"] = (
        f'{_XML_DECL}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Default Extension="xml" ContentType="application/xml"/>{content_types}</Types>'
    )
    parts["_rels/.rels"] = _rels([("rId1", "officeDocument", "ppt/presentation.xml")])
    parts["ppt/presentation.xml"] = (
        f'{_XML_DECL}<p:presentation {_NS}>'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f'<p:sldIdLst>{"".join(slide_ids)}</p:sldIdLst>'
        '<p:sldSz cx="9144000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>'
    )
    parts["ppt/_rels/presentation.xml.rels"] = _rels(presentation_rels)
    parts["ppt/slideMasters/slideMaster1.xml"] = (
        f'{_XML_DECL}<p:sldMaster {_NS}><p:cSld>{_EMPTY_TREE.format(shapes="")}</p:cSld>'
        '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
        'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
        '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst></p:sldMaster>'
    )
    parts["ppt/slideMasters/_rels/slideMaster1.xml.rels"] = _rels(
        [("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"), ("rId2", "theme", "../theme/theme1.xml")]
    )
    parts["ppt/slideLayouts/slideLayout1.xml"] = (
        f'{_XML_DECL}<p:sldLayout {_NS} type="blank" preserve="1"><p:cSld name="Blank">'
        f'{_EMPTY_TREE.format(shapes="")}</p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>'
    )
    parts["ppt/slideLayouts/_rels/slideLayout1.xml.rels"] = _rels([("rId1", "slideMaster", "../slideMasters/slideMaster1.xml")])
    parts["ppt/theme/theme1.xml"] = _THEME

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        # Fixed order and timestamp: the same slides give the same bytes.
        for path in ["[Content_Types].xml", "_rels/.rels"] + sorted(set(parts) - {"[Content_Types].xml", "_rels/.rels"}):
            info = zipfile.ZipInfo(path, date_time=(2026, 10, 12, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, parts[path].encode("utf-8"))
    return out.getvalue()
