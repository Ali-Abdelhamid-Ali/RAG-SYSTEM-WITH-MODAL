"""The LMS read contract (``lms-read-v1``) and its committed JSON Schema.

The bridge cannot import ``scr``, so ``test/contracts/lms/*.schema.json`` is
the copy it validates against.  These tests pin those files to what the models
generate, byte for byte, in both directions (no stale file, no missing file).
Regenerate after a reviewed contract change with::

    .venv/bin/python -c "from test.scr.integrations.test_lms_contract import write_schemas; write_schemas()"

The bridge-side schema test is the next wave's (``jsonschema`` is not a
dependency here).
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from scr.integrations import lms_contract
from scr.integrations.lms_contract import (
    LMS_CONTRACT_MODELS,
    LMS_FILE_CONTENT_TYPES,
    LMS_READ_CONTRACT_VERSION,
    MAX_CATALOG_PAGE_ITEMS,
    MAX_LESSON_BODY_BYTES,
    MAX_CONCURRENT_LMS_SYNCS,
    MAX_LMS_FILE_BYTES,
    MAX_LMS_FILE_CHUNK_BYTES,
    MAX_LMS_NAME_LENGTH,
    LmsAttachment,
    LmsCatalogPage,
    LmsCatalogRequest,
    LmsFileRequest,
    LmsIdentityExtension,
    LmsLessonContent,
    LmsLessonContentRequest,
    LmsNode,
    LmsSyncNotice,
    lms_contract_json_schemas,
    validate_lms_sync_principal,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA_DIR = REPO_ROOT / "test" / "contracts" / "lms"
DIGEST = "a" * 64
MODIFIED = "2026-10-12T09:30:00+00:00"
PRINCIPAL = "raven-lms-sync@service.invalid"
PDF = "application/pdf"


def _render(schema: dict) -> str:
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write_schemas() -> None:
    SCHEMA_DIR.mkdir(parents=True, exist_ok=True)
    for name, schema in lms_contract_json_schemas().items():
        (SCHEMA_DIR / f"{name}.schema.json").write_text(_render(schema), encoding="utf-8")


def _course(**overrides) -> dict:
    return {
        "doctype": "LMS Course",
        "name": "ophthalmology-101",
        "kind": "course",
        "parent": None,
        "title": "Ophthalmology",
        "title_ar": "طب العيون",
        "sort_order": 0,
        "published": True,
        "modified": MODIFIED,
        "digest": DIGEST,
        "education_course": "OPH-101",
        "programs": ["MBBCh"],
    } | overrides


def _lesson(**overrides) -> dict:
    return {
        "doctype": "Course Lesson",
        "name": "lesson-1",
        "kind": "lesson",
        "parent": "chapter-1",
        "title": "Glaucoma",
        "title_ar": None,
        "sort_order": 3,
        "published": None,
        "modified": MODIFIED,
        "digest": DIGEST,
        "education_course": None,
        "programs": [],
    } | overrides


def _attachment(**overrides) -> dict:
    return {
        "file": "a1b2c3d4e5",
        "file_name": "Glaucoma slides.pdf",
        "content_type": PDF,
        "size": 1024,
        "modified": MODIFIED,
        "digest": None,
    } | overrides


def _content(body: str = "# Glaucoma\n\nالضغط", **overrides) -> dict:
    return {
        "contract_version": LMS_READ_CONTRACT_VERSION,
        "lesson": "lesson-1",
        "course": "ophthalmology-101",
        "chapter": "chapter-1",
        "modified": MODIFIED,
        "body_html": body,
        "body_format": "markdown",
        "body_digest": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "attachments": [_attachment()],
    } | overrides


# --- the committed JSON Schema -------------------------------------------


def test_the_committed_json_schemas_are_exactly_what_the_models_generate():
    generated = {f"{name}.schema.json": _render(schema) for name, schema in lms_contract_json_schemas().items()}
    committed = {path.name: path.read_text(encoding="utf-8") for path in SCHEMA_DIR.glob("*.schema.json")}
    assert set(committed) == set(generated), "regenerate test/contracts/lms (see the module docstring)"
    for name, text in generated.items():
        assert committed[name] == text, f"{name} is stale; regenerate test/contracts/lms"


def test_every_contract_model_is_published_and_closed():
    assert {model.__name__ for model in LMS_CONTRACT_MODELS} == {
        "LmsNode", "LmsCatalogPage", "LmsAttachment", "LmsLessonContent", "LmsSyncNotice",
        "LmsIdentityExtension", "LmsCatalogRequest", "LmsLessonContentRequest", "LmsFileRequest",
    }
    for name, schema in lms_contract_json_schemas().items():
        assert schema["additionalProperties"] is False, name
        for definition in schema.get("$defs", {}).values():
            assert definition["additionalProperties"] is False, name
        assert LMS_CONTRACT_MODELS[[m.__name__ for m in LMS_CONTRACT_MODELS].index(name)].model_config["frozen"]


def test_the_schema_carries_the_bounds_the_bridge_must_enforce():
    schemas = lms_contract_json_schemas()
    assert schemas["LmsCatalogPage"]["properties"]["items"]["maxItems"] == MAX_CATALOG_PAGE_ITEMS == 500
    assert schemas["LmsLessonContent"]["properties"]["body_html"]["maxLength"] == MAX_LESSON_BODY_BYTES == 524288
    assert schemas["LmsAttachment"]["properties"]["size"]["maximum"] == MAX_LMS_FILE_BYTES
    assert set(schemas["LmsAttachment"]["properties"]["content_type"]["enum"]) == set(LMS_FILE_CONTENT_TYPES.values())
    assert set(LMS_FILE_CONTENT_TYPES) == {"pdf", "pptx", "docx", "txt"}
    assert schemas["LmsCatalogPage"]["properties"]["contract_version"]["const"] == "lms-read-v1"


def test_the_file_cap_is_the_declared_upload_default():
    """``MAX_LMS_FILE_BYTES`` is a literal so the schema is environment-free; pin it to the helper's default."""

    tree = ast.parse((REPO_ROOT / "scr" / "helper" / "__init__.py").read_text(encoding="utf-8"))
    defaults = [
        node.value.args[1]
        for node in tree.body
        if isinstance(node, ast.Assign)
        and [getattr(target, "id", None) for target in node.targets] == ["MAX_UPLOAD_BYTES"]
    ]
    assert len(defaults) == 1
    declared = eval(compile(ast.Expression(defaults[0]), "<default>", "eval"), {"__builtins__": {}})  # noqa: S307
    assert MAX_LMS_FILE_BYTES == declared == 50 * 1024 * 1024


def test_the_contract_imports_nothing_first_party():
    tree = ast.parse(Path(lms_contract.__file__).read_text(encoding="utf-8"))
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert not {name for name in imported if name.split(".")[0] in {"scr", "test", "tools"}}


# --- nodes and pages -------------------------------------------------------


def test_a_course_chapter_and_lesson_are_accepted_and_timestamps_become_utc():
    course = LmsNode.model_validate(_course(modified="2026-10-12T12:30:00+03:00"))
    assert course.modified == datetime(2026, 10, 12, 9, 30, tzinfo=UTC)
    assert course.modified.utcoffset() == timedelta(0)
    chapter = LmsNode.model_validate(_lesson(doctype="Course Chapter", kind="chapter", name="chapter-1", parent="ophthalmology-101"))
    assert chapter.parent == "ophthalmology-101"
    assert LmsNode.model_validate(_lesson()).programs == ()
    assert LmsNode.model_validate_json(json.dumps(_course())).title_ar == "طب العيون"


@pytest.mark.parametrize(
    "overrides",
    [
        {"modified": "2026-10-12T09:30:00"},  # naive
        {"digest": "A" * 64},
        {"digest": "a" * 63},
        {"name": "x" * (MAX_LMS_NAME_LENGTH + 1)},
        {"name": ""},
        {"name": "bad\x00name"},
        {"name": "bad\nname"},
        {"name": "bad\x85name"},
        {"name": "trailing "},
        {"name": "name\n"},
        {"digest": DIGEST + "\n"},
        {"name": "course\u00ad"},
        {"name": "course\u200b"},
        {"name": "course\u200c"},
        {"name": "course\u200d"},
        {"name": "course\u200e"},
        {"name": "course\u200f"},
        {"name": "course\u202a"},
        {"name": "course\u202e"},
        {"name": "course\u2060"},
        {"name": "course\u2064"},
        {"name": "course\u2066"},
        {"name": "course\u2069"},
        {"name": "course\ufeff"},
        {"title": "Glaucoma \u202e lecture"},
        {"title_ar": "\u200fطب"},
        {"education_course": "OPH\u200b-101"},
        {"title": " leading"},
        {"doctype": "Course Lesson"},  # kind course
        {"parent": "somewhere"},
        {"published": None},
        {"published": "true"},
        {"published": 1},
        {"sort_order": -1},
        {"sort_order": "3"},
        {"sort_order": 1.5},
        {"programs": ["MBBCh", "MBBCh"]},
        {"unexpected": "field"},
    ],
)
def test_a_malformed_course_is_refused(overrides):
    with pytest.raises(ValidationError):
        LmsNode.model_validate(_course(**overrides))


@pytest.mark.parametrize(
    "overrides",
    [
        {"parent": None},
        {"published": False},
        {"education_course": "OPH-101"},
        {"programs": ["MBBCh"]},
        {"kind": "chapter"},
    ],
)
def test_a_lesson_carries_no_course_only_fields(overrides):
    with pytest.raises(ValidationError):
        LmsNode.model_validate(_lesson(**overrides))


def test_a_node_is_frozen():
    node = LmsNode.model_validate(_course())
    with pytest.raises(ValidationError):
        node.title = "changed"


def test_a_catalog_page_is_bounded_unique_and_versioned():
    nodes = [_lesson(name=f"lesson-{index}") for index in range(MAX_CATALOG_PAGE_ITEMS)]
    page = LmsCatalogPage.model_validate(
        {"contract_version": "lms-read-v1", "items": nodes, "next_cursor": "eyJ0IjoxfQ"}
    )
    assert len(page.items) == 500
    assert LmsCatalogPage.model_validate({"contract_version": "lms-read-v1", "items": [], "next_cursor": None}).next_cursor is None
    for invalid in (
        {"items": nodes + [_lesson(name="lesson-extra")]},
        {"items": [_lesson(), _lesson()]},
        {"contract_version": "lms-read-v2"},
        {"next_cursor": ""},
        {"next_cursor": "has space"},
        {"next_cursor": "x" * 513},
        {"next_cursor": "abc"},  # empty page with a cursor: the bridge never advanced
    ):
        with pytest.raises(ValidationError):
            LmsCatalogPage.model_validate({"contract_version": "lms-read-v1", "items": [], "next_cursor": None} | invalid)


# --- lesson content and attachments ---------------------------------------


def test_lesson_content_is_accepted_with_a_matching_body_digest():
    content = LmsLessonContent.model_validate(_content())
    assert content.attachments[0].content_type == PDF
    LmsLessonContent.model_validate(_content(body=""))


def test_the_body_limit_counts_utf8_bytes_not_characters():
    at_limit = "a" * MAX_LESSON_BODY_BYTES
    LmsLessonContent.model_validate(_content(body=at_limit))
    with pytest.raises(ValidationError):
        LmsLessonContent.model_validate(_content(body=at_limit + "a"))
    # Two bytes per Arabic letter: within the character bound, over the byte bound.
    arabic = "ع" * (MAX_LESSON_BODY_BYTES // 2 + 1)
    assert len(arabic) <= MAX_LESSON_BODY_BYTES < len(arabic.encode("utf-8"))
    with pytest.raises(ValidationError, match="byte limit"):
        LmsLessonContent.model_validate(_content(body=arabic))


@pytest.mark.parametrize(
    "overrides",
    [
        {"body_digest": DIGEST},
        {"body_format": "pdf"},
        {"attachments": [_attachment(), _attachment()]},
        {"attachments": [_attachment(file=f"f{index}") for index in range(65)]},
        {"contract_version": "lms-read-v0"},
    ],
)
def test_malformed_lesson_content_is_refused(overrides):
    with pytest.raises(ValidationError):
        LmsLessonContent.model_validate(_content() | overrides)


@pytest.mark.parametrize(
    ("file_name", "content_type"),
    [(f"notes.{extension}", mime) for extension, mime in LMS_FILE_CONTENT_TYPES.items()]
    + [("NOTES.PDF", PDF), ("محاضرة ١.pptx", LMS_FILE_CONTENT_TYPES["pptx"])],
)
def test_each_allowed_attachment_type_is_accepted(file_name, content_type):
    LmsAttachment.model_validate(_attachment(file_name=file_name, content_type=content_type))


@pytest.mark.parametrize(
    "overrides",
    [
        {"content_type": "video/mp4", "file_name": "lecture.mp4"},
        {"content_type": "image/png", "file_name": "eye.png"},
        {"file_name": "slides.docx"},  # extension disagrees with PDF
        {"file_name": "slides"},
        {"file_name": ".pdf"},
        {"file_name": "../etc/passwd.pdf"},
        {"file_name": "dir\\slides.pdf"},
        {"size": 0},
        {"size": MAX_LMS_FILE_BYTES + 1},
        {"size": True},
        {"digest": "z" * 64},
        {"modified": "2026-10-12T09:30:00"},
    ],
)
def test_a_malformed_attachment_is_refused(overrides):
    with pytest.raises(ValidationError):
        LmsAttachment.model_validate(_attachment(**overrides))


def test_an_attachment_at_the_file_cap_is_accepted():
    assert LmsAttachment.model_validate(_attachment(size=MAX_LMS_FILE_BYTES, digest=DIGEST)).size == MAX_LMS_FILE_BYTES


# --- notices, identity, requests ------------------------------------------


@pytest.mark.parametrize("doctype", ["Course Lesson", "Course Chapter", "LMS Course", "File"])
@pytest.mark.parametrize("event", ["insert", "update", "delete"])
def test_every_sync_notice_shape_is_accepted(doctype, event):
    notice = LmsSyncNotice.model_validate({"doctype": doctype, "name": "x1", "event": event, "modified": "2026-10-12T09:30:00Z"})
    assert notice.modified.tzinfo is not None


@pytest.mark.parametrize(
    "overrides",
    [{"doctype": "User"}, {"event": "rename"}, {"modified": "2026-10-12T09:30:00"}, {"name": "x\ty"}, {"extra": 1}],
)
def test_a_malformed_sync_notice_is_refused(overrides):
    with pytest.raises(ValidationError):
        LmsSyncNotice.model_validate({"doctype": "File", "name": "x1", "event": "update", "modified": MODIFIED} | overrides)


def test_the_identity_extension_is_bounded_and_unique():
    assert LmsIdentityExtension.model_validate({"lms_course_ids": ["a", "b"]}).lms_course_ids == ("a", "b")
    assert LmsIdentityExtension.model_validate({"lms_course_ids": []}).lms_course_ids == ()
    LmsIdentityExtension.model_validate({"lms_course_ids": [f"c{index}" for index in range(512)]})
    for invalid in (
        ["a", "a"], [f"c{index}" for index in range(513)], ["bad\x00"], [" a"], ["course\u200b"],
        ["\ufeffcourse"], ["a\u2066b"], ["a\n"],
    ):
        with pytest.raises(ValidationError):
            LmsIdentityExtension.model_validate({"lms_course_ids": invalid})
    with pytest.raises(ValidationError):
        LmsIdentityExtension.model_validate({"lms_course_ids": [], "course_source_ids": []})


def test_read_requests_are_signed_as_the_service_principal_only():
    assert LmsCatalogRequest.model_validate({"owner_user_id": PRINCIPAL}).cursor is None
    LmsCatalogRequest.model_validate({"owner_user_id": PRINCIPAL, "cursor": "abc_-.~"})
    LmsLessonContentRequest.model_validate({"owner_user_id": PRINCIPAL, "lesson": "lesson-1"})
    LmsFileRequest.model_validate({"owner_user_id": PRINCIPAL, "file": "a1b2c3d4e5", "expected_digest": "a" * 64, "expected_size": 1, "offset": 0, "length": 1})
    for owner in ("student@example.edu", "Administrator", "Guest", "raven-lms-sync@service.invalid ", "x@service.invalid", ""):
        with pytest.raises(ValidationError):
            LmsCatalogRequest.model_validate({"owner_user_id": owner})
        with pytest.raises(ValueError):
            validate_lms_sync_principal(owner)
    assert validate_lms_sync_principal(PRINCIPAL) == PRINCIPAL
    with pytest.raises(ValueError):
        validate_lms_sync_principal(None)


def test_a_timestamp_in_another_zone_serializes_as_utc():
    notice = LmsSyncNotice(
        doctype="File", name="x1", event="delete",
        modified=datetime(2026, 10, 12, 12, 30, tzinfo=timezone(timedelta(hours=3))),
    )
    assert json.loads(notice.model_dump_json())["modified"] == "2026-10-12T09:30:00Z"


# --- review fixes: what the schema cannot say, how lms_file moves bytes ----


@pytest.mark.parametrize(
    ("pattern", "value"),
    [
        (lms_contract._TEXT_PATTERN, "name\n"),
        (lms_contract._FILE_NAME_PATTERN, "slides.pdf\n"),
        (lms_contract._SHA256_PATTERN, DIGEST + "\n"),
        (lms_contract.LMS_SYNC_PRINCIPAL_PATTERN, PRINCIPAL + "\n"),
    ],
)
def test_a_python_reader_must_fullmatch_the_published_patterns(pattern, value):
    """Python's ``$`` matches before a final newline; Pydantic and ``re.fullmatch`` do not."""

    assert re.search(pattern, value) is not None  # why re.search is not enough
    assert re.fullmatch(pattern, value) is None
    assert re.fullmatch(pattern, value[:-1]) is not None


def test_a_trailing_newline_is_refused_by_the_models():
    with pytest.raises(ValidationError):
        LmsNode.model_validate(_course(name="ophthalmology-101\n"))
    with pytest.raises(ValidationError):
        LmsNode.model_validate(_course(digest=DIGEST + "\n"))
    with pytest.raises(ValidationError):
        LmsAttachment.model_validate(_attachment(file_name="slides.pdf\n"))


def test_every_schema_lists_the_rules_only_the_models_enforce():
    schemas = lms_contract_json_schemas()
    assert set(lms_contract._INVARIANTS) == set(schemas)
    for name, schema in schemas.items():
        rules = schema["x-lms-model-only-invariants"]
        assert rules == [*lms_contract._COMMON_INVARIANTS, *lms_contract._INVARIANTS[name]], name
        assert any("re.fullmatch" in rule for rule in rules), name
        assert any("UTC offset" in rule for rule in rules), name
    assert any("published" in rule for rule in schemas["LmsNode"]["x-lms-model-only-invariants"])
    assert any("published" in rule for rule in schemas["LmsLessonContent"]["x-lms-model-only-invariants"])
    assert any("published" in rule for rule in schemas["LmsFileRequest"]["x-lms-model-only-invariants"])
    assert any("next_cursor is null" in rule for rule in schemas["LmsCatalogPage"]["x-lms-model-only-invariants"])


def test_repeatable_lists_are_unique_items_in_the_schema():
    schemas = lms_contract_json_schemas()
    assert schemas["LmsNode"]["properties"]["programs"]["uniqueItems"] is True
    assert schemas["LmsCatalogPage"]["properties"]["items"]["uniqueItems"] is True
    assert schemas["LmsLessonContent"]["properties"]["attachments"]["uniqueItems"] is True
    assert schemas["LmsIdentityExtension"]["properties"]["lms_course_ids"]["uniqueItems"] is True


@pytest.mark.parametrize("character", ["\u00ad", "\u200b", "\u200d", "\u202e", "\u2060", "\u2068", "\ufeff"])
def test_invisible_format_characters_are_refused_in_names_titles_and_file_names(character):
    with pytest.raises(ValidationError):
        LmsNode.model_validate(_course(name=f"oph{character}101"))
    with pytest.raises(ValidationError):
        LmsNode.model_validate(_course(title=f"Oph{character}thalmology"))
    with pytest.raises(ValidationError):
        LmsAttachment.model_validate(_attachment(file_name=f"slides{character}.pdf"))
    with pytest.raises(ValidationError):
        LmsSyncNotice.model_validate({"doctype": "File", "name": f"x{character}1", "event": "update", "modified": MODIFIED})


def test_arabic_text_is_still_accepted():
    node = LmsNode.model_validate(_course(title="طب العيون", title_ar="الجلوكوما والضغط", name="طب-العيون"))
    assert node.name == "طب-العيون"


def test_lms_file_moves_bounded_chunks_and_one_sync_runs_at_a_time():
    assert MAX_LMS_FILE_CHUNK_BYTES == 8 * 1024 * 1024 < MAX_LMS_FILE_BYTES
    assert MAX_CONCURRENT_LMS_SYNCS == 1
    schema = lms_contract_json_schemas()["LmsFileRequest"]
    assert schema["properties"]["length"]["maximum"] == MAX_LMS_FILE_CHUNK_BYTES
    assert schema["properties"]["length"]["minimum"] == 1
    assert schema["properties"]["offset"]["exclusiveMaximum"] == MAX_LMS_FILE_BYTES
    assert set(schema["required"]) == {"owner_user_id", "file", "offset", "length", "expected_digest", "expected_size"}
    last = LmsFileRequest.model_validate(
        {"owner_user_id": PRINCIPAL, "file": "f1", "expected_digest": "a" * 64, "expected_size": MAX_LMS_FILE_BYTES, "offset": MAX_LMS_FILE_BYTES - MAX_LMS_FILE_CHUNK_BYTES, "length": MAX_LMS_FILE_CHUNK_BYTES}
    )
    assert last.offset + last.length == MAX_LMS_FILE_BYTES
    docstring = lms_contract.__doc__ or ""
    assert "download" in docstring and "never base64" in docstring and "File.get_content()" in docstring


@pytest.mark.parametrize(
    "overrides",
    [
        {},  # no range at all
        {"offset": 0},
        {"length": 1},
        {"offset": 0, "length": 0},
        {"offset": 0, "length": MAX_LMS_FILE_CHUNK_BYTES + 1},
        {"offset": -1, "length": 1},
        {"offset": MAX_LMS_FILE_BYTES, "length": 1},
        {"offset": MAX_LMS_FILE_BYTES - 1, "length": 2},
        {"offset": "0", "length": 1},
        {"offset": 0, "length": True},
    ],
)
def test_a_malformed_file_range_is_refused(overrides):
    with pytest.raises(ValidationError):
        LmsFileRequest.model_validate({"owner_user_id": PRINCIPAL, "file": "f1"} | overrides)


def test_the_contract_states_that_drafts_are_never_read():
    docstring = lms_contract.__doc__ or ""
    assert "Only published courses are readable" in docstring
    assert "never reads a draft" in docstring
    for model in (LmsNode, LmsLessonContentRequest, LmsFileRequest, LmsLessonContent):
        assert "published" in (model.__doc__ or ""), model.__name__
