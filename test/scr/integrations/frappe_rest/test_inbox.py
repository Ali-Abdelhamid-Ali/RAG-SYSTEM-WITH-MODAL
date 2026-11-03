"""``RavenInboxPoller`` / ``RavenInboxReconciler`` / ``RavenInboxService`` (WS2).

Every Frappe call goes through ``httpx.MockTransport`` into ``FakeFrappe``; the
acceptance use case and the cursor table are in-memory doubles of their ports,
so these tests prove the poller's own rules: what is a question, which
revision it has, where the cursor goes, and what happens while Frappe is down.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import anyio
import pytest

from scr.integrations.frappe_rest.delivery import REPLY_KEY_FIELD, FrappeRestReplyPublisher
from scr.integrations.frappe_rest.inbox import (
    INBOX_CONSUMER,
    InboxAcceptance,
    InboxCursor,
    InboxQuestion,
    InboxUnavailable,
    OpenAnswerJob,
    RavenInboxPoller,
    RavenInboxReconciler,
    RavenInboxService,
)
from scr.integrations.frappe_rest.parsing import message_source_revision
from scr.integrations.frappe_rest.raven_source import FrappeRestRavenReader
from scr.integrations.frappe_rest.settings import RavenInboxSettings
from test.scr.integrations.frappe_rest._fake_frappe import (
    ASSISTANT,
    CHANNEL,
    OTHER,
    STUDENT,
    FakeFrappe,
    message,
    raven_conversation,
)

NOW = datetime(2026, 10, 29, 9, 10, tzinfo=UTC)
SITE = "frappe.example.invalid"


@dataclass
class MemoryCursorStore:
    """The ``InboxCursorStore`` port with the same lease rules as the SQL store."""

    rows: dict[str, dict] = field(default_factory=dict)
    now: datetime = NOW

    def claim(self, *, consumer, site, owner, lease_seconds, initial):
        row = self.rows.get(consumer)
        if row is None:
            self.rows[consumer] = {"site": site, "cursor": initial, "owner": owner,
                                   "expires": self.now + timedelta(seconds=lease_seconds)}
            return initial
        if row["owner"] not in (None, owner) and row["expires"] > self.now:
            return None
        row.update(owner=owner, expires=self.now + timedelta(seconds=lease_seconds))
        return row["cursor"]

    def advance(self, *, consumer, owner, cursor, lease_seconds):
        row = self.rows.get(consumer)
        if row is None or row["owner"] != owner:
            return False
        if cursor.key() > row["cursor"].key():
            row["cursor"] = cursor
        return True

    def release(self, *, consumer, owner):
        row = self.rows.get(consumer)
        if row is not None and row["owner"] == owner:
            row["owner"] = None

    @property
    def cursor(self) -> InboxCursor:
        return self.rows[INBOX_CONSUMER]["cursor"]


@dataclass
class RecordingAcceptor:
    """The ``InboxQuestionAcceptor`` port: records questions, answers ``outcomes`` in order."""

    received: list[InboxQuestion] = field(default_factory=list)
    outcomes: list[InboxAcceptance] = field(default_factory=list)

    async def accept(self, question: InboxQuestion) -> InboxAcceptance:
        self.received.append(question)
        if self.outcomes:
            return self.outcomes.pop(0)
        return InboxAcceptance(
            "accepted", reply_key=f"key-{question.message_id}-{question.source_revision}", job_state="pending"
        )


@dataclass
class World:
    fake: FakeFrappe
    store: MemoryCursorStore
    acceptor: RecordingAcceptor
    settings: RavenInboxSettings

    def poller(self, *, owner: str | None = None, clock=lambda: NOW, **client_overrides) -> RavenInboxPoller:
        client = self.fake.client(**client_overrides)
        return RavenInboxPoller(
            client=client,
            reader=FrappeRestRavenReader(client),
            acceptor=self.acceptor,
            publisher=FrappeRestReplyPublisher(client),
            cursor_store=self.store,
            settings=self.settings,
            site=SITE,
            owner=owner,
            clock=clock,
        )


def _settings(**overrides) -> RavenInboxSettings:
    values = {"page_size": 50, "settle_seconds": 0.0, "initial_lookback_seconds": 3600.0}
    values.update(overrides)
    return RavenInboxSettings(**values)


def _world(**settings) -> World:
    fake = FakeFrappe()
    raven_conversation(fake)
    return World(fake=fake, store=MemoryCursorStore(), acceptor=RecordingAcceptor(), settings=_settings(**settings))


def _run(function, *args, **kwargs):
    return anyio.run(lambda: function(*args, **kwargs))


def _placeholders(fake: FakeFrappe) -> list[dict]:
    return [row for row in fake.documents["Raven Message"].values() if row["owner"] == ASSISTANT and row.get("json")]


# -- what is a question ---------------------------------------------------------


def test_a_poll_hands_each_student_text_question_on_once_and_posts_its_placeholder() -> None:
    world = _world()
    poller = world.poller()
    report = _run(poller.poll_once)
    assert [(q.message_id, q.source_revision, q.question) for q in world.acceptor.received] == [
        ("q1", 0, "ما هو القلب؟"), ("q2", 0, "وما وظيفته؟"),
    ]
    assert all(q.owner_user_id == STUDENT and q.channel_id == CHANNEL for q in world.acceptor.received)
    # The assistant's own reply and the lone image are never questions.
    assert report.accepted == 2 and report.reasons == {"attachment": 1}
    placeholders = _placeholders(world.fake)
    assert sorted(json.loads(row["json"])[REPLY_KEY_FIELD] for row in placeholders) == ["key-q1-0", "key-q2-0"]
    assert {row["linked_message"] for row in placeholders} == {"q1", "q2"}
    # The cursor passed every row it read, the image included.
    assert world.store.cursor.message_id == "img1"
    # Nothing new: a second poll reads nothing and accepts nothing.
    again = _run(poller.poll_once)
    assert again.read == 0 and len(world.acceptor.received) == 2


def test_discovery_reads_raven_member_api_and_never_writes_a_visit() -> None:
    """2026-11-03: Raven scopes ``get_list`` of ``Raven Message`` to the caller's own rows,
    so the inbox finds its students' messages through ``get_all_channels`` + ``get_messages``."""
    world = _world()
    _run(world.poller().poll_once)
    paths = [request.url.path for request in world.fake.requests]
    assert "/api/method/raven.api.raven_channel.get_all_channels" in paths
    reads = [json.loads(request.content) for request in world.fake.requests
             if request.url.path == "/api/method/raven.api.chat_stream.get_messages"]
    assert reads and all(body["update_last_visit"] is False and body["channel_id"] == CHANNEL for body in reads)
    assert not any(request.method == "GET" and "Raven%20Message" in str(request.url) and "filters" in request.url.params
                   and ["owner", "!=", ASSISTANT] in json.loads(request.url.params["filters"])
                   for request in world.fake.requests), "a get_list Raven would scope to the assistant's own rows"


def test_a_quiet_channel_is_not_read_again() -> None:
    world = _world()
    poller = world.poller()
    _run(poller.poll_once)
    before = len([r for r in world.fake.requests if r.url.path.endswith("chat_stream.get_messages")])
    # Nothing new since the cursor: the DM's last message is not past it.
    world.fake.documents["Raven Channel"][CHANNEL]["last_message_timestamp"] = "2026-10-29 08:00:00.000000"
    _run(poller.poll_once)
    after = len([r for r in world.fake.requests if r.url.path.endswith("chat_stream.get_messages")])
    assert after == before


def test_a_message_in_a_channel_that_is_not_the_students_dm_is_skipped() -> None:
    world = _world()
    world.fake.put("Raven Channel", {"name": "group", "is_direct_message": 0, "creation": "2026-10-29 09:00:00.000000"})
    message(world.fake, "g1", STUDENT, "2026-10-29 09:04:00.000000", "سؤال في مجموعة", channel_id="group")
    message(world.fake, "o1", OTHER, "2026-10-29 09:05:00.000000", "شخص آخر")
    report = _run(world.poller().poll_once)
    assert [q.message_id for q in world.acceptor.received] == ["q1", "q2"]
    # A group channel is never listed as a DM (``get_all_channels``), so only
    # the stranger's message in the DM is read and refused.
    assert report.reasons["not_a_student_dm"] == 1


def test_an_unknown_message_type_is_skipped_and_a_command_is_handed_on_unchanged() -> None:
    world = _world()
    message(world.fake, "poll1", STUDENT, "2026-10-29 09:04:00.000000", "x", message_type="Poll")
    message(world.fake, "cmd1", STUDENT, "2026-10-29 09:05:00.000000", "/مواد")
    report = _run(world.poller().poll_once)
    assert report.reasons["message_type"] == 1
    assert world.acceptor.received[-1].question == "/مواد", "a course command reaches the acceptance use case as typed"


def test_the_images_in_the_questions_batch_are_attached_in_send_order_and_five_are_refused() -> None:
    world = _world()
    world.fake.documents["Raven Message"]["q2"]["message_batch_id"] = "batch-1"
    world.fake.documents["Raven Message"]["img1"]["message_batch_id"] = "batch-1"
    _run(world.poller().poll_once)
    assert {q.message_id: q.image_attachment_ids for q in world.acceptor.received} == {"q1": (), "q2": ("img1",)}

    def with_images(count: int):
        other = _world()
        for name in ("q2", "img1"):
            other.fake.documents["Raven Message"][name]["message_batch_id"] = "batch-2"
        for index in range(2, count + 1):
            other.fake.put("Raven Message", {**other.fake.documents["Raven Message"]["img1"], "name": f"img{index}",
                                              "creation": f"2026-10-29 09:03:4{index}.000000",
                                              "modified": f"2026-10-29 09:03:4{index}.000000"})
        return other, _run(other.poller().poll_once)

    two, _ = with_images(2)
    assert {q.message_id: q.image_attachment_ids for q in two.acceptor.received}["q2"] == ("img1", "img2")
    five, report = with_images(5)
    assert [q.message_id for q in five.acceptor.received] == ["q1"]
    assert report.reasons["too_many_images"] == 1
    # The student is told why, once, as a reply to the refused question.
    notices = [row for row in five.fake.documents["Raven Message"].values()
               if row.get("owner") == ASSISTANT and row.get("linked_message") == "q2"]
    assert report.notices == 1 and len(notices) == 1
    assert "4 صور" in notices[0]["content"]


def test_an_acceptance_refusal_gets_its_fixed_notice_and_a_conflict_none() -> None:
    from scr.integrations.frappe_rest.inbox import SKIP_NOTICES

    world = _world()
    world.acceptor.outcomes = [
        InboxAcceptance("skipped", reason="not_enrolled", status=403),
        InboxAcceptance("skipped", reason="stale_revision", status=409),
    ]
    report = _run(world.poller().poll_once)
    replies = {row["linked_message"]: row["content"] for row in world.fake.documents["Raven Message"].values()
               if row.get("owner") == ASSISTANT and row.get("linked_message")}
    assert replies == {"q1": SKIP_NOTICES["refused_403"]}
    assert report.notices == 1


# -- revisions, duplicates, the cursor -------------------------------------------


def test_an_edit_is_a_new_revision_and_a_reaction_is_not() -> None:
    world = _world()
    poller = world.poller()
    _run(poller.poll_once)
    rows = world.fake.documents["Raven Message"]
    # A reaction moves ``modified`` only: same text, still unedited, no new question.
    rows["q1"]["modified"] = "2026-10-29 09:06:00.000000"
    _run(poller.poll_once)
    assert len(world.acceptor.received) == 2
    # A real edit: new text, ``is_edited`` -- a positive revision from the text.
    rows["q2"].update(content="وما وظيفة القلب؟", is_edited=1, modified="2026-10-29 09:07:00.000000")
    _run(poller.poll_once)
    edited = world.acceptor.received[-1]
    assert edited.message_id == "q2" and edited.source_revision == message_source_revision(
        content="وما وظيفة القلب؟", is_edited=True
    ) and edited.source_revision > 0
    assert len(_placeholders(world.fake)) == 3, "the new revision gets its own placeholder"


def test_paging_drains_every_row_in_one_poll_and_a_restart_does_not_reread() -> None:
    world = _world(page_size=1)
    report = _run(world.poller().poll_once)
    assert [q.message_id for q in world.acceptor.received] == ["q1", "q2"] and report.read == 3
    # A new process (fresh ``seen``) resumes from the durable cursor.
    _run(world.poller().poll_once)
    assert len(world.acceptor.received) == 2


def test_a_reread_after_losing_the_cursor_is_idempotent_at_the_placeholder() -> None:
    world = _world()
    _run(world.poller().poll_once)
    sent = world.fake.sent
    world.store.rows.clear()  # the cursor row is gone: the same window is read again
    _run(world.poller().poll_once)
    assert [(q.message_id, q.source_revision) for q in world.acceptor.received[2:]] == [("q1", 0), ("q2", 0)]
    assert world.fake.sent == sent, "the same reply key finds its placeholder instead of posting another"


def test_the_cursor_never_passes_the_settle_bound_and_the_reread_is_deduplicated() -> None:
    world = _world(settle_seconds=30.0)
    clock = lambda: datetime(2026, 10, 29, 9, 3, 15, tzinfo=UTC)  # noqa: E731 - q2 is 15 s old
    poller = world.poller(clock=clock)
    _run(poller.poll_once)
    assert world.store.cursor.modified == clock() - timedelta(seconds=30)
    assert world.store.cursor.message_id is None
    report = _run(poller.poll_once)
    # q1 is behind the bound; q2 (handled, past the bound) is read again and de-duplicated.
    assert len(world.acceptor.received) == 2 and report.reasons.get("seen") == 1


def test_one_poller_holds_the_lease_at_a_time() -> None:
    world = _world()
    first = world.poller(owner="first")
    second = world.poller(owner="second")
    assert _run(first.poll_once).leased
    report = _run(second.poll_once)
    assert not report.leased and second.holds_lease is False
    _run(first.release)
    assert _run(second.poll_once).leased


# -- outages ---------------------------------------------------------------------


def test_frappe_down_backs_off_and_the_cursor_stays() -> None:
    world = _world()
    world.fake.failures = [503, 503, 503]
    service = RavenInboxService(
        poller=world.poller(circuit_failure_threshold=100), reconciler=None, settings=world.settings  # type: ignore[arg-type]
    )
    first = _run(service.run_once)
    second_failures = [503, 503, 503]
    world.fake.failures = second_failures
    second = _run(service.run_once)
    assert world.settings.poll_interval_seconds < first < second <= world.settings.backoff_max_seconds
    assert world.acceptor.received == []
    assert world.store.cursor == InboxCursor(NOW - timedelta(seconds=3600)), "the cursor did not move"
    # Frappe is back: the same rows are read and the delay returns to the interval.
    service._next_reconcile = float("inf")  # no reconcile in this test
    assert _run(service.run_once) == world.settings.poll_interval_seconds
    assert [q.message_id for q in world.acceptor.received] == ["q1", "q2"]


def test_an_unavailable_acceptance_keeps_the_cursor_and_is_retried() -> None:
    world = _world()
    world.acceptor.outcomes = [InboxAcceptance("retry", reason="job_queue_full", retry_after_seconds=3)]
    poller = world.poller()
    with pytest.raises(InboxUnavailable) as raised:
        _run(poller.poll_once)
    assert raised.value.retry_after_seconds == 3
    assert world.store.cursor == InboxCursor(NOW - timedelta(seconds=3600))
    _run(poller.poll_once)
    assert [q.message_id for q in world.acceptor.received] == ["q1", "q1", "q2"]


def test_a_skipped_question_is_not_offered_again_and_gets_no_placeholder() -> None:
    world = _world()
    world.acceptor.outcomes = [InboxAcceptance("skipped", reason="not_found")]
    report = _run(world.poller().poll_once)
    assert report.reasons["not_found"] == 1
    assert {row["linked_message"] for row in _placeholders(world.fake)} == {"q2"}


def test_a_delivered_job_gets_no_new_placeholder() -> None:
    world = _world()
    world.acceptor.outcomes = [InboxAcceptance("accepted", reply_key="k1", job_state="delivered")]
    _run(world.poller().poll_once)
    assert {row["linked_message"] for row in _placeholders(world.fake)} == {"q2"}


# -- the reconciler ----------------------------------------------------------------


@dataclass
class MemoryJobs:
    jobs: list[OpenAnswerJob]
    cancelled: list[str] = field(default_factory=list)
    silent: list[OpenAnswerJob] = field(default_factory=list)

    def list_open(self, *, accepted_before, limit):
        return self.jobs[:limit]

    def list_silent_failures(self, *, completed_after, limit):
        return self.silent[:limit]

    def cancel_for_deleted_question(self, *, job_id):
        self.cancelled.append(job_id)
        return True


def _job(question: str, key: str) -> OpenAnswerJob:
    return OpenAnswerJob(job_id=f"job-{question}", owner_user_id=STUDENT, channel_id=CHANNEL,
                         question_message_id=question, source_revision=0, reply_key=key, state="pending")


def test_the_reconciler_reposts_missing_placeholders_and_cancels_deleted_questions() -> None:
    world = _world()
    poller = world.poller()
    _run(poller.poll_once)
    message(world.fake, "q3", STUDENT, "2026-10-29 09:05:00.000000", "سؤال ثالث")
    world.fake.delete("Raven Message", "q1")
    jobs = MemoryJobs([_job("q1", "key-q1-0"), _job("q2", "key-q2-0"), _job("q9", "key-q9-0")])
    jobs.jobs.append(OpenAnswerJob(job_id="job-q2b", owner_user_id=STUDENT, channel_id=CHANNEL,
                                   question_message_id="q2", source_revision=0, reply_key="brand-new-key", state="pending"))
    reconciler = RavenInboxReconciler(poller=poller, jobs=jobs, client=world.fake.client(), settings=world.settings,
                                      clock=lambda: NOW)
    report = _run(reconciler.reconcile_once)
    # The rescan found the question a poll had not seen yet.
    assert world.acceptor.received[-1].message_id == "q3"
    # q1 was deleted in Raven; q9 never existed: both are cancelled.
    assert jobs.cancelled == ["job-q1", "job-q9"] and report.cancelled == 2
    # q2's placeholder already existed (idempotent); the missing one was posted.
    assert report.placeholders == 2
    keys = [json.loads(row["json"])[REPLY_KEY_FIELD] for row in _placeholders(world.fake)]
    assert keys.count("key-q2-0") == 1 and "brand-new-key" in keys


def test_the_reconciler_stops_while_frappe_is_down() -> None:
    world = _world()
    poller = world.poller()
    jobs = MemoryJobs([_job("q1", "key-q1-0")])
    reconciler = RavenInboxReconciler(poller=poller, jobs=jobs, client=world.fake.client(), settings=world.settings,
                                      clock=lambda: NOW)
    world.fake.failures = [503, 503, 503]
    report = _run(reconciler.reconcile_once)
    assert report.unavailable and jobs.cancelled == [] and report.placeholders == 0


def test_the_service_reconciles_on_its_own_interval_only_while_leased() -> None:
    world = _world(reconcile_interval_seconds=100.0)
    poller = world.poller()
    calls: list[int] = []

    class CountingReconciler:
        async def reconcile_once(self):
            calls.append(1)
            from scr.integrations.frappe_rest.inbox import ReconcileReport

            return ReconcileReport()

    ticks = iter([0.0, 0.0, 50.0, 150.0, 150.0])
    service = RavenInboxService(poller=poller, reconciler=CountingReconciler(), settings=world.settings,  # type: ignore[arg-type]
                                monotonic=lambda: next(ticks))
    for _ in range(3):
        _run(service.run_once)
    assert calls == [1, 1]


def test_run_stops_on_the_event_and_releases_the_lease() -> None:
    world = _world()
    poller = world.poller(owner="runner")

    class NoReconcile:
        async def reconcile_once(self):
            from scr.integrations.frappe_rest.inbox import ReconcileReport

            return ReconcileReport()

    service = RavenInboxService(poller=poller, reconciler=NoReconcile(), settings=world.settings)  # type: ignore[arg-type]

    async def scenario() -> None:
        stop = anyio.Event()
        async with anyio.create_task_group() as group:
            group.start_soon(service.run, stop)
            await anyio.sleep(0.05)
            stop.set()

    anyio.run(scenario)
    assert [q.message_id for q in world.acceptor.received] == ["q1", "q2"]
    assert world.store.rows[INBOX_CONSUMER]["owner"] is None


def test_the_inbox_settings_are_bounded_and_read_once_from_the_environment() -> None:
    from scr.integrations.frappe_rest.settings import FrappeRestSettingsError

    settings = RavenInboxSettings.from_environment({"RAVEN_POLL_INTERVAL_SECONDS": "1.5", "RAVEN_POLL_PAGE_SIZE": "10"})
    assert (settings.poll_interval_seconds, settings.page_size, settings.reconcile_interval_seconds) == (1.5, 10, 300.0)
    assert RavenInboxSettings.from_environment({}).poll_interval_seconds == 2.0
    for bad in ({"RAVEN_POLL_PAGE_SIZE": "0"}, {"RAVEN_POLL_INTERVAL_SECONDS": "x"}, {"RAVEN_INBOX_ENABLED": "yes"},
                {"RAVEN_POLL_LEASE_SECONDS": "5", "RAVEN_POLL_INTERVAL_SECONDS": "10"}):
        with pytest.raises(FrappeRestSettingsError):
            RavenInboxSettings.from_environment(bad)
    assert RavenInboxSettings.from_environment({"RAVEN_INBOX_ENABLED": "false"}).enabled is False


def test_the_reconciler_replaces_a_placeholder_left_by_a_silent_failure_once() -> None:
    from scr.integrations.frappe_rest.delivery import plain_text_to_raven_html
    from scr.integrations.frappe_rest.settings import DEFAULT_SUPERSEDED_TEXT

    world = _world()
    poller = world.poller()
    _run(poller.poll_once)  # placeholders for q1 and q2
    # q2's answer was delivered already: its reply is no longer the placeholder.
    q2_reply = next(row for row in _placeholders(world.fake) if row["linked_message"] == "q2")
    q2_reply.update(content="answer", text="<p>answer</p>")
    jobs = MemoryJobs([], silent=[_job("q1", "key-q1-0"), _job("q2", "key-q2-0"), _job("q3", "key-none")])
    reconciler = RavenInboxReconciler(poller=poller, jobs=jobs, client=world.fake.client(), settings=world.settings,
                                      clock=lambda: NOW)
    report = _run(reconciler.reconcile_once)
    assert report.superseded == 1
    q1_reply = next(row for row in _placeholders(world.fake) if row["linked_message"] == "q1")
    assert q1_reply["text"] == plain_text_to_raven_html(DEFAULT_SUPERSEDED_TEXT) and q2_reply["content"] == "answer"
    assert _run(reconciler.reconcile_once).superseded == 0, "an already replaced placeholder is left alone"


def test_a_dicom_file_sent_with_the_question_is_attached_like_an_image() -> None:
    """Raven types an upload by its MIME type, so a ``.dcm`` arrives as a ``File`` message."""
    world = _world()
    rows = world.fake.documents["Raven Message"]
    rows["q2"]["message_batch_id"] = "batch-d"
    world.fake.put("Raven Message", {**rows["img1"], "name": "dcm1", "message_type": "File",
                                     "file": "/private/files/chest.DCM", "message_batch_id": "batch-d",
                                     "creation": "2026-10-29 09:03:40.000000", "modified": "2026-10-29 09:03:40.000000"})
    world.fake.put("Raven Message", {**rows["img1"], "name": "pdf1", "message_type": "File",
                                     "file": "/private/files/notes.pdf", "message_batch_id": "batch-d",
                                     "creation": "2026-10-29 09:03:41.000000", "modified": "2026-10-29 09:03:41.000000"})
    _run(world.poller().poll_once)
    assert {q.message_id: q.image_attachment_ids for q in world.acceptor.received}["q2"] == ("dcm1",)
