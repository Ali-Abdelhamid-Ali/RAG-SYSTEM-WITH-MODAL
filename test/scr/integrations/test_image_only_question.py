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
from scr.shared.language import LANGUAGE_RULE_HEADER, image_language_rule
from scr.stores.access.backend_client import StudentAccessContext
from scr.shared.account_identity_epoch import identity_epoch_digest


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
    assert _image_question_text("", arabic) == LANGUAGE_RULE_HEADER + image_language_rule("ar")
    # Wave 4.4: the images arrive with this text, so it never says no image was sent.
    assert "No image" not in _image_question_text("", arabic)
    assert _image_question_text("", SimpleNamespace(image_only_language="en")) == LANGUAGE_RULE_HEADER + image_language_rule("en")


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


def test_the_dispatcher_answers_an_image_question_with_no_text(monkeypatch):
    """B1: empty question text must not fail the answer job (it stopped the answer worker)."""

    from test.scr.integrations.test_raven_job_service import _run_m53_library_answer

    run = _run_m53_library_answer(monkeypatch, question="", raw="A fundus photograph of the retina.", mode="image")
    assert len(run.generated) == 1
    [(_method, payload)] = run.persisted
    assert payload["content"].startswith("A fundus photograph")
    message = run.generated[0]["messages"][-1]
    assert message.images and message.content == LANGUAGE_RULE_HEADER + image_language_rule("ar")


@pytest.mark.non_rag_mariadb
def test_an_image_question_with_no_text_is_delivered_with_no_summary(migrated_native_schema):
    """B1: the delivery receipt of an image-only turn queues no summary (it has no words)."""

    from scr.DB.models import RagChatJob
    from test.scr.DB.crud.test_jobs import _model_decision

    owner = f"b1.{uuid4().hex[:8]}@example.invalid"
    access = StudentAccessContext(owner, "student", (), identity_epoch=identity_epoch_digest(owner_user_id=owner, created="2025-01-01 00:00:00"))
    answer_job_id, summary_job_id = uuid4(), uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(
            access=access, job_id=answer_job_id, site="synthetic-b1.test", channel_id=f"dm-{answer_job_id.hex}",
            question_message_id=f"img-{answer_job_id.hex}", source_revision=0, question="",
            question_digest=sha256(b"").hexdigest(), raven_reply_message_id=None,
            global_queue_limit=10_000, owner_queue_limit=10_000,
            library_selection=NativeLibrarySelection.for_images(images=[_image(f"img-{answer_job_id.hex}")]),
        )
        generation = repository.claim_next_generation(lease_seconds=30, native_only=True)
        while generation is not None and generation.id != answer_job_id:
            generation = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert generation is not None
        repository.mark_generation_started(job_id=answer_job_id, lease_fence=generation.lease_fence)
        repository.persist_native_answer_if_fenced(
            job_id=answer_job_id, lease_fence=generation.lease_fence, access=access,
            content="A fundus photograph.", answer_decision=_model_decision(),
        )
        delivery = repository.claim_next_delivery(lease_seconds=30, native_only=True)
        while delivery is not None and delivery.id != answer_job_id:
            delivery = repository.claim_next_delivery(lease_seconds=30, native_only=True)
        assert delivery is not None
        repository.record_native_delivery_receipt_and_enqueue_followups(
            job_id=answer_job_id, lease_fence=delivery.lease_fence, access=access,
            actual_raven_reply_message_id=f"answer-{answer_job_id.hex}", summary_job_id=summary_job_id,
        )
        session.commit()
    with Session(migrated_native_schema) as session:
        assert session.get(RagChatJob, answer_job_id).state == "delivered"
        assert session.get(RagChatJob, summary_job_id) is None
