"""B1 (2026-11-10): an image a student sends in Raven with no text is a question as an image.

The inbox tests cover which rows become one; these cover the layers after it:
the request contract, the durable acceptance (MariaDB), and the text the model
reads after the images.
"""
from __future__ import annotations

from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.schemas.native_library import NativeLibrarySelection
from scr.integrations.raven_job_contract import RavenJobRequest
from scr.integrations.raven_job_service import _image_question_text
from scr.integrations.raven_multimodal import NativeImageAttachmentReference
from scr.shared.language import LANGUAGE_RULE_HEADER, language_rule
from scr.stores.access.backend_client import StudentAccessContext


def _request(**overrides) -> RavenJobRequest:
    values = dict(owner_user_id="student@example.invalid", channel_id="dm-1", question_message_id="img-1",
                  source_revision=0, question="", image_attachment_ids=("img-1",))
    values.update(overrides)
    return RavenJobRequest(**values)


def _image(message_id: str = "img-1") -> NativeImageAttachmentReference:
    return NativeImageAttachmentReference(
        attachment_id=message_id, source_message_id=message_id, source_revision=0, server_handle="private-file-a",
        media_type="image/png", byte_size=10, sha256="a" * 64,
    )


def test_the_contract_takes_empty_text_only_with_an_image():
    assert _request().question == ""
    with pytest.raises(ValueError, match="must carry an image"):
        _request(image_attachment_ids=())


def test_the_model_reads_the_images_then_the_reply_language_when_no_words_came():
    arabic = SimpleNamespace(image_only_language="ar")
    assert _image_question_text("ايه ده؟", arabic) == "ايه ده؟"
    assert _image_question_text("", arabic) == LANGUAGE_RULE_HEADER + language_rule("ar")
    assert _image_question_text("", SimpleNamespace(image_only_language="en")) == LANGUAGE_RULE_HEADER + language_rule("en")


def test_the_reply_language_setting_is_checked(monkeypatch):
    from scr.integrations.raven_chat_service import RavenChatServiceSettings, ServiceConfigurationError

    monkeypatch.setenv("RAVEN_IMAGE_ONLY_LANGUAGE", "fr")
    settings = RavenChatServiceSettings(
        site="raven.localhost", service_token="t" * 32, database_url="mysql+pymysql://unused",
        redis_url="redis://unused:6379/0", model_gateway_url="http://gateway.internal:8000",
        model_gateway_api_key="legacy-only-key", cursor_secret="c" * 32, image_only_language="fr",
    )
    with pytest.raises(ServiceConfigurationError, match="RAVEN_IMAGE_ONLY_LANGUAGE"):
        settings.validate()


def _accept(session: Session, *, question: str, selection: NativeLibrarySelection | None):
    job_id = uuid4()
    return RagChatJobRepository(session).accept_native_answer_in_transaction(
        access=StudentAccessContext(f"b1.{uuid4().hex[:8]}@example.invalid", "student", ()), job_id=job_id,
        site="synthetic-b1.test", channel_id=f"dm-{job_id.hex}", question_message_id=f"img-{job_id.hex}",
        source_revision=0, question=question, question_digest=sha256(question.encode()).hexdigest(),
        raven_reply_message_id=None, global_queue_limit=10_000, owner_queue_limit=10_000,
        library_selection=selection,
    )


@pytest.mark.non_rag_mariadb
def test_an_empty_question_is_accepted_only_with_its_images(migrated_native_schema):
    with Session(migrated_native_schema) as session:
        job = _accept(session, question="", selection=NativeLibrarySelection.for_images(images=[_image()]))
        session.commit()
        assert job.question == "" and job.question_digest == sha256(b"").hexdigest()
    with Session(migrated_native_schema) as session, pytest.raises(ValueError, match="non-empty"):
        _accept(session, question="", selection=None)


def _candidate(**overrides):
    from datetime import UTC, datetime

    from scr.integrations.raven_native_source import RavenNativeSourceCandidate

    values = dict(
        owner_user_id="student@example.invalid", assigned_bot_id="bot@example.invalid",
        conversation_channel_id="dm-1", message_channel_id="dm-1", source_title=None,
        channel_created_at=datetime(2026, 11, 10, tzinfo=UTC), channel_last_activity_at=None,
        message_id="img-1", content="", content_type="image_only",
        message_created_at=datetime(2026, 11, 10, tzinfo=UTC), role="user", source_revision=0,
    )
    values.update(overrides)
    return RavenNativeSourceCandidate(**values)


def test_an_image_only_source_is_the_students_own_message_with_no_text():
    from scr.integrations.raven_native_source import RavenNativeSourceAdapter, RavenNativeSourceDenied

    adapter = RavenNativeSourceAdapter(site="raven.localhost", resolver=object())
    access = StudentAccessContext("student@example.invalid", "student", ())
    verify = lambda candidate: adapter.verify_candidate(  # noqa: E731
        access=access, channel_id="dm-1", message_id="img-1", candidate=candidate, expected_role="user")
    source = verify(_candidate())
    assert (source.content, source.role, source.question_digest) == ("", "user", sha256(b"").hexdigest())
    with pytest.raises(RavenNativeSourceDenied):
        verify(_candidate(content="words smuggled in"))
    with pytest.raises(RavenNativeSourceDenied):
        adapter.verify_candidate(access=access, channel_id="dm-1", message_id="img-1",
                                 candidate=_candidate(role="assistant"))
    with pytest.raises(RavenNativeSourceDenied):
        verify(_candidate(content_type="plain"))  # plain text may never be empty
