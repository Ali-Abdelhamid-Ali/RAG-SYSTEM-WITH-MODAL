"""Authenticated but invalid input: 422 with the canonical envelope, no echo.

api-flow-marker: p15-test-validation-v1

Runs without a database: FastAPI validates the body after the signed gate
and before any handler opens a session.
"""
from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest

from scr.integrations.raven_chat_service import ServiceConfigurationError
from scr.shared.service_auth import ServicePurpose

from ._retirement_admission import install_admission
from . import _harness as h
from . import _journey as j
from . import _schema as s
from .test_01_security_gate import claims_for, concrete, purpose_for

_MARKER = "api-flow-sensitive-marker-7Q"
_BAD_JSON_BODY = json.dumps([h.STUDENT_A, j.QUESTION_A, _MARKER]).encode()


def _assert_validation_envelope(response, label: str) -> None:
    assert response.status_code == 422, (label, response.status_code, response.text[:200])
    payload = response.json()
    assert set(payload) == {"error", "detail", "request_id"}, (label, payload)
    assert payload["error"] == "validation_error" and payload["detail"] == "Invalid request", (label, payload)
    UUID(payload["request_id"])
    assert response.headers["x-request-id"] == payload["request_id"]
    for value in (h.STUDENT_A, j.QUESTION_A, _MARKER):
        assert value not in response.text, f"{label}: the validation error echoed submitted data"


def _json_operations(schema: dict) -> list[tuple[str, str]]:
    found = []
    for method, path in s.operations(schema):
        body = schema["paths"][path][method.lower()].get("requestBody") or {}
        if "application/json" in body.get("content", {}):
            found.append((method, path))
    return found


# ``legacy-local`` (development auth with the local cookie routes) left the
# matrix with the retired local-anonymous chat; every profile is signed now.
@pytest.mark.parametrize("label", ["native+library"])
def test_every_json_operation_rejects_a_malformed_body_with_the_canonical_envelope(start_api, label, monkeypatch, tmp_path):
    api = start_api(label)
    install_admission(api, monkeypatch=monkeypatch, tmp_path=tmp_path)
    schema = api.call("GET", "/openapi.json").json()
    operations = _json_operations(schema)
    # 15 JSON operations since M8.2 removed the five JSON analytics/training
    # operations (20 before).
    s.assert_scan_matched_something(operations, minimum=15)
    for method, path in operations:
        purpose = purpose_for(path)
        owner, channel = claims_for(purpose) if purpose else (None, None)
        if path.startswith("/v1/admin/lms-sync/"):
            # Only the LMS sync principal reaches body validation there; any
            # other owner is a 403 before the body is validated.
            owner, channel = h.LMS_SYNC_PRINCIPAL, None
        response = api.call(method, concrete(path), purpose=purpose, owner=owner, channel=channel,
                            body=_BAD_JSON_BODY, headers={"origin": "http://127.0.0.1"})
        _assert_validation_envelope(response, f"{method} {path}")


def test_legacy_retirement_endpoint_refuses_all_payloads_and_echoes_nothing(start_api):
    api = start_api("native")
    for user in (h.STUDENT_A, h.STUDENT_A + " "):
        response = api.call("POST", "/v1/admin/identity-retirements", purpose=ServicePurpose.ADMIN,
                            json_body={"user_id": user, "confirmation_reference": "ticket-0001", "state": "retired"})
        assert response.status_code == 410
        assert h.STUDENT_A not in response.text


def test_every_multipart_upload_without_a_file_is_a_validation_error(start_api):
    api = start_api("native+library")
    for path, purpose, owner in (
        ("/v1/data/documents", ServicePurpose.LIBRARY, h.STUDENT_A),
        ("/v1/admin/academic-resources", ServicePurpose.LIBRARY_ADMIN, h.MODERATOR),
    ):
        body, content_type = j.multipart({"title": _MARKER}, filename="x.txt", content=b"x", media_type="text/plain")
        body = body.replace(b'name="file"', b'name="not_the_file"')
        response = api.call("POST", path, purpose=purpose, owner=owner, body=body, content_type=content_type)
        _assert_validation_envelope(response, path)


def _job(**overrides) -> dict:
    payload = {"owner_user_id": h.STUDENT_A, "channel_id": j.CHANNEL_A, "question_message_id": "m-1",
               "source_revision": 0, "question": j.QUESTION_A}
    payload.update(overrides)
    return payload


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(_job(max_new_tokens=1024), id="max_new_tokens-above-ceiling"),
        pytest.param(_job(max_new_tokens=513), id="max_new_tokens-513"),
        pytest.param(_job(question="x" * 12_001), id="question-over-12000"),
        pytest.param(_job(question=""), id="empty-question"),
        pytest.param(_job(source_revision=-1), id="negative-revision"),
        pytest.param(_job(source_revision="1"), id="string-revision"),
        pytest.param(_job(owner_user_id="o" * 141), id="owner-over-140"),
        pytest.param(_job(library_selection={"course_ref": "not-a-course-ref"}), id="bad-course-ref"),
        pytest.param(_job(library_selection={"course_ref": h.COURSE_REF, "chapter_refs": ["c"] * 51}), id="51-chapters"),
        # An image without a selection is no longer a 422 (M13 T15): the API
        # scopes it from the chosen courses or answers "choose a course
        # first" (test_70_course_commands.py).  A malformed id still is.
        pytest.param(_job(image_attachment_id="img\x00-1"), id="image-id-with-a-control-character"),
    ],
)
def test_job_acceptance_refuses_invalid_questions_with_422_not_500(start_api, payload, monkeypatch, tmp_path):
    api = start_api("native+library")
    install_admission(api, monkeypatch=monkeypatch, tmp_path=tmp_path)
    owner = payload["owner_user_id"] if len(payload["owner_user_id"]) <= 140 else h.STUDENT_A
    response = api.call("POST", "/v1/raven/jobs", purpose=ServicePurpose.JOBS, owner=owner, channel=j.CHANNEL_A,
                        json_body=payload)
    _assert_validation_envelope(response, "POST /v1/raven/jobs")


def test_a_chat_title_is_bounded_by_255_characters_not_bytes(start_api):
    """The limit is characters, sourced from scr/DB/validation.py.

    The 200-character Arabic title (~370 bytes) passes validation here and is
    accepted end to end, through MariaDB, by the ordered journey.
    """

    from scr.DB.validation import MAX_CHAT_TITLE_LENGTH

    assert MAX_CHAT_TITLE_LENGTH == 255
    assert len(j.ARABIC_TITLE) == 200 and len(j.ARABIC_TITLE.encode("utf-8")) > 255
    api = start_api("native")
    chat = api.chat_id(j.CHANNEL_A)
    over = api.call("PATCH", f"/v1/chats/{chat}", purpose=ServicePurpose.CHAT_METADATA, owner=h.STUDENT_A,
                    channel=j.CHANNEL_A, json_body={"title": "ق" * 256})
    _assert_validation_envelope(over, "PATCH title 256")
    within = api.call("PATCH", f"/v1/chats/{chat}", purpose=ServicePurpose.CHAT_METADATA, owner=h.STUDENT_A,
                      channel=j.CHANNEL_A, json_body={"title": j.ARABIC_TITLE})
    assert within.status_code != 422, "a 200-character Arabic title was refused by validation"


def test_the_answer_token_ceiling_is_a_startup_refusal_not_a_request_failure(start_api):
    """RAVEN_CHAT_MAX_NEW_TOKENS above the answer cap cannot reach a request at all."""

    from scr.prompt_budget import MAX_ANSWER_TOKENS

    with pytest.raises(ServiceConfigurationError, match=f"RAVEN_CHAT_MAX_NEW_TOKENS must be 1..{MAX_ANSWER_TOKENS}"):
        start_api("native", env={"RAVEN_CHAT_MAX_NEW_TOKENS": str(MAX_ANSWER_TOKENS + 1)})


def test_the_answer_token_ceiling_itself_is_accepted(start_api):
    from scr.prompt_budget import MAX_ANSWER_TOKENS

    api = start_api("native", env={"RAVEN_CHAT_MAX_NEW_TOKENS": str(MAX_ANSWER_TOKENS)})
    assert api.app.state.raven_chat_settings.max_new_tokens == MAX_ANSWER_TOKENS
    assert api.call("GET", "/v1/health/chat/live").status_code == 200


@pytest.mark.parametrize(
    ("method", "path", "purpose", "params"),
    [
        ("GET", "/v1/chats/{chat}/messages", ServicePurpose.CHAT_METADATA, {"limit": 0}),
        ("GET", "/v1/chats/{chat}/messages", ServicePurpose.CHAT_METADATA, {"limit": 101}),
        ("GET", "/v1/data/my-files", ServicePurpose.LIBRARY, {"limit": 0}),
        ("GET", "/v1/admin/academic-resources", ServicePurpose.LIBRARY_ADMIN, {}),
    ],
)
def test_query_parameters_are_bounded(start_api, method, path, purpose, params):
    api = start_api("native+library")
    target = path.replace("{chat}", str(api.chat_id(j.CHANNEL_A)))
    owner, channel = claims_for(purpose)
    response = api.call(method, target, purpose=purpose, owner=owner, channel=channel, params=params)
    _assert_validation_envelope(response, f"{method} {path} {params}")


def test_a_non_uuid_chat_path_is_a_validation_error(start_api):
    api = start_api("native")
    response = api.call("GET", "/v1/chats/not-a-uuid", purpose=ServicePurpose.CHAT_METADATA, owner=h.STUDENT_A,
                        channel=j.CHANNEL_A)
    _assert_validation_envelope(response, "GET /v1/chats/not-a-uuid")


# ---------------------------------------------------------------------------
# A repository-side ValueError must never surface as a 500
# ---------------------------------------------------------------------------
#
# Each case below reached the shared ``Exception`` handler in ``scr.main`` as
# a 500 ``internal_error`` before 2026-10-06 (measured with this harness):
# the transport contract accepted a value that the metadata service or the job
# repository then refused with ``ValueError`` / a Pydantic ``ValidationError``.
# The contracts now import the repository validators, so the same request is
# the canonical 422 before any handler runs.

_ARABIC_3 = "ﻻ"  # three UTF-8 bytes
_ARABIC_2 = "ط"  # two UTF-8 bytes


def _arabic_exact_bytes(count: int) -> str:
    threes, remainder = divmod(count, 3)
    text = (_ARABIC_3 * (threes - 1) + _ARABIC_2 * 2) if remainder == 1 else (_ARABIC_3 * threes + _ARABIC_2 * (remainder // 2))
    assert len(text.encode("utf-8")) == count
    return text


@pytest.mark.parametrize(
    ("path", "owner", "fields"),
    [
        pytest.param("/v1/raven/jobs/citations/reply", None, {"reply_message_id": "r\x01x"}, id="citations-reply-control-char"),
        pytest.param("/v1/raven/jobs/relevance/reply", None, {"reply_message_id": "r\x01x"}, id="relevance-reply-control-char"),
        pytest.param("/v1/raven/jobs/terminal/reply", None, {"reply_message_id": "r\x01x"}, id="terminal-reply-control-char"),
        pytest.param("/v1/raven/jobs/terminal/reply", "student a@example.invalid", {"reply_message_id": "r-1"},
                     id="terminal-reply-owner-with-inner-space"),
        pytest.param("/v1/raven/jobs/citations/reply", None, {"reply_message_id": _ARABIC_3 * 256},
                     id="citations-reply-256-arabic-chars"),
        pytest.param("/v1/raven/jobs/status", "student a@example.invalid", {"question_message_id": "m-1"},
                     id="status-owner-with-inner-space"),
        pytest.param("/v1/raven/jobs/status", None, {"question_message_id": "m\x01"}, id="status-control-char"),
        pytest.param("/v1/raven/jobs/cancel-uncertain", None, {"question_message_id": "m\x01"}, id="cancel-control-char"),
        pytest.param("/v1/raven/jobs", None, {"question_message_id": "m\x01", "question": j.QUESTION_A},
                     id="accept-control-char"),
    ],
)
def test_invalid_locator_refused_before_repository(start_api, path, owner, fields, monkeypatch, tmp_path):
    api = start_api("native+library")
    install_admission(api, monkeypatch=monkeypatch, tmp_path=tmp_path)
    owner = owner or h.STUDENT_A
    body = {"owner_user_id": owner, "channel_id": j.CHANNEL_A, **fields}
    response = api.call("POST", path, purpose=ServicePurpose.JOBS, owner=owner, channel=j.CHANNEL_A, json_body=body)
    if owner == "student a@example.invalid":
        assert response.status_code == 503
        assert response.json()['detail'] == 'identity_unavailable'
        assert owner not in response.text
    else:
        _assert_validation_envelope(response, f"POST {path}")


@pytest.mark.parametrize("byte_count", [254, 255])
def test_a_routing_claim_at_the_255_byte_limit_is_authenticated_and_never_500(start_api, byte_count, monkeypatch, tmp_path):
    """The signed owner/channel claim is the one *byte*-bounded identifier.

    254 and 255 bytes of Arabic sign, verify and pass the 255-*character*
    contract; with no job behind them the answer is the resolver's 404.
    """

    api = start_api("native+library")
    install_admission(api, monkeypatch=monkeypatch, tmp_path=tmp_path)
    channel = _arabic_exact_bytes(byte_count)
    body = {"owner_user_id": h.STUDENT_A, "channel_id": channel, "question_message_id": "m-1"}
    response = api.call("POST", "/v1/raven/jobs/status", purpose=ServicePurpose.JOBS, owner=h.STUDENT_A,
                        channel=channel, json_body=body)
    assert response.status_code == 404, response.text[:200]
    assert response.json() == j.envelope_of(response, error="not_found", detail="not_found")


def test_a_256_byte_routing_claim_cannot_be_signed():
    from scr.shared.service_auth import ServiceAuthConfigurationError

    channel = _arabic_exact_bytes(256)
    assert len(channel) <= 255  # characters: the contract alone would accept it
    with pytest.raises(ServiceAuthConfigurationError):
        h.signed_headers(purpose=ServicePurpose.JOBS, method="POST", path="/v1/raven/jobs/status", body=b"{}",
                         owner=h.STUDENT_A, channel=channel, content_type="application/json")


@pytest.mark.parametrize(
    ("path_suffix", "body"),
    [
        pytest.param("", {"title": _ARABIC_3 * 256}, id="title-256-three-byte-chars"),
        pytest.param("/messages/m-1/feedback", {"feedback": "dislike", "detail": _arabic_exact_bytes(2_049)},
                     id="feedback-detail-2049-bytes"),
        pytest.param("/messages/m-1/feedback", {"feedback": "dislike", "suggested_answer": _arabic_exact_bytes(12_001)},
                     id="suggested-answer-12001-bytes"),
    ],
)
def test_over_limit_arabic_text_is_a_422_before_the_repository(start_api, path_suffix, body):
    """One byte (or one character) over each real limit, refused at the boundary.

    The limits are the repository's own (``scr/DB/validation.py``): a title is
    255 *characters*, a feedback detail 2 048 *bytes*, a suggested answer
    12 000 *bytes*.  The at-limit acceptance is proven against the migrated
    MariaDB head by ``test_at_limit_arabic_text_is_stored_through_mariadb``.
    """

    api = start_api("native")
    method = "PATCH"
    path = f"/v1/chats/{api.chat_id(j.CHANNEL_A)}{path_suffix}"
    response = api.call(method, path, purpose=ServicePurpose.CHAT_METADATA, owner=h.STUDENT_A, channel=j.CHANNEL_A,
                        json_body=body)
    _assert_validation_envelope(response, f"{method} {path_suffix or '/'} {sorted(body)}")


def test_at_limit_arabic_text_is_stored_through_mariadb(db, start_api, api_flow_world, tmp_path):
    """At-limit Arabic is accepted end to end at the migrated head; one over is
    the canonical 422, never a 500.  Needs MariaDB (``db`` marks it
    ``non_rag_mariadb``): SQLite ignores the ``VARCHAR`` lengths this proves.

    * title: 85 three-byte characters is 255 bytes, 86 is 258, 255 is 765 --
      every one fits ``VARCHAR(255)`` on ``utf8mb4``, which counts characters.
    * memory: the approved fact is the resolver-proven message itself, bounded
      at 2 048 bytes by the repository; 2 049 is refused as 422.
    """

    from sqlalchemy import text

    frappe = api_flow_world.frappe
    frappe.add_user(h.STUDENT_A)
    channel = frappe.dm(h.STUDENT_A)
    frappe.post(channel, h.STUDENT_A, j.QUESTION_A)
    originals = tmp_path / "originals"
    originals.mkdir()
    env = {**h.rest_mode_environment(api_flow_world, tmp_path), "RAVEN_LIBRARY_ORIGINAL_ROOT": str(originals)}
    api = start_api("native", workers=False, env=env)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    path = j.chat_path(ctx, channel)
    # A rename updates the typed ``conversation_state`` row and is 404 while
    # none exists; the first UI ``open`` event is what creates it in Raven
    # (``conversation_activity.py`` ``ensure_native_conversation_state_locked``).
    event = {"ui_session_id": str(uuid4()), "event_id": str(uuid4()), "event_type": "open"}
    assert j.ok(j.meta(ctx, "POST", j.chat_path(ctx, channel, "/events"), channel=channel, json_body=event)) == {"status": "recorded"}
    for count in (85, 86, 255):
        title = _ARABIC_3 * count
        renamed = j.ok(j.meta(ctx, "PATCH", path, channel=channel, json_body={"title": title}))
        assert renamed["title"] == title and renamed["title_source"] == "manual"
        assert j.ok(j.meta(ctx, "GET", path, channel=channel))["title"] == title
        with db.connect() as connection:
            saved = connection.execute(text("SELECT display_title FROM user_memory_facts WHERE record_type = 'conversation_state' AND user_id = :owner AND raven_channel_id = :channel"),
                                       {"owner": h.STUDENT_A, "channel": channel}).scalar_one()
        assert saved == title and len(saved) == count
    j.refused(ctx, j.meta(ctx, "PATCH", path, channel=channel, json_body={"title": _ARABIC_3 * 256}), 422)

    for byte_count, accepted in ((2_047, True), (2_048, True), (2_049, False)):
        content = _arabic_exact_bytes(byte_count)
        message_id = frappe.post(channel, h.STUDENT_A, content)
        response = j.meta(ctx, "POST", j.chat_path(ctx, channel, "/memory/facts"),
                          channel=channel, json_body={"source": "native", "native_source_message_id": message_id})
        if accepted:
            fact = j.ok(response)
            assert fact["content"] == content
            with db.connect() as connection:
                saved = connection.execute(text("SELECT content FROM user_memory_facts WHERE raven_source_message_id = :message AND record_type = 'approved_fact'"),
                                           {"message": message_id}).scalar_one()
            assert saved == content and len(saved.encode("utf-8")) == byte_count
            j.ok(j.meta(ctx, "DELETE", j.chat_path(ctx, channel, f"/memory/facts/{fact['fact_id']}"), channel=channel))
        else:
            payload = j.refused(ctx, response, 422, detail="invalid_memory_fact")
            assert payload["error"] == "validation_error"
