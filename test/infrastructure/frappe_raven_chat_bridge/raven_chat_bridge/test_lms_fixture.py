"""The synthetic LMS fixture (M13 T17a), driven through an in-memory Frappe facade."""

from __future__ import annotations

import ast
import copy
import datetime
import io
import json
import re
import tempfile
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from infrastructure.frappe_raven_chat_bridge.raven_chat_bridge import library_fixture, lms_fixture

_BRIDGE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge"
_LMS_DOCTYPES = {
    "LMS Course", "Course Chapter", "Course Lesson", "LMS Enrollment", "LMS Course Progress", "File", "User", "Role",
}
_EDUCATION_DOCTYPES = {"Course", "Program", "Academic Year", "Student", "Program Enrollment", "Course Enrollment"}


class _Row(SimpleNamespace):
    def get(self, field, default=None):
        return getattr(self, field, default)


class _Doc:
    def __init__(self, api, values):
        self._api = api
        self.name = None
        self.docstatus = 0
        for field, value in values.items():
            self.set(field, value)

    def get(self, field, default=None):
        return getattr(self, field, default)

    def set(self, field, value):
        if isinstance(value, list):
            value = [_Row(**row, idx=index) for index, row in enumerate(value, start=1)]
        setattr(self, field, value)

    def append(self, table, row):
        rows = list(getattr(self, table, None) or [])
        rows.append(_Row(**row, idx=len(rows) + 1))
        setattr(self, table, rows)

    def insert(self, *, ignore_permissions):
        assert ignore_permissions is True
        self._api._insert(self)
        return self

    def save(self, *, ignore_permissions):
        assert ignore_permissions is True
        assert self._api.store[self.doctype].get(self.name) is self
        if self.doctype == "Course Lesson" and isinstance(getattr(self, "content", None), str):
            # Like the LMS's ``sanitize_editorjs``: the stored text is re-serialised.
            parsed = json.loads(self.content)
            parsed["time"] = 1760000000000
            self.content = json.dumps(parsed)
        self._api.saves.append((self.doctype, self.name))
        return self

    def submit(self):
        assert self.docstatus == 0
        self.docstatus = 1
        self._api.saves.append((self.doctype, self.name))

    def cancel(self):
        assert self.docstatus == 1
        self.docstatus = 2

    def add_roles(self, *roles):
        for role in roles:
            self.append("roles", {"role": role})
        self._api.saves.append((self.doctype, self.name))


def _matches(doc, filters) -> bool:
    for field, expected in (filters or {}).items():
        actual = doc.get(field)
        if isinstance(expected, list):
            operator, operand = expected
            if operator == "in" and actual not in operand:
                return False
            if operator == "!=" and actual == operand:
                return False
            if operator == "<" and not actual < operand:
                return False
        elif actual != expected:
            return False
    return True


class _Database:
    def __init__(self, api):
        self.api = api
        self.commits = 0
        self.savepoints: dict[str, dict] = {}
        self.rollbacks: list[str] = []

    def exists(self, doctype, name):
        if doctype == "DocType":
            return name in self.api.doctypes
        if isinstance(name, dict):
            return any(_matches(doc, name) for doc in self.api.store[doctype].values())
        return name in self.api.store[doctype]

    def get_value(self, doctype, filters, fieldname="name"):
        for doc in self.api.store[doctype].values():
            if _matches(doc, filters):
                return doc.get(fieldname)
        return None

    def commit(self):
        self.commits += 1

    def savepoint(self, name):
        self.savepoints[name] = {doctype: dict(docs) for doctype, docs in self.api.store.items()}

    def rollback(self, *, save_point):
        saved = self.savepoints[save_point]
        self.api.store.clear()
        self.api.store.update({doctype: dict(docs) for doctype, docs in saved.items()})
        self.rollbacks.append(save_point)


# Who links whom, for the non-``force`` delete: (doctype, field, child table or None).
_LINKS = {
    "LMS Course": [("Course Chapter", "course", None), ("Course Lesson", "course", None),
                   ("LMS Enrollment", "course", None), ("LMS Course Progress", "course", None),
                   ("Course", "lms_course", None), ("Course", "custom_lms_course", None)],
    "Course Chapter": [("Course Lesson", "chapter", None), ("LMS Course", "chapter", "chapters")],
    "Course Lesson": [("Course Chapter", "lesson", "lessons"), ("LMS Enrollment", "current_lesson", None)],
    "Academic Year": [("Program Enrollment", "academic_year", None)],
}


class _Frappe:
    LinkExistsError = type("LinkExistsError", (Exception,), {})
    site_root: Path | None = None

    def __init__(self, *, conf=None, doctypes=None, fields=None, common=None, site=lms_fixture.FIXTURE_SITE):
        site_conf = {lms_fixture.FIXTURE_ENABLED_CONF: True} if conf is None else conf
        # ``frappe.conf`` is common_site_config.json merged with site_config.json.
        self.conf = {**(common or {}), **site_conf}
        self.local = SimpleNamespace(site=site)
        self.site_dir = Path(tempfile.mkdtemp(dir=self.site_root))
        (self.site_dir / "site_config.json").write_text(json.dumps(site_conf), encoding="utf-8")
        self.doctypes = set(_LMS_DOCTYPES | _EDUCATION_DOCTYPES if doctypes is None else doctypes)
        self.fields = {"Course Lesson": {"body", "content"}, "Course": {"lms_course"}} if fields is None else fields
        self.store: dict[str, dict[str, _Doc]] = defaultdict(dict)
        self.db = _Database(self)
        self.inserted: list[tuple[str, str]] = []
        self.saves: list[tuple[str, str]] = []
        self.deleted: list[tuple[str, str, bool]] = []
        self.linked_users: set[str] = set()
        self.counter = 0
        self.seed({"doctype": "Role", "role_name": lms_fixture.STUDENT_ROLE})

    def seed(self, values):
        return self.get_doc(values).insert(ignore_permissions=True)

    def get_site_path(self, *parts):
        return str(self.site_dir.joinpath(*parts))

    def get_meta(self, doctype):
        return SimpleNamespace(has_field=lambda field: field in self.fields.get(doctype, set()))

    def get_doc(self, *args):
        if len(args) == 2:
            return self.store[args[0]][args[1]]
        values = dict(args[0])
        doc = _Doc(self, values)
        return doc

    def _insert(self, doc):
        self.counter += 1
        values = doc.__dict__
        by_field = {
            "User": "email", "Course": "course_name", "Program": "program_name",
            "Academic Year": "academic_year_name", "Role": "role_name",
        }
        if doc.doctype in by_field:
            name = values[by_field[doc.doctype]]
        elif doc.doctype == "LMS Course":
            name = re.sub(r"[^a-z0-9]+", "-", doc.title.lower()).strip("-") or f"course-{self.counter}"
        elif doc.doctype in {"Course Chapter", "Course Lesson"}:
            name = f"{self.counter:04d} {doc.title}"
        else:
            name = f"{doc.doctype}-{self.counter:04d}"
        assert name not in self.store[doc.doctype], (doc.doctype, name)
        if doc.doctype == "File":
            doc.file_url = ("/private/files/" if doc.is_private else "/files/") + doc.file_name
        if doc.doctype == "User":
            doc.roles = list(getattr(doc, "roles", None) or [])
        doc.name = name
        self.store[doc.doctype][name] = doc
        self.inserted.append((doc.doctype, name))

    def get_all(self, doctype, filters=None, fields=None, pluck=None, limit_page_length=None, order_by=None):
        docs = [doc for doc in self.store[doctype].values() if _matches(doc, filters)]
        if pluck:
            return [doc.get(pluck) for doc in docs]
        return [{field: doc.get(field) for field in (fields or ["name"])} for doc in docs]

    def delete_doc(self, doctype, name, *, force=False, ignore_permissions=False, delete_permanently=False):
        assert ignore_permissions is True and delete_permanently is True
        if doctype == "User":
            # Frappe runs on_trash before the link check; Raven's User on_trash
            # removes the user's channel memberships.
            for key, member in list(self.store["Raven Channel Member"].items()):
                if member.get("user_id") == name:
                    del self.store["Raven Channel Member"][key]
        if doctype == "User" and name in self.linked_users and not force:
            raise self.LinkExistsError(name)
        if not force:
            for source, field, table in _LINKS.get(doctype, ()):
                for doc in self.store[source].values():
                    rows = (doc.get(table) or ()) if table else (doc,)
                    if any(row.get(field) == name for row in rows):
                        raise self.LinkExistsError(f"{doctype} {name} is linked from {source} {doc.name}")
        del self.store[doctype][name]
        self.deleted.append((doctype, name, force))

    def snapshot(self):
        return {doctype: sorted(docs) for doctype, docs in self.store.items() if docs}


@pytest.fixture(autouse=True)
def _isolated_bench(monkeypatch, tmp_path):
    monkeypatch.setenv(lms_fixture.FIXTURE_OPT_IN, lms_fixture.FIXTURE_OPT_IN_VALUE)
    monkeypatch.setattr(_Frappe, "site_root", tmp_path)


@pytest.fixture
def fake(monkeypatch):
    api = _Frappe()
    monkeypatch.setattr(lms_fixture, "frappe", api)
    return api


def _course(summary, key):
    return next(course for course in summary["courses"] if course["key"] == key)


def _lessons(api, course):
    return [doc for doc in api.store["Course Lesson"].values() if doc.course == course]


# --- the gate ---------------------------------------------------------------


@pytest.mark.parametrize("value", [None, False, 0, "true", "1", "yes", 2])
def test_the_fixture_is_off_unless_site_config_sets_the_flag_to_true(monkeypatch, value):
    conf = {} if value is None else {lms_fixture.FIXTURE_ENABLED_CONF: value}
    api = _Frappe(conf=conf)
    monkeypatch.setattr(lms_fixture, "frappe", api)
    before = list(api.inserted)

    with pytest.raises(lms_fixture.LmsFixtureError, match="disabled"):
        lms_fixture.install_lms_fixture()
    with pytest.raises(lms_fixture.LmsFixtureError, match="disabled"):
        lms_fixture.uninstall_lms_fixture()

    assert api.inserted == before
    assert api.deleted == [] and api.db.commits == 0


def test_the_flag_accepts_json_true_and_one(monkeypatch):
    for value in (True, 1):
        api = _Frappe(conf={lms_fixture.FIXTURE_ENABLED_CONF: value})
        monkeypatch.setattr(lms_fixture, "frappe", api)
        assert lms_fixture.install_lms_fixture()["fixture"] == lms_fixture.FIXTURE_TAG


def _refused_without_writes(api, match):
    with pytest.raises(lms_fixture.LmsFixtureError, match=match):
        lms_fixture.install_lms_fixture()
    with pytest.raises(lms_fixture.LmsFixtureError, match=match):
        lms_fixture.uninstall_lms_fixture()
    assert api.deleted == [] and api.db.commits == 0
    assert set(api.store) == {"Role"}


def test_a_bench_wide_flag_in_common_site_config_alone_is_refused(monkeypatch):
    api = _Frappe(conf={}, common={lms_fixture.FIXTURE_ENABLED_CONF: True})
    assert api.conf[lms_fixture.FIXTURE_ENABLED_CONF] is True  # frappe.conf would say yes
    monkeypatch.setattr(lms_fixture, "frappe", api)
    _refused_without_writes(api, "disabled")


@pytest.mark.parametrize("site", ["university.example.edu", "raven.localhost.evil", "", None])
def test_any_site_but_the_isolated_one_is_refused_even_with_the_flag(monkeypatch, site):
    api = _Frappe(site=site)
    monkeypatch.setattr(lms_fixture, "frappe", api)
    _refused_without_writes(api, "limited to the isolated site")


@pytest.mark.parametrize("value", [None, "", "1", "true", "isolated-marker "])
def test_the_environment_opt_in_must_be_the_exact_literal(monkeypatch, fake, value):
    if value is None:
        monkeypatch.delenv(lms_fixture.FIXTURE_OPT_IN)
    else:
        monkeypatch.setenv(lms_fixture.FIXTURE_OPT_IN, value)
    _refused_without_writes(fake, lms_fixture.FIXTURE_OPT_IN)


@pytest.mark.parametrize("text", [None, "{not json", "[true]"])
def test_a_missing_or_unreadable_site_config_is_refused(fake, text):
    path = fake.site_dir / "site_config.json"
    if text is None:
        path.unlink()
    else:
        path.write_text(text, encoding="utf-8")
    _refused_without_writes(fake, "disabled")


def test_the_isolated_site_is_the_library_fixtures_site():
    assert lms_fixture.FIXTURE_SITE == library_fixture.FIXTURE_SITE == "raven.localhost"


def _docstring_commands():
    return [line.strip() for line in (lms_fixture.__doc__ or "").splitlines() if line.strip().startswith(("bench ", "RAVEN_"))]


def test_the_documented_set_config_values_parse_like_bench_does(monkeypatch):
    """``bench set-config --parse`` runs ``ast.literal_eval``: ``true`` would be an error."""

    values = {}
    for command in _docstring_commands():
        if " set-config" not in command:
            continue
        words = command.split()
        assert "--parse" in words and words[-2] == lms_fixture.FIXTURE_ENABLED_CONF, command
        assert words[words.index("--site") + 1] == lms_fixture.FIXTURE_SITE
        values[len(values)] = ast.literal_eval(words[-1])
    assert values == {0: True, 1: False}
    with pytest.raises(ValueError):
        ast.literal_eval("true")
    for value, allowed in ((values[0], True), (values[1], False)):
        api = _Frappe(conf={lms_fixture.FIXTURE_ENABLED_CONF: value})
        monkeypatch.setattr(lms_fixture, "frappe", api)
        if allowed:
            assert lms_fixture.install_lms_fixture()["fixture"] == lms_fixture.FIXTURE_TAG
        else:
            _refused_without_writes(api, "disabled")


def test_the_documented_execute_commands_carry_the_opt_in_and_the_site():
    executes = [command for command in _docstring_commands() if " execute " in command]
    assert [command.rsplit(".", 1)[-1] for command in executes] == ["install_lms_fixture", "uninstall_lms_fixture"]
    for command in executes:
        assert command.startswith(f"{lms_fixture.FIXTURE_OPT_IN}={lms_fixture.FIXTURE_OPT_IN_VALUE} bench --site {lms_fixture.FIXTURE_SITE} ")


def test_the_fixture_refuses_without_frappe(monkeypatch):
    monkeypatch.setattr(lms_fixture, "frappe", None)
    with pytest.raises(lms_fixture.LmsFixtureError, match="unavailable"):
        lms_fixture.install_lms_fixture()


def test_no_function_is_whitelisted_for_http():
    source = (_BRIDGE / "lms_fixture.py").read_text(encoding="utf-8")
    functions = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.FunctionDef)]
    assert {"install_lms_fixture", "uninstall_lms_fixture"} <= {node.name for node in functions}
    decorators = {ast.unparse(decorator) for node in functions for decorator in node.decorator_list}
    assert decorators == {"property"}
    assert "lms_fixture" not in (_BRIDGE / "hooks.py").read_text(encoding="utf-8")
    assert "bench --site raven.localhost execute raven_chat_bridge.lms_fixture.install_lms_fixture" in source


def test_the_fixture_refuses_a_site_without_lms(monkeypatch):
    api = _Frappe(doctypes=_LMS_DOCTYPES - {"Course Lesson"})
    monkeypatch.setattr(lms_fixture, "frappe", api)
    with pytest.raises(lms_fixture.LmsFixtureError, match="Course Lesson"):
        lms_fixture.install_lms_fixture()
    assert api.db.commits == 0


# --- what it creates ----------------------------------------------------------


def test_install_creates_the_published_upcoming_and_draft_courses(fake):
    summary = lms_fixture.install_lms_fixture()

    courses = {doc.name: doc for doc in fake.store["LMS Course"].values()}
    assert len(courses) == 4 and all(doc.tags == lms_fixture.FIXTURE_TAG for doc in courses.values())
    states = {course["key"]: (course["published"], course["upcoming"], course["expected_live"]) for course in summary["courses"]}
    assert states == {"c1": (True, False, True), "c2": (True, False, True), "c3": (True, True, False), "c4": (False, False, False)}
    for course in summary["courses"]:
        doc = courses[course["name"]]
        assert (doc.published, doc.upcoming) == (int(course["published"]), int(course["upcoming"]))
        assert doc.status == ("Approved" if course["published"] else "In Progress")
        assert [row.instructor for row in doc.instructors] == [lms_fixture.FIXTURE_INSTRUCTOR]
    assert re.search(r"[؀-ۿ]", _course(summary, "c1")["title"])
    assert _course(summary, "c2")["title"].isascii()
    assert fake.db.commits == 1


class _StaleCheckingFrappe(_Frappe):
    """Frappe's optimistic lock: a document read before someone else wrote it cannot be saved.

    On a real bench (LMS 2.63) inserting a ``Course Chapter`` writes its
    ``LMS Course`` (the chapter references), so a course read before its
    chapters were created raised ``TimestampMismatchError`` on save (T17).
    """

    TimestampMismatchError = type("TimestampMismatchError", (Exception,), {})

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.versions: dict[tuple[str, str], int] = defaultdict(int)

    def get_doc(self, *args):
        doc = super().get_doc(*args)
        if len(args) == 2:
            doc._loaded_version = self.versions[(args[0], args[1])]
        return doc

    def _insert(self, doc):
        super()._insert(doc)
        doc._loaded_version = 0
        if doc.doctype == "Course Chapter":
            self.versions[("LMS Course", doc.course)] += 1

    def check_save(self, doc):
        if getattr(doc, "_loaded_version", 0) != self.versions[(doc.doctype, doc.name)]:
            raise self.TimestampMismatchError(f"{doc.name} ({doc.doctype}) has been modified after you have opened it")
        self.versions[(doc.doctype, doc.name)] += 1
        doc._loaded_version = self.versions[(doc.doctype, doc.name)]


def test_a_course_is_read_again_after_its_chapters_are_created(monkeypatch):
    api = _StaleCheckingFrappe()
    monkeypatch.setattr(lms_fixture, "frappe", api)
    original_save = _Doc.save

    def save(self, *, ignore_permissions):
        api.check_save(self)
        return original_save(self, ignore_permissions=ignore_permissions)

    monkeypatch.setattr(_Doc, "save", save)
    summary = lms_fixture.install_lms_fixture()

    for course in summary["courses"]:
        doc = api.store["LMS Course"][course["name"]]
        assert [row.chapter for row in doc.chapters] == [chapter["name"] for chapter in course["chapters"]]
    assert lms_fixture.install_lms_fixture() == summary


class _ChapterSaveTouchesCourse(_StaleCheckingFrappe):
    """LMS also writes the course when one of its chapters is saved (found by the P5 rehearsal)."""

    def check_save(self, doc):
        super().check_save(doc)
        if doc.doctype == "Course Chapter":
            self.versions[("LMS Course", doc.course)] += 1


def test_a_course_is_read_again_after_its_chapters_are_emptied_on_uninstall(monkeypatch):
    api = _ChapterSaveTouchesCourse()
    monkeypatch.setattr(lms_fixture, "frappe", api)
    original_save = _Doc.save

    def save(self, *, ignore_permissions):
        api.check_save(self)
        return original_save(self, ignore_permissions=ignore_permissions)

    monkeypatch.setattr(_Doc, "save", save)
    summary = lms_fixture.install_lms_fixture()
    result = lms_fixture.uninstall_lms_fixture()

    assert result["kept"] == []
    assert sorted(result["removed"]["LMS Course"]) == sorted(course["name"] for course in summary["courses"])
    assert not api.store.get("LMS Course")


def test_published_courses_have_ordered_chapters_and_lessons(fake):
    summary = lms_fixture.install_lms_fixture()

    for key in ("c1", "c2"):
        course = _course(summary, key)
        doc = fake.store["LMS Course"][course["name"]]
        assert len(course["chapters"]) == 2
        assert [(row.chapter, row.idx) for row in doc.chapters] == [
            (chapter["name"], index) for index, chapter in enumerate(course["chapters"], start=1)
        ]
        for chapter in course["chapters"]:
            assert 2 <= len(chapter["lessons"]) <= 3
            chapter_doc = fake.store["Course Chapter"][chapter["name"]]
            assert chapter_doc.course == course["name"]
            assert [(row.lesson, row.idx) for row in chapter_doc.lessons] == [
                (lesson["name"], index) for index, lesson in enumerate(chapter["lessons"], start=1)
            ]
            for lesson in chapter["lessons"]:
                lesson_doc = fake.store["Course Lesson"][lesson["name"]]
                assert (lesson_doc.chapter, lesson_doc.course) == (chapter["name"], course["name"])
    for key in ("c3", "c4"):
        course = _course(summary, key)
        assert [len(chapter["lessons"]) for chapter in course["chapters"]] == [1]


def test_lesson_bodies_cover_arabic_english_short_and_editorjs(fake):
    summary = lms_fixture.install_lms_fixture()
    lessons = [fake.store["Course Lesson"][lesson["name"]] for course in summary["courses"] for chapter in course["chapters"] for lesson in chapter["lessons"]]

    bodies = [doc.body for doc in lessons]
    assert all("{{file:" not in body for body in bodies)
    assert any(re.search(r"[؀-ۿ]{20}", body.replace(" ", "")) for body in bodies)
    assert any(body.isascii() and len(body) > 80 for body in bodies)
    assert any(len(body) <= 10 for body in bodies)
    for key in ("c1", "c2"):
        editorjs = [doc for doc in _lessons(fake, _course(summary, key)["name"]) if doc.get("content")]
        assert len(editorjs) == 1
        content = json.loads(editorjs[0].content)
        assert {block["type"] for block in content["blocks"]} >= {"header", "paragraph", "list"}
        assert "{{file:" not in editorjs[0].content
    content_lessons = [lesson for course in summary["courses"] for chapter in course["chapters"] for lesson in chapter["lessons"] if lesson["body_field"] == "content"]
    assert len(content_lessons) == 2


def test_the_editorjs_upload_block_points_at_its_content_attachment(fake):
    summary = lms_fixture.install_lms_fixture()
    lesson = next(
        lesson for chapter in _course(summary, "c1")["chapters"] for lesson in chapter["lessons"] if lesson["body_field"] == "content"
    )
    blocks = json.loads(fake.store["Course Lesson"][lesson["name"]].content)["blocks"]
    upload = next(block for block in blocks if block["type"] == "upload")
    (attached,) = lesson["files"]
    assert upload["data"]["file_url"] == attached["file_url"]
    assert attached["attached_to_field"] == "content" and attached["file_name"].endswith(".pptx")


def test_attachments_cover_pdf_pptx_image_and_a_desk_attachment(fake):
    summary = lms_fixture.install_lms_fixture()
    files = {
        item["file_name"]: (item, lesson)
        for course in summary["courses"] for chapter in course["chapters"]
        for lesson in chapter["lessons"] for item in lesson["files"]
    }
    kinds = {name.rsplit(".", 1)[-1] for name in files}
    assert kinds == {"pdf", "pptx", "png"}

    image, _ = next(value for name, value in files.items() if name.endswith(".png"))
    assert image["attached_to_field"] == "body" and image["expected_indexable"] is False
    desk, desk_lesson = next(value for value in files.values() if value[0]["attached_to_field"] is None)
    assert desk["file_name"].endswith(".pdf") and desk["expected_indexable"] is False
    # The body links the Desk attachment, which the reader must still refuse.
    assert desk["file_url"] in fake.store["Course Lesson"][desk_lesson["name"]].body
    indexable = {name for name, (item, _) in files.items() if item["expected_indexable"]}
    assert {name.rsplit(".", 1)[-1] for name in indexable} == {"pdf", "pptx"}
    assert {item["is_private"] for item, _ in files.values()} == {True, False}
    stored = {doc.file_name: doc for doc in fake.store["File"].values()}
    assert set(stored) == set(files)
    for name, (item, lesson) in files.items():
        doc = stored[name]
        assert (doc.attached_to_doctype, doc.attached_to_name) == ("Course Lesson", lesson["name"])
        assert doc.attached_to_field == item["attached_to_field"]
        assert name.startswith(lms_fixture.FIXTURE_FILE_PREFIX)
    # Frappe dedupes equal bytes into one URL: every file must differ.
    contents = [doc.content for doc in stored.values()]
    assert len(set(contents)) == len(contents)


def test_the_generated_documents_parse_with_the_libraries_the_api_uses(fake, tmp_path):
    from PIL import Image

    from scr.stores.documents.extraction import load_pdf_documents, load_pptx_documents

    lms_fixture.install_lms_fixture()
    for doc in fake.store["File"].values():
        path = tmp_path / doc.file_name
        path.write_bytes(doc.content)
        if doc.file_name.endswith(".pdf"):
            pages = load_pdf_documents(str(path))
            assert pages and all(page.page_content.strip() for page in pages)
        elif doc.file_name.endswith(".pptx"):
            slides = load_pptx_documents(str(path))
            assert len(slides) == 2 and all(slide.page_content.strip() for slide in slides)
        else:
            image = Image.open(io.BytesIO(doc.content))
            image.verify()
            assert image.format == "PNG"


def test_the_expected_indexable_flags_follow_the_readers_own_rules():
    tree = ast.parse((_BRIDGE / "lms_read.py").read_text(encoding="utf-8"))
    values = {}
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) else None)
        if isinstance(target, ast.Name) and target.id in {"LMS_FILE_CONTENT_TYPES", "_STUDENT_ATTACHMENT_FIELDS"}:
            values[target.id] = ast.literal_eval(node.value)
    assert set(values["LMS_FILE_CONTENT_TYPES"]) == lms_fixture.INDEXABLE_EXTENSIONS
    assert set(values["_STUDENT_ATTACHMENT_FIELDS"]) == lms_fixture.STUDENT_ATTACHMENT_FIELDS


def test_two_website_students_each_enrolled_in_one_course(fake):
    summary = lms_fixture.install_lms_fixture()

    for user in lms_fixture.FIXTURE_USERS:
        doc = fake.store["User"][user]
        assert doc.user_type == "Website User" and doc.first_name == lms_fixture.FIXTURE_FIRST_NAME
        assert [row.role for row in doc.roles] == [lms_fixture.STUDENT_ROLE]
        assert user.endswith("@example.invalid")
    enrollments = sorted((doc.member, doc.course, doc.member_type) for doc in fake.store["LMS Enrollment"].values())
    assert enrollments == sorted([
        (lms_fixture.STUDENT_A, _course(summary, "c1")["name"], "Student"),
        (lms_fixture.STUDENT_B, _course(summary, "c2")["name"], "Student"),
    ])


def test_education_links_course_one_and_enrolls_student_b_in_its_program(fake):
    summary = lms_fixture.install_lms_fixture()
    education = summary["education"]

    assert education["installed"] is True and education["link_field"] == "lms_course"
    course = fake.store["Course"][lms_fixture.EDUCATION_COURSE]
    assert course.lms_course == _course(summary, "c1")["name"] == education["linked_lms_course"]
    program = fake.store["Program"][lms_fixture.EDUCATION_PROGRAM]
    assert [row.course for row in program.courses] == [lms_fixture.EDUCATION_COURSE]
    (student,) = fake.store["Student"].values()
    assert student.user == lms_fixture.STUDENT_B
    (enrollment,) = fake.store["Program Enrollment"].values()
    assert (enrollment.student, enrollment.program, enrollment.docstatus) == (student.name, program.name, 1)
    assert enrollment.academic_year == lms_fixture.ACADEMIC_YEAR
    assert [row.course for row in enrollment.courses] == [lms_fixture.EDUCATION_COURSE]


@pytest.mark.parametrize(
    ("course_fields", "expected"),
    [({"custom_lms_course"}, "custom_lms_course"), (set(), None)],
)
def test_education_link_uses_whichever_field_the_site_has(monkeypatch, course_fields, expected):
    api = _Frappe(fields={"Course Lesson": {"body", "content"}, "Course": course_fields})
    monkeypatch.setattr(lms_fixture, "frappe", api)

    education = lms_fixture.install_lms_fixture()["education"]

    course = api.store["Course"][lms_fixture.EDUCATION_COURSE]
    assert education["link_field"] == expected
    for field in lms_fixture.EDUCATION_LINK_FIELDS:
        assert course.get(field) == (education["linked_lms_course"] if field == expected else None)
    assert len(api.store["Program Enrollment"]) == 1


def test_a_site_without_education_gets_the_lms_part_only(monkeypatch):
    api = _Frappe(doctypes=_LMS_DOCTYPES)
    monkeypatch.setattr(lms_fixture, "frappe", api)

    summary = lms_fixture.install_lms_fixture()

    assert summary["education"] == {"installed": False}
    assert not any(api.store[doctype] for doctype in _EDUCATION_DOCTYPES)
    assert len(api.store["LMS Course"]) == 4


def test_without_the_content_field_every_lesson_uses_its_body(monkeypatch):
    api = _Frappe(fields={"Course Lesson": {"body"}, "Course": {"lms_course"}})
    monkeypatch.setattr(lms_fixture, "frappe", api)

    summary = lms_fixture.install_lms_fixture()

    assert summary["editorjs_content"] is False
    assert not any(doc.get("content") for doc in api.store["Course Lesson"].values())
    assert {lesson["body_field"] for course in summary["courses"] for chapter in course["chapters"] for lesson in chapter["lessons"]} == {"body"}


# --- idempotence --------------------------------------------------------------


def test_install_is_idempotent(fake):
    first = lms_fixture.install_lms_fixture()
    inserted, saves = list(fake.inserted), list(fake.saves)
    state = {doctype: {name: copy.deepcopy({k: v for k, v in doc.__dict__.items() if k != "_api"}) for name, doc in docs.items()} for doctype, docs in fake.store.items()}

    second = lms_fixture.install_lms_fixture()

    assert second == first
    assert fake.inserted == inserted and fake.saves == saves
    assert state == {doctype: {name: {k: v for k, v in doc.__dict__.items() if k != "_api"} for name, doc in docs.items()} for doctype, docs in fake.store.items()}


def test_install_repairs_a_lost_reference_order_without_new_records(fake):
    summary = lms_fixture.install_lms_fixture()
    course = fake.store["LMS Course"][_course(summary, "c1")["name"]]
    course.set("chapters", [{"chapter": row.chapter} for row in reversed(course.chapters)])
    inserted = list(fake.inserted)

    lms_fixture.install_lms_fixture()

    assert [row.chapter for row in course.chapters] == [chapter["name"] for chapter in _course(summary, "c1")["chapters"]]
    assert fake.inserted == inserted


def test_install_refuses_a_non_fixture_user_with_the_fixture_email(fake):
    fake.seed({"doctype": "User", "email": lms_fixture.STUDENT_A, "first_name": "Real", "user_type": "Website User"})
    with pytest.raises(lms_fixture.LmsFixtureError, match="non-fixture user"):
        lms_fixture.install_lms_fixture()
    assert fake.db.commits == 0


def test_install_refuses_a_non_fixture_program_with_the_fixture_name(fake):
    fake.seed({"doctype": "Program", "program_name": lms_fixture.EDUCATION_PROGRAM, "program_abbreviation": "REAL"})
    with pytest.raises(lms_fixture.LmsFixtureError, match="non-fixture Program"):
        lms_fixture.install_lms_fixture()
    assert fake.db.commits == 0


def test_a_course_with_the_same_title_but_no_marker_is_never_adopted(fake):
    title = lms_fixture.COURSES[0].title
    real = fake.seed({"doctype": "LMS Course", "title": title, "tags": "", "published": 1})

    summary = lms_fixture.install_lms_fixture()

    assert _course(summary, "c1")["name"] != real.name
    assert real.get("chapters") is None


# --- uninstall ----------------------------------------------------------------


def _seed_foreign(api):
    """Records that are not the fixture's and must survive its uninstall."""

    api.seed({"doctype": "User", "email": "someone@example.invalid", "first_name": "Someone", "user_type": "Website User"})
    other = api.seed({"doctype": "LMS Course", "title": "Real course", "tags": "", "published": 1})
    chapter = api.seed({"doctype": "Course Chapter", "title": "Real chapter", "course": other.name})
    lesson = api.seed({"doctype": "Course Lesson", "title": "Real lesson", "chapter": chapter.name, "course": other.name})
    api.seed({"doctype": "File", "file_name": "real.pdf", "is_private": 0, "attached_to_doctype": "Course Lesson",
              "attached_to_name": lesson.name, "attached_to_field": "body"})
    api.seed({"doctype": "LMS Enrollment", "course": other.name, "member": "someone@example.invalid"})
    api.seed({"doctype": "Course", "course_name": "Real Education course", "description": "real"})
    api.seed({"doctype": "Academic Year", "academic_year_name": "2026-2027"})


def test_uninstall_removes_exactly_what_install_created(fake):
    _seed_foreign(fake)
    before = fake.snapshot()
    foreign = {(doctype, name) for doctype, names in before.items() for name in names}

    lms_fixture.install_lms_fixture()
    result = lms_fixture.uninstall_lms_fixture()

    assert fake.snapshot() == before
    assert result["kept"] == []
    assert not foreign & {(doctype, name) for doctype, name, _ in fake.deleted}
    assert set(result["removed"]) >= {"LMS Course", "Course Chapter", "Course Lesson", "File", "LMS Enrollment", "User", "Program Enrollment", "Student", "Program", "Course", "Academic Year"}
    # Nothing goes with ``force``: Frappe's link check stays on for every delete.
    assert fake.deleted and all(force is False for _, _, force in fake.deleted)


def test_uninstall_without_an_install_deletes_nothing(fake):
    _seed_foreign(fake)
    before = fake.snapshot()

    result = lms_fixture.uninstall_lms_fixture()

    assert fake.snapshot() == before and fake.deleted == []
    assert result["removed"] == {}


def test_uninstall_keeps_a_course_a_real_student_enrolled_in(fake):
    summary = lms_fixture.install_lms_fixture()
    c1 = _course(summary, "c1")["name"]
    fake.seed({"doctype": "LMS Enrollment", "course": c1, "member": "someone@example.invalid"})

    result = lms_fixture.uninstall_lms_fixture()

    assert {"doctype": "LMS Course", "name": c1, "reason": "non-fixture records depend on it"} in result["kept"]
    assert c1 in fake.store["LMS Course"]
    assert all(doc.course == c1 for doc in fake.store["Course Chapter"].values())
    assert {doc.member for doc in fake.store["LMS Enrollment"].values()} == {"someone@example.invalid", lms_fixture.STUDENT_A}
    assert len(fake.store["LMS Course"]) == 1


def test_uninstall_keeps_a_user_another_record_still_links(fake):
    lms_fixture.install_lms_fixture()
    fake.linked_users.add(lms_fixture.STUDENT_B)

    result = lms_fixture.uninstall_lms_fixture()

    assert result["kept"] == [{"doctype": "User", "name": lms_fixture.STUDENT_B, "reason": "LinkExistsError"}]
    assert set(fake.store["User"]) == {lms_fixture.STUDENT_B}


def test_a_user_kept_for_a_link_keeps_what_its_on_trash_hooks_removed(fake):
    lms_fixture.install_lms_fixture()
    fake.seed({"doctype": "Raven Channel Member", "user_id": lms_fixture.STUDENT_B, "channel_id": "dm-b"})
    fake.linked_users.add(lms_fixture.STUDENT_B)

    result = lms_fixture.uninstall_lms_fixture()

    assert result["kept"] == [{"doctype": "User", "name": lms_fixture.STUDENT_B, "reason": "LinkExistsError"}]
    assert [doc.user_id for doc in fake.store["Raven Channel Member"].values()] == [lms_fixture.STUDENT_B]
    assert fake.db.rollbacks == ["rag_lms_fixture_delete"]


def test_uninstall_never_deletes_a_non_fixture_user_with_the_fixture_email(fake):
    fake.seed({"doctype": "User", "email": lms_fixture.STUDENT_A, "first_name": "Real", "user_type": "Website User"})

    result = lms_fixture.uninstall_lms_fixture()

    assert lms_fixture.STUDENT_A in fake.store["User"]
    assert result["kept"] == [{"doctype": "User", "name": lms_fixture.STUDENT_A, "reason": "not a fixture user"}]


# --- review fixes: Academic Year marker, stored-content normalisation, foreign children


def test_install_refuses_an_academic_year_with_the_fixture_name_but_other_dates(fake):
    fake.seed({"doctype": "Academic Year", "academic_year_name": lms_fixture.ACADEMIC_YEAR,
               "year_start_date": "2026-08-01", "year_end_date": "2027-07-31"})
    with pytest.raises(lms_fixture.LmsFixtureError, match="non-fixture Academic Year"):
        lms_fixture.install_lms_fixture()
    assert fake.db.commits == 0


def test_uninstall_keeps_an_academic_year_with_the_fixture_name_but_other_dates(fake):
    fake.seed({"doctype": "Academic Year", "academic_year_name": lms_fixture.ACADEMIC_YEAR,
               "year_start_date": "2026-08-01", "year_end_date": "2027-07-31"})

    result = lms_fixture.uninstall_lms_fixture()

    assert lms_fixture.ACADEMIC_YEAR in fake.store["Academic Year"]
    assert result["kept"] == [{"doctype": "Academic Year", "name": lms_fixture.ACADEMIC_YEAR, "reason": "not a fixture academic year"}]
    assert fake.deleted == []


def test_the_academic_year_marker_accepts_the_dates_frappe_returns(fake):
    lms_fixture.install_lms_fixture()
    year = fake.store["Academic Year"][lms_fixture.ACADEMIC_YEAR]
    year.year_start_date, year.year_end_date = datetime.date(2026, 9, 1), datetime.date(2027, 8, 31)

    assert lms_fixture.install_lms_fixture()["education"]["academic_year"] == lms_fixture.ACADEMIC_YEAR
    lms_fixture.uninstall_lms_fixture()
    assert lms_fixture.ACADEMIC_YEAR not in fake.store["Academic Year"]


def test_a_re_serialised_editorjs_content_is_not_saved_again(fake):
    lms_fixture.install_lms_fixture()
    stored = [doc.content for doc in fake.store["Course Lesson"].values() if doc.get("content")]
    # The fake re-serialised them like the LMS does: escaped, new ``time``.
    assert len(stored) == 2 and all(text.isascii() and '"time": 1760000000000' in text for text in stored)
    saves = list(fake.saves)

    lms_fixture.install_lms_fixture()

    assert fake.saves == saves


def test_install_rewrites_content_whose_blocks_changed(fake):
    summary = lms_fixture.install_lms_fixture()
    lesson = next(fake.store["Course Lesson"][item["name"]] for chapter in _course(summary, "c2")["chapters"]
                  for item in chapter["lessons"] if item["body_field"] == "content")
    lesson.content = json.dumps({"time": 1, "blocks": [{"type": "paragraph", "data": {"text": "edited"}}]})

    lms_fixture.install_lms_fixture()

    assert {block["type"] for block in json.loads(lesson.content)["blocks"]} >= {"header", "table"}


@pytest.mark.parametrize("stored", ["not json", "[]", None])
def test_unparseable_content_never_counts_as_the_fixtures(stored):
    blocks = [{"type": "paragraph", "data": {"text": "x"}}]
    assert lms_fixture._same_editorjs(stored, blocks) is False
    assert lms_fixture._same_editorjs(json.dumps({"blocks": blocks}), blocks) is True
    assert lms_fixture._same_editorjs(None, None) is True


def _seed_foreign_lesson(api, summary, *, referenced=True):
    chapter = _course(summary, "c1")["chapters"][0]
    course = _course(summary, "c1")["name"]
    lesson = api.seed({"doctype": "Course Lesson", "title": "Instructor's own lesson", "chapter": chapter["name"], "course": course})
    if referenced:
        api.store["Course Chapter"][chapter["name"]].append("lessons", {"lesson": lesson.name})
    return course, chapter["name"], lesson.name


def test_install_keeps_a_lesson_reference_someone_else_added(fake):
    summary = lms_fixture.install_lms_fixture()
    _, chapter, foreign = _seed_foreign_lesson(fake, summary)

    lms_fixture.install_lms_fixture()

    lessons = [row.lesson for row in fake.store["Course Chapter"][chapter].lessons]
    fixture = [item["name"] for item in _course(summary, "c1")["chapters"][0]["lessons"]]
    assert lessons == fixture + [foreign]


@pytest.mark.parametrize("referenced", [True, False])
def test_uninstall_keeps_a_course_with_a_foreign_lesson_in_a_fixture_chapter(fake, referenced):
    summary = lms_fixture.install_lms_fixture()
    course, chapter, foreign = _seed_foreign_lesson(fake, summary, referenced=referenced)

    result = lms_fixture.uninstall_lms_fixture()

    assert {"doctype": "LMS Course", "name": course, "reason": "non-fixture records depend on it"} in result["kept"]
    assert foreign in fake.store["Course Lesson"] and chapter in fake.store["Course Chapter"]
    assert course in fake.store["LMS Course"]
    assert not any(name in {course, chapter, foreign} for _, name, _ in fake.deleted)


def test_uninstall_keeps_a_course_with_a_foreign_chapter(fake):
    summary = lms_fixture.install_lms_fixture()
    course = _course(summary, "c2")["name"]
    chapter = fake.seed({"doctype": "Course Chapter", "title": "Instructor's chapter", "course": course})
    fake.store["LMS Course"][course].append("chapters", {"chapter": chapter.name})

    result = lms_fixture.uninstall_lms_fixture()

    assert {"doctype": "LMS Course", "name": course, "reason": "non-fixture records depend on it"} in result["kept"]
    assert chapter.name in fake.store["Course Chapter"]
    assert {doc.course for doc in fake.store["Course Chapter"].values()} == {course}


def test_a_record_the_fixture_does_not_know_stops_the_delete_through_the_link_check(fake):
    summary = lms_fixture.install_lms_fixture()
    c1 = _course(summary, "c1")
    lesson = c1["chapters"][0]["lessons"][0]["name"]
    # A record in another course still points at a fixture lesson (like a
    # batch, a certificate or a submission would): ``force`` would orphan it.
    other = fake.seed({"doctype": "LMS Course", "title": "Real course", "tags": "", "published": 1})
    fake.seed({"doctype": "LMS Enrollment", "course": other.name, "member": "someone@example.invalid", "current_lesson": lesson})

    result = lms_fixture.uninstall_lms_fixture()

    assert lesson in fake.store["Course Lesson"]
    kept = {(item["doctype"], item["name"]) for item in result["kept"]}
    assert ("Course Lesson", lesson) in kept and ("LMS Course", c1["name"]) in kept
    assert all(force is False for _, _, force in fake.deleted)
    # The other fixture courses are gone as usual.
    assert set(fake.store["LMS Course"]) == {c1["name"], other.name}


def test_uninstall_skips_a_tagged_course_whose_title_is_not_the_fixtures(fake):
    stray = fake.seed({"doctype": "LMS Course", "title": "Someone tagged this", "tags": lms_fixture.FIXTURE_TAG})

    result = lms_fixture.uninstall_lms_fixture()

    assert stray.name in fake.store["LMS Course"]
    assert result["kept"] == [{"doctype": "LMS Course", "name": stray.name, "reason": "tagged, but not a fixture course title"}]


# --- the generated bytes ------------------------------------------------------


def test_generated_files_are_deterministic():
    spec = lms_fixture.COURSES[0].chapters[0].lessons[2].files[0]
    assert lms_fixture.file_bytes(spec) == lms_fixture.file_bytes(spec)
    assert lms_fixture.pdf_bytes((("a",),)).startswith(b"%PDF-1.4") and lms_fixture.pdf_bytes((("a",),)).endswith(b"%%EOF\n")


def test_the_pdf_builder_refuses_text_it_cannot_render():
    with pytest.raises(lms_fixture.LmsFixtureError, match="ASCII"):
        lms_fixture.pdf_bytes((("نص",),))
    with pytest.raises(lms_fixture.LmsFixtureError, match="page"):
        lms_fixture.pdf_bytes(())
