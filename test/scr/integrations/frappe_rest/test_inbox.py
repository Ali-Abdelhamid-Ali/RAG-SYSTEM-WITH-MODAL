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
    FILE_NOTICES,
    PollReport,
    FILE_REFUSAL_REASONS,
    INBOX_CONSUMER,
    FileCourse,
    FileStaging,
    FileState,
    InboxFileIntake,
    file_idempotency_key,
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
    raven_thread,
)

NOW = datetime(2026, 10, 29, 9, 10, tzinfo=UTC)
SITE = "frappe.example.invalid"


@dataclass
class MemoryCursorStore:
    """The ``InboxCursorStore`` port with the same lease rules as the SQL store."""

    rows: dict[str, dict] = field(default_factory=dict)
    now: datetime = NOW
    scans: dict = field(default_factory=dict)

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

    def load_channel_scan(self, *, consumer, site):
        return self.scans.get(consumer)

    def pending_channel_scans(self, *, site, mode):
        return [scan for scan in self.scans.values() if scan.mode == mode and not scan.complete]

    def save_channel_scan(self, *, consumer, site, scan, owner):
        if scan is None:
            self.scans.pop(consumer, None)
        else:
            self.scans[consumer] = scan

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

    def poller(self, *, owner: str | None = None, clock=lambda: NOW, file_intake=None,
               **client_overrides) -> RavenInboxPoller:
        client = self.fake.client(**client_overrides)
        return RavenInboxPoller(
            file_intake=file_intake,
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
    # The lone image of the fake conversation is no question in these tests
    # (B1, an image sent with no text, has its own tests below).
    values = {"page_size": 50, "settle_seconds": 0.0, "initial_lookback_seconds": 3600.0,
              "image_only_questions": False}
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


def test_an_image_sent_with_no_text_is_a_question_of_its_own() -> None:
    """B1 (2026-11-10): the images, and no words -- the model card's shape."""

    world = _world(image_only_questions=True)
    report = _run(world.poller().poll_once)
    received = {q.message_id: (q.question, q.image_attachment_ids) for q in world.acceptor.received}
    assert received == {"q1": ("ما هو القلب؟", ()), "q2": ("وما وظيفته؟", ()), "img1": ("", ("img1",))}
    assert report.accepted == 3 and "attachment" not in report.reasons
    assert "img1" in {row["linked_message"] for row in _placeholders(world.fake)}


def test_an_image_whose_batch_has_text_rides_with_that_text() -> None:
    world = _world(image_only_questions=True)
    world.fake.documents["Raven Message"]["q2"]["message_batch_id"] = "batch-1"
    world.fake.documents["Raven Message"]["img1"]["message_batch_id"] = "batch-1"
    report = _run(world.poller().poll_once)
    assert {q.message_id: q.image_attachment_ids for q in world.acceptor.received} == {"q1": (), "q2": ("img1",)}
    assert report.reasons == {"attachment": 1}


def test_several_images_with_no_text_are_one_question_asked_by_the_first() -> None:
    world = _world(image_only_questions=True)
    world.fake.documents["Raven Message"]["img1"]["message_batch_id"] = "batch-9"
    world.fake.put("Raven Message", {**world.fake.documents["Raven Message"]["img1"], "name": "img2",
                                     "creation": "2026-10-29 09:03:45.000000", "modified": "2026-10-29 09:03:45.000000"})
    report = _run(world.poller().poll_once)
    images = {q.message_id: q.image_attachment_ids for q in world.acceptor.received if not q.question}
    assert images == {"img1": ("img1", "img2")}
    assert report.reasons == {"attachment": 1}


def test_image_only_questions_can_be_switched_off() -> None:
    world = _world(image_only_questions=False)
    report = _run(world.poller().poll_once)
    assert [q.message_id for q in world.acceptor.received] == ["q1", "q2"]
    assert report.reasons == {"attachment": 1}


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


def test_an_image_the_model_does_not_read_gets_the_png_or_jpeg_notice() -> None:
    """2026-11-16: a WebP/GIF/HEIC/DICOM image is refused by name, never in silence."""
    from scr.integrations.frappe_rest.inbox import SKIP_NOTICES

    world = _world()
    world.acceptor.outcomes = [
        InboxAcceptance("skipped", reason="native_image_unsupported", status=422),
        InboxAcceptance("skipped", reason="invalid_job", status=422),
    ]
    _run(world.poller().poll_once)
    replies = {row["linked_message"]: row["content"] for row in world.fake.documents["Raven Message"].values()
               if row.get("owner") == ASSISTANT and row.get("linked_message")}
    assert replies == {"q1": SKIP_NOTICES["image_unreadable"], "q2": SKIP_NOTICES["refused_422"]}
    assert "PNG أو JPEG" in replies["q1"] and "DICOM" not in replies["q1"]


def test_the_unsupported_image_refusal_is_a_named_422_and_any_other_denial_stays_404() -> None:
    from scr.integrations.raven_chat_service import _native_source_http_error
    from scr.integrations.raven_native_source import RavenNativeImageUnsupported, RavenNativeSourceDenied

    named = _native_source_http_error(RavenNativeImageUnsupported("x"))
    assert (named.status_code, named.detail) == (422, "native_image_unsupported")
    hidden = _native_source_http_error(RavenNativeSourceDenied("x"))
    assert (hidden.status_code, hidden.detail) == (404, "not_found")


def test_a_question_over_the_limit_gets_the_acceptors_worded_notice() -> None:
    """R5: the 429 refusal is a ``SKIP_NOTICES`` key; the acceptor's text carries the configured numbers."""
    from scr.integrations.frappe_rest.inbox import SKIP_NOTICES

    world = _world()
    worded = "وصلت لحد الأسئلة: 3 أسئلة كل دقيقة. استنى شوية وابعت تاني."
    world.acceptor.outcomes = [
        InboxAcceptance("skipped", reason="rate_limited", status=429, notice=worded),
        InboxAcceptance("skipped", reason="rate_limited", status=429),
    ]
    report = _run(world.poller().poll_once)
    replies = {row["linked_message"]: row["content"] for row in world.fake.documents["Raven Message"].values()
               if row.get("owner") == ASSISTANT and row.get("linked_message")}
    assert replies == {"q1": worded, "q2": SKIP_NOTICES["refused_429"]}
    assert report.notices == 2 and report.reasons["rate_limited"] == 2 and report.accepted == 0
    assert SKIP_NOTICES["refused_429"] == "وصلت لحد الأسئلة: 10 أسئلة كل 5 دقايق. استنى شوية وابعت تاني."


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

    #: B3: the answers waiting for a cold model, and the ones that stopped waiting since.
    waiting: list[OpenAnswerJob] = field(default_factory=list)
    stopped_waiting: set[str] = field(default_factory=set)
    waiting_checks: list[str] = field(default_factory=list)

    def list_waiting_for_model(self, *, limit):
        return self.waiting[:limit]

    def is_waiting_for_model(self, *, job_id):
        self.waiting_checks.append(job_id)
        return job_id not in self.stopped_waiting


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
    world = _world(reconcile_interval_seconds=100.0, cold_start_check_seconds=0.0)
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


# -- B3 (2026-11-05): the "⏳" says the model is waking -----------------------------


def _cold(question: str, key: str) -> OpenAnswerJob:
    return OpenAnswerJob(job_id=f"job-{question}", owner_user_id=STUDENT, channel_id=CHANNEL,
                         question_message_id=question, source_revision=0, reply_key=key, state="pending",
                         failure_kind="model_cold_start")


def _reply(world: World, question: str) -> dict:
    return next(row for row in _placeholders(world.fake) if row["linked_message"] == question)


def test_a_waiting_answers_placeholder_becomes_the_cold_start_notice_once() -> None:
    from scr.integrations.frappe_rest.settings import DEFAULT_COLD_START_TEXT, DEFAULT_PLACEHOLDER_TEXT

    world = _world()
    poller = world.poller()
    _run(poller.poll_once)  # placeholders for q1 and q2
    jobs = MemoryJobs([], waiting=[_cold("q1", "key-q1-0"), _cold("q2", "key-q2-0"), _cold("q7", "key-none")])
    reconciler = RavenInboxReconciler(poller=poller, jobs=jobs, client=world.fake.client(), settings=world.settings,
                                      clock=lambda: NOW)
    report = _run(reconciler.announce_model_waits)
    assert (report.waiting, report.notices, report.unavailable) == (3, 2, False)
    assert _reply(world, "q1")["content"] == DEFAULT_COLD_START_TEXT == "⏳ الموديل بيصحى، ممكن ياخد لحد 5 دقايق…"
    assert _reply(world, "q2")["content"] == DEFAULT_COLD_START_TEXT
    edits = [row for row in _placeholders(world.fake) if row.get("is_edited")]
    assert len(edits) == 2
    # Idempotent: a second pass edits nothing and does not even re-read the replies it already changed.
    assert _run(reconciler.announce_model_waits).notices == 0
    assert jobs.waiting_checks == ["job-q1", "job-q2"]
    # A fresh process (no memory) still sees the notice and leaves it alone.
    fresh = RavenInboxReconciler(poller=poller, jobs=jobs, client=world.fake.client(), settings=world.settings)
    assert _run(fresh.announce_model_waits).notices == 0
    assert DEFAULT_PLACEHOLDER_TEXT != DEFAULT_COLD_START_TEXT


def test_the_notice_never_replaces_a_final_answer_or_an_answer_that_stopped_waiting() -> None:
    world = _world()
    poller = world.poller()
    _run(poller.poll_once)
    _reply(world, "q1").update(content="the answer", text="<p>the answer</p>")
    jobs = MemoryJobs([], waiting=[_cold("q1", "key-q1-0"), _cold("q2", "key-q2-0")], stopped_waiting={"job-q2"})
    reconciler = RavenInboxReconciler(poller=poller, jobs=jobs, client=world.fake.client(), settings=world.settings)
    assert _run(reconciler.announce_model_waits).notices == 0
    assert _reply(world, "q1")["content"] == "the answer"
    assert _reply(world, "q2")["content"] == world.fake.client().settings.placeholder_text
    assert jobs.waiting_checks == ["job-q2"], "the answered reply is never re-checked, the other just before the edit"


def test_the_cold_start_check_stops_while_frappe_is_down() -> None:
    world = _world()
    poller = world.poller()
    _run(poller.poll_once)
    jobs = MemoryJobs([], waiting=[_cold("q1", "key-q1-0"), _cold("q2", "key-q2-0")])
    reconciler = RavenInboxReconciler(poller=poller, jobs=jobs, client=world.fake.client(), settings=world.settings)
    world.fake.failures = [503] * 6
    report = _run(reconciler.announce_model_waits)
    assert report.unavailable and report.notices == 0


def test_a_silent_failure_after_the_cold_start_notice_is_still_superseded() -> None:
    from scr.integrations.frappe_rest.settings import DEFAULT_SUPERSEDED_TEXT

    world = _world()
    poller = world.poller()
    _run(poller.poll_once)
    jobs = MemoryJobs([], waiting=[_cold("q1", "key-q1-0")])
    reconciler = RavenInboxReconciler(poller=poller, jobs=jobs, client=world.fake.client(), settings=world.settings,
                                      clock=lambda: NOW)
    assert _run(reconciler.announce_model_waits).notices == 1
    jobs.waiting, jobs.silent = [], [_job("q1", "key-q1-0")]
    assert _run(reconciler.reconcile_once).superseded == 1
    assert _reply(world, "q1")["content"] == DEFAULT_SUPERSEDED_TEXT


def test_the_service_checks_for_cold_answers_on_its_own_short_interval() -> None:
    from scr.integrations.frappe_rest.inbox import ColdStartReport, ReconcileReport

    world = _world(reconcile_interval_seconds=1000.0, cold_start_check_seconds=15.0)
    poller = world.poller()
    calls: list[str] = []

    class Reconciler:
        async def reconcile_once(self):
            calls.append("reconcile")
            return ReconcileReport()

        async def announce_model_waits(self):
            calls.append("cold")
            return ColdStartReport()

    clock = iter([0.0, 0.0, 0.0, 0.0, 10.0, 10.0, 20.0, 20.0, 20.0])
    service = RavenInboxService(poller=poller, reconciler=Reconciler(), settings=world.settings,  # type: ignore[arg-type]
                                monotonic=lambda: next(clock))
    for _ in range(3):
        _run(service.run_once)
    assert calls == ["reconcile", "cold", "cold"]
    off = _world(cold_start_check_seconds=0.0)
    calls.clear()
    service = RavenInboxService(poller=off.poller(), reconciler=Reconciler(), settings=off.settings)  # type: ignore[arg-type]
    _run(service.run_once)
    assert calls == ["reconcile"]


def test_the_cold_start_settings_are_read_once_and_checked() -> None:
    from scr.integrations.frappe_rest.settings import DEFAULT_COLD_START_TEXT, FrappeRestSettingsError

    settings = RavenInboxSettings.from_environment({})
    assert (settings.cold_start_check_seconds, settings.cold_start_text) == (15.0, DEFAULT_COLD_START_TEXT)
    settings = RavenInboxSettings.from_environment({"RAVEN_INBOX_COLD_START_CHECK_SECONDS": "0",
                                                    "RAVEN_INBOX_COLD_START_TEXT": "⏳ wait"})
    assert (settings.cold_start_check_seconds, settings.cold_start_text) == (0.0, "⏳ wait")
    for bad in ({"RAVEN_INBOX_COLD_START_CHECK_SECONDS": "-1"}, {"RAVEN_INBOX_COLD_START_CHECK_SECONDS": "601"}):
        with pytest.raises(FrappeRestSettingsError):
            RavenInboxSettings.from_environment(bad)
    with pytest.raises(FrappeRestSettingsError, match="RAVEN_INBOX_COLD_START_TEXT"):
        RavenInboxSettings(cold_start_text=" ")


# -- W5-c (2026-11-05): the summaries are log_metric events -------------------------


def test_the_poll_reconcile_and_cold_start_summaries_are_metric_events(monkeypatch) -> None:
    import scr.integrations.frappe_rest.inbox as inbox
    from scr.integrations.frappe_rest.inbox import ColdStartReport, ReconcileReport

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(inbox, "log_metric", lambda event, **fields: events.append((event, fields)) or True)
    world = _world(reconcile_interval_seconds=1000.0, cold_start_check_seconds=15.0)

    class Reconciler:
        async def reconcile_once(self):
            return ReconcileReport(rescan=PollReport(read=4, accepted=1), open_jobs=2, placeholders=1, cancelled=1)

        async def announce_model_waits(self):
            return ColdStartReport(waiting=1, notices=1)

    service = RavenInboxService(poller=world.poller(), reconciler=Reconciler(), settings=world.settings)  # type: ignore[arg-type]
    _run(service.run_once)
    # Plan 2026-11-10: each row also has its own ``raven_inbox_message`` line (tested
    # in ``test_inbox_observability.py``); this test pins the summaries only.
    summaries = {"raven_inbox_poll", "raven_inbox_reconcile", "raven_inbox_cold_start"}
    assert [event for event in events if event[0] in summaries] == [
        ("raven_inbox_poll", {"inbox_leased": True, "inbox_read": 3, "inbox_accepted": 2, "inbox_skipped": 1,
                              "inbox_placeholders": 2, "inbox_notices": 0, "inbox_files_staged": 0,
                              "inbox_files_finished": 0, "inbox_threads_opened": 0}),
        ("raven_inbox_reconcile", {"inbox_open_jobs": 2, "inbox_placeholders": 1, "inbox_cancelled": 1,
                                   "inbox_superseded": 0, "inbox_unavailable": False, "inbox_read": 4,
                                   "inbox_accepted": 1}),
        ("raven_inbox_cold_start", {"inbox_waiting_jobs": 1, "inbox_cold_start_notices": 1,
                                    "inbox_unavailable": False}),
    ]
    events.clear()
    _run(service.run_once)  # nothing new, nothing due: an idle poll is silent
    assert events == []


def test_the_inbox_events_survive_the_production_json_formatter() -> None:
    import logging

    from scr.observability import _JsonMetricFormatter, _safe_payload

    payload = _safe_payload("raven_inbox_poll", {"inbox_read": 3, "inbox_leased": True, "inbox_skipped": -1,
                                                 "inbox_accepted": True, "channel_id": "secret"})
    assert payload == {"event": "raven_inbox_poll", "inbox_read": 3, "inbox_leased": True}
    record = logging.LogRecord("rag.metrics", logging.INFO, __file__, 1, "rag_metric %s",
                               (json.dumps({"event": "raven_inbox_cold_start", "inbox_waiting_jobs": 2,
                                            "inbox_cold_start_notices": 1, "inbox_unavailable": False}),), None)
    rendered = json.loads(_JsonMetricFormatter().format(record))
    assert (rendered["event"], rendered["inbox_waiting_jobs"], rendered["inbox_cold_start_notices"],
            rendered["inbox_unavailable"]) == ("raven_inbox_cold_start", 2, 1, False)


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


# -- W6 (2026-11-05): threads of the DM are conversations of their own ------------


def _thread(world: World, *, root: str = "a1", **options) -> str:
    thread = raven_thread(world.fake, root, **options)
    message(world.fake, "t1", STUDENT, "2026-10-29 09:06:00.000000", "سؤال في الخيط", channel_id=thread)
    return thread


def test_a_question_in_a_thread_of_the_dm_is_accepted_with_its_parent_and_answered_in_the_thread() -> None:
    world = _world()
    thread = _thread(world)
    report = _run(world.poller().poll_once)
    by_id = {question.message_id: question for question in world.acceptor.received}
    assert set(by_id) == {"q1", "q2", "t1"} and report.accepted == 3
    assert (by_id["t1"].channel_id, by_id["t1"].parent_channel_id) == (thread, CHANNEL)
    assert by_id["q1"].parent_channel_id is None, "a DM question has no parent"
    [placeholder] = [row for row in _placeholders(world.fake) if row["linked_message"] == "t1"]
    assert placeholder["channel_id"] == thread, "the reply goes inside the thread"
    paths = [request.url.path for request in world.fake.requests]
    assert "/api/method/raven.api.threads.get_all_threads" in paths
    assert "/api/method/raven.api.threads.get_thread_details" in paths


@pytest.mark.parametrize("options", [
    {"members": (STUDENT, ASSISTANT, OTHER)},  # someone else joined the thread
    {"is_dm_thread": 0},                       # a thread of a channel, not of the DM
])
def test_a_thread_that_is_not_the_students_dm_thread_is_refused(options) -> None:
    world = _world()
    _thread(world, **options)
    report = _run(world.poller().poll_once)
    assert "t1" not in {question.message_id for question in world.acceptor.received}
    assert report.reasons.get("not_a_student_dm", 0) == (1 if "members" in options else 0)


def test_an_ai_thread_is_never_listed() -> None:
    world = _world()
    _thread(world, is_ai_thread=1)
    _run(world.poller().poll_once)
    assert "t1" not in {question.message_id for question in world.acceptor.received}
    reads = [json.loads(request.content)["channel_id"] for request in world.fake.requests
             if request.url.path.endswith("chat_stream.get_messages")]
    assert "a1" not in reads


# -- W6 (2026-11-05): a student's file goes into their private library -----------

PDF = b"%PDF-1.4 tiny"


@dataclass
class RecordingIntake:
    """The ``InboxFileIntake`` port: one course outcome, recorded stagings, scripted states."""

    course_outcome: FileCourse = field(default_factory=lambda: FileCourse("chosen", "lms-course/abc"))
    staging: FileStaging = field(default_factory=lambda: FileStaging("accepted"))
    states: list[FileState] = field(default_factory=list)
    staged: list[dict] = field(default_factory=list)
    courses: list[dict] = field(default_factory=list)
    state_calls: int = 0

    async def course(self, *, owner_user_id, channel_id, parent_channel_id):
        self.courses.append({"owner": owner_user_id, "channel": channel_id, "parent": parent_channel_id})
        return self.course_outcome

    async def stage(self, *, owner_user_id, course_ref, filename, content, idempotency_key):
        self.staged.append({"owner": owner_user_id, "course_ref": course_ref, "filename": filename,
                            "content": content, "key": idempotency_key})
        return self.staging

    async def state(self, *, owner_user_id, idempotency_key):
        self.state_calls += 1
        if self.states:
            return self.states.pop(0)
        return FileState("processing" if self.staged else "missing")


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _file(world: World, name: str = "f1", url: str = "/private/files/Cardio Notes.pdf", *,
          content: bytes = PDF, channel_id: str = CHANNEL, creation: str = "2026-10-29 09:04:00.000000") -> None:
    world.fake.put("Raven Message", {
        "name": name, "owner": STUDENT, "creation": creation, "modified": creation, "channel_id": channel_id,
        "text": None, "content": None, "message_type": "File", "file": url, "is_edited": 0,
    })
    world.fake.files[url] = content


def _file_replies(world: World, name: str = "f1") -> list[dict]:
    return [row for row in world.fake.documents["Raven Message"].values()
            if row["owner"] == ASSISTANT and row.get("linked_message") == name]


def _downloads(world: World, url: str = "/private/files/Cardio Notes.pdf") -> int:
    from urllib.parse import unquote

    return sum(1 for request in world.fake.requests if unquote(request.url.path) == url)


def test_a_pdf_is_staged_once_under_its_message_key_and_its_reply_moves_to_ready() -> None:
    world, intake, clock = _world(file_status_poll_seconds=30.0), RecordingIntake(), Clock()
    assert isinstance(intake, InboxFileIntake)
    _file(world)
    poller = world.poller(file_intake=intake, clock=clock)
    report = _run(poller.poll_once)
    assert report.files_staged == 1 and _downloads(world) == 1
    [staged] = intake.staged
    assert staged == {"owner": STUDENT, "course_ref": "lms-course/abc", "filename": "Cardio Notes.pdf",
                      "content": PDF, "key": file_idempotency_key("f1")}
    [reply] = _file_replies(world)
    assert reply["content"] == FILE_NOTICES["received"] and reply["channel_id"] == CHANNEL
    assert json.loads(reply["json"])[REPLY_KEY_FIELD] == "file-f1"
    # The poll checked it once (still processing); polls within the throttle read nothing.
    assert intake.state_calls == 1
    intake.states = [FileState("ready")]
    for seconds in (5, 10, 29):
        clock.now = NOW + timedelta(seconds=seconds)
        _run(poller.poll_once)
    assert intake.state_calls == 1, "the status check is throttled"
    clock.now = NOW + timedelta(seconds=40)
    report = _run(poller.poll_once)
    [reply] = _file_replies(world)
    assert reply["content"] == FILE_NOTICES["ready"] and report.files_finished == 1
    # A rescan after that neither downloads nor stages again.
    _run(poller.rescan, since=NOW - timedelta(hours=1))
    assert _downloads(world) == 1 and len(intake.staged) == 1 and len(_file_replies(world)) == 1


def test_a_restarted_poller_follows_a_pending_reply_without_downloading_again() -> None:
    world, intake = _world(), RecordingIntake()
    _file(world)
    _run(world.poller(file_intake=intake).poll_once)
    fresh = RecordingIntake(states=[FileState("failed", "no_text")])
    restarted = world.poller(file_intake=fresh)
    _run(restarted.rescan, since=NOW - timedelta(hours=1))
    _run(restarted.check_pending_files, PollReport())
    assert _downloads(world) == 1 and fresh.staged == []
    [reply] = _file_replies(world)
    assert reply["content"] == FILE_NOTICES["refused"].format(reason=FILE_REFUSAL_REASONS["no_text"])


def test_a_pending_reply_with_nothing_in_the_library_is_downloaded_and_staged_again() -> None:
    world, intake = _world(), RecordingIntake(staging=FileStaging("retry"))
    _file(world)
    _run(world.poller(file_intake=intake).poll_once)
    restarted_intake = RecordingIntake(states=[FileState("missing")])
    restarted = world.poller(file_intake=restarted_intake)
    _run(restarted.rescan, since=NOW - timedelta(hours=1))
    _run(restarted.check_pending_files, PollReport())
    assert _downloads(world) == 2 and restarted_intake.staged[0]["key"] == file_idempotency_key("f1")


@pytest.mark.parametrize(("course", "notice"), [
    (FileCourse("none"), FILE_NOTICES["no_course"]),
    (FileCourse("many"), FILE_NOTICES["many_courses"]),
    (FileCourse("denied"), FILE_NOTICES["refused"].format(reason=FILE_REFUSAL_REASONS["not_enrolled"])),
])
def test_without_exactly_one_chosen_course_the_student_is_told_and_nothing_is_downloaded(course, notice) -> None:
    world, intake = _world(), RecordingIntake(course_outcome=course)
    _file(world)
    poller = world.poller(file_intake=intake)
    report = _run(poller.poll_once)
    [reply] = _file_replies(world)
    assert reply["content"] == notice and report.notices == 1
    assert _downloads(world) == 0 and intake.staged == []
    _run(poller.rescan, since=NOW - timedelta(hours=1))
    assert len(_file_replies(world)) == 1, "the notice is posted once"


def test_an_unsupported_file_gets_a_fixed_notice_and_a_dicom_file_stays_an_image() -> None:
    world, intake = _world(), RecordingIntake()
    _file(world, "f1", "/private/files/slides.key")
    _file(world, "f2", "/private/files/scan.dcm")
    report = _run(world.poller(file_intake=intake).poll_once)
    [reply] = _file_replies(world, "f1")
    assert reply["content"] == FILE_NOTICES["unsupported_file"]
    assert _file_replies(world, "f2") == [] and report.reasons["attachment"] == 2  # img1 and the DICOM
    assert intake.staged == [] and intake.courses == []


def test_a_file_above_the_byte_limit_is_refused_without_staging() -> None:
    world, intake = _world(file_max_bytes=4), RecordingIntake()
    _file(world)
    _run(world.poller(file_intake=intake).poll_once)
    [reply] = _file_replies(world)
    assert reply["content"] == FILE_NOTICES["refused"].format(reason=FILE_REFUSAL_REASONS["too_large"])
    assert intake.staged == []


def test_a_library_refusal_is_shown_with_its_reason() -> None:
    world, intake = _world(), RecordingIntake(staging=FileStaging("refused", "unsupported"))
    _file(world)
    _run(world.poller(file_intake=intake).poll_once)
    [reply] = _file_replies(world)
    assert reply["content"] == FILE_NOTICES["refused"].format(reason=FILE_REFUSAL_REASONS["unsupported"])


def test_a_file_in_a_thread_goes_to_the_threads_course_and_its_reply_stays_in_the_thread() -> None:
    world, intake = _world(), RecordingIntake()
    thread = _thread(world)
    _file(world, "f1", channel_id=thread, creation="2026-10-29 09:07:00.000000")
    _run(world.poller(file_intake=intake).poll_once)
    assert intake.courses == [{"owner": STUDENT, "channel": thread, "parent": CHANNEL}]
    [reply] = _file_replies(world)
    assert reply["channel_id"] == thread


def test_an_old_file_is_left_alone_and_the_intake_can_be_switched_off() -> None:
    world, intake = _world(file_max_age_seconds=60.0), RecordingIntake()
    _file(world)  # 6 minutes before NOW
    report = _run(world.poller(file_intake=intake).poll_once)
    assert report.reasons["file_too_old"] == 1 and _file_replies(world) == []
    off = _world(file_intake_enabled=False)
    _file(off)
    report = _run(off.poller(file_intake=intake).poll_once)
    assert report.reasons["attachment"] == 2 and _file_replies(off) == []


def test_the_file_settings_are_bounded_and_read_from_the_environment() -> None:
    settings = RavenInboxSettings.from_environment({
        "RAVEN_INBOX_FILE_INTAKE_ENABLED": "false", "RAVEN_INBOX_FILE_MAX_BYTES": "1048576",
        "RAVEN_INBOX_FILE_STATUS_POLL_SECONDS": "20", "RAVEN_INBOX_FILE_MAX_AGE_SECONDS": "7200",
    })
    assert (settings.file_intake_enabled, settings.file_max_bytes, settings.file_status_poll_seconds,
            settings.file_max_age_seconds) == (False, 1_048_576, 20.0, 7200.0)
    defaults = RavenInboxSettings()
    assert (defaults.file_intake_enabled, defaults.file_max_bytes) == (True, 50 * 1024 * 1024)
    from scr.integrations.frappe_rest.settings import FrappeRestSettingsError

    for environ in ({"RAVEN_INBOX_FILE_MAX_BYTES": str(50 * 1024 * 1024 + 1)},
                    {"RAVEN_INBOX_FILE_STATUS_POLL_SECONDS": "0"}, {"RAVEN_INBOX_FILE_INTAKE_ENABLED": "yes"}):
        with pytest.raises(FrappeRestSettingsError):
            RavenInboxSettings.from_environment(environ)


def test_the_file_keys_are_deterministic_and_fit_the_library() -> None:
    from scr.integrations.frappe_rest.inbox import file_reply_key

    assert file_reply_key("abc123") == "file-abc123"
    assert file_idempotency_key("0123456789") == "raven-0123456789"
    short = file_idempotency_key("ab")
    assert short.startswith("raven-") and 16 <= len(short) <= 128 and short == file_idempotency_key("ab")


# -- B9 (release 2026-11-08): a question sent with its files waits for them -------


def _batched_question_with_files(world: World, count: int, *, suffix: str = "pdf") -> None:
    world.fake.documents["Raven Message"]["q2"]["message_batch_id"] = "batch-f"
    for index in range(1, count + 1):
        _file(world, f"bf{index}", url=f"/private/files/notes-{index}.{suffix}",
              creation=f"2026-10-29 09:03:4{index}.000000")
        world.fake.documents["Raven Message"][f"bf{index}"]["message_batch_id"] = "batch-f"


def test_the_files_in_the_questions_batch_are_staged_and_the_question_waits_for_them() -> None:
    from scr.integrations.frappe_rest.inbox import file_idempotency_key

    world, intake = _world(), RecordingIntake()
    _batched_question_with_files(world, 2)
    _run(world.poller(file_intake=intake).poll_once)
    by_id = {question.message_id: question for question in world.acceptor.received}
    assert by_id["q2"].file_message_ids == ("bf1", "bf2") and by_id["q1"].file_message_ids == ()
    assert by_id["q2"].pending_file_keys == (file_idempotency_key("bf1"), file_idempotency_key("bf2"))
    assert {staged["key"] for staged in intake.staged} == set(by_id["q2"].pending_file_keys)


def test_more_files_than_the_setting_refuse_the_question_with_its_notice() -> None:
    from scr.integrations.frappe_rest.inbox import SKIP_NOTICES

    world, intake = _world(max_batch_files=1), RecordingIntake()
    _batched_question_with_files(world, 2)
    report = _run(world.poller(file_intake=intake).poll_once)
    assert [question.message_id for question in world.acceptor.received] == ["q1"]
    assert report.reasons["too_many_files"] == 1
    notices = [row for row in world.fake.documents["Raven Message"].values()
               if row.get("owner") == ASSISTANT and row.get("linked_message") == "q2"]
    assert [row["content"] for row in notices] == [SKIP_NOTICES["too_many_files"]]


def test_an_unsupported_file_or_no_file_intake_is_never_waited_for() -> None:
    world, intake = _world(), RecordingIntake()
    _batched_question_with_files(world, 1, suffix="zip")
    _run(world.poller(file_intake=intake).poll_once)
    assert {q.message_id: q.file_message_ids for q in world.acceptor.received}["q2"] == ()
    without = _world()
    _batched_question_with_files(without, 1)
    _run(without.poller().poll_once)
    assert {q.message_id: q.file_message_ids for q in without.acceptor.received}["q2"] == ()


def test_the_batch_file_setting_is_bounded() -> None:
    from scr.integrations.frappe_rest.settings import FrappeRestSettingsError, RavenInboxSettings

    assert RavenInboxSettings.from_environment({}).max_batch_files == 3
    assert RavenInboxSettings.from_environment({"RAVEN_INBOX_MAX_BATCH_FILES": "10"}).max_batch_files == 10
    with pytest.raises(FrappeRestSettingsError):
        RavenInboxSettings.from_environment({"RAVEN_INBOX_MAX_BATCH_FILES": "11"})


# -- capacity plan 2026-11-09 (phase 3.2): many students in one poll -----------------


def _many_students(fake: FakeFrappe, count: int, *, per_student: int = 1) -> list[str]:
    """``count`` more student DMs, each with ``per_student`` new questions."""

    students = []
    for index in range(count):
        student = f"burst-{index:03d}@example.invalid"
        channel = f"{student} _ {ASSISTANT}"
        fake.put("Raven Channel", {
            "name": channel, "is_direct_message": 1, "is_self_message": 0,
            "dm_user_1": student, "dm_user_2": ASSISTANT,
            "creation": "2026-10-29 09:00:00.000000", "last_message_timestamp": "2026-10-29 09:05:00.000000",
        })
        fake.put("Raven Channel Member", {"name": f"burst-member-{index}-s", "channel_id": channel, "user_id": student})
        fake.put("Raven Channel Member", {"name": f"burst-member-{index}-a", "channel_id": channel, "user_id": ASSISTANT})
        for turn in range(per_student):
            message(fake, f"burst-q{index:03d}-{turn}", student, f"2026-10-29 09:04:{10 + turn:02d}.000000",
                    f"سؤال {index} رقم {turn}", channel_id=channel)
        students.append(student)
    return students


@dataclass
class ConcurrentAcceptor(RecordingAcceptor):
    """Holds each acceptance briefly and records how many ran at once."""

    running: int = 0
    most: int = 0

    async def accept(self, question: InboxQuestion) -> InboxAcceptance:
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await anyio.sleep(0.002)
            return await super().accept(question)
        finally:
            self.running -= 1


def test_a_burst_of_students_is_accepted_in_one_poll_at_most_the_inbox_concurrency_at_once() -> None:
    async def run_burst() -> None:
        full, release = anyio.Event(), anyio.Event()

        class BarrierAcceptor(ConcurrentAcceptor):
            async def accept(self, question: InboxQuestion) -> InboxAcceptance:
                self.running += 1
                self.most = max(self.most, self.running)
                if self.running == 8:
                    full.set()
                try:
                    await release.wait()
                    return await RecordingAcceptor.accept(self, question)
                finally:
                    self.running -= 1

        world = _world(concurrency=8)
        world.acceptor = BarrierAcceptor()
        students = _many_students(world.fake, 60)
        reports = []

        async def poll() -> None:
            reports.append(await world.poller().poll_once())

        with anyio.fail_after(10):
            async with anyio.create_task_group() as group:
                group.start_soon(poll)
                await full.wait()
                await anyio.sleep(0)  # let other ready tasks try to enter
                assert world.acceptor.running == 8
                assert world.acceptor.most == 8
                assert not world.acceptor.received
                release.set()
        accepted = {question.owner_user_id for question in world.acceptor.received}
        assert set(students) <= accepted and reports[0].accepted == 62
        assert world.acceptor.most == 8
        assert len(_placeholders(world.fake)) == 62

    anyio.run(run_burst)


def test_one_students_messages_stay_in_their_order_while_students_run_at_once() -> None:
    world = _world(concurrency=8)
    world.acceptor = ConcurrentAcceptor()
    students = _many_students(world.fake, 10, per_student=3)
    _run(world.poller().poll_once)
    for index, student in enumerate(students):
        order = [question.message_id for question in world.acceptor.received if question.owner_user_id == student]
        assert order == [f"burst-q{index:03d}-{turn}" for turn in range(3)]
    assert world.acceptor.most > 1


def test_one_unavailable_acceptance_in_a_burst_is_raised_as_itself_and_the_cursor_stays() -> None:
    world = _world(concurrency=8)
    _many_students(world.fake, 20)
    world.acceptor.outcomes = [InboxAcceptance("retry", reason="job_queue_full", retry_after_seconds=4)]
    with pytest.raises(InboxUnavailable) as raised:
        _run(world.poller().poll_once)
    assert raised.value.retry_after_seconds == 4
    assert world.store.cursor == InboxCursor(NOW - timedelta(seconds=3600))


def test_the_inbox_concurrency_is_a_bounded_setting() -> None:
    assert RavenInboxSettings().concurrency == 8
    assert RavenInboxSettings.from_environment({"RAVEN_INBOX_CONCURRENCY": "4"}).concurrency == 4
    for value in ("0", "65", "x"):
        with pytest.raises(Exception, match="RAVEN_INBOX_CONCURRENCY"):
            RavenInboxSettings.from_environment({"RAVEN_INBOX_CONCURRENCY": value})


def _overflow_channel(world, total=45):
    template = dict(world.fake.documents["Raven Message"]["q1"])
    world.fake.documents["Raven Message"].clear()
    for index in range(total):
        stamp = f"2026-10-29 09:01:{index:02}.000000"
        world.fake.put("Raven Message", {**template, "name": f"backlog-{index:03}", "creation": stamp,
                                        "modified": stamp, "content": f"Question {index}", "text": f"Question {index}"})


def test_channel_overflow_resumes_after_restart_without_advancing_over_unread_history():
    world = _world(page_size=2)
    _overflow_channel(world)
    _run(world.poller(owner="same-owner").poll_once)
    assert world.store.cursor == InboxCursor(NOW - timedelta(seconds=3600)), "unread history pins the global cursor"
    # New poller objects deliberately lose every process-local cache.
    for _ in range(4):
        _run(world.poller(owner="same-owner").poll_once)
    assert {q.message_id for q in world.acceptor.received} == {f"backlog-{i:03}" for i in range(45)}


def test_reconciler_overflow_resumes_its_original_window_after_restart():
    world = _world(page_size=2)
    _overflow_channel(world)
    _run(world.poller().rescan, since=NOW - timedelta(hours=1))
    for _ in range(4):
        _run(world.poller().rescan, since=NOW - timedelta(minutes=8))
    assert {q.message_id for q in world.acceptor.received} == {f"backlog-{i:03}" for i in range(45)}


def test_resumed_scan_never_skips_new_arrivals_when_an_old_message_was_edited():
    world = _world(page_size=2)
    _overflow_channel(world)
    _run(world.poller(owner="stable-owner").poll_once)
    template = dict(world.fake.documents["Raven Message"]["backlog-000"])
    world.fake.put("Raven Message", {**template, "name": "arrived-during-scan",
                                    "creation": "2026-10-29 09:11:00.000000",
                                    "modified": "2026-10-29 09:11:00.000000"})
    world.fake.documents["Raven Message"]["backlog-004"].update(
        modified="2026-10-29 09:12:00.000000", is_edited=1,
    )
    later = lambda: NOW + timedelta(minutes=3)
    _run(world.poller(owner="stable-owner", clock=later).poll_once)
    assert world.store.cursor.modified <= NOW, "the initial scan ceiling fences newer unseen arrivals"
    for _ in range(3):
        _run(world.poller(owner="stable-owner", clock=later).poll_once)
    assert "arrived-during-scan" in {q.message_id for q in world.acceptor.received}


def test_dispatcher_finishing_between_wait_check_and_notice_keeps_final_answer():
    from scr.integrations.frappe_rest.delivery import PublishedReply
    world = _world()
    poller = world.poller()
    _run(poller.poll_once)
    jobs = MemoryJobs([], waiting=[_cold("q1", "key-q1-0")])
    def stale_wait_check(*, job_id):
        reply = _reply(world, "q1")
        poller.publisher._publish_final(reply=PublishedReply(reply["name"], CHANNEL), text_html="<p>final answer</p>")
        return True  # the check was true just before the dispatcher completed
    jobs.is_waiting_for_model = stale_wait_check
    reconciler = RavenInboxReconciler(poller=poller, jobs=jobs, client=world.fake.client(), settings=world.settings)
    assert _run(reconciler.announce_model_waits).notices == 0
    assert _reply(world, "q1")["text"] == "<p>final answer</p>"
