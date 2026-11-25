"""The dispatcher's mobile ports: ledger history and stored-only delivery; Raven untouched (WS3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import anyio
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from scr.DB.models.rag_chat_job import RagChatJob
from scr.integrations.assistant_mobile.channel import (
    MobileChannelDeliveryRouter,
    MobileChannelHistoryRouter,
    MobileTurnHistory,
    mobile_question_source,
)
from scr.integrations.raven_job_contract import RavenDeliveryCallback, RavenDeliveryReceipt, deterministic_reply_id
from scr.integrations.raven_job_service import _receipt_confirms_reply
from scr.integrations.raven_native_source import RavenNativeSourceAdapter, RavenNativeSourceDenied, VerifiedRavenSource
from scr.shared.mobile_channel import MOBILE_ASSISTANT_BOT_ID, mobile_channel_id, mobile_message_id
from scr.stores.access import StudentAccessContext

SITE = "college.test"
USER = "student@example.invalid"
CHANNEL = mobile_channel_id(SITE, USER, "eye-anatomy")
T0 = datetime(2026, 10, 29, 9, 0, 0)
ACCESS = StudentAccessContext(user_id=USER, role="student", course_offering_ids=())


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    RagChatJob.__table__.create(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _job(sessions, *, minutes: int, state: str = "delivered", owner: str = USER, channel: str = CHANNEL,
         answer: str | None = "An answer.", completed_after: int = 1, question: str | None = None):
    request_id = uuid4()
    message = mobile_message_id(request_id)
    job = RagChatJob(
        id=uuid4(), job_key=uuid4().hex, kind="answer", owner_user_id=owner, site=SITE, channel_id=channel,
        question_message_id=message, source_revision=0, question=f"Question {minutes}?" if question is None else question,
        question_digest="0" * 64,
        state=state, accepted_at=T0 + timedelta(minutes=minutes),
        completed_at=T0 + timedelta(minutes=minutes + completed_after) if state == "delivered" else None,
        answer_content=answer if state == "delivered" else None,
        raven_reply_message_id=str(deterministic_reply_id(SITE, channel, message, 0)) if state == "delivered" else None,
    )
    with sessions() as session, session.begin():
        session.add(job)
    return job


def test_history_is_question_then_answer_per_turn_through_the_current_question(sessions) -> None:
    first = _job(sessions, minutes=0)
    second = _job(sessions, minutes=5)
    current = _job(sessions, minutes=10, state="generating")
    history = MobileTurnHistory(sessions, site=SITE)
    sources = history.history_through_source(access=ACCESS, channel_id=CHANNEL, message_id=current.question_message_id,
                                             limit=50, expected_final_role="user")
    assert [(item.role, item.content) for item in sources] == [
        ("user", "Question 0?"), ("assistant", "An answer."), ("user", "Question 5?"), ("assistant", "An answer."),
        ("user", "Question 10?"),
    ]
    assert all(isinstance(item, VerifiedRavenSource) for item in sources)
    assert {item.assigned_bot_id for item in sources} == {MOBILE_ASSISTANT_BOT_ID}
    assert sources[-1].message_id == current.question_message_id and sources[-1].owner_user_id == USER
    window = history.history_through_source(access=ACCESS, channel_id=CHANNEL, message_id=current.question_message_id,
                                            limit=2, expected_final_role="user")
    assert [item.content for item in window] == ["An answer.", "Question 10?"]
    del first, second


def test_an_answer_finished_after_a_later_question_is_not_before_it(sessions) -> None:
    _job(sessions, minutes=0, completed_after=20)
    current = _job(sessions, minutes=5, state="pending")
    sources = MobileTurnHistory(sessions, site=SITE).history_through_source(
        access=ACCESS, channel_id=CHANNEL, message_id=current.question_message_id, limit=10)
    assert [item.role for item in sources] == ["user", "user"]


def test_an_assistant_reply_resolves_by_its_receipt_name(sessions) -> None:
    job = _job(sessions, minutes=0)
    history = MobileTurnHistory(sessions, site=SITE)
    reply = history.resolve_verified_message(access=ACCESS, channel_id=CHANNEL, message_id=job.raven_reply_message_id,
                                             expected_role="assistant")
    assert reply.role == "assistant" and reply.content == "An answer."
    sources = history.history_through_source(access=ACCESS, channel_id=CHANNEL, message_id=job.raven_reply_message_id,
                                             limit=10, expected_final_role="assistant")
    assert [item.role for item in sources] == ["user", "assistant"]


def test_another_students_conversation_or_a_raven_channel_is_denied(sessions) -> None:
    job = _job(sessions, minutes=0)
    other = StudentAccessContext(user_id="other@example.invalid", role="student", course_offering_ids=())
    history = MobileTurnHistory(sessions, site=SITE)
    with pytest.raises(RavenNativeSourceDenied):
        history.history_through_source(access=other, channel_id=CHANNEL, message_id=job.question_message_id, limit=5)
    with pytest.raises(RavenNativeSourceDenied):
        history.history_through_source(access=ACCESS, channel_id="a@x _ b@x", message_id=job.question_message_id, limit=5)
    with pytest.raises(RavenNativeSourceDenied):
        history.history_through_source(access=ACCESS, channel_id=CHANNEL, message_id="mobile:unknown", limit=5)
    with pytest.raises(RavenNativeSourceDenied):
        history.list_page(access=ACCESS, channel_id=CHANNEL, before=None, limit=5)


class RavenHistory:
    def __init__(self) -> None:
        self.calls = []

    def history_through_source(self, **kwargs):
        self.calls.append(("history", kwargs["channel_id"]))
        return ("raven",)

    def resolve_verified_message(self, **kwargs):
        self.calls.append(("resolve", kwargs["channel_id"]))
        return "raven"

    def list_page(self, **kwargs):
        self.calls.append(("page", kwargs["channel_id"]))
        return "raven"

    def get_conversation(self, **kwargs):
        return "conversation"


def test_the_history_router_sends_only_mobile_channels_to_the_ledger(sessions) -> None:
    job = _job(sessions, minutes=0)
    raven = RavenHistory()
    router = MobileChannelHistoryRouter(raven=raven, mobile=MobileTurnHistory(sessions, site=SITE))
    assert router.history_through_source(access=ACCESS, channel_id="dm-1", message_id="m", limit=5) == ("raven",)
    assert router.resolve_verified_message(access=ACCESS, channel_id="dm-1", message_id="m", expected_role="user") == "raven"
    assert router.list_page(access=ACCESS, channel_id="dm-1", before=None, limit=5) == "raven"
    assert router.get_conversation(access=ACCESS, channel_id="dm-1") == "conversation"
    assert raven.calls == [("history", "dm-1"), ("resolve", "dm-1"), ("page", "dm-1")]
    mobile = router.history_through_source(access=ACCESS, channel_id=CHANNEL, message_id=job.question_message_id, limit=5)
    assert mobile[-1].message_id == job.question_message_id and len(raven.calls) == 3


class RavenDelivery:
    assigns_reply_names = True

    def __init__(self) -> None:
        self.delivered, self.closed = [], False

    async def deliver(self, payload):
        self.delivered.append(payload.channel_id)
        return RavenDeliveryReceipt(job_id=payload.job_id, raven_reply_message_id="frappe-1",
                                    requested_reply_message_id=str(payload.reply_message_id))

    async def close(self):
        self.closed = True


def _payload(channel: str) -> RavenDeliveryCallback:
    reply = deterministic_reply_id(SITE, channel, "q", 0)
    return RavenDeliveryCallback(
        job_id=uuid4(), owner_user_id=USER, channel_id=channel, question_message_id="q", source_revision=0,
        reply_message_id=reply, question_digest="0" * 64, reply="An answer.", lms_access_contract="lms-access-v1",
        lms_source_lessons=[],
    )


@pytest.mark.parametrize("assigns", [True, False])
def test_a_mobile_delivery_is_stored_with_a_receipt_the_dispatcher_accepts(assigns) -> None:
    raven = RavenDelivery()
    raven.assigns_reply_names = assigns
    router = MobileChannelDeliveryRouter(raven)
    payload = _payload(CHANNEL)
    receipt = anyio.run(router.deliver, payload)
    assert raven.delivered == [], "no Raven call for a mobile job"
    assert receipt.raven_reply_message_id == str(payload.reply_message_id)
    assert router.assigns_reply_names is assigns
    assert _receipt_confirms_reply(router, receipt, payload.reply_message_id)


def test_a_raven_delivery_passes_through_unchanged() -> None:
    raven = RavenDelivery()
    router = MobileChannelDeliveryRouter(raven)
    receipt = anyio.run(router.deliver, _payload("dm-1"))
    assert raven.delivered == ["dm-1"] and receipt.raven_reply_message_id == "frappe-1"
    anyio.run(router.close)
    assert raven.closed


def test_a_new_question_becomes_a_verified_user_source() -> None:
    adapter = RavenNativeSourceAdapter(site=SITE, resolver=None)
    message = mobile_message_id(uuid4())
    source = mobile_question_source(adapter=adapter, owner_user_id=USER, channel_id=CHANNEL, message_id=message,
                                    question="What is the cornea?", asked_at=datetime(2026, 10, 29, tzinfo=UTC))
    assert (source.role, source.site, source.conversation_channel_id, source.message_id) == ("user", SITE, CHANNEL, message)
    assert source.source_revision == 0 and source.content == "What is the cornea?"
    with pytest.raises(RavenNativeSourceDenied):
        mobile_question_source(adapter=adapter, owner_user_id=USER, channel_id="dm-1", message_id=message,
                               question="q", asked_at=datetime(2026, 10, 29, tzinfo=UTC))


def test_an_image_with_no_text_is_an_image_only_source_and_only_the_current_question_in_history(sessions) -> None:
    """2026-11-10 (parity with Raven B1): the empty question is the images alone; an earlier one is not history."""
    adapter = RavenNativeSourceAdapter(site=SITE, resolver=None)
    message = mobile_message_id(uuid4())
    source = mobile_question_source(adapter=adapter, owner_user_id=USER, channel_id=CHANNEL, message_id=message,
                                    question="", asked_at=datetime(2026, 10, 29, tzinfo=UTC))
    assert source.content == "" and source.role == "user"
    _job(sessions, minutes=0, question="", answer="صورة مربع أزرق.")
    _job(sessions, minutes=5)
    current = _job(sessions, minutes=10, state="generating", question="")
    history = MobileTurnHistory(sessions, site=SITE)
    sources = history.history_through_source(access=ACCESS, channel_id=CHANNEL, message_id=current.question_message_id,
                                             limit=50, expected_final_role="user")
    assert [(item.role, item.content) for item in sources] == [
        ("assistant", "صورة مربع أزرق."), ("user", "Question 5?"), ("assistant", "An answer."), ("user", ""),
    ], "the earlier image-only question is not a history message; its reply and the current one are"
    window = history.history_through_source(access=ACCESS, channel_id=CHANNEL, message_id=current.question_message_id,
                                            limit=2, expected_final_role="user")
    assert [item.content for item in window] == ["An answer.", ""]


def test_history_finds_source_after_five_hundred_turns(sessions) -> None:
    for minute in range(501):
        _job(sessions, minutes=minute, state="pending")
    current = _job(sessions, minutes=501, state="pending")
    history = MobileTurnHistory(sessions, site=SITE)
    source = history.resolve_verified_message(access=ACCESS, channel_id=CHANNEL,
                                              message_id=current.question_message_id, expected_role="user")
    window = history.history_through_source(access=ACCESS, channel_id=CHANNEL,
                                            message_id=current.question_message_id, limit=2)
    assert source.content == "Question 501?"
    assert [item.content for item in window] == ["Question 500?", "Question 501?"]
    assert window[-1].channel_created_at == T0.replace(tzinfo=UTC)
