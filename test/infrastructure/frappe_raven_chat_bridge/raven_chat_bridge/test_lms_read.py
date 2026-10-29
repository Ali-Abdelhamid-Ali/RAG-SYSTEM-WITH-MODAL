"""The bridge's signed LMS reads (M13 T6/T7), without a Frappe site.

Every answer is checked twice: against the committed JSON Schema under
``test/contracts/lms/`` (what the bridge can see) with a small strict
validator, and against the Pydantic contract models (what the API accepts).
``jsonschema`` is not in the test environment, so the validator below covers
exactly the keywords those schemas use and matches every pattern with
``re.fullmatch`` and every date-time with an explicit offset, as the
contract's ``x-lms-model-only-invariants`` require.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import inspect
import json
import re
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import pytest

from scr.integrations import lms_contract

_ROOT = Path(__file__).resolve().parents[4]
_BRIDGE_SOURCE = _ROOT / "infrastructure/frappe_raven_chat_bridge"
_SCHEMAS = _ROOT / "test/contracts/lms"
PRINCIPAL = "lms-sync@service.invalid"
DENIAL = "Raven LMS read is not authorized"
T0 = datetime(2026, 10, 1, 9, 30, 0)


# --- a strict validator for the committed schemas -------------------------


def _schema(name: str) -> dict:
    return json.loads((_SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))


def _validate(instance, schema: dict, root: dict | None = None, path: str = "$") -> None:
    root = root or schema
    if "$ref" in schema:
        target = root
        for part in schema["$ref"].removeprefix("#/").split("/"):
            target = target[part]
        return _validate(instance, target, root, path)
    if "anyOf" in schema:
        errors = []
        for option in schema["anyOf"]:
            try:
                return _validate(instance, option, root, path)
            except AssertionError as error:
                errors.append(str(error))
        raise AssertionError(f"{path}: no anyOf branch matched: {errors}")
    kind = schema.get("type")
    checks = {
        "string": lambda value: isinstance(value, str),
        "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
        "boolean": lambda value: isinstance(value, bool),
        "null": lambda value: value is None,
        "array": lambda value: isinstance(value, list),
        "object": lambda value: isinstance(value, dict),
    }
    if kind is not None:
        assert checks[kind](instance), f"{path}: expected {kind}, got {type(instance).__name__}"
    if "const" in schema:
        assert instance == schema["const"], f"{path}: const"
    if "enum" in schema:
        assert instance in schema["enum"], f"{path}: enum"
    if isinstance(instance, str):
        assert len(instance) >= schema.get("minLength", 0), f"{path}: minLength"
        assert len(instance) <= schema.get("maxLength", 10**9), f"{path}: maxLength"
        if "pattern" in schema:
            assert re.fullmatch(schema["pattern"], instance), f"{path}: pattern"
        if schema.get("format") == "date-time":
            parsed = datetime.fromisoformat(instance.replace("Z", "+00:00"))
            assert parsed.utcoffset() is not None, f"{path}: naive date-time"
    if isinstance(instance, int) and not isinstance(instance, bool):
        assert instance >= schema.get("minimum", -(10**18)), f"{path}: minimum"
        assert instance <= schema.get("maximum", 10**18), f"{path}: maximum"
        if "exclusiveMaximum" in schema:
            assert instance < schema["exclusiveMaximum"], f"{path}: exclusiveMaximum"
    if isinstance(instance, list):
        assert len(instance) <= schema.get("maxItems", 10**9), f"{path}: maxItems"
        if schema.get("uniqueItems"):
            rendered = [json.dumps(item, sort_keys=True) for item in instance]
            assert len(set(rendered)) == len(rendered), f"{path}: uniqueItems"
        for index, item in enumerate(instance):
            _validate(item, schema.get("items", {}), root, f"{path}[{index}]")
    if isinstance(instance, dict):
        properties = schema.get("properties", {})
        for key in schema.get("required", ()):
            assert key in instance, f"{path}: missing {key}"
        if schema.get("additionalProperties") is False:
            assert set(instance) <= set(properties), f"{path}: extra {set(instance) - set(properties)}"
        for key, value in instance.items():
            if key in properties:
                _validate(value, properties[key], root, f"{path}.{key}")


def _conforms(instance, name: str) -> None:
    """The bridge's answer passes the committed schema and the API's model."""

    _validate(instance, _schema(name))
    getattr(lms_contract, name).model_validate(instance)


def test_the_validator_is_not_vacuous() -> None:
    schema = _schema("LmsAttachment")
    good = {
        "file": "f1", "file_name": "a.pdf", "content_type": "application/pdf",
        "size": 1, "modified": "2026-10-01T00:00:00Z", "digest": None,
    }
    _validate(good, schema)
    for broken in (
        {**good, "extra": 1},
        {**good, "file": "f1\n"},
        {**good, "size": True},
        {**good, "modified": "2026-10-01T00:00:00"},
        {**good, "content_type": "image/png"},
        {key: value for key, value in good.items() if key != "file"},
    ):
        with pytest.raises(AssertionError):
            _validate(broken, schema)


# --- a Frappe stub with real filter semantics ------------------------------


def _like(pattern: str) -> re.Pattern:
    out, index = [], 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\" and index + 1 < len(pattern):
            out.append(re.escape(pattern[index + 1]))
            index += 2
            continue
        out.append(".*" if char == "%" else "." if char == "_" else re.escape(char))
        index += 1
    return re.compile("".join(out), re.DOTALL)


def _matches(row: dict, field: str, condition) -> bool:
    value = row.get(field)
    if isinstance(condition, list):
        operator, operand = condition
        if operator == "in":
            return value in operand
        if operator == "like":
            return isinstance(value, str) and _like(operand).fullmatch(value) is not None
        raise AssertionError(operator)
    return value == condition


class Site:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "site"
        (self.root / "public/files").mkdir(parents=True)
        (self.root / "private/files").mkdir(parents=True)
        self.tables: dict[str, list[dict]] = {}
        self.installed = {"LMS Course", "Course Chapter", "Course Lesson", "LMS Enrollment", "Course", "Program Course"}
        self.users: set[str] = set()
        self.course_fields = {"course_name", "custom_lms_course"}
        self.max_file_mb: int | None = None
        self.calls: list[tuple[str, dict]] = []

    def add(self, doctype: str, **row) -> dict:
        row.setdefault("modified", T0)
        self.tables.setdefault(doctype, []).append(row)
        return row

    def file(self, name: str, url: str, content: bytes | None = None, **row) -> dict:
        if content is not None:
            relative = url.removeprefix("/")
            target = self.root / ("public/" + relative if relative.startswith("files/") else relative)
            target.write_bytes(content)
        return self.add("File", name=name, file_url=url, is_folder=0, **row)

    def get_all(self, doctype, filters=None, fields=None, pluck=None, order_by=None, limit=None, or_filters=None):
        self.calls.append((doctype, {"filters": filters, "fields": fields, "or_filters": or_filters}))
        rows = list(self.tables.get(doctype, []))
        if isinstance(filters, dict):
            rows = [row for row in rows if all(_matches(row, key, value) for key, value in filters.items())]
        elif filters:
            for field, operator, operand in filters:
                assert operator == ">"
                rows = [row for row in rows if row[field] > operand]
        if or_filters:
            rows = [
                row for row in rows
                if any(_matches(row, field, [operator, operand]) for field, operator, operand in or_filters)
            ]
        if order_by:
            field = order_by.split()[0]
            rows.sort(key=lambda row: row.get(field) or "")
        if limit:
            rows = rows[:limit]
        if pluck:
            return [row.get(pluck) for row in rows]
        return [{field: row.get(field) for field in (fields or ["name"])} for row in rows]

    def exists(self, doctype, name):
        if doctype == "DocType":
            return name if name in self.installed else None
        if doctype == "User":
            return name if name in self.users else None
        raise AssertionError(doctype)

    def get_single_value(self, doctype, field):
        assert (doctype, field) == ("System Settings", "max_file_size")
        return self.max_file_mb

    def get_meta(self, doctype):
        fields = self.course_fields if doctype == "Course" else set()
        return types.SimpleNamespace(has_field=lambda field: field in fields)

    def get_doc(self, doctype, name):
        assert doctype == "File"
        row = next(row for row in self.tables["File"] if row["name"] == name)
        relative = row["file_url"].removeprefix("/")
        path = self.root / ("public/" + relative if relative.startswith("files/") else relative)

        def get_content(*_args, **_kwargs):
            raise AssertionError("lms_file must not call File.get_content()")

        return types.SimpleNamespace(get_full_path=lambda: str(path), get_content=get_content)

    def get_site_path(self, *parts):
        return str(self.root.joinpath(*parts))


def _file_version(site, name):
    try:
        data = Path(site.get_doc("File", name).get_full_path()).read_bytes()
    except (StopIteration, FileNotFoundError):
        data = b"x"
    return {"expected_digest": hashlib.sha256(data).hexdigest(), "expected_size": len(data)}


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


@pytest.fixture
def lms(monkeypatch: pytest.MonkeyPatch, site: Site):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.local = types.SimpleNamespace(site="raven.localhost", response={})
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.ValidationError = ValueError
    frappe.PermissionError = PermissionError
    frappe.get_installed_apps = lambda: []
    frappe.conf = {"raven_chat_bridge_lms_sync_principal": PRINCIPAL, "raven_chat_bridge_timezone": "Africa/Cairo"}
    frappe.logged = []
    frappe.log_error = lambda **kwargs: frappe.logged.append(kwargs)
    frappe.get_all = site.get_all
    frappe.get_meta = site.get_meta
    frappe.get_doc = site.get_doc
    frappe.get_site_path = site.get_site_path
    frappe.db = types.SimpleNamespace(exists=site.exists, get_single_value=site.get_single_value)
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    events = types.ModuleType("raven_chat_bridge.events")
    events.signed = []
    events._require_callback_request = lambda **kwargs: events.signed.append(kwargs)
    events._authorized_thread_bot = lambda *_args: None
    events._text = lambda value: ""
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.events", events)
    auth = types.ModuleType("raven_chat_bridge.service_auth")
    auth.service_purpose = lambda value: value
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.service_auth", auth)
    module = importlib.import_module("raven_chat_bridge.lms_read")
    module.signed = events.signed
    return module


EDITORJS = json.dumps({
    "blocks": [
        {"type": "header", "data": {"text": "Femur <b>anatomy</b>"}},
        {"type": "paragraph", "data": {"text": "The femur is the longest bone.<br>It articulates &amp; bears weight."}},
        {"type": "list", "data": {"items": [{"content": "Head", "items": [{"content": "Fovea", "items": []}]}, "Shaft"]}},
        {"type": "table", "data": {"content": [["Part", "Note"], ["Neck", "fracture risk"]]}},
        {"type": "image", "data": {"file": {"url": "/files/photo.png"}}},
        {"type": "upload", "data": {"file_url": "/files/handout.txt", "file_type": "TXT"}},
        # Links the LMS finds with ``LOCATE``: an encoded href, an escaped name
        # with spaces and parentheses, and two files that are the instructor's
        # however they are linked.
        {"type": "paragraph", "data": {"text": (
            'See <a href="/private/files/linked%20deck.pptx">the deck</a>, '
            '<a href="/private/files/Lecture 1 (final) &amp; notes.pdf">lecture 1</a>, '
            '<a href="/private/files/desk.docx">desk</a> and [teacher](/private/files/teacher.pdf).'
        )}},
    ]
})


def _university(site: Site) -> None:
    """Two live courses, one upcoming, one draft, with a realistic lesson tree."""

    site.add("LMS Course", name="anatomy-1", title="Anatomy", published=1, upcoming=0)
    site.add("LMS Course", name="physiology-1", title="  Physiology​ ", published=1, upcoming=None)
    site.add("LMS Course", name="soon-1", title="Coming soon", published=1, upcoming=1)
    site.add("LMS Course", name="draft-1", title="Draft", published=0, upcoming=0)
    site.add("Course Chapter", name="0001 Bones", title="Bones", course="anatomy-1", is_scorm_package=0)
    site.add("Course Chapter", name="0002 Muscles", title="العضلات", course="anatomy-1", is_scorm_package=0)
    site.add("Course Chapter", name="0003 SCORM", title="Package", course="anatomy-1", is_scorm_package=1)
    site.add("Course Chapter", name="0004 Soon", title="Soon chapter", course="soon-1", is_scorm_package=0)
    site.add("Course Chapter", name="0005 Draft", title="Draft chapter", course="draft-1", is_scorm_package=0)
    site.add("Course Chapter", name="0006 Unlisted", title="Unlisted", course="anatomy-1", is_scorm_package=0)
    for parent, chapter, idx in (
        ("anatomy-1", "0001 Bones", 1), ("anatomy-1", "0002 Muscles", 2), ("anatomy-1", "0003 SCORM", 3),
        ("soon-1", "0004 Soon", 1), ("draft-1", "0005 Draft", 1),
    ):
        site.add("Chapter Reference", parent=parent, parenttype="LMS Course", parentfield="chapters", chapter=chapter, idx=idx)
    site.add(
        "Course Lesson", name="0001 Femur", title="Femur", chapter="0001 Bones", course="anatomy-1",
        is_scorm_package=0, content=EDITORJS,
        # Hidden behind ``content``: neither its text nor its links are read.
        body='Legacy. See [old](/private/files/legacy.pdf) and {{ PDF("/files/missing.pdf") }}.',
        instructor_content="SECRET instructor text", instructor_notes="SECRET notes",
    )
    site.add(
        "Course Lesson", name="0002 Tibia", title="Tibia", chapter="0001 Bones", course="anatomy-1",
        is_scorm_package=0, content="not json", body="## Tibia\n\nShin bone.",
    )
    site.add("Course Lesson", name="0003 Orphan", title="Orphan", chapter="0001 Bones", course="anatomy-1", is_scorm_package=0, body="x")
    site.add("Course Lesson", name="0004 Biceps", title="Biceps", chapter="0002 Muscles", course="anatomy-1", is_scorm_package=0, body="<p>Two heads.</p>")
    site.add("Course Lesson", name="0005 Soon lesson", title="Soon", chapter="0004 Soon", course="soon-1", is_scorm_package=0, body="Soon")
    site.add("Course Lesson", name="0006 Draft lesson", title="Draft", chapter="0005 Draft", course="draft-1", is_scorm_package=0, body="Draft")
    for parent, lesson, idx in (
        ("0001 Bones", "0001 Femur", 2), ("0001 Bones", "0002 Tibia", 1), ("0002 Muscles", "0004 Biceps", 1),
        ("0004 Soon", "0005 Soon lesson", 1), ("0005 Draft", "0006 Draft lesson", 1),
    ):
        site.add("Lesson Reference", parent=parent, parenttype="Course Chapter", parentfield="lessons", lesson=lesson, idx=idx)
    attached = {"attached_to_doctype": "Course Lesson", "attached_to_name": "0001 Femur"}
    site.file("FILE-slides", "/private/files/slides.pdf", b"%PDF-1.7 slides" * 100, file_name="slides.pdf", attached_to_field="content", **attached)
    site.file("FILE-photo", "/private/files/photo.png", b"\x89PNG\r\n\x1a\n", file_name="photo.png", attached_to_field="content", **attached)
    site.file("FILE-video", "/private/files/talk.mp4", b"video", file_name="talk.mp4", attached_to_field="content", **attached)
    site.file("FILE-desk", "/private/files/desk.docx", b"desk", file_name="desk.docx", attached_to_field=None, **attached)
    site.file("FILE-teacher", "/private/files/teacher.pdf", b"teacher", file_name="teacher.pdf", attached_to_field="instructor_content", **attached)
    site.file("FILE-linked", "/private/files/linked deck.pptx", b"PK pptx deck", file_name="linked deck.pptx")
    site.file(
        "FILE-lecture", "/private/files/Lecture 1 (final) & notes.pdf", b"%PDF lecture", file_name="Lecture 1 (final) & notes.pdf",
    )
    site.file("FILE-legacy", "/private/files/legacy.pdf", b"%PDF legacy", file_name="legacy.pdf")
    # ``file_url`` is not unique: Frappe dedupes identical content into one URL.
    site.file("FILE-handout-b", "/files/handout.txt", b"handout text", file_name="handout.txt")
    site.file("FILE-handout-a", "/files/handout.txt", None, file_name="handout.txt")
    site.file("FILE-remote", "https://example.org/files/remote.pdf", None, file_name="remote.pdf", attached_to_field="content", **attached)
    site.file("FILE-soon", "/private/files/soon.pdf", b"soon", file_name="soon.pdf", attached_to_doctype="Course Lesson", attached_to_name="0005 Soon lesson", attached_to_field="content")
    site.add("Course", name="Human Anatomy", custom_lms_course="anatomy-1")
    site.add("Program Course", parent="MBBS", parenttype="Program", course="Human Anatomy")
    site.add("Program Course", parent="BDS", parenttype="Program", course="Human Anatomy")


def _pages(lms, **kwargs) -> list[dict]:
    pages, cursor = [], None
    for _ in range(100):
        page = lms.lms_catalog(owner_user_id=PRINCIPAL, cursor=cursor, **kwargs)
        _conforms(page, "LmsCatalogPage")
        pages.append(page)
        cursor = page["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("the catalogue never ended")


# --- authorization --------------------------------------------------------


@pytest.mark.parametrize(
    ("configured", "owner", "users"),
    [
        (None, PRINCIPAL, set()),
        ("", PRINCIPAL, set()),
        ("LMS-Sync@service.invalid", "LMS-Sync@service.invalid", set()),
        ("lms-sync@example.com", "lms-sync@example.com", set()),
        ("lms-sync@service.invalid\n", "lms-sync@service.invalid\n", set()),
        (PRINCIPAL, "other-sync@service.invalid", set()),
        (PRINCIPAL, PRINCIPAL + " ", set()),
        (PRINCIPAL, None, set()),
        # A lone surrogate cannot be encoded: still the same denial, not a 500.
        (PRINCIPAL, "\ud800", set()),
        (PRINCIPAL, "lms-sync\ud800@service.invalid", set()),
        (PRINCIPAL, PRINCIPAL, {PRINCIPAL}),
    ],
)
def test_every_method_refuses_without_the_configured_service_principal(lms, site, configured, owner, users) -> None:
    _university(site)
    lms.frappe.conf["raven_chat_bridge_lms_sync_principal"] = configured
    site.users = users
    for call in (
        lambda: lms.lms_catalog(owner_user_id=owner),
        lambda: lms.lms_lesson_content(owner_user_id=owner, lesson="0001 Femur"),
        lambda: lms.lms_file(owner_user_id=owner, file="FILE-slides", offset=0, length=10, **_file_version(site, "FILE-slides")),
    ):
        with pytest.raises(PermissionError, match=f"^{DENIAL}$"):
            call()
    # Refused before any LMS read; the user lookup is the only query.
    assert {doctype for doctype, _ in site.calls} <= set()
    assert lms.frappe.local.response == {}


def test_the_signature_is_an_owner_only_native_read_for_the_principal(lms, site) -> None:
    _university(site)
    lms.lms_catalog(owner_user_id=PRINCIPAL)
    lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0002 Tibia")
    lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-slides", offset=0, length=1, **_file_version(site, "FILE-slides"))
    assert lms.signed == [
        {"purpose": "native-read", "owner_user_id": PRINCIPAL, "channel_id": None, "require_channel_claim": False},
    ] * 3


def test_user_collision_is_logged_without_the_principal_and_refused(lms, site) -> None:
    site.users = {PRINCIPAL}
    with pytest.raises(PermissionError, match=f"^{DENIAL}$"):
        lms.lms_catalog(owner_user_id=PRINCIPAL)
    assert lms.frappe.logged == [{
        "title": "Raven LMS sync principal collision",
        "message": "A User conflicts with the configured service principal; LMS sync is refused.",
    }]
    assert PRINCIPAL not in repr(lms.frappe.logged)
    assert site.calls == []


def test_collision_logging_failure_cannot_allow_the_principal(lms, site) -> None:
    site.users = {PRINCIPAL}
    def broken_log(**kwargs):
        raise RuntimeError("Error Log unavailable")
    lms.frappe.log_error = broken_log
    with pytest.raises(PermissionError, match=f"^{DENIAL}$"):
        lms.lms_catalog(owner_user_id=PRINCIPAL)
    assert site.calls == []


def test_a_signature_failure_stops_before_any_lms_read(lms, site) -> None:
    _university(site)

    def refuse(**_kwargs):
        raise PermissionError("Raven callback is unauthorized")

    lms._require_callback_request = refuse
    with pytest.raises(PermissionError):
        lms.lms_catalog(owner_user_id=PRINCIPAL)
    assert site.calls == []


def test_the_request_parameters_are_the_contract_request_bodies(lms) -> None:
    for function, model in (
        (lms.lms_catalog, "LmsCatalogRequest"),
        (lms.lms_lesson_content, "LmsLessonContentRequest"),
        (lms.lms_file, "LmsFileRequest"),
    ):
        parameters = inspect.signature(function).parameters
        declared = set(_schema(model)["properties"])
        assert declared <= set(parameters), model
        # Anything beyond the contract body is optional (``limit`` only).
        assert all(parameters[name].default is None for name in set(parameters) - declared), model


# --- the catalogue --------------------------------------------------------


def test_the_catalogue_lists_live_courses_with_their_ordered_tree(lms, site) -> None:
    _university(site)
    [page] = _pages(lms)
    items = {(item["doctype"], item["name"]): item for item in page["items"]}

    assert sorted(items) == [
        ("Course Chapter", "0001 Bones"), ("Course Chapter", "0002 Muscles"),
        ("Course Lesson", "0001 Femur"), ("Course Lesson", "0002 Tibia"), ("Course Lesson", "0004 Biceps"),
        ("LMS Course", "anatomy-1"), ("LMS Course", "draft-1"), ("LMS Course", "physiology-1"), ("LMS Course", "soon-1"),
    ]
    assert items[("LMS Course", "anatomy-1")]["published"] is True
    assert items[("LMS Course", "physiology-1")]["title"] == "Physiology"
    # Upcoming is listed so the API withdraws it, exactly like a draft, and
    # neither has a chapter or lesson below it.
    assert items[("LMS Course", "soon-1")]["published"] is False
    assert items[("LMS Course", "draft-1")]["published"] is False
    parents = {item["parent"] for item in page["items"]}
    assert not parents & {"soon-1", "draft-1", "0004 Soon", "0005 Draft"}
    # The real order is the reference row's idx, not the name.
    assert items[("Course Lesson", "0002 Tibia")]["sort_order"] == 1
    assert items[("Course Lesson", "0001 Femur")]["sort_order"] == 2
    assert items[("Course Chapter", "0002 Muscles")] | {"digest": None} == {
        "doctype": "Course Chapter", "name": "0002 Muscles", "kind": "chapter", "parent": "anatomy-1",
        "title": "العضلات", "title_ar": None, "sort_order": 2, "published": None,
        "modified": "2026-10-01T06:30:00.000000Z", "education_course": None, "programs": [], "digest": None,
    }
    # Education links read through whatever field the site has.
    assert items[("LMS Course", "anatomy-1")]["education_course"] == "Human Anatomy"
    assert items[("LMS Course", "anatomy-1")]["programs"] == ["BDS", "MBBS"]
    assert items[("LMS Course", "physiology-1")]["education_course"] is None


def test_the_education_link_is_optional_on_the_site(lms, site) -> None:
    _university(site)
    site.course_fields = {"course_name"}
    [page] = _pages(lms)
    course = next(item for item in page["items"] if item["name"] == "anatomy-1")
    assert (course["education_course"], course["programs"]) == (None, [])

    site.installed -= {"Course", "Program Course"}
    [page] = _pages(lms)
    assert next(item for item in page["items"] if item["name"] == "anatomy-1")["programs"] == []


def test_two_education_courses_for_one_lms_course_name_no_single_course(lms, site) -> None:
    _university(site)
    site.add("Course", name="Anatomy II", custom_lms_course="anatomy-1")
    site.add("Program Course", parent="PharmD", parenttype="Program", course="Anatomy II")
    [page] = _pages(lms)
    course = next(item for item in page["items"] if item["name"] == "anatomy-1")
    assert (course["education_course"], course["programs"]) == (None, ["BDS", "MBBS", "PharmD"])


@pytest.mark.parametrize("limit", [1, 2, 3, 500])
def test_pagination_is_a_stable_keyset_that_covers_everything_once(lms, site, limit) -> None:
    _university(site)
    [whole] = _pages(lms)
    pages = _pages(lms, limit=limit)
    names = [(item["doctype"], item["name"]) for page in pages for item in page["items"]]
    assert names == [(item["doctype"], item["name"]) for item in whole["items"]]
    assert all(len(page["items"]) <= limit for page in pages)
    assert all(page["items"] for page in pages[:-1])
    assert all(re.fullmatch(lms._CURSOR_PATTERN, page["next_cursor"]) for page in pages[:-1])


def test_a_write_between_pages_does_not_shift_the_cursor(lms, site) -> None:
    _university(site)
    first = lms.lms_catalog(owner_user_id=PRINCIPAL, limit=2)
    assert [item["name"] for item in first["items"]] == ["anatomy-1", "draft-1"]
    # A course inserted before the cursor is not re-read and nothing is skipped.
    site.add("LMS Course", name="aaa-1", title="New", published=1, upcoming=0)
    second = lms.lms_catalog(owner_user_id=PRINCIPAL, cursor=first["next_cursor"], limit=2)
    assert [item["name"] for item in second["items"]] == ["physiology-1", "soon-1"]


def test_an_empty_lms_is_one_final_empty_page(lms, site) -> None:
    assert _pages(lms) == [{"contract_version": "lms-read-v1", "items": [], "next_cursor": None}]


@pytest.mark.parametrize("cursor", ["", "3~YQ", "0~", "x~YQ", "0~YQ=", "0~" + "A" * 600, "0~YWFh\n", 7])
def test_a_malformed_cursor_is_refused(lms, site, cursor) -> None:
    with pytest.raises(ValueError, match="cursor is invalid"):
        lms.lms_catalog(owner_user_id=PRINCIPAL, cursor=cursor)


@pytest.mark.parametrize("limit", [0, 501, True, "10", -1])
def test_a_page_larger_than_the_contract_is_refused(lms, site, limit) -> None:
    with pytest.raises(ValueError, match="limit is invalid"):
        lms.lms_catalog(owner_user_id=PRINCIPAL, limit=limit)


def test_a_reorder_changes_the_digest_although_no_modified_changed(lms, site) -> None:
    _university(site)
    before = {item["name"]: item["digest"] for item in _pages(lms)[0]["items"]}
    for ref in site.tables["Lesson Reference"]:
        if ref["lesson"] in {"0001 Femur", "0002 Tibia"}:
            ref["idx"] = 3 - ref["idx"]
    after = {item["name"]: item["digest"] for item in _pages(lms)[0]["items"]}
    assert {name for name in before if before[name] != after[name]} == {"0001 Femur", "0002 Tibia"}
    assert _pages(lms)[0]["items"] == _pages(lms)[0]["items"]


def test_a_lesson_whose_reference_row_is_gone_is_not_listed(lms, site) -> None:
    _university(site)
    site.tables["Lesson Reference"] = [ref for ref in site.tables["Lesson Reference"] if ref["lesson"] != "0004 Biceps"]
    names = {item["name"] for item in _pages(lms)[0]["items"]}
    assert "0004 Biceps" not in names and "0002 Muscles" in names


# --- lesson content -------------------------------------------------------


def test_lesson_content_is_the_student_body_and_the_student_attachments(lms, site) -> None:
    _university(site)
    content = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0001 Femur")
    _conforms(content, "LmsLessonContent")

    assert (content["lesson"], content["chapter"], content["course"]) == ("0001 Femur", "0001 Bones", "anatomy-1")
    assert content["body_format"] == "editorjs_text"
    assert content["body_html"] == (
        "Femur anatomy\n\nThe femur is the longest bone.\nIt articulates & bears weight.\n\n"
        "- Head\n  - Fovea\n- Shaft\n\nPart | Note\nNeck | fracture risk\n\n"
        "See the deck, lecture 1, desk and [teacher](/private/files/teacher.pdf)."
    )
    assert "SECRET" not in json.dumps(content)
    lesson_reads = [call for doctype, call in site.calls if doctype == "Course Lesson"]
    assert all("instructor_content" not in (call["fields"] or ()) for call in lesson_reads)
    assert all("instructor_notes" not in (call["fields"] or ()) for call in lesson_reads)
    # Attached to the student field, an upload block (deduped URL -> smallest
    # name) and two links in ``content``.  Not: the Desk sidebar attachment
    # and the instructor's file (both linked in ``content`` too), the image,
    # the video, the remote file, the link in the hidden legacy body, the
    # link to a File that does not exist.
    assert [(item["file"], item["file_name"], item["content_type"], item["size"]) for item in content["attachments"]] == [
        ("FILE-handout-a", "handout.txt", "text/plain", len(b"handout text")),
        ("FILE-lecture", "Lecture 1 (final) & notes.pdf", "application/pdf", len(b"%PDF lecture")),
        ("FILE-linked", "linked deck.pptx", lms.LMS_FILE_CONTENT_TYPES["pptx"], len(b"PK pptx deck")),
        ("FILE-slides", "slides.pdf", "application/pdf", len(b"%PDF-1.7 slides" * 100)),
    ]
    # Every file fits the hashing budget, so every digest is the real one.
    assert {item["file"]: item["digest"] for item in content["attachments"]} == {
        "FILE-handout-a": hashlib.sha256(b"handout text").hexdigest(),
        "FILE-lecture": hashlib.sha256(b"%PDF lecture").hexdigest(),
        "FILE-linked": hashlib.sha256(b"PK pptx deck").hexdigest(),
        "FILE-slides": hashlib.sha256(b"%PDF-1.7 slides" * 100).hexdigest(),
    }


def test_the_apis_lesson_text_reads_the_bridges_editorjs_text_as_it_is(lms, site) -> None:
    """The contract end to end: what the bridge sends is what the worker stages (T17).

    The API once parsed ``editorjs_text`` as EditorJS JSON, so every lesson
    written in the LMS editor was refused (``lesson_body_invalid_editorjs``)
    and never indexed.
    """

    from scr.stores.documents.html_text import build_lesson_notes_file

    _university(site)
    content = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0001 Femur")
    notes = build_lesson_notes_file(content["body_html"], content["body_format"])

    assert notes is not None and notes.source_media_type == "text/plain"
    # The same lines, only trimmed (normalisation drops a nested list's indent).
    assert notes.lesson_text.text.splitlines() == [line.strip() for line in content["body_html"].splitlines()]
    assert "It articulates & bears weight." in notes.lesson_text.text


@pytest.mark.parametrize(("inline", "expected"), [
    ("Before <script>alert(1)</script>after", "Before after"),
    ("<SCRIPT type='text/javascript'>\nsteal()\n</SCRIPT >Visible", "Visible"),
    ("A<style>p { color: red }</style>B", "AB"),
    ('A<iframe src="https://example.invalid/x">fallback text</iframe>B', "AB"),
    ('A<iframe src="https://example.invalid/x"/>B', "AB"),
    ("A<noscript>no js</noscript><template>t</template><object>o</object>B", "AB"),
    ("A<!-- hidden note -->B", "AB"),
    ("Kept <script>never closed", "Kept"),
    ("<b>Bold</b> &amp; <i>plain</i><br>line", "Bold & plain\nline"),
    ("Escaped &lt;script&gt; stays text", "Escaped <script> stays text"),
    # HTML5 ignores the slash on a non-void element: this script holds leak().
    ("A<script/>leak()</script>B", "AB"),
    ("A<style />p{}</style>B<iframe/>C", "ABC"),
    # Same-name nesting is counted, so the outer closer ends the element.
    ("A<script><script>x</script>y</script>B", "AB"),
    ("A<script>x</script>B<script>y</script>C", "ABC"),
    # A tag rebuilt by a removal is removed in turn (here the rebuilt script
    # lost its closer to the first pass, so it drops the rest: fail closed).
    ("A<scr<script>x</script>ipt>alert(1)</script>B", "A"),
    ("A<scr<!-- c -->ipt>alert(1)</script>B", "AB"),
    ("A</script>B", "AB"),
    ("A<script src=x", "A"),
    ("<p>Kept</p><style", "Kept"),
])
def test_inline_text_drops_hidden_elements_with_their_content(lms, inline, expected) -> None:
    """``<script>`` inside a paragraph was indexed as text once its tags went (T17 §9-ط)."""

    assert lms._inline_text(inline) == expected


def test_inline_text_stays_linear_on_unfinished_hidden_tags(lms) -> None:
    """Many ``<script`` openers with no ``>`` must not cost quadratic time."""

    assert lms._inline_text("Kept" + "<script" * 50_000) == "Kept"
    assert lms._inline_text("Kept" + "<iframe/>" * 50_000) == "Kept"


def test_a_script_in_an_editorjs_paragraph_never_reaches_the_lesson_text(lms, site) -> None:
    _university(site)
    site.add(
        "Course Lesson", name="0009 Patella", title="Patella", chapter="0001 Bones", course="anatomy-1",
        is_scorm_package=0, content=json.dumps({"blocks": [
            {"type": "paragraph", "data": {"text": "Sesamoid bone.<script>alert(1)</script>"}},
            {"type": "table", "data": {"content": [["Cell<style>x{}</style>", "<iframe>frame</iframe>Ok"]]}},
            {"type": "list", "data": {"items": [{"content": "Item<script>bad()</script>", "items": []}]}},
        ]}),
    )
    site.add("Lesson Reference", parent="0001 Bones", parenttype="Course Chapter", parentfield="lessons",
             lesson="0009 Patella", idx=9)
    content = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0009 Patella")
    _conforms(content, "LmsLessonContent")
    assert content["body_html"] == "Sesamoid bone.\n\nCell | Ok\n\n- Item"
    for leaked in ("alert", "x{}", "frame", "bad()"):
        assert leaked not in content["body_html"]


def test_the_legacy_markdown_body_is_used_when_editorjs_has_no_text(lms, site) -> None:
    _university(site)
    tibia = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0002 Tibia")
    biceps = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0004 Biceps")
    _conforms(tibia, "LmsLessonContent")
    assert (tibia["body_format"], tibia["body_html"], tibia["attachments"]) == ("markdown", "## Tibia\n\nShin bone.", [])
    assert (biceps["body_format"], biceps["body_html"]) == ("html", "<p>Two heads.</p>")


@pytest.mark.parametrize("lesson", ["0005 Soon lesson", "0006 Draft lesson", "0003 Orphan", "no such lesson", "0002 Tibia "])
def test_a_lesson_no_student_can_open_gets_the_same_no_body_denial(lms, site, lesson) -> None:
    _university(site)
    error = ValueError if lesson.endswith(" ") else PermissionError
    with pytest.raises(error):
        lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson=lesson)
    if error is PermissionError:
        with pytest.raises(PermissionError, match=f"^{DENIAL}$"):
            lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson=lesson)


def test_a_lesson_body_over_the_byte_bound_is_refused_not_truncated(lms, site) -> None:
    _university(site)
    tibia = next(row for row in site.tables["Course Lesson"] if row["name"] == "0002 Tibia")
    tibia["body"] = "ع" * (lms.MAX_LESSON_BODY_BYTES // 2 + 1)
    with pytest.raises(ValueError, match="body exceeds its bound"):
        lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0002 Tibia")


def test_an_attachment_over_the_site_file_size_is_not_listed(lms, site) -> None:
    _university(site)
    site.max_file_mb = 1
    site.file(
        "FILE-big", "/private/files/big.pdf", b"x" * (1024 * 1024 + 1), file_name="big.pdf",
        attached_to_doctype="Course Lesson", attached_to_name="0001 Femur", attached_to_field="content",
    )
    files = [item["file"] for item in lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0001 Femur")["attachments"]]
    assert "FILE-big" not in files and "FILE-slides" in files
    with pytest.raises(ValueError, match="expected file version"):
        lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-big", offset=0, length=1, **_file_version(site, "FILE-big"))


# --- file bytes -----------------------------------------------------------


def test_lms_file_streams_byte_ranges_from_disk_as_a_download(lms, site) -> None:
    _university(site)
    data = b"%PDF-1.7 slides" * 100
    chunks, offset = [], 0
    while offset < len(data):
        lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-slides", offset=offset, length=600, **_file_version(site, "FILE-slides"))
        response = lms.frappe.local.response
        assert (response["type"], response["content_type"], response["filename"]) == (
            "download", "application/octet-stream", "lms-file.bin",
        )
        assert "message" not in response
        chunks.append(response["filecontent"])
        offset += 600
    assert b"".join(chunks) == data
    assert [len(chunk) for chunk in chunks] == [600, 600, 300]  # the last one is clipped
    with pytest.raises(ValueError, match="range is invalid"):
        lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-slides", offset=len(data), length=1, **_file_version(site, "FILE-slides"))


def test_lms_file_serves_a_linked_attachment_by_its_listed_file(lms, site) -> None:
    _university(site)
    lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-linked", offset=3, length=5, **_file_version(site, "FILE-linked"))
    assert lms.frappe.local.response["filecontent"] == b"pptx "
    lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-handout-a", offset=0, length=100, **_file_version(site, "FILE-handout-a"))
    assert lms.frappe.local.response["filecontent"] == b"handout text"
    lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-lecture", offset=0, length=100, **_file_version(site, "FILE-lecture"))
    assert lms.frappe.local.response["filecontent"] == b"%PDF lecture"


@pytest.mark.parametrize(
    "name",
    [
        "FILE-desk", "FILE-teacher", "FILE-photo", "FILE-video", "FILE-remote", "FILE-soon", "FILE-handout-b",
        "FILE-legacy", "FILE-none",
    ],
)
def test_lms_file_refuses_anything_lms_lesson_content_does_not_list(lms, site, name) -> None:
    _university(site)
    with pytest.raises(PermissionError, match=f"^{DENIAL}$"):
        lms.lms_file(owner_user_id=PRINCIPAL, file=name, offset=0, length=1, **_file_version(site, name))
    assert lms.frappe.local.response == {}


@pytest.mark.parametrize(
    ("offset", "length"),
    [(-1, 1), (0, 0), (0, 8 * 1024 * 1024 + 1), (50 * 1024 * 1024, 1), (50 * 1024 * 1024 - 1, 2), (True, 1), (0, "1"), (1.0, 1)],
)
def test_lms_file_refuses_a_range_outside_the_contract(lms, site, offset, length) -> None:
    _university(site)
    with pytest.raises(ValueError, match="range is invalid"):
        lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-slides", offset=offset, length=length, **_file_version(site, "FILE-slides"))


def test_a_file_whose_path_escapes_the_site_file_roots_is_not_served(lms, site, tmp_path) -> None:
    _university(site)
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"secret")
    link = site.root / "private/files/escape.pdf"
    link.symlink_to(outside)
    site.file(
        "FILE-escape", "/private/files/escape.pdf", None, file_name="escape.pdf",
        attached_to_doctype="Course Lesson", attached_to_name="0002 Tibia", attached_to_field="content",
    )
    assert lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0002 Tibia")["attachments"] == []
    with pytest.raises(PermissionError):
        lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-escape", offset=0, length=1, **_file_version(site, "FILE-escape"))


def test_lms_file_never_reads_through_file_get_content(lms) -> None:
    source = Path(lms.__file__).read_text(encoding="utf-8")
    called = {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
    }
    assert {"get_content", "b64encode", "getLogger"}.isdisjoint(called)
    assert "import logging" not in source
    # The only log is the fixed collision diagnostic before any content read.
    logged = [
        (function.name, call)
        for function in ast.parse(source).body if isinstance(function, ast.FunctionDef)
        for call in ast.walk(function)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
        and call.func.attr == "log_error"
    ]
    assert len(logged) == 1 and logged[0][0] == "_require_lms_principal"
    assert all(isinstance(keyword.value, ast.Constant) for keyword in logged[0][1].keywords)


# --- the copies of the contract -------------------------------------------


def test_the_bridge_constants_are_the_contract_constants(lms) -> None:
    for name in (
        "LMS_READ_CONTRACT_VERSION", "MAX_CATALOG_PAGE_ITEMS", "MAX_LESSON_BODY_BYTES", "MAX_LMS_FILE_BYTES",
        "MAX_LMS_FILE_CHUNK_BYTES", "MAX_LESSON_ATTACHMENTS", "MAX_LMS_COURSE_IDS", "MAX_LMS_PROGRAMS",
        "MAX_LMS_NAME_LENGTH", "MAX_LMS_TITLE_LENGTH", "MAX_LMS_FILE_NAME_LENGTH", "MAX_LMS_SORT_ORDER",
        "MAX_CURSOR_LENGTH", "LMS_FILE_CONTENT_TYPES", "LMS_SYNC_PRINCIPAL_PATTERN",
        "_TEXT_PATTERN", "_FILE_NAME_PATTERN", "_CURSOR_PATTERN",
    ):
        assert getattr(lms, name) == getattr(lms_contract, name), name


def test_the_bridge_patterns_are_the_committed_schema_patterns(lms) -> None:
    node = _schema("LmsCatalogPage")["$defs"]["LmsNode"]["properties"]
    assert node["name"]["pattern"] == lms._TEXT_PATTERN
    assert _schema("LmsAttachment")["properties"]["file_name"]["pattern"] == lms._FILE_NAME_PATTERN
    assert _schema("LmsCatalogRequest")["properties"]["owner_user_id"]["pattern"] == lms.LMS_SYNC_PRINCIPAL_PATTERN
    assert _schema("LmsCatalogPage")["properties"]["next_cursor"]["anyOf"][0]["pattern"] == lms._CURSOR_PATTERN
    assert _schema("LmsCatalogPage")["properties"]["items"]["maxItems"] == lms.MAX_CATALOG_PAGE_ITEMS


def test_every_lms_method_has_the_signed_body_bound() -> None:
    guard = ast.parse((_BRIDGE_SOURCE / "raven_chat_bridge/wsgi_s2s_guard.py").read_text(encoding="utf-8"))
    assignment = next(
        node for node in guard.body
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "S2S_METHODS"
    )
    S2S_METHODS = {element.value for element in assignment.value.args[0].elts}
    assert {f"raven_chat_bridge.lms_read.{name}" for name in ("lms_catalog", "lms_lesson_content", "lms_file")} <= S2S_METHODS


def test_the_timezone_conversion_uses_the_bridge_zone(lms) -> None:
    assert lms._rfc3339(lms._utc(datetime(2026, 1, 1, 2, 0))) == "2026-01-01T00:00:00.000000Z"
    assert lms._rfc3339(lms._utc(datetime(2026, 1, 1, 2, 0, tzinfo=UTC))) == "2026-01-01T02:00:00.000000Z"
    lms.frappe.conf.pop("raven_chat_bridge_timezone")
    with pytest.raises(ValueError, match="timezone must be configured"):
        lms._utc(datetime(2026, 1, 1))


def test_quote_variants_of_a_linked_url_both_resolve(lms) -> None:
    assert lms._quoted("/private/files/linked deck.pptx") == quote("/private/files/linked deck.pptx", safe="/")
    assert lms._like("/files/a_b%c") == "%/files/a\\_b\\%c%"


def test_scanning_crosses_read_batches_past_rows_no_student_can_see(lms, site, monkeypatch) -> None:
    """A page keeps scanning past unreadable rows; the batch size is not the page."""

    _university(site)
    [whole] = _pages(lms)
    for index in range(7):
        site.add("Course Chapter", name=f"0000 Hidden {index}", title="Hidden", course="draft-1", is_scorm_package=0)
    monkeypatch.setattr(lms, "MAX_CATALOG_PAGE_ITEMS", 2)
    pages = _pages(lms)
    assert [item["name"] for page in pages for item in page["items"]] == [item["name"] for item in whole["items"]]
    assert all(len(page["items"]) == 2 for page in pages[:-1])


# --- review fixes (B1) ----------------------------------------------------


def _attach(site: Site, lesson: str, name: str, url: str, content: bytes | None, **row) -> None:
    site.file(name, url, content, attached_to_doctype="Course Lesson", attached_to_name=lesson, **row)


def test_a_lesson_attachment_of_the_instructor_stays_hidden_when_the_body_links_it(lms, site) -> None:
    """A Desk or instructor ``File`` linked in the displayed body is still the instructor's."""

    _university(site)
    tibia = next(row for row in site.tables["Course Lesson"] if row["name"] == "0002 Tibia")
    tibia["body"] = "See [desk](/private/files/desk.docx) and {{ PDF(\"/private/files/teacher.pdf\") }}."
    content = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0002 Tibia")
    assert content["attachments"] == []
    for name in ("FILE-desk", "FILE-teacher"):
        with pytest.raises(PermissionError, match=f"^{DENIAL}$"):
            lms.lms_file(owner_user_id=PRINCIPAL, file=name, offset=0, length=1, **_file_version(site, name))
    # The same URL behind an unattached ``File`` is the student's: the dedupe
    # survivor is picked among the rows the instructor rule leaves.
    site.file("FILE-desk-z", "/private/files/desk.docx", None, file_name="desk.docx")
    content = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0002 Tibia")
    assert [item["file"] for item in content["attachments"]] == ["FILE-desk-z"]
    lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-desk-z", offset=0, length=4, **_file_version(site, "FILE-desk-z"))
    assert lms.frappe.local.response["filecontent"] == b"desk"


def test_editorjs_content_without_text_is_still_the_displayed_body(lms, site) -> None:
    _university(site)
    tibia = next(row for row in site.tables["Course Lesson"] if row["name"] == "0002 Tibia")
    tibia["content"] = json.dumps({"blocks": [
        {"type": "upload", "data": {"file_url": "/files/handout.txt", "file_type": "TXT"}},
        {"type": "image", "data": {"file": {"url": "/files/photo.png"}}},
    ]})
    tibia["body"] = "Hidden legacy text, see [old](/private/files/legacy.pdf)."
    content = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0002 Tibia")
    _conforms(content, "LmsLessonContent")
    assert (content["body_format"], content["body_html"]) == ("editorjs_text", "")
    assert [item["file"] for item in content["attachments"]] == ["FILE-handout-a"]
    # Empty blocks fall back to the legacy body, links included.
    tibia["content"] = json.dumps({"blocks": []})
    content = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0002 Tibia")
    assert (content["body_format"], content["body_html"]) == ("markdown", tibia["body"])
    assert [item["file"] for item in content["attachments"]] == ["FILE-legacy"]


@pytest.mark.parametrize(
    ("file_name", "url"),
    [("lecture.pdf", "/private/files/lecture.mp4"), ("lecture.pdf", "/private/files/lecture.docx"), ("notes", "/private/files/notes.png")],
)
def test_the_listed_type_is_the_type_of_the_bytes_on_disk(lms, site, file_name, url) -> None:
    _university(site)
    _attach(site, "0002 Tibia", "FILE-relabelled", url, b"not what the label says", file_name=file_name, attached_to_field="content")
    assert lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0002 Tibia")["attachments"] == []
    with pytest.raises(PermissionError, match=f"^{DENIAL}$"):
        lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-relabelled", offset=0, length=1, **_file_version(site, "FILE-relabelled"))


def test_a_draft_course_node_carries_neither_its_title_nor_its_edits(lms, site) -> None:
    _university(site)
    before = {item["name"]: item for item in _pages(lms)[0]["items"]}
    assert (before["draft-1"]["title"], before["soon-1"]["title"]) == ("draft-1", "soon-1")
    rendered = json.dumps(_pages(lms))
    assert "Draft" not in rendered.replace("draft-1", "") and "Coming soon" not in rendered
    for row in site.tables["LMS Course"]:
        if row["name"] in {"draft-1", "soon-1", "anatomy-1"}:
            row["title"] = row["title"] + " v2"
            row["modified"] = datetime(2026, 10, 2, 9, 0, 0)
    after = {item["name"]: item for item in _pages(lms)[0]["items"]}
    assert after["draft-1"]["digest"] == before["draft-1"]["digest"]
    assert after["soon-1"]["digest"] == before["soon-1"]["digest"]
    assert after["anatomy-1"]["digest"] != before["anatomy-1"]["digest"]
    # Publishing it is a change the API sees.
    next(row for row in site.tables["LMS Course"] if row["name"] == "draft-1")["published"] = 1
    published = {item["name"]: item for item in _pages(lms)[0]["items"]}["draft-1"]
    assert (published["title"], published["published"]) == ("Draft v2", True)
    assert published["digest"] != before["draft-1"]["digest"]


def test_the_attachment_digest_stops_at_the_hashing_budget(lms, site, monkeypatch) -> None:
    _university(site)
    monkeypatch.setattr(lms, "_DIGEST_BUDGET_BYTES", len(b"handout text") + len(b"%PDF lecture") + len(b"PK pptx deck"))
    content = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0001 Femur")
    _conforms(content, "LmsLessonContent")
    digests = {item["file"]: item["digest"] for item in content["attachments"]}
    assert digests["FILE-slides"] is None
    assert digests["FILE-linked"] == hashlib.sha256(b"PK pptx deck").hexdigest()


def test_lms_file_reads_only_the_attached_lesson_and_only_the_requested_file(lms, site) -> None:
    _university(site)
    opened: list[str] = []
    get_doc = site.get_doc
    lms.frappe.get_doc = lambda doctype, name: opened.append(name) or get_doc(doctype, name)
    lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-slides", offset=0, length=1, **_file_version(site, "FILE-slides"))
    # No LIKE scan of every lesson, and no other attachment statted.
    assert not [call for doctype, call in site.calls if doctype == "Course Lesson" and call["or_filters"]]
    assert opened == ["FILE-slides"]


def test_a_file_linked_from_more_lessons_than_one_request_reads_is_refused_loudly(lms, site, monkeypatch) -> None:
    _university(site)
    monkeypatch.setattr(lms, "_MAX_LINKED_LESSONS", 2)
    for index in range(3):
        site.add(
            "Course Lesson", name=f"0000 Draft link {index}", title="Draft", chapter="0005 Draft", course="draft-1",
            is_scorm_package=0, body="[deck](/private/files/linked%20deck.pptx)",
        )
    with pytest.raises(ValueError, match="linked lesson count exceeds its bound"):
        lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-linked", offset=0, length=1, **_file_version(site, "FILE-linked"))
    # Within the bound, the readable lesson is found and served.
    monkeypatch.setattr(lms, "_MAX_LINKED_LESSONS", 4)
    lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-linked", offset=0, length=2, **_file_version(site, "FILE-linked"))
    assert lms.frappe.local.response["filecontent"] == b"PK"


def test_targeted_digest_resolves_an_attachment_past_the_shared_manifest_budget(lms, site, monkeypatch):
    _university(site)
    first = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0001 Femur")
    target = first["attachments"][-1]
    monkeypatch.setattr(lms, "_DIGEST_BUDGET_BYTES", target["size"])
    default = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0001 Femur")
    assert next(a for a in default["attachments"] if a["file"] == target["file"])["digest"] is None
    focused = lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0001 Femur", digest_file=target["file"])
    assert next(a for a in focused["attachments"] if a["file"] == target["file"])["digest"] == target["digest"]


def test_file_ranges_reject_same_size_mutation_even_with_restored_mtime(lms, site):
    _university(site)
    version = _file_version(site, "FILE-slides")
    lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-slides", offset=0, length=5, **version)
    path = Path(site.get_doc("File", "FILE-slides").get_full_path())
    stamp = path.stat()
    path.write_bytes(b"x" * version["expected_size"])
    import os
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    lms.frappe.local.response.clear()
    with pytest.raises(ValueError, match="version changed"):
        lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-slides", offset=5, length=5, **version)
    assert lms.frappe.local.response == {}


def test_malformed_editorjs_uses_the_native_legacy_body_fallback(lms):
    row = {"content": json.dumps({"blocks": [{"type": "paragraph", "data": "invalid"}]}), "body": "<p>legacy text</p>"}
    assert lms._lesson_body(row) == ("html", "<p>legacy text</p>")


def _install_audited_native_policy(lms, site, monkeypatch):
    """Execute the pinned university functions against an in-memory ORM seam."""
    class Row(dict):
        __getattr__ = dict.__getitem__
    original_get_all = lms.frappe.get_all
    def get_all(doctype, **kwargs):
        start = kwargs.pop("limit_start", 0)
        page = kwargs.pop("limit_page_length", None)
        rows = original_get_all(doctype, **kwargs)
        return [Row(row) if isinstance(row, dict) else row for row in rows[start:start + page if page is not None else None]]
    original_exists = lms.frappe.db.exists
    def exists(doctype, name):
        if doctype in {"User", "DocType"}:
            return original_exists(doctype, name)
        return any(row["name"] == name for row in site.tables.get(doctype, []))
    def get_value(doctype, name, fields, as_dict=False):
        row = next((row for row in site.tables.get(doctype, []) if row["name"] == name), None)
        return Row({field: row.get(field) for field in fields}) if row else None
    monkeypatch.setattr(lms.frappe, "get_all", get_all)
    monkeypatch.setattr(lms.frappe.db, "exists", exists)
    monkeypatch.setattr(lms.frappe.db, "get_value", get_value, raising=False)
    monkeypatch.setattr(lms.frappe, "get_installed_apps", lambda: ["frappe", "lms", "eye_college"])
    native = types.ModuleType("eye_college.demo.isolation")
    native.frappe = lms.frappe
    native.re = re
    native.DEMO_RE = r"^\s*(#{1,6}\s*)?\[EC-DEMO\]"
    fixture = _ROOT / "bridge/tests/fixtures/eye_college_demo_policy.py.fixture"
    manifest = json.loads(fixture.with_name("eye_college_demo_policy.manifest.json").read_text())
    assert hashlib.sha256(fixture.read_bytes()).hexdigest() == manifest["excerpt_sha256"]
    exec(compile(fixture.read_text(), str(fixture), "exec"), native.__dict__)
    for name in ("eye_college", "eye_college.demo"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, native.__name__, native)
    return native


@pytest.mark.parametrize("marker", ["course", "linked_education", "chapter", "lesson"])
def test_native_demo_policy_is_shared_by_catalog_content_file_identity_and_authorize(lms, site, monkeypatch, marker):
    _university(site)
    _install_audited_native_policy(lms, site, monkeypatch)
    lesson = "0001 Femur"
    lesson_row = next(row for row in site.tables["Course Lesson"] if row["name"] == lesson)
    course, chapter = lesson_row["course"], lesson_row["chapter"]
    if marker == "linked_education":
        site.add("Course", name="ordinary-education", course_name="## [EC-DEMO] protected", lms_course=course)
    else:
        doctype, name = {"course": ("LMS Course", course), "chapter": ("Course Chapter", chapter), "lesson": ("Course Lesson", lesson)}[marker]
        next(row for row in site.tables[doctype] if row["name"] == name)["title"] = "# [EC-DEMO] protected"
    catalog = lms.lms_catalog(owner_user_id=PRINCIPAL)["items"]
    assert not any(row["name"] == lesson for row in catalog)
    if marker in {"course", "linked_education"}:
        assert next(row for row in catalog if row["name"] == course)["published"] is False
        site.add("LMS Enrollment", name="enrolled", member="student", course=course)
        assert lms.enrolled_live_lms_courses("student", limit=10) == ([], 0)
    with pytest.raises(PermissionError):
        lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson=lesson)
    with pytest.raises(PermissionError):
        lms.lms_file(owner_user_id=PRINCIPAL, file="FILE-slides", offset=0, length=1, **_file_version(site, "FILE-slides"))
    access = importlib.import_module("raven_chat_bridge.lms_access")
    monkeypatch.setattr(access, "_eligible_student", lambda owner: None)
    lms.frappe.session = types.SimpleNamespace(user="Guest")
    for name in ["lms", "lms.lms", "lms.lms.utils", "lms.lms.permissions"]:
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["lms.lms.utils"].get_membership = lambda course: {"member": "student"}
    sys.modules["lms.lms.permissions"].get_lesson_gate = lambda course: (set(), None)
    assert access.allowed_lms_lessons("student", course, [lesson]) == []
    assert lms.frappe.session.user == "Guest"


@pytest.mark.parametrize("broken", ["missing", "malformed_apps", "malformed_result", "native_failure"])
def test_installed_native_policy_fails_closed_on_missing_or_malformed_evidence(lms, site, monkeypatch, broken):
    _university(site)
    native = _install_audited_native_policy(lms, site, monkeypatch)
    if broken == "missing":
        monkeypatch.delattr(lms.frappe, "get_installed_apps")
    elif broken == "malformed_apps":
        monkeypatch.setattr(lms.frappe, "get_installed_apps", lambda: "eye_college")
    elif broken == "malformed_result":
        native.record_is_demo = lambda *a: None
    else:
        def fail(*a):
            raise RuntimeError("native unavailable")
        native.record_is_demo = fail
    with pytest.raises(PermissionError, match="policy is unavailable"):
        lms.lms_lesson_content(owner_user_id=PRINCIPAL, lesson="0001 Femur")
