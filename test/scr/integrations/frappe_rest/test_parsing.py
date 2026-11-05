"""Pure REST value parsing: names, checks, site-time datetimes, revisions, image types."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from scr.integrations.frappe_rest.parsing import (
    FrappeValueError,
    frappe_bool,
    frappe_datetime,
    message_source_revision,
    required_name,
    sniff_image_media_type,
)


def test_a_naive_frappe_datetime_is_read_in_the_site_zone() -> None:
    cairo = ZoneInfo("Africa/Cairo")
    value = frappe_datetime("2026-01-15 12:00:00.250000", cairo)
    assert value == datetime(2026, 1, 15, 10, 0, 0, 250000, tzinfo=UTC)
    assert frappe_datetime("2026-01-15 12:00:00", ZoneInfo("UTC")).tzinfo is UTC


@pytest.mark.parametrize("bad", [None, "", "yesterday", 12])
def test_an_invalid_datetime_refuses(bad: object) -> None:
    with pytest.raises(FrappeValueError):
        frappe_datetime(bad, ZoneInfo("UTC"))


def test_check_values_and_names() -> None:
    assert frappe_bool(1) is True and frappe_bool(0) is False and frappe_bool(True) is True
    with pytest.raises(FrappeValueError):
        frappe_bool("1")
    assert required_name("q-1") == "q-1"
    for bad in ("", " q", "q\n", None, "x" * 256):
        with pytest.raises(FrappeValueError):
            required_name(bad)


def test_an_unedited_message_is_revision_zero_and_an_edit_depends_only_on_text() -> None:
    assert message_source_revision(content="نص", is_edited=False) == 0
    first = message_source_revision(content="نص", is_edited=True)
    assert 1 <= first <= 2_147_483_647
    assert message_source_revision(content="نص", is_edited=True) == first
    assert message_source_revision(content="نص آخر", is_edited=True) != first


def test_image_types_come_from_magic_bytes_only() -> None:
    assert sniff_image_media_type(b"\x89PNG\r\n\x1a\n....") == "image/png"
    assert sniff_image_media_type(b"\xff\xd8\xff\xe0....") == "image/jpeg"
    assert sniff_image_media_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert sniff_image_media_type(b"<svg></svg>") is None


# -- W6 (2026-11-05): a student's file message ---------------------------------------


def test_a_file_message_is_a_student_file_unless_it_is_a_dicom_image() -> None:
    from scr.integrations.frappe_rest.parsing import is_question_image_message, is_student_file_message

    pdf = {"message_type": "File", "file": "/private/files/notes.pdf"}
    dicom = {"message_type": "File", "file": "/private/files/scan.DCM"}
    assert is_student_file_message(pdf) and not is_question_image_message(pdf)
    assert not is_student_file_message(dicom) and is_question_image_message(dicom)
    for other in ({"message_type": "Image", "file": "/files/a.png"}, {"message_type": "File", "file": ""},
                  {"message_type": "Text", "file": None}, None):
        assert not is_student_file_message(other)


def test_the_file_name_comes_from_the_url_decoded_and_bounded() -> None:
    from scr.integrations.frappe_rest.parsing import file_message_filename

    assert file_message_filename("/private/files/Cardio%20Notes.pdf?fid=1") == "Cardio Notes.pdf"
    assert file_message_filename("/files/a.txt") == "a.txt"
    for bad in ("/private/files/", "/private/files/a\x00.pdf", "/files/" + "a" * 300):
        with pytest.raises(FrappeValueError):
            file_message_filename(bad)
