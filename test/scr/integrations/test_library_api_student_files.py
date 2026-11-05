"""The student-file use case: private scope always, one status vocabulary, a round-trip cursor."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from scr.integrations import library_api as student_files
from scr.integrations.library_api import (
    STUDENT_FILE_STATUSES,
    StudentFileCursorInvalid,
    StudentFiles,
    decode_file_cursor,
    encode_file_cursor,
    student_file_status,
)


class _Library:
    def __init__(self, runtime) -> None:
        self.calls: list[tuple[str, dict]] = []

    def stage_file(self, **arguments):
        self.calls.append(("stage_file", arguments))
        return "accepted"

    def list_private_resources_page(self, **arguments):
        self.calls.append(("page", arguments))
        return "page"

    def request_resource_deletion(self, **arguments):
        self.calls.append(("delete", arguments))
        return ("job",)


def test_every_call_is_private_and_reaches_the_library(monkeypatch) -> None:
    monkeypatch.setattr(student_files, "LibraryApiService", _Library)
    files = StudentFiles(runtime=object())
    file_id = uuid4()
    assert files.stage(actor="a", course_ref="C1", filename="notes.pdf", content_type="application/pdf",
                       content=b"%PDF-", idempotency_key="mobile-key-0000000001") == "accepted"
    assert files.page(actor="a", course_ref="C1", cursor=None, limit=20) == "page"
    assert files.delete(actor="a", file_id=file_id) == ("job",)
    (name, staged), (_, paged), (_, deleted) = files._library.calls
    assert staged["scope"] == "private" and staged["course_ref"] == "C1" and staged["chapter_ref"] is None
    assert paged == {"actor": "a", "course_ref": "C1", "cursor": None, "limit": 20}
    assert deleted == {"actor": "a", "resource_id": file_id}


@pytest.mark.parametrize(("state", "status"), [
    ("pending", "processing"), ("processing", "processing"), ("active", "ready"), ("failed", "failed"),
    ("deletion_pending", "deleting"), ("deleted", "deleting"), ("something-new", "processing"),
])
def test_core_states_map_onto_the_channel_vocabulary(state, status) -> None:
    assert student_file_status(state) == status and status in STUDENT_FILE_STATUSES


def test_the_cursor_round_trips_and_a_foreign_one_is_refused() -> None:
    cursor = (datetime(2026, 11, 3, 12, 0, tzinfo=UTC), uuid4())
    assert decode_file_cursor(encode_file_cursor(cursor)) == cursor
    for bad in ("", "not-base64!", encode_file_cursor(cursor)[:-4]):
        with pytest.raises(StudentFileCursorInvalid):
            decode_file_cursor(bad)


def test_a_raven_file_gets_the_media_type_the_library_takes_for_its_suffix() -> None:
    """W6 (2026-11-05): a Raven file message has no upload type; its suffix names it."""

    from scr.integrations.library_api import student_file_media_type

    assert student_file_media_type("Notes.PDF") == "application/pdf"
    assert student_file_media_type("a.txt") == "text/plain"
    assert student_file_media_type("deck.pptx").endswith("presentationml.presentation")
    assert student_file_media_type("doc.docx").endswith("wordprocessingml.document")
    assert student_file_media_type("song.mp3") is None and student_file_media_type("noext") is None
