"""``RestRavenDeliveryClient``: revalidate, find-or-post the "⏳", then the final edit (WS2)."""

from __future__ import annotations

import json
from hashlib import sha256
from uuid import UUID, uuid4

import anyio
import pytest

from scr.integrations.frappe_rest.delivery import REPLY_KEY_FIELD, FrappeRestReplyPublisher, plain_text_to_raven_html
from scr.integrations.frappe_rest.raven_source import build_rest_native_raven_ports
from scr.shared.lms_access import LMS_ACCESS_CONTRACT
from scr.integrations.frappe_rest.rest_delivery import RestRavenDeliveryClient
from scr.integrations.frappe_rest.settings import DEFAULT_PLACEHOLDER_TEXT, DEFAULT_SUPERSEDED_TEXT
from scr.integrations.raven_job_contract import (
    FAILURE_NOTICE_GENERAL,
    RavenDeliveryCallback,
    RavenDeliveryError,
    RavenDeliveryStaleSource,
    RavenDeliveryTerminal,
)
from test.scr.integrations.frappe_rest._fake_frappe import ASSISTANT, CHANNEL, STUDENT, FakeFrappe, raven_conversation

QUESTION = "وما وظيفته؟"
REPLY_ID = UUID("7a1e0c2e-1111-4111-8111-000000000002")
ANSWER = "القلب يضخ الدم.\n\n📚 المصادر\n[S1] كتاب <التشريح> — ص 4"


@pytest.fixture
def fake() -> FakeFrappe:
    value = FakeFrappe()
    raven_conversation(value)
    return value


def _client(fake: FakeFrappe, **overrides) -> RestRavenDeliveryClient:
    client = fake.client(**overrides)
    ports = build_rest_native_raven_ports(site="raven.localhost", client=client)
    return RestRavenDeliveryClient(
        source_adapter=ports.source_adapter,
        publisher=FrappeRestReplyPublisher(client),
        superseded_text=DEFAULT_SUPERSEDED_TEXT,
    )


def _payload(*, reply: str = ANSWER, question: str = QUESTION, revision: int = 0) -> RavenDeliveryCallback:
    return RavenDeliveryCallback(
        job_id=uuid4(), owner_user_id=STUDENT, channel_id=CHANNEL, question_message_id="q2", source_revision=revision,
        reply_message_id=REPLY_ID, question_digest=sha256(question.encode()).hexdigest(), reply=reply,
        lms_access_contract=LMS_ACCESS_CONTRACT, lms_source_lessons=[],
    )


def _deliver(client: RestRavenDeliveryClient, payload: RavenDeliveryCallback):
    return anyio.run(client.deliver, payload)


def _replies(fake: FakeFrappe) -> list[dict]:
    return [row for row in fake.documents["Raven Message"].values() if row["owner"] == ASSISTANT and row.get("json")]


def test_the_placeholder_posted_at_acceptance_becomes_the_final_answer_with_its_sources(fake: FakeFrappe) -> None:
    publisher = FrappeRestReplyPublisher(fake.client())
    placeholder = anyio.run(lambda: publisher.post_placeholder(
        channel_id=CHANNEL, question_message_id="q2", reply_key=str(REPLY_ID)))
    assert fake.documents["Raven Message"][placeholder.message_id]["text"] == plain_text_to_raven_html(DEFAULT_PLACEHOLDER_TEXT)
    receipt = _deliver(_client(fake), _payload())
    assert receipt.raven_reply_message_id == placeholder.message_id
    assert receipt.requested_reply_message_id == str(REPLY_ID)
    stored = fake.documents["Raven Message"][placeholder.message_id]
    # Escaped HTML, the «📚 المصادر» block kept, no second message.
    assert stored["text"] == plain_text_to_raven_html(ANSWER) and "&lt;التشريح&gt;" in stored["text"]
    assert "📚 المصادر" in stored["text"] and fake.sent == 1


def test_the_final_edit_carries_the_bidi_isolated_text_and_the_payload_is_unchanged(fake: FakeFrappe) -> None:
    """Plan P3: the presentation step runs on the text sent to Raven only."""
    from scr.shared.bidi import LRI, PDI, RLM, isolate_ltr_runs

    answer = "القلب يضخ الدم {{1}} عبر Aorta.\n\nالمصادر:\n• {{1}}Gray's Anatomy — ص 44"
    client = fake.client()
    ports = build_rest_native_raven_ports(site="raven.localhost", client=client)
    delivery = RestRavenDeliveryClient(
        source_adapter=ports.source_adapter, publisher=FrappeRestReplyPublisher(client),
        superseded_text=DEFAULT_SUPERSEDED_TEXT, present_text=isolate_ltr_runs,
    )
    payload = _payload(reply=answer)
    receipt = _deliver(delivery, payload)
    stored = fake.documents["Raven Message"][receipt.raven_reply_message_id]
    assert stored["text"] == plain_text_to_raven_html(isolate_ltr_runs(answer))
    assert RLM in stored["text"] and LRI + "{{1}}Gray's Anatomy" + PDI in stored["text"]
    assert LRI + "Aorta" in stored["text"] and payload.reply == answer


def test_delivery_without_a_placeholder_posts_one_and_a_repeat_is_idempotent(fake: FakeFrappe) -> None:
    client = _client(fake)
    first = _deliver(client, _payload())
    second = _deliver(client, _payload())
    assert first.raven_reply_message_id == second.raven_reply_message_id
    replies = _replies(fake)
    assert len(replies) == 1 and json.loads(replies[0]["json"]) == {REPLY_KEY_FIELD: str(REPLY_ID)}
    assert replies[0]["linked_message"] == "q2" and replies[0]["text"] == plain_text_to_raven_html(ANSWER)


def test_the_failure_notice_replaces_the_placeholder(fake: FakeFrappe) -> None:
    client = _client(fake)
    anyio.run(lambda: FrappeRestReplyPublisher(fake.client()).post_placeholder(
        channel_id=CHANNEL, question_message_id="q2", reply_key=str(REPLY_ID)))
    receipt = _deliver(client, _payload(reply=FAILURE_NOTICE_GENERAL))
    assert fake.documents["Raven Message"][receipt.raven_reply_message_id]["text"] == plain_text_to_raven_html(
        FAILURE_NOTICE_GENERAL
    )


def test_an_edited_question_is_stale_and_its_placeholder_says_so(fake: FakeFrappe) -> None:
    anyio.run(lambda: FrappeRestReplyPublisher(fake.client()).post_placeholder(
        channel_id=CHANNEL, question_message_id="q2", reply_key=str(REPLY_ID)))
    fake.documents["Raven Message"]["q2"].update(content="سؤال آخر", is_edited=1)
    with pytest.raises(RavenDeliveryStaleSource):
        _deliver(_client(fake), _payload())
    assert _replies(fake)[0]["text"] == plain_text_to_raven_html(DEFAULT_SUPERSEDED_TEXT)


def test_a_deleted_question_is_terminal_and_never_gets_a_new_reply(fake: FakeFrappe) -> None:
    fake.delete("Raven Message", "q2")
    with pytest.raises(RavenDeliveryTerminal):
        _deliver(_client(fake), _payload())
    assert fake.sent == 0


def test_frappe_down_is_a_retryable_delivery_error(fake: FakeFrappe) -> None:
    fake.failures.extend([503, 503, 503])
    with pytest.raises(RavenDeliveryError) as raised:
        _deliver(_client(fake), _payload())
    assert not isinstance(raised.value, RavenDeliveryTerminal)
    assert fake.sent == 0


def test_reply_unavailable_preserves_retry_after(fake: FakeFrappe) -> None:
    from scr.integrations.frappe_rest.delivery import RavenReplyUnavailable

    client = _client(fake)

    async def unavailable(**_kwargs):
        raise RavenReplyUnavailable("rate limited", retry_after_seconds=60)

    client._publisher.post_placeholder = unavailable
    with pytest.raises(RavenDeliveryError) as raised:
        _deliver(client, _payload())
    assert raised.value.retry_after_seconds == 60


def test_a_reply_the_assistant_may_not_edit_is_terminal(fake: FakeFrappe) -> None:
    client = _client(fake)
    original = fake.__call__
    import httpx

    def refuse_put(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(403, json={"exc_type": "PermissionError"})
        return original(request)

    fake_client = fake.client()
    fake_client._http = httpx.Client(transport=httpx.MockTransport(refuse_put), follow_redirects=False)
    ports = build_rest_native_raven_ports(site="raven.localhost", client=fake_client)
    client = RestRavenDeliveryClient(source_adapter=ports.source_adapter, publisher=FrappeRestReplyPublisher(fake_client),
                                     superseded_text=DEFAULT_SUPERSEDED_TEXT)
    with pytest.raises(RavenDeliveryTerminal):
        _deliver(client, _payload())


def test_close_leaves_the_shared_client_to_its_owner(fake: FakeFrappe) -> None:
    client = _client(fake)
    anyio.run(client.close)
    assert _deliver(client, _payload()).raven_reply_message_id


def test_delivery_denies_revoked_lms_lesson_before_publishing(fake: FakeFrappe) -> None:
    class DeniedLessons:
        def authorize_lms_lessons_fresh(self, *, owner_user_id, course, lessons):
            return frozenset()

    client = fake.client()
    ports = build_rest_native_raven_ports(site="raven.localhost", client=client)
    delivery = RestRavenDeliveryClient(
        source_adapter=ports.source_adapter, publisher=FrappeRestReplyPublisher(client),
        superseded_text=DEFAULT_SUPERSEDED_TEXT, lesson_authorizer=DeniedLessons(),
    )
    payload = _payload().model_copy(update={"lms_source_lessons": [{"course": "course", "lessons": ["lesson"]}]})
    with pytest.raises(RavenDeliveryTerminal):
        _deliver(delivery, payload)
    assert fake.sent == 0
