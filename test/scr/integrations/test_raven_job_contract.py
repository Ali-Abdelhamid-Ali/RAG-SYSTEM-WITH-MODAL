"""Revision-aware deterministic Raven identities without network or database I/O."""
from __future__ import annotations

import pytest

from scr.integrations.raven_job_contract import (
    deterministic_generation_job_id,
    deterministic_job_id,
    deterministic_reply_id,
)


def test_revision_zero_preserves_legacy_identity_and_positive_revision_is_distinct() -> None:
    values = ("synthetic.test", "thread-synthetic", "message-synthetic")
    legacy_default = deterministic_job_id(*values)
    legacy_explicit = deterministic_job_id(*values, source_revision=0)
    revision_one = deterministic_job_id(*values, source_revision=1)
    revision_two = deterministic_job_id(*values, source_revision=2)

    assert legacy_default == legacy_explicit
    assert len({legacy_default, revision_one, revision_two}) == 3
    assert deterministic_reply_id(*values, source_revision=0) == deterministic_reply_id(*values)
    assert deterministic_reply_id(*values, source_revision=1) != deterministic_reply_id(*values)
    assert deterministic_generation_job_id("summary", *values, source_revision=1) != deterministic_generation_job_id(
        "summary", *values, source_revision=2
    )


@pytest.mark.parametrize("revision", [-1, True, 2_147_483_648, "1", None])
def test_revision_identity_rejects_invalid_values_without_coercion(revision: object) -> None:
    with pytest.raises(ValueError, match="source_revision"):
        deterministic_job_id("synthetic.test", "thread-synthetic", "message-synthetic", source_revision=revision)  # type: ignore[arg-type]


def test_delivery_headers_sign_effective_host_and_exact_callback_bytes() -> None:
    """The callback connects privately but signs the Host Frappe verifies."""

    import asyncio
    from datetime import UTC, datetime
    from uuid import uuid4

    from scr.integrations.raven_job_contract import RavenBridgeDeliveryClient, RavenDeliveryCallback, RavenDeliverySettings
    from scr.shared.service_auth import (
        ServiceAuthRequest,
        ServiceAuthSettings,
        ServiceKey,
        ServicePurpose,
        verify_http_request,
    )

    class Replay:
        async def consume(self, *, key: str, ttl_seconds: int) -> bool:
            return True

    key = ServiceKey("api-result-a", ServicePurpose.RESULT_WRITE, "raven.localhost", b"r" * 32)
    sender = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    delivery = RavenBridgeDeliveryClient(
        RavenDeliverySettings(
            callback_url="http://raven-bridge:8000/api/method/raven_chat_bridge.events.deliver_job_result",
            callback_token="legacy-only-token" * 2,
            callback_host="raven.localhost",
        ),
        service_auth_settings=sender,
        site="raven.localhost",
    )
    payload = RavenDeliveryCallback(
        lms_access_contract="lms-access-v1", lms_source_lessons=[],
        job_id=uuid4(), owner_user_id="student-a", channel_id="channel-a", question_message_id="source-a",
        source_revision=1, reply_message_id=uuid4(), question_digest="a" * 64, reply="إجابة",
    )
    import json
    body = json.dumps(payload.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = delivery._headers(payload=payload, body=body)
    receiver = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="raven.localhost", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    principal = asyncio.run(
        verify_http_request(
            ServiceAuthRequest("POST", "http", "raven.localhost", "/api/method/raven_chat_bridge.events.deliver_job_result", "", headers, body),
            settings=receiver, purpose=ServicePurpose.RESULT_WRITE, expected_site="raven.localhost",
            replay_store=Replay(), require_owner_channel=True, now=datetime.now(UTC),
        )
    )
    assert headers["host"] == "raven.localhost"
    assert principal.channel_id == "channel-a"



import pytest
from pydantic import ValidationError
from uuid import uuid4

from scr.integrations.raven_chat_service import RavenJobStatusRequest
from scr.integrations.raven_job_contract import RavenDeliveryCallback, RavenJobAccepted, RavenJobRequest


@pytest.mark.parametrize("revision", [True, False, "1", -1])
def test_native_revision_wire_models_reject_coercion_and_negative_values(revision: object) -> None:
    request = {
        "owner_user_id": "student-a",
        "channel_id": "thread-a",
        "question_message_id": "source-a",
        "question": "synthetic question",
        "source_revision": revision,
    }
    with pytest.raises(ValidationError):
        RavenJobRequest(**request)
    with pytest.raises(ValidationError):
        RavenJobStatusRequest(**{key: value for key, value in request.items() if key != "question"})
    with pytest.raises(ValidationError):
        RavenDeliveryCallback(**{
            "job_id": uuid4(), "owner_user_id": "student-a", "channel_id": "thread-a",
            "question_message_id": "source-a", "source_revision": revision, "reply_message_id": uuid4(),
            "question_digest": "a" * 64, "reply": "synthetic reply",
        })
    with pytest.raises(ValidationError):
        RavenJobAccepted(job_id=uuid4(), reply_message_id=uuid4(), status="pending", source_revision=revision)


def test_native_revision_wire_models_accept_zero_and_positive_integers() -> None:
    for revision in (0, 1):
        assert RavenJobRequest(
            owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a",
            question="synthetic question", source_revision=revision,
        ).source_revision == revision
        assert RavenJobStatusRequest(
            owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a", source_revision=revision
        ).source_revision == revision


def test_library_selection_wire_contract_accepts_only_bounded_identifier_lists() -> None:
    course_ref = "course/" + "a" * 64
    selection = RavenJobRequest(
        owner_user_id="student-a",
        channel_id="thread-a",
        question_message_id="source-a",
        question="synthetic question",
        source_revision=1,
        library_selection={
            "course_ref": course_ref,
            "chapter_refs": ["chapter:week-1"],
            "private_resource_ids": [str(uuid4())],
        },
    ).library_selection
    assert selection is not None
    assert selection.course_ref == course_ref

    with pytest.raises(ValidationError):
        RavenJobRequest(
            owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a",
            question="synthetic question",
            library_selection={"course_ref": "course/not-a-canonical-ref", "chapter_refs": []},
        )
    with pytest.raises(ValidationError):
        RavenJobRequest(
            owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a",
            question="synthetic question",
            library_selection={"course_ref": course_ref, "chapter_refs": ["chapter:\x00bad"]},
        )


def test_library_selection_wire_contract_accepts_exclusive_bounded_multicourse_entries() -> None:
    first, second = "course/" + "a" * 64, "course/" + "b" * 64
    request = RavenJobRequest(
        owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a", question="synthetic",
        library_selection={"courses": [
            {"course_ref": first, "chapter_refs": ["chapter:a"]},
            {"course_ref": second, "private_resource_ids": [str(uuid4())]},
        ]},
    )
    assert request.library_selection is not None and len(request.library_selection.courses) == 2
    with pytest.raises(ValidationError, match="exclusive"):
        RavenJobRequest(owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a", question="synthetic",
            library_selection={"course_ref": first, "courses": [{"course_ref": first}, {"course_ref": second}]})


def test_image_attachment_wire_id_is_accepted_with_or_without_a_library_selection() -> None:
    """M13 T15: the no-patch bridge sends an image with no selection.

    The API, not the contract, decides its scope: the conversation's chosen
    courses, or a fixed "choose a course first" reply
    (``test/api_flow/test_70_course_commands.py``).
    """

    request = {
        "owner_user_id": "student-a", "channel_id": "thread-a", "question_message_id": "source-a",
        "question": "Describe the attached diagram", "source_revision": 2,
        "image_attachment_id": "raven-image-a",
    }
    assert RavenJobRequest(**request).library_selection is None
    with pytest.raises(ValidationError, match="image_attachment_id is invalid"):
        RavenJobRequest(**{**request, "image_attachment_id": "bad\x00image"})
    accepted = RavenJobRequest(
        **request,
        library_selection={"course_ref": "course/" + "a" * 64},
    )
    assert accepted.image_attachment_id == "raven-image-a"
    with pytest.raises(ValidationError):
        RavenJobRequest(**{**request, "image_attachment_id": "bad\x00image", "library_selection": {"course_ref": "course/" + "a" * 64}})


def test_the_failure_notice_is_a_closed_deterministic_arabic_vocabulary() -> None:
    """First-question fixes: a failed job tells Raven, in Arabic, with no detail."""

    from scr.integrations.raven_job_contract import (
        FAILURE_NOTICE_FILE_STAGING,
        FAILURE_NOTICE_GENERAL,
        FAILURE_NOTICE_LIBRARY,
        FAILURE_NOTICE_TEXTS,
        MAX_REPLY_BYTES,
        RavenDeliveryCallback,
        failure_notice_text,
    )

    assert FAILURE_NOTICE_TEXTS == {FAILURE_NOTICE_GENERAL, FAILURE_NOTICE_LIBRARY, FAILURE_NOTICE_FILE_STAGING}
    # B9 (release 2026-11-08): a file the student sent with the question could not be read.
    assert failure_notice_text("file_staging_failed") == FAILURE_NOTICE_FILE_STAGING
    assert failure_notice_text("library_context_unavailable") == FAILURE_NOTICE_LIBRARY
    assert failure_notice_text("library_context_invalid") == FAILURE_NOTICE_LIBRARY
    for kind in ("pre_dispatch_retry_exhausted", "invalid_structured_answer_output", None, "", "unexpected"):
        assert failure_notice_text(kind) == FAILURE_NOTICE_GENERAL
    for notice in FAILURE_NOTICE_TEXTS:
        assert notice == notice.strip() and "<" not in notice and ">" not in notice
        assert len(notice.encode("utf-8")) < min(300, MAX_REPLY_BYTES)
        assert not any(character.isascii() and character.isalpha() for character in notice)
        # It fits the success path's own callback contract unchanged.
        RavenDeliveryCallback(
            lms_access_contract="lms-access-v1", lms_source_lessons=[],
            job_id=uuid4(), owner_user_id="student-a", channel_id="thread-a", question_message_id="question-a",
            reply_message_id=uuid4(), question_digest="a" * 64, reply=notice,
        )
