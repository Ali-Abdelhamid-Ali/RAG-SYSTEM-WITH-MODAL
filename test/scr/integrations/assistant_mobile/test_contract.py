"""The ``eye_college`` wire contract, pinned by golden JSON (WS3)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from typing import get_args
from uuid import UUID

import pytest
from pydantic import ValidationError

from scr.DB.validation import AnswerOutcome
from scr.integrations.assistant_mobile.contract import (
    CITATION_TYPE,
    ERROR_TYPES,
    MOBILE_STATUSES,
    STATUS_MESSAGES,
    AssistantAskRequest,
    MobileCitation,
    TurnView,
    envelope,
    frappe_error_body,
    iso_with_offset,
    status_for_job,
    turn_payload,
)

REQUEST_ID = UUID("6f1c2b0a-3d4e-4f5a-8b6c-7d8e9f0a1b2c")
TURN_ID = "11111111-2222-5333-8444-555555555555"
CREATED = datetime(2026, 10, 29, 11, 5, 12, 345678, tzinfo=UTC)
NOW = datetime(2026, 10, 29, 11, 5, 30, 999999, tzinfo=UTC)
PLUS_THREE = timezone(timedelta(hours=3))


def test_the_status_vocabulary_is_eye_colleges_exactly() -> None:
    assert MOBILE_STATUSES == {
        "answered", "answer_partial", "no_sources", "search_incomplete", "no_answer", "provider_unavailable",
        "provider_invalid", "privacy_blocked", "invalid_request", "request_in_progress", "retention_unconfigured",
    }
    assert set(STATUS_MESSAGES) == MOBILE_STATUSES


@pytest.mark.parametrize("state", [None, "pending", "processing", "generating", "answered", "delivering"])
def test_every_unfinished_job_is_in_progress(state) -> None:
    assert status_for_job(state) == "request_in_progress"


def test_an_uncertain_job_ends_the_turn_as_no_answer() -> None:
    assert status_for_job("uncertain", failure_kind="generation_lease_expired") == "no_answer"


@pytest.mark.parametrize(("outcome", "status"), [
    ("model", "answered"), ("clarification", "answered"), ("outside_sources", "no_sources"),
    ("no_context", "no_sources"), (None, "answered"),
])
def test_a_delivered_answer_maps_by_its_outcome(outcome, status) -> None:
    assert status_for_job("delivered", outcome=outcome) == status


def test_the_outcome_table_covers_every_answer_outcome() -> None:
    for outcome in get_args(AnswerOutcome):
        assert status_for_job("delivered", outcome=outcome) in MOBILE_STATUSES


@pytest.mark.parametrize(("failure_kind", "status"), [
    ("invalid_model_answer", "provider_invalid"),
    ("invalid_structured_answer_output", "provider_invalid"),
    ("incomplete_provider_output", "provider_invalid"),
    ("library_context_unavailable", "search_incomplete"),
    ("library_context_transient", "search_incomplete"),
    ("query_rewrite_failed", "search_incomplete"),
    ("gateway_admission_rejected", "provider_unavailable"),
    ("paid_budget_unavailable", "provider_unavailable"),
    ("upstream_5xx", "provider_unavailable"),
    ("cancelled", "no_answer"),
    ("native_source_stale", "no_answer"),
    (None, "no_answer"),
])
def test_a_failed_job_maps_by_its_failure_kind(failure_kind, status) -> None:
    assert status_for_job("failed", failure_kind=failure_kind) == status


@pytest.mark.parametrize("status", sorted(MOBILE_STATUSES))
def test_golden_success_envelope_for_every_status(status) -> None:
    answered = status in {"answered", "no_sources"}
    turn = TurnView(
        status=status, request_id=REQUEST_ID, course="eye-anatomy", lesson=None, turn_id=TURN_ID, created_at=CREATED,
        answer="The cornea is avascular. [S1]" if answered else None,
        citations=(MobileCitation(course="eye-anatomy", lesson="cornea", title="Cornea notes"),) if answered else (),
    )
    body = envelope(turn_payload(turn, PLUS_THREE), now=NOW, zone=PLUS_THREE)
    expected = {"message": {"data": {
        "status": status,
        "question": None,
        "answer": "The cornea is avascular. [S1]" if answered else None,
        "citations": [{
            "type": "published_course_lesson", "file_id": None, "number": None, "course": "eye-anatomy", "lesson": "cornea",
            "title": "Cornea notes", "page": None, "chapter_number": None, "lesson_number": None, "excerpt": None,
        }] if answered else [],
        "course": "eye-anatomy",
        "lesson": None,
        "search_truncated": False,
        "message": STATUS_MESSAGES[status],
        "turn_id": TURN_ID,
        "request_id": "6f1c2b0a-3d4e-4f5a-8b6c-7d8e9f0a1b2c",
        "created_at": "2026-10-29T14:05:12+03:00",
        "expires_on": None,
    }, "meta": {"server_time": "2026-10-29T14:05:30+03:00"}}}
    assert json.dumps(body, ensure_ascii=False) == json.dumps(expected, ensure_ascii=False)
    # The exact key order of the contract's example.
    assert list(body["message"]["data"]) == [
        "status", "question", "answer", "citations", "course", "lesson", "search_truncated", "message", "turn_id",
        "request_id", "created_at", "expires_on",
    ]


def test_server_time_is_iso_8601_with_an_explicit_offset_even_in_utc() -> None:
    assert iso_with_offset(NOW, UTC) == "2026-10-29T11:05:30+00:00"
    assert iso_with_offset(NOW.replace(tzinfo=None), UTC) == "2026-10-29T11:05:30+00:00"


@pytest.mark.parametrize(("status_code", "exc_type"), [
    (401, "AuthenticationError"), (403, "PermissionError"), (404, "DoesNotExistError"),
    (417, "ValidationError"), (429, "TooManyRequestsError"), (503, "ServiceUnavailableError"),
])
def test_golden_frappe_error_body_for_every_status(status_code, exc_type) -> None:
    body = frappe_error_body(status_code, "Not permitted")
    assert body == {"exc_type": exc_type, "_server_messages": "[\"{\\\"message\\\": \\\"Not permitted\\\"}\"]"}
    assert json.loads(json.loads(body["_server_messages"])[0]) == {"message": "Not permitted"}
    assert ERROR_TYPES[status_code] == exc_type


def test_a_status_with_no_frappe_type_is_refused() -> None:
    with pytest.raises(ValueError):
        frappe_error_body(422, "no")


def _body(**overrides):
    return {"course": "eye-anatomy", "question": "What is the cornea?", "lesson": None, "mode": "answer",
            "request_id": str(REQUEST_ID), **overrides}


def test_a_valid_request_parses_and_mode_defaults_to_answer() -> None:
    body = _body()
    del body["mode"]
    request = AssistantAskRequest.model_validate(body)
    assert (request.course, request.lesson, request.mode, request.request_id) == ("eye-anatomy", None, "answer", REQUEST_ID)


@pytest.mark.parametrize("overrides", [
    {"question": "   "}, {"question": "x" * 4001}, {"course": ""}, {"course": " padded"},
    {"lesson": ""}, {"mode": "chat"}, {"request_id": "not-a-uuid"},
    {"request_id": "6f1c2b0a-3d4e-1f5a-8b6c-7d8e9f0a1b2c"},  # a UUIDv1
    {"user": "someone@example.invalid"},  # P7: no student field
    {"course": 7},
])
def test_an_invalid_request_is_refused(overrides) -> None:
    with pytest.raises(ValidationError):
        AssistantAskRequest.model_validate(_body(**overrides))


def test_course_may_be_omitted_or_null_and_then_the_question_is_general() -> None:
    """2026-11-10 (plan wave 3): the service decides when that is allowed (material none or images)."""
    body = _body()
    del body["course"]
    omitted = AssistantAskRequest.model_validate(body)
    explicit_null = AssistantAskRequest.model_validate(_body(course=None))
    assert omitted.course is None and omitted.general and explicit_null.general
    assert omitted.effective_material == "none"
    assert not AssistantAskRequest.model_validate(_body()).general, "a request with a course is unchanged"


def test_the_question_may_be_empty_or_omitted_for_an_image_only_ask() -> None:
    """2026-11-10 (parity with Raven B1): the service refuses it unless the ask carries images."""
    body = _body()
    del body["question"]
    assert AssistantAskRequest.model_validate(body).image_only
    assert AssistantAskRequest.model_validate(_body(question="")).question == ""
    assert not AssistantAskRequest.model_validate(_body()).image_only


def test_the_question_limit_is_inclusive() -> None:
    assert AssistantAskRequest.model_validate(_body(question="x" * 4000)).question == "x" * 4000


def test_a_citation_payload_always_names_the_contract_type() -> None:
    assert MobileCitation(course=None, lesson=None, title="Book").payload()["type"] == CITATION_TYPE


def test_a_students_own_file_is_cited_as_a_student_file_with_its_id() -> None:
    from scr.integrations.assistant_mobile.contract import MobileCitation

    own = MobileCitation(course="eye-anatomy", lesson=None, title="My notes", number=2, page="ص 3", file_id="f-1")
    assert own.payload()["type"] == "student_file" and own.payload()["file_id"] == "f-1"
    book = MobileCitation(course="eye-anatomy", lesson="cornea", title="Book", chapter_number=2, lesson_number=3)
    assert book.payload()["type"] == "published_course_lesson" and book.payload()["file_id"] is None
    assert (book.payload()["chapter_number"], book.payload()["lesson_number"]) == (2, 3)


def test_the_question_follows_the_status_and_is_null_when_unknown() -> None:
    """2026-11-05: the app redraws its history from each turn's ``question``."""

    turn = TurnView(status="answered", request_id=REQUEST_ID, course="eye-anatomy", lesson=None, turn_id=TURN_ID,
                    created_at=CREATED, answer="x", question="ما هو القرنية؟")
    data = turn_payload(turn, PLUS_THREE)
    assert list(data)[:3] == ["status", "question", "answer"] and data["question"] == "ما هو القرنية؟"
    assert turn_payload(TurnView("request_in_progress", REQUEST_ID, "c", None, None, None), PLUS_THREE)["question"] is None


def test_a_turn_may_carry_its_own_message_and_otherwise_shows_the_status_line() -> None:
    """B3: the waking-model line replaces ``request_in_progress``'s fixed line only when given."""
    from datetime import UTC
    from uuid import uuid4

    from scr.integrations.assistant_mobile.contract import (
        MODEL_WAKING_MESSAGE,
        STATUS_MESSAGES,
        TurnView,
        turn_payload,
    )

    plain = TurnView("request_in_progress", uuid4(), "C1", None, None, None)
    assert turn_payload(plain, UTC)["message"] == STATUS_MESSAGES["request_in_progress"]
    waking = TurnView("request_in_progress", uuid4(), "C1", None, None, None, message=MODEL_WAKING_MESSAGE)
    assert turn_payload(waking, UTC)["message"] == MODEL_WAKING_MESSAGE
