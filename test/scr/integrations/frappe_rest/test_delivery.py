"""``FrappeRestReplyPublisher``: an idempotent "⏳" reply, then a ``PUT`` of the answer."""

from __future__ import annotations

import json

import anyio
import pytest

from scr.integrations.frappe_rest.delivery import (
    REPLY_KEY_FIELD,
    FrappeRestReplyPublisher,
    PublishedReply,
    RavenReplyPublisher,
    RavenReplyTerminal,
    RavenReplyUnavailable,
    plain_text_to_raven_html,
)
from scr.integrations.frappe_rest.settings import DEFAULT_PLACEHOLDER_TEXT
from test.scr.integrations.frappe_rest._fake_frappe import ASSISTANT, CHANNEL, FakeFrappe, raven_conversation

_KEY = "7a1e0c2e-1111-4111-8111-000000000001"


@pytest.fixture
def fake() -> FakeFrappe:
    value = FakeFrappe()
    raven_conversation(value)
    return value


def _run(coroutine_function, *args, **kwargs):
    return anyio.run(lambda: coroutine_function(*args, **kwargs))


def test_the_publisher_satisfies_its_port(fake: FakeFrappe) -> None:
    assert isinstance(FrappeRestReplyPublisher(fake.client()), RavenReplyPublisher)


def test_the_placeholder_is_a_tagged_reply_to_the_question_and_is_idempotent(fake: FakeFrappe) -> None:
    publisher = FrappeRestReplyPublisher(fake.client())
    first = _run(publisher.post_placeholder, channel_id=CHANNEL, question_message_id="q2", reply_key=_KEY)
    second = _run(publisher.post_placeholder, channel_id=CHANNEL, question_message_id="q2", reply_key=_KEY)
    assert first == second == PublishedReply(message_id="reply-1", channel_id=CHANNEL)
    assert fake.sent == 1
    stored = fake.documents["Raven Message"]["reply-1"]
    assert (stored["owner"], stored["linked_message"], stored["is_reply"]) == (ASSISTANT, "q2", 1)
    assert json.loads(stored["json"]) == {REPLY_KEY_FIELD: _KEY}
    assert stored["text"] == plain_text_to_raven_html(DEFAULT_PLACEHOLDER_TEXT)


def test_a_different_reply_key_gets_its_own_placeholder(fake: FakeFrappe) -> None:
    publisher = FrappeRestReplyPublisher(fake.client())
    _run(publisher.post_placeholder, channel_id=CHANNEL, question_message_id="q2", reply_key=_KEY)
    other = _run(publisher.post_placeholder, channel_id=CHANNEL, question_message_id="q2", reply_key=_KEY + "-r2")
    assert other.message_id == "reply-2"


def test_the_final_answer_replaces_the_placeholder_text(fake: FakeFrappe) -> None:
    publisher = FrappeRestReplyPublisher(fake.client())
    reply = _run(publisher.post_placeholder, channel_id=CHANNEL, question_message_id="q2", reply_key=_KEY)
    final = _run(publisher.publish_final, reply=reply, text_html="<p>الإجابة</p>")
    assert final == reply
    assert fake.documents["Raven Message"]["reply-1"]["text"] == "<p>الإجابة</p>"
    assert fake.requests[-1].method == "PUT"


def test_a_gone_reply_is_terminal_and_an_outage_is_retryable(fake: FakeFrappe) -> None:
    publisher = FrappeRestReplyPublisher(fake.client(max_retries=0))
    with pytest.raises(RavenReplyTerminal):
        _run(publisher.publish_final, reply=PublishedReply(message_id="gone", channel_id=CHANNEL), text_html="<p>x</p>")
    with pytest.raises(RavenReplyTerminal):
        _run(publisher.publish_final, reply=PublishedReply(message_id="q1", channel_id=CHANNEL), text_html="  ")
    fake.failures.append(503)
    with pytest.raises(RavenReplyUnavailable):
        _run(publisher.post_placeholder, channel_id=CHANNEL, question_message_id="q2", reply_key=_KEY)


def test_plain_text_is_escaped_into_paragraphs() -> None:
    assert plain_text_to_raven_html("a < b\nسطر\n\n<script>x</script>") == (
        "<p>a &lt; b<br>سطر</p><p>&lt;script&gt;x&lt;/script&gt;</p>"
    )


def test_the_reply_to_a_threads_root_question_goes_in_the_thread_unlinked(fake: FakeFrappe) -> None:
    """2026-11-09: Raven links a reply only within its channel, and the root lives in the DM."""
    fake.client().create_thread("q2")
    publisher = FrappeRestReplyPublisher(fake.client())
    first = _run(publisher.post_placeholder, channel_id="q2", question_message_id="q2", reply_key=_KEY)
    second = _run(publisher.post_placeholder, channel_id="q2", question_message_id="q2", reply_key=_KEY)
    assert first == second == PublishedReply(message_id="reply-1", channel_id="q2")
    stored = fake.documents["Raven Message"]["reply-1"]
    assert (stored["channel_id"], stored["linked_message"], stored["is_reply"]) == ("q2", None, 0)
    assert _run(publisher.find_reply, channel_id="q2", question_message_id="q2", reply_key=_KEY) == first
    # A follow-up inside the thread is still a linked reply.
    fake.put("Raven Message", {**fake.documents["Raven Message"]["q1"], "name": "t1", "channel_id": "q2",
                               "creation": "2026-10-29 09:07:00.000000"})
    linked = _run(publisher.post_placeholder, channel_id="q2", question_message_id="t1", reply_key=_KEY + "-t1")
    assert fake.documents["Raven Message"][linked.message_id]["linked_message"] == "t1"


def test_find_reply_scans_beyond_first_page(fake: FakeFrappe) -> None:
    publisher = FrappeRestReplyPublisher(fake.client())
    for index in range(21):
        _run(publisher.post_placeholder, channel_id=CHANNEL, question_message_id="q2", reply_key=f"key-{index:02}")
    found = _run(publisher.find_reply, channel_id=CHANNEL, question_message_id="q2", reply_key="key-20")
    assert found == PublishedReply(message_id="reply-21", channel_id=CHANNEL)
