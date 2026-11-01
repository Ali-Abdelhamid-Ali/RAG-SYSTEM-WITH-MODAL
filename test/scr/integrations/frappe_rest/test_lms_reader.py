"""``FrappeRestLmsReader``: the LMS sync's reader over Frappe REST (review-fix-a).

Driven against ``FakeFrappe`` through ``httpx.MockTransport``: the fake checks
that every LMS read uses the read-only service account.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from scr.integrations.frappe_rest.lms_reader import FrappeRestLmsReader
from scr.integrations.frappe_rest.settings import LmsRestReaderSettings
from scr.integrations.lms_contract import LmsCatalogPage, LmsLessonContent
from scr.integrations.lms_reader import FrappeLmsReader, LmsReaderRejected, LmsReaderUnavailable
from scr.stores.library.lms_ports import LmsContentReader
from test.scr.integrations.frappe_rest._fake_frappe import SERVICE_KEY, FakeFrappe

STAMP = "2026-10-29 09:00:00.000000"
PDF = b"%PDF-1.7 fake lecture bytes"


def _lms(fake: FakeFrappe) -> FakeFrappe:
    fake.put("LMS Course", {"name": "anatomy", "title": "Anatomy", "published": 1, "upcoming": 0, "modified": STAMP,
                            "chapters": [{"chapter": "ch-1", "idx": 1}]})
    fake.put("LMS Course", {"name": "draft", "title": "Secret draft", "published": 0, "upcoming": 0, "modified": STAMP,
                            "chapters": [{"chapter": "ch-draft", "idx": 1}]})
    fake.put("Course Chapter", {"name": "ch-1", "title": "Heart", "course": "anatomy", "is_scorm_package": 0,
                                "modified": STAMP, "lessons": [{"lesson": "les-1", "idx": 2}, {"lesson": "les-scorm", "idx": 3}]})
    fake.put("Course Chapter", {"name": "ch-draft", "title": "Hidden", "course": "draft", "is_scorm_package": 0,
                                "modified": STAMP, "lessons": [{"lesson": "les-draft", "idx": 1}]})
    content = json.dumps({"blocks": [
        {"type": "paragraph", "data": {"text": "The <b>heart</b> pumps.<script>x()</script>"}},
        {"type": "upload", "data": {"file_url": "/files/linked.pdf"}},
    ]})
    fake.put("Course Lesson", {"name": "les-1", "title": "Pump", "chapter": "ch-1", "course": "anatomy",
                               "is_scorm_package": 0, "modified": STAMP, "content": content, "body": "legacy",
                               "instructor_notes": "never read"})
    fake.put("Course Lesson", {"name": "les-scorm", "title": "Scorm", "chapter": "ch-1", "course": "anatomy",
                               "is_scorm_package": 1, "modified": STAMP})
    fake.put("Course Lesson", {"name": "les-draft", "title": "Draft", "chapter": "ch-draft", "course": "draft",
                               "is_scorm_package": 0, "modified": STAMP})
    fake.put("File", {"name": "file-1", "file_name": "lecture.pdf", "file_url": "/private/files/lecture.pdf",
                      "file_size": len(PDF), "is_folder": 0, "is_private": 1, "modified": STAMP,
                      "attached_to_doctype": "Course Lesson", "attached_to_name": "les-1", "attached_to_field": "content"})
    fake.put("File", {"name": "file-instructor", "file_name": "key.pdf", "file_url": "/private/files/key.pdf",
                      "file_size": 10, "is_folder": 0, "is_private": 1, "modified": STAMP,
                      "attached_to_doctype": "Course Lesson", "attached_to_name": "les-1", "attached_to_field": None})
    fake.put("File", {"name": "file-linked", "file_name": "linked.pdf", "file_url": "/files/linked.pdf",
                      "file_size": 7, "is_folder": 0, "is_private": 0, "modified": STAMP,
                      "attached_to_doctype": None, "attached_to_name": None, "attached_to_field": None})
    fake.put("File", {"name": "file-video", "file_name": "talk.mp4", "file_url": "/private/files/talk.mp4",
                      "file_size": 10, "is_folder": 0, "is_private": 1, "modified": STAMP,
                      "attached_to_doctype": "Course Lesson", "attached_to_name": "les-1", "attached_to_field": "content"})
    fake.service_files["/private/files/lecture.pdf"] = PDF
    return fake


def _reader(fake: FakeFrappe, **settings: int) -> FrappeRestLmsReader:
    return FrappeRestLmsReader(fake.client(), settings=LmsRestReaderSettings(**settings), max_file_bytes=1024)


def _nodes(reader: FrappeRestLmsReader) -> list:
    return [item for page in reader.catalog_pages() for item in page.items]


def test_both_readers_implement_the_library_port() -> None:
    assert isinstance(_reader(FakeFrappe()), LmsContentReader)
    for name in ("catalog_pages", "lesson_content", "file_bytes", "close"):
        assert callable(getattr(FrappeLmsReader, name)) and callable(getattr(FrappeRestLmsReader, name))


def test_the_catalogue_lists_only_what_a_student_can_open_in_the_lms_order() -> None:
    nodes = _nodes(_reader(_lms(FakeFrappe())))
    by_name = {node.name: node for node in nodes}
    assert [node.kind for node in nodes] == ["course", "course", "chapter", "lesson"]
    assert by_name["anatomy"].published is True and by_name["anatomy"].title == "Anatomy"
    # An unpublished course is listed alone, under its name, so the sync withdraws it.
    assert by_name["draft"].published is False and by_name["draft"].title == "draft"
    assert "ch-draft" not in by_name and "les-draft" not in by_name and "les-scorm" not in by_name
    assert by_name["ch-1"].parent == "anatomy" and by_name["ch-1"].sort_order == 1
    assert by_name["les-1"].parent == "ch-1" and by_name["les-1"].sort_order == 2
    assert by_name["anatomy"].education_course is None and by_name["anatomy"].programs == ()


def test_every_lms_read_uses_the_service_account() -> None:
    fake = _lms(FakeFrappe())
    reader = _reader(fake)
    _nodes(reader)
    reader.lesson_content("les-1")
    reader.file_bytes("file-1", len(PDF))
    assert fake.requests and all(r.headers["authorization"] == SERVICE_KEY.authorization() for r in fake.requests)


def test_an_unchanged_node_keeps_its_digest() -> None:
    first = {node.name: node.digest for node in _nodes(_reader(_lms(FakeFrappe())))}
    second = {node.name: node.digest for node in _nodes(_reader(_lms(FakeFrappe())))}
    assert first == second
    fake = _lms(FakeFrappe())
    fake.documents["Course Chapter"]["ch-1"]["lessons"][0]["idx"] = 5
    reordered = {node.name: node.digest for node in _nodes(_reader(fake))}
    assert reordered["les-1"] != first["les-1"] and reordered["anatomy"] == first["anatomy"]


def test_the_catalogue_is_paged_and_never_truncated() -> None:
    fake = _lms(FakeFrappe())
    for index in range(5):
        fake.put("LMS Course", {"name": f"extra-{index}", "title": "x", "published": 0, "modified": STAMP})
    assert len(_nodes(_reader(fake, page_size=2))) == 9
    with pytest.raises(LmsReaderRejected) as raised:
        _nodes(_reader(fake, page_size=2, max_rows_per_doctype=3))
    assert raised.value.code == "too_many_pages"


def test_a_page_is_a_contract_page() -> None:
    pages = list(_reader(_lms(FakeFrappe())).catalog_pages())
    assert len(pages) == 1 and isinstance(pages[0], LmsCatalogPage) and pages[0].next_cursor is None
    assert list(_reader(FakeFrappe()).catalog_pages())[0].items == ()


def test_a_lesson_is_its_displayed_body_and_its_student_attachments() -> None:
    reader = _reader(_lms(FakeFrappe()))
    _nodes(reader)
    content = reader.lesson_content("les-1")
    assert isinstance(content, LmsLessonContent)
    assert content.body_format == "editorjs_text" and content.body_html == "The heart pumps."
    assert content.body_digest == hashlib.sha256(b"The heart pumps.").hexdigest()
    assert (content.course, content.chapter) == ("anatomy", "ch-1")
    assert [item.file for item in content.attachments] == ["file-1", "file-linked"]
    assert all(item.digest is None for item in content.attachments)


def test_a_lesson_the_catalogue_did_not_place_is_denied() -> None:
    reader = _reader(_lms(FakeFrappe()))
    with pytest.raises(LmsReaderRejected) as raised:
        reader.lesson_content("les-1")
    assert raised.value.code == "denied"
    _nodes(reader)
    for lesson in ("les-draft", "les-scorm"):
        with pytest.raises(LmsReaderRejected):
            reader.lesson_content(lesson)


def test_a_file_is_read_only_when_listed_and_checked_by_size_and_digest() -> None:
    reader = _reader(_lms(FakeFrappe()))
    _nodes(reader)
    with pytest.raises(LmsReaderRejected) as raised:
        reader.file_bytes("file-1", len(PDF))
    assert raised.value.code == "denied"
    reader.lesson_content("les-1")
    assert reader.file_bytes("file-1", len(PDF), digest=hashlib.sha256(PDF).hexdigest()) == PDF
    with pytest.raises(LmsReaderRejected) as raised:
        reader.file_bytes("file-1", len(PDF), digest="0" * 64)
    assert raised.value.code == "file_digest_mismatch"
    with pytest.raises(LmsReaderRejected) as raised:
        reader.file_bytes("file-1", len(PDF) + 1)
    assert raised.value.code == "file_size_mismatch"
    with pytest.raises(LmsReaderRejected) as raised:
        reader.file_bytes("file-1", 4096)
    assert raised.value.code == "file_too_large"


def test_an_outage_is_transient_and_a_refusal_is_not() -> None:
    fake = _lms(FakeFrappe())
    fake.failures.extend([503, 503, 503])
    with pytest.raises(LmsReaderUnavailable):
        _nodes(_reader(fake))
    fake = _lms(FakeFrappe())
    fake.failures.append(403)
    with pytest.raises(LmsReaderRejected) as raised:
        _nodes(_reader(fake))
    assert raised.value.code == "denied"
