"""``scr/DB/schemas/pending_files.py`` (B9, release 2026-11-08)."""
from __future__ import annotations

import pytest

from scr.DB.schemas.pending_files import (
    MAX_PENDING_FILE_KEYS, decode_pending_file_keys, encode_pending_file_keys, validate_pending_file_keys,
)

KEYS = ("raven-file-message-0001", "raven-file-message-0002")


def test_keys_round_trip_in_send_order_and_nothing_is_null():
    raw = encode_pending_file_keys(KEYS)
    assert raw == '{"keys":["raven-file-message-0001","raven-file-message-0002"],"version":1}'
    assert decode_pending_file_keys(raw) == KEYS
    assert encode_pending_file_keys(()) is None and decode_pending_file_keys(None) == ()


@pytest.mark.parametrize("keys", [
    ("short",), ("raven-file message-0001",), (KEYS[0], KEYS[0]),
    tuple(f"raven-file-message-{index:04d}" for index in range(MAX_PENDING_FILE_KEYS + 1)), "raven-file-message-0001",
])
def test_invalid_keys_are_refused(keys):
    with pytest.raises(ValueError):
        validate_pending_file_keys(keys)


@pytest.mark.parametrize("raw", ['{"keys":[],"version":1}', '{"version":1,"keys":["raven-file-message-0001"]}',
                                 '{"keys":["raven-file-message-0001"],"version":2}', "[]", "not json"])
def test_a_non_canonical_or_foreign_stored_value_is_refused(raw):
    with pytest.raises(ValueError):
        decode_pending_file_keys(raw)


def test_the_job_request_carries_validated_keys():
    from pydantic import ValidationError
    from scr.integrations.raven_job_contract import RavenJobRequest

    base = dict(owner_user_id="student@example.invalid", channel_id="channel-1", question_message_id="q1",
                question="what is in my notes?")
    assert RavenJobRequest(**base, pending_file_keys=KEYS).pending_file_keys == KEYS
    assert RavenJobRequest(**base).pending_file_keys == ()
    with pytest.raises(ValidationError):
        RavenJobRequest(**base, pending_file_keys=("bad key",))


# -- the selection a waiting answer is widened to (dispatcher, B9) --

from uuid import UUID  # noqa: E402

from scr.DB.schemas.native_library import (  # noqa: E402
    NativeLibraryCourseSelection, NativeLibrarySelection, is_widened_selection, require_single_course,
    widen_selection_with_files,
)

COURSE = "course/" + "a" * 64
OWN = UUID("00000000-0000-4000-8000-000000000001")
NEW = UUID("00000000-0000-4000-8000-000000000002")


def _v2(*courses: str, private=()) -> NativeLibrarySelection:
    return NativeLibrarySelection.from_course_selections(course_selections=tuple(
        NativeLibraryCourseSelection.from_values(course_ref=course, chapter_refs=("academic:one",),
                                                 private_resource_ids=private, lesson_refs=("lesson-1",))
        for course in courses
    ))


def test_a_ready_file_becomes_the_questions_only_material_in_its_course():
    """Student-modes plan 2026-11-09 (owner): a question sent with a file is
    answered from that file only, in its course (shape kept)."""
    accepted = _v2(COURSE, private=(OWN,))
    widened = widen_selection_with_files(accepted, (NEW,))
    entry = widened.course_selections[0]
    assert entry.private_resource_ids == (str(NEW),)
    assert (entry.course_ref, entry.chapter_refs, entry.lesson_refs) == (COURSE, (), ())
    # The acceptance digest of the wider choice, and a round trip through storage.
    assert NativeLibrarySelection.from_canonical_json(widened.canonical_json).digest == widened.digest != accepted.digest
    v1 = NativeLibrarySelection.from_values(course_ref=COURSE, chapter_refs=("academic:one",))
    assert widen_selection_with_files(v1, (str(NEW),)).private_resource_ids == (str(NEW),)
    assert widen_selection_with_files(v1, (NEW,)).course_selections == ()


def test_only_one_chosen_course_can_wait_for_files():
    with pytest.raises(ValueError):
        require_single_course(_v2(COURSE, "course/" + "b" * 64))
    with pytest.raises(ValueError):
        require_single_course(None)
    with pytest.raises(ValueError):
        widen_selection_with_files(_v2(COURSE, "course/" + "b" * 64), (NEW,))


def test_a_widened_job_is_recognised_as_the_same_accepted_question():
    accepted = _v2(COURSE, private=(OWN,))
    widened = widen_selection_with_files(accepted, (NEW,))
    assert is_widened_selection(widened, accepted, pending_keys=KEYS[:1]) is True
    assert is_widened_selection(accepted, accepted, pending_keys=KEYS) is False  # nothing added
    two = widen_selection_with_files(accepted, (NEW, UUID(int=3)))
    assert is_widened_selection(two, accepted, pending_keys=KEYS[:1]) is False  # more files than keys
    other = widen_selection_with_files(_v2("course/" + "b" * 64, private=(OWN,)), (NEW,))
    assert is_widened_selection(other, accepted, pending_keys=KEYS) is False
