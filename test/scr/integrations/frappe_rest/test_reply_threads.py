"""``ReplyThreads`` through the real ``RavenInboxPoller`` (2026-11-09, owner).

With ``RAVEN_INBOX_REPLY_IN_NEW_THREAD`` on, each new DM question is answered
in a thread the assistant opens on it.  Every Frappe call goes through
``FakeFrappe`` (which, like Raven, names a thread after its root message and
refuses a reply linked across channels).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import anyio
import pytest

from scr.integrations.frappe_rest.delivery import FrappeRestReplyPublisher
from scr.integrations.frappe_rest.errors import FrappeRequestRejected, FrappeUnavailable
from scr.integrations.frappe_rest.inbox import InboxUnavailable, RavenInboxPoller
from scr.integrations.frappe_rest.raven_source import FrappeRestRavenReader
from scr.integrations.frappe_rest.reply_threads import AnsweredQuestions, ReplyThreads
from test.scr.integrations.frappe_rest._fake_frappe import (
    ASSISTANT,
    CHANNEL,
    STUDENT,
    FakeFrappe,
    message,
    raven_conversation,
    raven_thread,
)
from test.scr.integrations.frappe_rest.test_inbox import NOW, SITE, MemoryCursorStore, RecordingAcceptor, _settings


@dataclass
class AnsweredInDm:
    """The ``AnsweredQuestions`` port: the questions whose answer job already exists."""

    answered: set[tuple[str, str, int]] = field(default_factory=set)

    def answered_in(self, *, channel_id: str, message_id: str, source_revision: int) -> bool:
        return (channel_id, message_id, source_revision) in self.answered


@dataclass
class World:
    fake: FakeFrappe
    acceptor: RecordingAcceptor = field(default_factory=RecordingAcceptor)
    store: MemoryCursorStore = field(default_factory=MemoryCursorStore)
    answered: AnsweredInDm = field(default_factory=AnsweredInDm)

    def poller(self, *, enabled: bool = True, client=None) -> RavenInboxPoller:
        client = client if client is not None else self.fake.client()
        return RavenInboxPoller(
            client=client,
            reader=FrappeRestRavenReader(client),
            acceptor=self.acceptor,
            publisher=FrappeRestReplyPublisher(client),
            cursor_store=self.store,
            settings=_settings(reply_in_new_thread=enabled),
            site=SITE,
            clock=lambda: NOW,
            reply_threads=ReplyThreads(
                client, answered=self.answered, is_command=lambda text: text.startswith("/"),
            ),
        )


@pytest.fixture
def world() -> World:
    fake = FakeFrappe()
    raven_conversation(fake)
    return World(fake=fake)


def _run(function, *args, **kwargs):
    return anyio.run(lambda: function(*args, **kwargs))


def _placements(world: World) -> dict[str, tuple[str, str | None]]:
    return {q.message_id: (q.channel_id, q.parent_channel_id) for q in world.acceptor.received}


def test_the_answered_port_is_satisfied() -> None:
    assert isinstance(AnsweredInDm(), AnsweredQuestions)


def test_off_by_default_every_question_stays_in_the_dm(world: World) -> None:
    _run(world.poller(enabled=False).poll_once)
    assert _placements(world) == {"q1": (CHANNEL, None), "q2": (CHANNEL, None)}
    assert world.fake.threads_created == []


def test_each_new_dm_question_is_answered_in_a_thread_the_assistant_opens(world: World) -> None:
    report = _run(world.poller().poll_once)
    assert world.fake.threads_created == ["q1", "q2"]
    assert _placements(world) == {"q1": ("q1", CHANNEL), "q2": ("q2", CHANNEL)}
    assert report.threads_opened == 2 and report.accepted == 2
    for question in ("q1", "q2"):
        thread = world.fake.documents["Raven Channel"][question]
        assert (thread["owner"], thread["is_dm_thread"]) == (ASSISTANT, 1)
        members = {row["user_id"] for row in world.fake.documents["Raven Channel Member"].values()
                   if row["channel_id"] == question}
        assert members == {STUDENT, ASSISTANT}
        [placeholder] = [row for row in world.fake.documents["Raven Message"].values()
                         if row["owner"] == ASSISTANT and row.get("json") and row["channel_id"] == question]
        assert placeholder["linked_message"] is None, "the root lives in the DM; Raven links only within a channel"
        assert json.loads(placeholder["json"])


def test_the_root_read_again_keeps_its_thread_and_opens_no_second_one(world: World) -> None:
    _run(world.poller().poll_once)
    # A fresh poller (a restart: no in-process seen set) reads the moved roots again.
    world.store.rows.clear()
    _run(world.poller().poll_once)
    assert world.fake.threads_created == ["q1", "q2"]
    assert {(q.message_id, q.channel_id) for q in world.acceptor.received} == {("q1", "q1"), ("q2", "q2")}


def test_a_command_stays_in_the_dm(world: World) -> None:
    message(world.fake, "c1", STUDENT, "2026-10-29 09:04:00.000000", "/مواد")
    _run(world.poller().poll_once)
    assert _placements(world)["c1"] == (CHANNEL, None)
    assert "c1" not in world.fake.threads_created


def test_a_question_already_answered_in_the_dm_stays_there(world: World) -> None:
    world.answered.answered.add((CHANNEL, "q1", 0))
    _run(world.poller().poll_once)
    assert _placements(world)["q1"] == (CHANNEL, None)
    assert world.fake.threads_created == ["q2"]


def test_a_thread_the_student_opened_leaves_its_root_in_the_dm(world: World) -> None:
    raven_thread(world.fake, "q1", owner=STUDENT)
    message(world.fake, "t1", STUDENT, "2026-10-29 09:06:00.000000", "داخل الخيط", channel_id="q1")
    _run(world.poller().poll_once)
    placements = _placements(world)
    assert placements["q1"] == (CHANNEL, None)
    assert placements["t1"] == ("q1", CHANNEL), "a question inside a thread is answered there"
    assert world.fake.threads_created == ["q2"]


def test_an_unreachable_frappe_holds_the_cursor(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    client = world.fake.client()

    def unavailable(message_id: str) -> str:
        raise FrappeUnavailable("down", retry_after_seconds=7)

    monkeypatch.setattr(client, "create_thread", unavailable)
    with pytest.raises(InboxUnavailable) as raised:
        _run(world.poller(client=client).poll_once)
    assert raised.value.retry_after_seconds == 7
    assert world.acceptor.received == []


def test_a_refused_thread_answers_in_the_dm(world: World, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    client = world.fake.client()

    def refused(message_id: str) -> str:
        raise FrappeRequestRejected("no", status=417)

    monkeypatch.setattr(client, "create_thread", refused)
    _run(world.poller(client=client).poll_once)
    assert _placements(world) == {"q1": (CHANNEL, None), "q2": (CHANNEL, None)}
    assert "raven_inbox_thread_open_failed" in caplog.text


def test_a_thread_opened_but_answered_as_refused_is_found_and_used(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The thread was created but the reply was lost (a duplicate on the next call): the message tells."""

    client = world.fake.client()
    real = client.create_thread

    def lost_reply(message_id: str) -> str:
        real(message_id)
        raise FrappeRequestRejected("duplicate", status=409)

    monkeypatch.setattr(client, "create_thread", lost_reply)
    _run(world.poller(client=client).poll_once)
    assert _placements(world) == {"q1": ("q1", CHANNEL), "q2": ("q2", CHANNEL)}
