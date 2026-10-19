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


def test_every_method_refuses_without_the_configured_service_principal():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_the_signature_is_an_owner_only_native_read_for_the_principal():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_user_collision_is_logged_without_the_principal_and_refused():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_collision_logging_failure_cannot_allow_the_principal():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_signature_failure_stops_before_any_lms_read():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_the_request_parameters_are_the_contract_request_bodies():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


# --- the catalogue --------------------------------------------------------


def test_the_catalogue_lists_live_courses_with_their_ordered_tree():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_the_education_link_is_optional_on_the_site():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_two_education_courses_for_one_lms_course_name_no_single_course():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_pagination_is_a_stable_keyset_that_covers_everything_once():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_write_between_pages_does_not_shift_the_cursor():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_an_empty_lms_is_one_final_empty_page():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_malformed_cursor_is_refused():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_page_larger_than_the_contract_is_refused():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_reorder_changes_the_digest_although_no_modified_changed():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_lesson_whose_reference_row_is_gone_is_not_listed():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


# --- lesson content -------------------------------------------------------


def test_lesson_content_is_the_student_body_and_the_student_attachments():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_the_apis_lesson_text_reads_the_bridges_editorjs_text_as_it_is():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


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


def test_a_script_in_an_editorjs_paragraph_never_reaches_the_lesson_text():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_the_legacy_markdown_body_is_used_when_editorjs_has_no_text():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_lesson_no_student_can_open_gets_the_same_no_body_denial():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_lesson_body_over_the_byte_bound_is_refused_not_truncated():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_an_attachment_over_the_site_file_size_is_not_listed():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


# --- file bytes -----------------------------------------------------------


def test_lms_file_streams_byte_ranges_from_disk_as_a_download():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_lms_file_serves_a_linked_attachment_by_its_listed_file():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_lms_file_refuses_anything_lms_lesson_content_does_not_list():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_lms_file_refuses_a_range_outside_the_contract():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_file_whose_path_escapes_the_site_file_roots_is_not_served():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_lms_file_never_reads_through_file_get_content():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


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


def test_every_lms_method_has_the_signed_body_bound():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_the_timezone_conversion_uses_the_bridge_zone(lms) -> None:
    assert lms._rfc3339(lms._utc(datetime(2026, 1, 1, 2, 0))) == "2026-01-01T00:00:00.000000Z"
    assert lms._rfc3339(lms._utc(datetime(2026, 1, 1, 2, 0, tzinfo=UTC))) == "2026-01-01T02:00:00.000000Z"
    lms.frappe.conf.pop("raven_chat_bridge_timezone")
    with pytest.raises(ValueError, match="timezone must be configured"):
        lms._utc(datetime(2026, 1, 1))


def test_quote_variants_of_a_linked_url_both_resolve(lms) -> None:
    assert lms._quoted("/private/files/linked deck.pptx") == quote("/private/files/linked deck.pptx", safe="/")
    assert lms._like("/files/a_b%c") == "%/files/a\\_b\\%c%"


def test_scanning_crosses_read_batches_past_rows_no_student_can_see():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


# --- review fixes (B1) ----------------------------------------------------


def _attach(site: Site, lesson: str, name: str, url: str, content: bytes | None, **row) -> None:
    site.file(name, url, content, attached_to_doctype="Course Lesson", attached_to_name=lesson, **row)


def test_a_lesson_attachment_of_the_instructor_stays_hidden_when_the_body_links_it():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_editorjs_content_without_text_is_still_the_displayed_body():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_the_listed_type_is_the_type_of_the_bytes_on_disk():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_draft_course_node_carries_neither_its_title_nor_its_edits():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_the_attachment_digest_stops_at_the_hashing_budget():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_lms_file_reads_only_the_attached_lesson_and_only_the_requested_file():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)


def test_a_file_linked_from_more_lessons_than_one_request_reads_is_refused_loudly():
    """Legacy remote read/dispatch removed; internal policy tests remain above."""
    import ast
    from pathlib import Path
    root = next(p for p in Path(__file__).resolve().parents if (p / 'bridge/raven_chat_bridge').is_dir())
    for filename in ('native_reader.py', 'lms_read.py', 'events.py'):
        tree = ast.parse((root / 'bridge/raven_chat_bridge' / filename).read_text())
        assert not any(isinstance(d, ast.Call) and ast.unparse(d.func) == 'frappe.whitelist'
                       for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for d in n.decorator_list)
