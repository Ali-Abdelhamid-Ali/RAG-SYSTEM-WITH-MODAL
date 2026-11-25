"""The mobile use case over in-memory ports: idempotency, waiting, rate limit, paging (WS3)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import anyio
import pytest

from scr.DB.schemas.native_library import cited_source_lines, strip_cited_sources_block
from scr.integrations.assistant_mobile.composition import BearerTokenIdentity, MobileQuestionSources, mobile_bearer_verifier
from scr.integrations.assistant_mobile.service import AssistantMobileService, MobileRefusal, MobileUnavailable
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.assistant_mobile.store import TurnCitationRow, TurnExists, TurnJob, TurnRecord
from scr.integrations.raven_job_contract import deterministic_job_id
from scr.shared.mobile_channel import mobile_channel_id, mobile_message_id

SITE = "college.test"
USER = "student@example.invalid"
OTHER = "other@example.invalid"
COURSE = "eye-anatomy"
START = datetime(2026, 10, 29, 11, 0, 0, tzinfo=UTC)
ANSWER = "The cornea is avascular. [S1]\n\n📚 المصادر:\n[S1] Cornea notes"


class Store:
    """``MobileTurnStore``'s interface over dicts."""

    def __init__(self) -> None:
        self.raven_questions = []
        self.turns: dict[tuple[str, UUID], TurnRecord] = {}
        self.jobs: dict[UUID, TurnJob] = {}
        self.cited: dict[UUID, list[TurnCitationRow]] = {}
        self.race: TurnRecord | None = None

    def find(self, *, owner_user_id, request_id):
        return self.turns.get((owner_user_id, request_id))

    def insert(self, record):
        if self.race is not None:
            self.turns[(record.owner_user_id, record.request_id)] = self.race
            self.race = None
            raise TurnExists("raced")
        key = (record.owner_user_id, record.request_id)
        if key in self.turns:
            raise TurnExists("taken")
        self.turns[key] = record

    def delete_unaccepted(self, record):
        if record.job_id in self.jobs:
            return False
        return self.turns.pop((record.owner_user_id, record.request_id), None) is not None

    #: R5: questions the same student asked in Raven (the real count reads both channels' jobs).
    raven_questions: list[datetime] = []

    def count_since(self, *, owner_user_id, since):
        mobile = sum(1 for (owner, _), turn in self.turns.items() if owner == owner_user_id and turn.created_at >= since)
        return mobile + sum(1 for asked in self.raven_questions if asked >= since)

    def conversations(self, *, owner_user_id, course):
        from scr.integrations.assistant_mobile.store import ConversationRow

        groups: dict[str, list[TurnRecord]] = {}
        for (owner, _), turn in sorted(self.turns.items(), key=lambda item: item[1].created_at):
            if owner == owner_user_id and turn.course == course:
                groups.setdefault(turn.channel_id, []).append(turn)
        rows = [ConversationRow(
            channel_id=channel, conversation_id=next((t.conversation_id for t in turns if t.conversation_id), None),
            last_activity_at=turns[-1].created_at, turn_count=len(turns),
            first_question=getattr(self.jobs.get(turns[0].job_id), "question", None),
        ) for channel, turns in groups.items()]
        return sorted(rows, key=lambda row: (row.last_activity_at, row.channel_id), reverse=True)

    def conversation_anchor(self, *, owner_user_id, course, channel_id):
        return next((row for row in self.conversations(owner_user_id=owner_user_id, course=course)
                     if row.channel_id == channel_id), None)

    def conversation_page(self, *, owner_user_id, course, limit, before=None):
        rows = self.conversations(owner_user_id=owner_user_id, course=course)
        if before is not None:
            rows = [row for row in rows if (row.last_activity_at, row.channel_id) <
                    (before.last_activity_at, before.channel_id)]
        return rows[:limit]

    def page(self, *, owner_user_id, limit, before=None, course=None, channel_id=None, general=False):
        mine = sorted((turn for (owner, _), turn in self.turns.items()
                       if owner == owner_user_id and course in (None, turn.course)
                       and (not general or turn.course is None)
                       and channel_id in (None, turn.channel_id)),
                      key=lambda turn: (turn.created_at, turn.job_id), reverse=True)
        if before is not None:
            mine = [turn for turn in mine if (turn.created_at, turn.job_id) < (before.created_at, before.job_id)]
        return mine[:limit]

    def jobs_for_turns(self, records):
        return {record.job_id: self.jobs[record.job_id] for record in records if record.job_id in self.jobs}

    def citations_for_jobs(self, jobs):
        return {job: self.citations(job) for job in jobs}

    def job(self, record):
        return self.jobs.get(record.job_id)

    def citations(self, job):
        return self.cited.get(UUID(job.question_message_id.split(":", 1)[1]), [])


@dataclass
class Acceptor:
    store: Store
    finish: str | None = "delivered"  # the state the "dispatcher" leaves the job in, None = still pending
    outcome: str = "model"
    failure_kind: str | None = None
    error: Exception | None = None
    accepted: list[Any] = field(default_factory=list)

    async def accept(self, source, *, library_selection, question_quota=None):
        if self.error is not None:
            raise self.error
        if question_quota is not None:
            from scr.DB.crud import StudentQuestionQuotaExceeded
            recent = sum(1 for turn in self.store.turns.values()
                         if turn.owner_user_id == source.owner_user_id and turn.job_id in self.store.jobs
                         and turn.created_at >= question_quota.since)
            recent += sum(1 for asked in self.store.raven_questions if asked >= question_quota.since)
            if recent >= question_quota.limit:
                raise StudentQuestionQuotaExceeded("student question limit reached")
        self.accepted.append((source, library_selection))
        job_id = deterministic_job_id(source.site, source.conversation_channel_id, source.message_id, 0)
        delivered = self.finish == "delivered"
        self.store.jobs[job_id] = TurnJob(
            state=self.finish or "pending", answer_content=ANSWER if delivered else None,
            outcome=self.outcome if delivered else None, failure_kind=self.failure_kind,
            owner_user_id=source.owner_user_id, site=source.site, channel_id=source.conversation_channel_id,
            question_message_id=source.message_id, source_revision=0, question_digest=source.question_digest,
            question=source.content,
        )
        request_id = UUID(source.message_id.split(":", 1)[1])
        self.store.cited[request_id] = [TurnCitationRow(rank=1, title="Cornea notes", course=COURSE, lesson="cornea")]
        return job_id


class Enrollments:
    def __init__(self, courses=(COURSE,), error: Exception | None = None) -> None:
        self.courses, self.error, self.calls = set(courses), error, 0

    def is_enrolled(self, *, owner_user_id, course):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return course in self.courses


class Selections:
    def __init__(self, result: Any = "selection", error: Exception | None = None) -> None:
        self.result, self.error, self.calls = result, error, []

    def for_images(self, *, images):
        # Student-modes plan 2026-11-09: an image question searches nothing.
        self.images = images
        return ("images-only", images)

    async def resolve(self, *, owner_user_id, course, lesson, images=(), lessons=(), files=()):
        self.calls.append((owner_user_id, course, lesson))
        self.images = images
        self.selected = (lessons, files)
        if self.error is not None:
            raise self.error
        return self.result


class Clock:
    def __init__(self) -> None:
        self.now = START
        self.mono = 0.0

    def wall(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono


def _token_identity(logged_user) -> BearerTokenIdentity:
    """The real check over a fake Frappe: a valid introspection, then ``logged_user``."""

    import time as _time

    from scr.integrations.frappe_rest.oauth import TokenIntrospection

    class Authority:
        def introspect_token(self, token):
            return TokenIntrospection(active=True, client_id="eye_college_mobile", exp=int(_time.time()) + 3600)

        def get_logged_user(self, token):
            return logged_user(token)

    return BearerTokenIdentity(mobile_bearer_verifier(Authority(), AssistantMobileSettings(token_cache_seconds=0)))


def _source(*, owner_user_id, channel_id, message_id, question, asked_at):
    from types import SimpleNamespace
    from scr.integrations.raven_job_contract import canonical_question_digest

    return SimpleNamespace(owner_user_id=owner_user_id, site=SITE, conversation_channel_id=channel_id,
                           message_id=message_id, content=question, question_digest=canonical_question_digest(question))


def _service(store=None, acceptor=None, enrollments=None, *, wait=0.0, **settings):
    store = store or Store()
    clock = Clock()
    service = AssistantMobileService(
        settings=AssistantMobileSettings(enabled=True, sync_wait_seconds=wait, poll_interval_seconds=0.05, **settings),
        verifier=_token_identity(lambda token: USER),
        enrollments=enrollments or Enrollments(),
        store=store,
        acceptor=acceptor if acceptor is not None else Acceptor(store),
        source_factory=_source,
        citation_reader=store,
        answer_text=strip_cited_sources_block,
        cited_lines=cited_source_lines,
        selection_factory=lambda request: Selections(),
        site=SITE,
        clock=clock.wall,
        monotonic=clock.monotonic,
    )
    return service, store, clock


def _body(request_id: UUID | None = None, **overrides) -> bytes:
    return json.dumps({"course": COURSE, "question": "What is the cornea?", "lesson": None, "mode": "answer",
                       "request_id": str(request_id or uuid4()), **overrides}).encode()


def _ask(service, body, selections=None, owner=USER):
    return anyio.run(lambda: service.ask(owner, body, selections=selections or Selections()))


def _data(response):
    return response["message"]["data"]


def test_an_answered_question_returns_the_stored_answer_and_cited_sources() -> None:
    service, store, _ = _service()
    request_id = uuid4()
    data = _data(_ask(service, _body(request_id)))
    assert data["status"] == "answered"
    assert data["answer"] == "The cornea is avascular. [S1]", "the server's sources block is left to citations[]"
    assert data["citations"] == [{"type": "published_course_lesson", "file_id": None, "number": None, "course": COURSE,
                                  "lesson": "cornea", "title": "Cornea notes", "page": None,
                                  "chapter_number": None, "lesson_number": None, "excerpt": None}]
    channel = mobile_channel_id(SITE, USER, COURSE)
    assert data["turn_id"] == str(deterministic_job_id(SITE, channel, mobile_message_id(request_id), 0))
    assert data["request_id"] == str(request_id) and data["created_at"] == "2026-10-29T11:00:00+00:00"


def test_citations_follow_the_numbers_the_answer_text_carries() -> None:
    """2026-11-03: ``citations[n - 1]`` is ``{{n}}`` -- first-citation order, one number per book+page."""
    answer = ("Light enters {{1}} and is focused {{2}}; again {{1}}.\n\nالمصادر:\n"
              "• {{1}}Anatomy and Physiology 2e — ص 44\n• {{2}}World report on vision — ص 3–4")
    service, store, _ = _service()
    original = service.acceptor.accept

    async def accept(source, *, library_selection, question_quota=None):
        job_id = await original(source, library_selection=library_selection)
        store.jobs[job_id] = replace(store.jobs[job_id], answer_content=answer)
        # The reader returns label order (S1 = the WHO report), not the text's numbers.
        store.cited[UUID(source.message_id.split(":", 1)[1])] = [
            TurnCitationRow(rank=1, title="World report on vision", course=COURSE, lesson="who"),
            TurnCitationRow(rank=2, title="Anatomy and Physiology 2e", course=COURSE, lesson="anatomy"),
        ]
        return job_id

    service.acceptor.accept = accept
    citations = _data(_ask(service, _body()))["citations"]
    assert [(c["number"], c["title"], c["page"], c["lesson"]) for c in citations] == [
        (1, "Anatomy and Physiology 2e", "ص 44", "anatomy"),
        (2, "World report on vision", "ص 3–4", "who"),
    ]


def test_one_book_cited_on_two_slides_gives_two_citations_with_their_own_slide() -> None:
    """Plan 2026-11-19 (4.6): exact pages can give one source two numbers; each keeps its page."""
    answer = ("Ethylene oxide runs 3-4 hr {{1}}; glutaraldehyde kills in 10 min {{2}}.\n\nالمصادر:\n"
              "• {{1}}(8) Sterilization and disinfection — شريحة 30\n"
              "• {{2}}(8) Sterilization and disinfection — شريحة 27")
    service, store, _ = _service()
    original = service.acceptor.accept

    async def accept(source, *, library_selection, question_quota=None):
        job_id = await original(source, library_selection=library_selection)
        store.jobs[job_id] = replace(store.jobs[job_id], answer_content=answer)
        store.cited[UUID(source.message_id.split(":", 1)[1])] = [
            TurnCitationRow(rank=1, title="(8) Sterilization and disinfection", course=COURSE, lesson="steril"),
        ]
        return job_id

    service.acceptor.accept = accept
    citations = _data(_ask(service, _body()))["citations"]
    assert [(c["number"], c["page"], c["lesson"]) for c in citations] == [
        (1, "شريحة 30", "steril"), (2, "شريحة 27", "steril"),
    ]


def test_the_answer_and_titles_leave_through_the_presentation_step_and_the_store_stays_unmarked() -> None:
    """Plan P3: bidi isolation runs on the way out, never on the stored answer."""
    from scr.shared.bidi import LRI, RLM, isolate_ltr_runs

    arabic = "القلب يضخ الدم {{1}} عبر Aorta.\n\n📚 المصادر:\n• {{1}}تشريح Gray — ص 44"
    service, store, _ = _service()
    service.present_text = isolate_ltr_runs
    acceptor = service.acceptor
    original = acceptor.accept

    async def accept(source, *, library_selection, question_quota=None):
        job_id = await original(source, library_selection=library_selection)
        store.jobs[job_id] = replace(store.jobs[job_id], answer_content=arabic)
        store.cited[UUID(source.message_id.split(":", 1)[1])] = [
            TurnCitationRow(rank=1, title="تشريح Gray", course=COURSE, lesson="cornea")]
        return job_id

    acceptor.accept = accept
    data = _data(_ask(service, _body()))
    assert data["answer"] == isolate_ltr_runs(strip_cited_sources_block(arabic))
    assert data["answer"].startswith(RLM) and LRI + "Aorta" in data["answer"]
    assert data["citations"][0]["title"] == isolate_ltr_runs("تشريح Gray")
    [job] = store.jobs.values()
    assert job.answer_content == arabic, "the stored answer carries no mark"


def test_the_same_request_id_returns_the_same_turn_without_a_second_question() -> None:
    service, store, _ = _service()
    acceptor = service.acceptor
    request_id = uuid4()
    first = _data(_ask(service, _body(request_id)))
    second = _data(_ask(service, _body(request_id)))
    assert first == second
    assert len(acceptor.accepted) == 1


def test_a_concurrent_duplicate_replays_the_winner() -> None:
    service, store, _ = _service()
    request_id = uuid4()
    _ask(service, _body(request_id))
    winner = store.turns[(USER, request_id)]
    store.turns.clear()
    store.race = winner
    assert _data(_ask(service, _body(request_id)))["turn_id"] == str(winner.job_id)
    assert len(service.acceptor.accepted) == 1


@pytest.mark.parametrize("change", [{"question": "Another question"}, {"course": "eye-physiology"},
                                    {"lesson": "cornea"}, {"mode": "sources"}])
def test_a_request_id_replayed_with_another_request_is_417(change) -> None:
    service, _, _ = _service(enrollments=Enrollments(courses=(COURSE, "eye-physiology")))
    request_id = uuid4()
    _ask(service, _body(request_id))
    with pytest.raises(MobileRefusal) as refused:
        _ask(service, _body(request_id, **change))
    assert refused.value.status_code == 417


def test_the_job_id_is_bound_to_the_student() -> None:
    service, store, _ = _service()
    request_id = uuid4()
    mine = _data(_ask(service, _body(request_id)))["turn_id"]
    theirs = _data(_ask(service, _body(request_id), owner=OTHER))["turn_id"]
    assert mine != theirs


def test_an_unfinished_answer_is_request_in_progress_and_the_turn_reads_it_later() -> None:
    service, store, _ = _service()
    service.acceptor.finish = None
    request_id = uuid4()
    pending = _data(_ask(service, _body(request_id)))
    assert pending["status"] == "request_in_progress" and pending["request_id"] == str(request_id)
    assert pending["answer"] is None and pending["citations"] == []
    job_id = UUID(pending["turn_id"])
    store.jobs[job_id] = replace(store.jobs[job_id], state="delivered", answer_content=ANSWER, outcome="model")
    later = _data(anyio.run(service.turn, USER, str(request_id)))
    assert later["status"] == "answered" and later["citations"][0]["title"] == "Cornea notes"


def test_ask_waits_without_a_thread_until_the_answer_or_the_deadline() -> None:
    service, store, clock = _service(wait=1.0)
    service.acceptor.finish = None
    sleeps: list[float] = []

    async def scenario():
        real_sleep = anyio.sleep

        async def sleep(seconds):
            sleeps.append(seconds)
            clock.mono += seconds
            if len(sleeps) == 3:
                job_id = next(iter(store.jobs))
                store.jobs[job_id] = replace(store.jobs[job_id], state="delivered", answer_content=ANSWER, outcome="model")
            await real_sleep(0)

        import scr.integrations.assistant_mobile.service as module
        original = module.anyio.sleep
        module.anyio.sleep = sleep
        try:
            return await service.ask(USER, _body(), selections=Selections())
        finally:
            module.anyio.sleep = original

    assert _data(anyio.run(scenario))["status"] == "answered"
    # Capacity review 2026-11-09 (B10): each gap doubles (ASSISTANT_SYNC_POLL_BACKOFF).
    assert sleeps == pytest.approx([0.05, 0.1, 0.2])


def test_the_wait_ends_at_the_deadline_with_request_in_progress() -> None:
    service, store, clock = _service(wait=0.12)
    service.acceptor.finish = None

    async def scenario():
        import scr.integrations.assistant_mobile.service as module

        async def sleep(seconds):
            clock.mono += seconds

        original = module.anyio.sleep
        module.anyio.sleep = sleep
        try:
            return await service.ask(USER, _body(), selections=Selections())
        finally:
            module.anyio.sleep = original

    assert _data(anyio.run(scenario))["status"] == "request_in_progress"
    assert clock.mono == pytest.approx(0.12)


@pytest.mark.parametrize(("finish", "outcome", "failure_kind", "status", "has_answer"), [
    ("delivered", "outside_sources", None, "no_sources", True),
    ("failed", "model", "invalid_model_answer", "provider_invalid", False),
    ("failed", "model", "library_context_unavailable", "search_incomplete", False),
    ("failed", "model", "gateway_admission_rejected", "provider_unavailable", False),
])
def test_terminal_jobs_map_through_the_one_table(finish, outcome, failure_kind, status, has_answer) -> None:
    store = Store()
    service, _, _ = _service(store, Acceptor(store, finish=finish, outcome=outcome, failure_kind=failure_kind))
    data = _data(_ask(service, _body()))
    assert data["status"] == status
    assert (data["answer"] is not None) is has_answer


def test_sources_mode_returns_citations_without_the_answer() -> None:
    service, _, _ = _service()
    data = _data(_ask(service, _body(mode="sources")))
    assert data["status"] == "answered" and data["answer"] is None and len(data["citations"]) == 1


def test_a_course_the_student_is_not_enrolled_in_is_403_and_accepts_nothing() -> None:
    service, store, _ = _service(enrollments=Enrollments(courses=()))
    with pytest.raises(MobileRefusal) as refused:
        _ask(service, _body())
    assert refused.value.status_code == 403
    assert store.turns == {} and service.acceptor.accepted == []


def test_an_enrolment_outage_is_503() -> None:
    service, store, _ = _service(enrollments=Enrollments(error=MobileUnavailable("down")))
    with pytest.raises(MobileUnavailable):
        _ask(service, _body())
    assert store.turns == {}


def test_a_course_with_nothing_indexed_is_no_sources_without_a_turn() -> None:
    service, store, _ = _service()
    # The whole course is chosen explicitly (no ``material`` is the model alone, 2026-11-09).
    data = _data(_ask(service, _body(material="course"), Selections(result=None)))
    assert data["status"] == "no_sources" and data["turn_id"] is None and data["created_at"] is None
    assert store.turns == {} and service.acceptor.accepted == []


def test_a_lesson_is_passed_to_the_selection() -> None:
    service, _, _ = _service()
    selections = Selections()
    _ask(service, _body(lesson="cornea"), selections)
    assert selections.calls == [(USER, COURSE, "cornea")]


def test_a_chat_command_is_invalid_request_and_never_a_job() -> None:
    service, store, _ = _service()
    data = _data(_ask(service, _body(question="/مواد")))
    assert data["status"] == "invalid_request" and store.turns == {}


def test_the_rate_limit_counts_new_turns_in_the_window() -> None:
    service, store, clock = _service(rate_limit_per_window=2, rate_window_seconds=600)
    _ask(service, _body())
    _ask(service, _body())
    with pytest.raises(MobileRefusal) as refused:
        _ask(service, _body())
    assert refused.value.status_code == 429
    clock.now += timedelta(seconds=601)
    assert _data(_ask(service, _body()))["status"] == "answered"


def test_the_rate_limit_counts_the_students_raven_questions_too() -> None:
    """R5: one limit across both channels -- questions asked in Raven fill the mobile window."""

    service, store, clock = _service(rate_limit_per_window=3, rate_window_seconds=300)
    store.raven_questions = [clock.now - timedelta(seconds=60), clock.now - timedelta(seconds=30)]
    _ask(service, _body())
    with pytest.raises(MobileRefusal) as refused:
        _ask(service, _body())
    assert refused.value.status_code == 429
    clock.now += timedelta(seconds=271)  # the first Raven question leaves the window
    assert _data(_ask(service, _body()))["status"] == "answered"


def test_the_rate_limit_settings_are_the_shared_ones() -> None:
    settings = AssistantMobileSettings.from_environment({"RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW": "4",
                                                         "RAVEN_STUDENT_RATE_WINDOW_SECONDS": "120"})
    assert (settings.rate_limit_per_window, settings.rate_window_seconds) == (4, 120)
    assert (AssistantMobileSettings.from_environment({}).rate_limit_per_window,
            AssistantMobileSettings.from_environment({}).rate_window_seconds) == (10, 300)


def test_a_waiting_answer_says_the_model_is_waking_while_it_waits() -> None:
    """B3: ``request_in_progress`` with ``failure_kind=model_cold_start`` carries the waking message."""
    from scr.integrations.assistant_mobile.contract import MODEL_WAKING_MESSAGE, STATUS_MESSAGES

    store = Store()
    service, _, _ = _service(store, Acceptor(store, finish=None, failure_kind="model_cold_start"))
    data = _data(_ask(service, _body()))
    assert (data["status"], data["message"]) == ("request_in_progress", MODEL_WAKING_MESSAGE)
    assert MODEL_WAKING_MESSAGE == "النموذج يستيقظ الآن، وقد يستغرق ذلك حتى 5 دقائق…"
    store2 = Store()
    service, _, _ = _service(store2, Acceptor(store2, finish=None, failure_kind="model_capacity"))
    assert _data(_ask(service, _body()))["message"] == STATUS_MESSAGES["request_in_progress"]
    store3 = Store()
    service, _, _ = _service(store3, Acceptor(store3, finish="failed", failure_kind="model_cold_start"))
    data = _data(_ask(service, _body()))
    assert data["status"] == "provider_unavailable" and data["message"] == STATUS_MESSAGES["provider_unavailable"]


# -- M1: GET /v1/assistant/conversations ------------------------------------------


def _conversations(service, owner=USER, **query):
    return _data(anyio.run(lambda: service.conversations(owner, **{"course": COURSE, "limit": None, "before": None,
                                                                  **query})))


def test_conversations_list_the_default_and_each_new_one_newest_activity_first() -> None:
    service, store, clock = _service()
    first, second = str(uuid4()), str(uuid4())
    _ask(service, _body(question="Default question"))
    clock.now += timedelta(minutes=1)
    _ask(service, _body(question="First side question", conversation_id=first))
    clock.now += timedelta(minutes=1)
    _ask(service, _body(question="Second side question", conversation_id=second))
    clock.now += timedelta(minutes=1)
    _ask(service, _body(question="Back to the first", conversation_id=first))
    assert {turn.conversation_id for turn in store.turns.values()} == {None, first, second}
    data = _conversations(service)
    assert [(item["conversation_id"], item["first_question"], item["turn_count"]) for item in data["conversations"]] == [
        (first, "First side question", 2), (second, "Second side question", 1), (None, "Default question", 1),
    ]
    assert data["conversations"][0]["last_activity_at"] == "2026-10-29T11:03:00+00:00"
    assert (data["course"], data["limit"], data["before"], data["next_before"]) == (COURSE, 20, None, None)
    assert _conversations(service, owner=OTHER)["conversations"] == []


def test_conversations_page_with_before_and_next_before() -> None:
    service, _, clock = _service()
    ids = []
    _ask(service, _body())
    for _ in range(3):
        clock.now += timedelta(minutes=1)
        ids.append(str(uuid4()))
        _ask(service, _body(conversation_id=ids[-1]))
    page = _conversations(service, limit="2")
    assert [item["conversation_id"] for item in page["conversations"]] == [ids[2], ids[1]]
    assert page["next_before"] == ids[1]
    rest = _conversations(service, limit="2", before=page["next_before"])
    assert [item["conversation_id"] for item in rest["conversations"]] == [ids[0], None]
    assert rest["next_before"] is None
    tail = _conversations(service, limit="1", before=ids[0])
    assert [item["conversation_id"] for item in tail["conversations"]] == [None] and tail["next_before"] is None
    assert _conversations(service, before="default")["conversations"] == []


@pytest.mark.parametrize(("query", "message"), [
    ({"course": "x" * 141}, "course is invalid."),
    ({"limit": "0"}, "limit must be between 1 and 50."),
    ({"limit": "51"}, "limit must be between 1 and 50."),
    ({"limit": "x"}, "limit must be between 1 and 50."),
    ({"before": "not-a-uuid"}, "Invalid conversation_id."),
    ({"before": str(uuid4())}, "before is not one of your conversations."),
])
def test_a_bad_conversation_query_is_417(query, message) -> None:
    service, _, _ = _service()
    _ask(service, _body())
    with pytest.raises(MobileRefusal) as refused:
        _conversations(service, **query)
    assert (refused.value.status_code, refused.value.message) == (417, message)


def test_a_replay_is_never_rate_limited() -> None:
    service, _, _ = _service(rate_limit_per_window=1)
    request_id = uuid4()
    _ask(service, _body(request_id))
    assert _data(_ask(service, _body(request_id)))["status"] == "answered"


def test_a_full_queue_releases_the_request_id_for_a_retry() -> None:
    store = Store()
    acceptor = Acceptor(store, error=MobileUnavailable("queue full"))
    service, _, _ = _service(store, acceptor)
    request_id = uuid4()
    with pytest.raises(MobileUnavailable):
        _ask(service, _body(request_id))
    assert store.turns == {}
    acceptor.error = None
    assert _data(_ask(service, _body(request_id)))["status"] == "answered"


def test_a_turn_whose_job_was_never_written_is_accepted_on_replay() -> None:
    service, store, _ = _service()
    request_id = uuid4()
    _ask(service, _body(request_id))
    store.jobs.clear()
    assert _data(_ask(service, _body(request_id)))["status"] == "answered"
    assert len(service.acceptor.accepted) == 2


@pytest.mark.parametrize("body", [b"", b"{", b"[]", json.dumps({"course": COURSE}).encode()])
def test_an_invalid_body_is_417(body) -> None:
    service, _, _ = _service()
    with pytest.raises(MobileRefusal) as refused:
        _ask(service, body)
    assert refused.value.status_code == 417


def test_a_turn_of_another_student_or_an_unknown_id_is_404() -> None:
    service, _, _ = _service()
    request_id = uuid4()
    _ask(service, _body(request_id))
    for owner, value in ((OTHER, str(request_id)), (USER, str(uuid4())), (USER, "not-a-uuid")):
        with pytest.raises(MobileRefusal) as refused:
            anyio.run(service.turn, owner, value)
        assert refused.value.status_code == 404


def test_turns_are_paged_newest_first_with_a_before_cursor() -> None:
    service, _, clock = _service()
    ids = []
    for _ in range(5):
        ids.append(uuid4())
        _ask(service, _body(ids[-1]))
        clock.now += timedelta(seconds=1)

    def page(limit=None, before=None):
        return _data(anyio.run(lambda: service.turns(USER, limit=limit, before=before)))

    first = page(limit="2")
    assert [turn["request_id"] for turn in first["turns"]] == [str(ids[4]), str(ids[3])]
    assert first["limit"] == 2 and first["before"] is None and first["next_before"] == str(ids[3])
    second = page(limit="2", before=first["next_before"])
    assert [turn["request_id"] for turn in second["turns"]] == [str(ids[2]), str(ids[1])]
    last = page(limit="2", before=second["next_before"])
    assert [turn["request_id"] for turn in last["turns"]] == [str(ids[0])] and last["next_before"] is None
    assert len(page()["turns"]) == 5
    assert _data(anyio.run(lambda: service.turns(OTHER, limit=None, before=None)))["turns"] == []


@pytest.mark.parametrize(("limit", "before"), [("0", None), ("51", None), ("ten", None), (None, "not-a-uuid"),
                                               (None, str(uuid4()))])
def test_a_bad_page_request_is_417(limit, before) -> None:
    service, _, _ = _service()
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: service.turns(USER, limit=limit, before=before))
    assert refused.value.status_code == 417


def test_a_refused_token_is_401_and_an_outage_503() -> None:
    from scr.integrations.frappe_rest.errors import FrappeAuthError, FrappeUnavailable

    service, _, _ = _service()
    for error, expected in ((FrappeAuthError("no", status=401), MobileRefusal), (FrappeUnavailable("down"), MobileUnavailable)):
        def refuse(token, error=error):
            raise error
        service.verifier = _token_identity(refuse)
        with pytest.raises(expected):
            anyio.run(lambda: service.identify("token", client_ip="203.0.113.1"))


def test_identify_returns_the_principal_of_the_token() -> None:
    service, _, _ = _service()
    principal = anyio.run(lambda: service.identify("token", client_ip="203.0.113.1"))
    assert (principal.sub, principal.channel, principal.client_id) == (USER, "mobile", "eye_college_mobile")


def test_a_source_the_adapter_refuses_releases_the_turn_and_is_417() -> None:
    from scr.integrations.raven_native_source import RavenNativeSourceDenied

    service, store, _ = _service()

    def refuse(**_kwargs):
        raise RavenNativeSourceDenied("invalid native message content")

    service.source_factory = MobileQuestionSources(refuse)
    with pytest.raises(MobileRefusal) as refused:
        _ask(service, _body())
    assert refused.value.status_code == 417 and store.turns == {}


def test_turns_can_be_filtered_to_one_course() -> None:
    service, _, clock = _service()
    first, second = uuid4(), uuid4()
    _ask(service, _body(first))
    clock.now += timedelta(seconds=1)
    _ask(service, _body(second))
    service.store.turns[(USER, second)] = replace(service.store.turns[(USER, second)], course="OTHER-COURSE")

    def page(**arguments):
        return _data(anyio.run(lambda: service.turns(USER, limit=None, before=None, **arguments)))

    only = page(course="OTHER-COURSE")
    assert [turn["request_id"] for turn in only["turns"]] == [str(second)] and only["course"] == "OTHER-COURSE"
    assert len(page()["turns"]) == 2 and page()["course"] is None
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: service.turns(USER, limit=None, before=str(first), course="OTHER-COURSE"))
    assert refused.value.status_code == 417, "a cursor from another course is refused"
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: service.turns(USER, limit=None, before=None, course="x" * 141))
    assert refused.value.status_code == 417


@pytest.mark.parametrize("grounded", [True, False])
def test_status_reports_the_grounded_setting(grounded) -> None:
    service, _, _ = _service()
    service.settings = replace(service.settings, grounded_enabled=grounded)
    assert _data(service.status()) == {"assistant_grounded": grounded}


# -- a question with an image (2026-11-03) -------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class _Stager:
    def __init__(self, error: Exception | None = None) -> None:
        self.error, self.staged, self.forgotten = error, [], []

    def stage(self, *, channel_id, message_id, content, index=0):
        if self.error is not None:
            raise self.error
        self.staged.append((channel_id, message_id, content))
        return f"ref:{message_id}:{index}"

    def forget(self, *, channel_id, message_id):
        self.forgotten.append((channel_id, message_id))


def test_an_image_is_staged_under_the_question_and_joins_its_selection() -> None:
    service, _, _ = _service()
    service.image_stager = stager = _Stager()
    selections = Selections()
    request_id = uuid4()
    data = _data(anyio.run(lambda: service.ask(USER, _body(request_id), selections=selections, images=(PNG,))))
    message = mobile_message_id(request_id)
    assert stager.staged == [(mobile_channel_id(SITE, USER, COURSE), message, PNG)]
    assert selections.images == (f"ref:{message}:0",) and data["status"] == "answered"
    assert stager.forgotten == []


def test_an_image_whose_question_is_not_accepted_remains_for_safe_replay() -> None:
    service, store, _ = _service()
    service.acceptor = Acceptor(store, error=MobileUnavailable("queue full"))
    service.image_stager = stager = _Stager()
    with pytest.raises(MobileUnavailable):
        anyio.run(lambda: service.ask(USER, _body(), selections=Selections(), images=(PNG,)))
    assert len(stager.staged) == 1 and stager.forgotten == []


@pytest.mark.parametrize(("stager", "expected"), [
    (None, MobileUnavailable), (_Stager(ValueError("not an image")), MobileRefusal),
    (_Stager(ConnectionError("redis down")), MobileUnavailable),
])
def test_an_image_that_cannot_be_staged_is_refused_before_any_job(stager, expected) -> None:
    service, store, _ = _service()
    service.image_stager = stager
    with pytest.raises(expected) as refused:
        anyio.run(lambda: service.ask(USER, _body(), selections=Selections(), images=(PNG,)))
    if expected is MobileRefusal:
        assert refused.value.status_code == 417
    assert store.jobs == {}



def test_up_to_the_limit_images_are_staged_in_send_order_and_more_are_refused() -> None:
    service, store, _ = _service()
    service.image_stager = stager = _Stager()
    selections = Selections()
    request_id = uuid4()
    anyio.run(lambda: service.ask(USER, _body(request_id), selections=selections, images=(PNG, b"two", b"three")))
    message = mobile_message_id(request_id)
    assert selections.images == tuple(f"ref:{message}:{index}" for index in range(3))
    assert [content for _, _, content in stager.staged] == [PNG, b"two", b"three"]
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: service.ask(USER, _body(), selections=Selections(), images=(PNG,) * 5))
    assert refused.value.status_code == 417


# -- the chat's selection (2026-11-04): material, lessons, files ------------------


def test_the_model_alone_is_asked_with_no_material_and_no_search() -> None:
    service, store, _ = _service()
    selections = Selections()
    data = _data(_ask(service, _body(material="none"), selections=selections))
    assert data["status"] == "answered"
    assert selections.calls == [], "no library is searched"
    [(_source, library_selection)] = service.acceptor.accepted
    assert library_selection is None, "the dispatcher answers as a plain chat"


def test_images_need_no_material_and_search_nothing() -> None:
    """Student-modes plan 2026-11-09 (owner): an image goes straight to the model."""

    service, store, _ = _service()
    service.image_stager = _Stager()
    selections = Selections()
    data = _data(anyio.run(lambda: service.ask(USER, _body(material="none"), selections=selections, images=(PNG,))))
    assert data["status"] == "answered" and selections.calls == []
    [(_source, library_selection)] = service.acceptor.accepted
    assert library_selection[0] == "images-only"


def test_chosen_lessons_and_own_files_reach_the_resolver_and_nothing_else() -> None:
    service, _store, _ = _service()
    own = uuid4()
    selections = Selections()
    _ask(service, _body(lessons=["lens", "cornea"], lesson="cornea", files=[str(own)]), selections=selections)
    assert selections.selected == (("cornea", "lens"), (own,))


def test_a_replayed_request_id_must_repeat_its_selection() -> None:
    service, _store, _ = _service()
    request_id = uuid4()
    _ask(service, _body(request_id, lessons=["cornea"]))
    _ask(service, _body(request_id, lessons=["cornea"]))  # the same: replayed
    with pytest.raises(MobileRefusal) as refused:
        _ask(service, _body(request_id, lessons=["lens"]))
    assert refused.value.status_code == 417


def test_a_request_without_the_new_fields_keeps_its_old_digest() -> None:
    from scr.integrations.assistant_mobile.contract import AssistantAskRequest
    from scr.integrations.assistant_mobile.service import _turn_digest
    from scr.integrations.raven_job_contract import canonical_question_digest

    request = AssistantAskRequest.model_validate_json(_body(lesson="cornea"))
    assert _turn_digest(request) == canonical_question_digest(request.question)


def test_the_course_menu_is_the_catalogs_lines_in_the_envelope() -> None:
    import anyio

    from scr.integrations.assistant_mobile.courses import MobileCourse

    class Catalog:
        async def courses(self, *, owner_user_id: str):
            assert owner_user_id == "student@example.invalid"
            return (MobileCourse(course="OPH-101", title="طب العيون 1", chapter_count=4),)

    service = replace(_service()[0], course_catalog_factory=lambda request: Catalog())
    body = anyio.run(service.courses, "student@example.invalid", object())
    assert body["message"]["data"] == {"courses": [{"course": "OPH-101", "title": "طب العيون 1", "chapter_count": 4}]}


def test_the_course_menu_without_a_catalog_is_unavailable() -> None:
    import anyio
    import pytest

    from scr.integrations.assistant_mobile.service import MobileUnavailable

    with pytest.raises(MobileUnavailable):
        anyio.run(replace(_service()[0], course_catalog_factory=None).courses, "student@example.invalid", object())


def test_the_lesson_list_is_the_catalogs_chapters_in_the_envelope() -> None:
    import anyio
    import pytest

    from scr.integrations.assistant_mobile.courses import MobileChapter, MobileLesson
    from scr.integrations.assistant_mobile.service import MobileRefusal

    class Catalog:
        async def lessons(self, *, owner_user_id: str, course: str):
            assert (owner_user_id, course) == ("student@example.invalid", "OPH-101")
            return (MobileChapter(chapter="ch-1", title="Cornea", chapter_number=1, lessons=(
                MobileLesson(lesson="l-1", title="Anatomy", lesson_number=1, has_material=True),)),)

    service = replace(_service()[0], course_catalog_factory=lambda request: Catalog())
    body = anyio.run(service.lessons, "student@example.invalid", "OPH-101", object())
    assert body["message"]["data"] == {"course": "OPH-101", "chapters": [{
        "chapter": "ch-1", "title": "Cornea", "chapter_number": 1,
        "lessons": [{"lesson": "l-1", "title": "Anatomy", "lesson_number": 1, "has_material": True}],
    }]}
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(service.lessons, "student@example.invalid", "bad\nname", object())
    assert refused.value.status_code == 417


def test_a_student_file_named_by_its_file_name_in_the_block_is_still_a_student_file() -> None:
    """Production 2026-11-04: the block named ``e2e-note.txt`` while the resource title was ``e2e-note``."""

    from scr.integrations.assistant_mobile.store import TurnCitationRow

    service = _service()[0]
    rows = [TurnCitationRow(rank=1, title="e2e-note", course=COURSE, lesson=None, file_id="f-1",
                            source_name="e2e-note.txt")]
    answer = "The code is X {{1}}.\n\nالمصادر:\n• {{1}}e2e-note.txt"
    [citation] = service._citations(answer, rows, course=COURSE)
    assert citation.payload()["type"] == "student_file" and citation.payload()["file_id"] == "f-1"


def test_a_model_only_question_releases_the_material_binding_first() -> None:
    released: list[dict] = []
    service, store, _clock = _service()
    service = replace(service, release_material=lambda **kwargs: released.append(kwargs))
    _ask(service, _body(material="none", question="Hello?"))
    assert released and released[0]["owner_user_id"] == USER and released[0]["site"] == SITE
    released.clear()
    _ask(service, _body(material="course", question="What is the cornea?"))
    assert released == [], "a question on material keeps its binding"


# -- W6 (2026-11-05): conversations within a course -------------------------------


def test_a_conversation_id_is_its_own_channel_and_omitting_it_keeps_the_old_one() -> None:
    service, store, _ = _service()
    default, first, second = uuid4(), uuid4(), uuid4()
    conversation, other = uuid4(), uuid4()
    _ask(service, _body(default))
    _ask(service, _body(first, conversation_id=str(conversation)))
    _ask(service, _body(second, conversation_id=str(other)))
    channels = {request_id: store.turns[(USER, request_id)].channel_id for request_id in (default, first, second)}
    assert channels[default] == mobile_channel_id(SITE, USER, COURSE), "no conversation_id: the earlier channel"
    assert channels[first] == mobile_channel_id(SITE, USER, COURSE, str(conversation))
    assert len(set(channels.values())) == 3, "each conversation is its own history"
    [accepted_first] = [item for item in service.acceptor.accepted if item[0].conversation_channel_id == channels[first]]
    assert accepted_first is not None


def test_a_replay_in_another_conversation_is_417_and_a_bad_conversation_id_is_refused() -> None:
    service, _, _ = _service()
    request_id, conversation = uuid4(), uuid4()
    _ask(service, _body(request_id, conversation_id=str(conversation)))
    assert _data(_ask(service, _body(request_id, conversation_id=str(conversation))))["status"]
    for change in ({}, {"conversation_id": str(uuid4())}):
        with pytest.raises(MobileRefusal) as refused:
            _ask(service, _body(request_id, **change))
        assert refused.value.status_code == 417
    for bad in ("not-a-uuid", "00000000-0000-1000-8000-000000000000"):
        with pytest.raises(MobileRefusal) as refused:
            _ask(service, _body(uuid4(), conversation_id=bad))
        assert refused.value.status_code == 417


def test_turns_can_be_read_per_conversation() -> None:
    service, _, clock = _service()
    conversation = uuid4()
    default, inside = uuid4(), uuid4()
    _ask(service, _body(default))
    clock.now += timedelta(seconds=1)
    _ask(service, _body(inside, conversation_id=str(conversation)))

    def page(**arguments):
        return _data(anyio.run(lambda: service.turns(USER, limit=None, before=None, **arguments)))

    listed = page(course=COURSE, conversation_id=str(conversation))
    assert [turn["request_id"] for turn in listed["turns"]] == [str(inside)]
    assert listed["conversation_id"] == str(conversation)
    assert len(page(course=COURSE)["turns"]) == 2, "without conversation_id: every turn of the course, as before"
    # 2026-11-10: a conversation_id without a course is a general conversation (it was 417), here empty.
    assert page(conversation_id=str(conversation))["turns"] == []
    for arguments in ({"course": COURSE, "conversation_id": "nope"}, {"course": COURSE, "general": "true"},
                      {"general": "yes"}):
        with pytest.raises(MobileRefusal) as refused:
            anyio.run(lambda arguments=arguments: service.turns(USER, limit=None, before=None, **arguments))
        assert refused.value.status_code == 417
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: service.turns(USER, limit=None, before=str(default), course=COURSE,
                                        conversation_id=str(conversation)))
    assert refused.value.status_code == 417, "a cursor from another conversation is refused"
    # One turn read inside its conversation; read as another conversation's it does not exist.
    assert _data(anyio.run(lambda: service.turn(USER, str(inside), conversation_id=str(conversation))))
    for wrong in (str(uuid4()), "bad"):
        with pytest.raises(MobileRefusal) as refused:
            anyio.run(lambda wrong=wrong: service.turn(USER, str(inside), conversation_id=wrong))
        assert refused.value.status_code == 404


# -- 2026-11-05: every turn carries the student's question ------------------------


def test_ask_turn_and_turns_carry_the_question_as_asked() -> None:
    service, store, _ = _service()
    request_id = uuid4()
    asked = _data(_ask(service, _body(request_id, question="ما وظيفة القرنية؟")))
    assert asked["question"] == "ما وظيفة القرنية؟" and list(asked)[:2] == ["status", "question"]
    assert _data(anyio.run(lambda: service.turn(USER, str(request_id))))["question"] == "ما وظيفة القرنية؟"
    listed = _data(anyio.run(lambda: service.turns(USER, limit=None, before=None)))
    assert [turn["question"] for turn in listed["turns"]] == ["ما وظيفة القرنية؟"]


def test_a_turn_whose_job_is_unavailable_has_a_null_question() -> None:
    service, store, _ = _service()
    request_id = uuid4()
    _ask(service, _body(request_id))
    store.jobs.clear()  # e.g. a turn recorded before its job was written
    assert _data(anyio.run(lambda: service.turn(USER, str(request_id))))["question"] is None


def test_a_refused_or_sourceless_ask_echoes_its_question() -> None:
    service, _, _ = _service()
    assert _data(_ask(service, _body(question="/مواد")))["question"] == "/مواد"
    empty = _data(_ask(service, _body(material="course", question="What?"), selections=Selections(result=None)))
    assert (empty["status"], empty["question"]) == ("no_sources", "What?")


# -- the job-done hint (capacity review B2/B10, 2026-11-10) ---------------------------


class _Signals:
    """A ``JobDoneWaiter`` double: ``fire`` makes the open wait return early; ``broken`` fails."""

    def __init__(self, clock: Clock, *, broken: str | None = None) -> None:
        self.clock, self.broken = clock, broken
        self.fired: set[UUID] = set()
        self.opened: list[UUID] = []
        self.closed: list[UUID] = []
        self.waits: list[tuple[float, bool]] = []

    def subscribe(self, job_id):
        from contextlib import asynccontextmanager

        signals = self

        class _Signal:
            async def wait(self, seconds):
                if signals.broken == "wait":
                    raise ConnectionError("redis down")
                woke = job_id in signals.fired
                signals.fired.discard(job_id)
                signals.clock.mono += 0.0 if woke else seconds
                signals.waits.append((seconds, woke))
                return woke

        @asynccontextmanager
        async def context():
            if signals.broken == "subscribe":
                raise ConnectionError("redis down")
            self.opened.append(job_id)
            try:
                yield _Signal()
            finally:
                self.closed.append(job_id)

        return context()


def _patched_sleep(clock: Clock, sleeps: list[float]):
    import scr.integrations.assistant_mobile.service as module

    async def sleep(seconds):
        sleeps.append(seconds)
        clock.mono += seconds

    return module, sleep


def _deliver_on(store: Store, *, signals: _Signals | None = None):
    """A step that finishes the job (and, with ``signals``, publishes its hint)."""

    def finish():
        job_id = next(iter(store.jobs))
        store.jobs[job_id] = replace(store.jobs[job_id], state="delivered", answer_content=ANSWER, outcome="model")
        if signals is not None:
            signals.fired.add(job_id)

    return finish


def test_the_hint_wakes_the_held_ask_before_its_next_poll() -> None:
    service, store, clock = _service(wait=20.0)
    service.acceptor.finish = None
    service.job_done = signals = _Signals(clock)
    original = signals.subscribe

    def subscribe(job_id):
        # The dispatcher commits the answer and publishes while the ask holds its subscription.
        signals.fired.add(job_id)
        store.jobs[job_id] = replace(store.jobs[job_id], state="delivered", answer_content=ANSWER, outcome="model")
        return original(job_id)

    signals.subscribe = subscribe
    data = _data(_ask(service, _body()))
    assert data["status"] == "answered"
    # The subscription opened before the first read; the row already read final, so no pause was needed.
    assert len(signals.opened) == 1 and signals.closed == signals.opened and signals.waits == []


def test_a_hint_that_arrives_during_a_pause_ends_it_at_once() -> None:
    service, store, clock = _service(wait=20.0)
    service.acceptor.finish = None
    service.job_done = signals = _Signals(clock)
    finish = _deliver_on(store, signals=signals)

    real_subscribe = signals.subscribe

    def subscribe(job_id):
        context = real_subscribe(job_id)

        class _Wrapped:
            async def __aenter__(self):
                signal = await context.__aenter__()
                inner = signal.wait

                async def wait(seconds):
                    if not signals.waits:
                        finish()  # the job ends during the first pause
                    return await inner(seconds)

                signal.wait = wait
                return signal

            async def __aexit__(self, *exc):
                return await context.__aexit__(*exc)

        return _Wrapped()

    signals.subscribe = subscribe
    data = _data(_ask(service, _body()))
    assert data["status"] == "answered"
    assert signals.waits == [(0.05, True)], "one pause, ended by the hint; no further poll"
    assert clock.mono == 0.0, "no time spent waiting for the next poll"


def test_a_lost_hint_falls_back_to_the_same_polling() -> None:
    service, store, clock = _service(wait=1.0)
    service.acceptor.finish = None
    service.job_done = signals = _Signals(clock)  # never fires: the message was lost
    real_subscribe = signals.subscribe

    def subscribe(job_id):
        context = real_subscribe(job_id)

        class _Wrapped:
            async def __aenter__(self):
                signal = await context.__aenter__()
                inner = signal.wait

                async def wait(seconds):
                    woke = await inner(seconds)
                    if len(signals.waits) == 3:
                        _deliver_on(store)()  # committed, but no message
                    return woke

                signal.wait = wait
                return signal

            async def __aexit__(self, *exc):
                return await context.__aexit__(*exc)

        return _Wrapped()

    signals.subscribe = subscribe
    assert _data(_ask(service, _body()))["status"] == "answered"
    assert [seconds for seconds, _woke in signals.waits] == pytest.approx([0.05, 0.1, 0.2]), "the B10 backoff, unchanged"
    assert not any(woke for _seconds, woke in signals.waits)


@pytest.mark.parametrize("broken", ["subscribe", "wait"])
def test_redis_down_is_plain_polling_and_never_fails_the_ask(broken) -> None:
    service, store, clock = _service(wait=1.0)
    service.acceptor.finish = None
    service.job_done = _Signals(clock, broken=broken)
    sleeps: list[float] = []
    module, sleep = _patched_sleep(clock, sleeps)

    async def scenario():
        async def counted(seconds):
            await sleep(seconds)
            if len(sleeps) == 2:
                _deliver_on(store)()

        original = module.anyio.sleep
        module.anyio.sleep = counted
        try:
            return await service.ask(USER, _body(), selections=Selections())
        finally:
            module.anyio.sleep = original

    assert _data(anyio.run(scenario))["status"] == "answered"
    assert sleeps == pytest.approx([0.05, 0.1])


def test_the_turn_long_poll_waits_for_the_answer_bounded_by_its_setting() -> None:
    service, store, clock = _service(turn_wait_max_seconds=5.0)
    service.acceptor.finish = None
    request_id = uuid4()
    assert _data(_ask(service, _body(request_id)))["status"] == "request_in_progress"
    sleeps: list[float] = []
    module, sleep = _patched_sleep(clock, sleeps)

    async def scenario(wait):
        original = module.anyio.sleep
        module.anyio.sleep = sleep
        try:
            return await service.turn(USER, str(request_id), wait=wait)
        finally:
            module.anyio.sleep = original

    started = clock.mono
    assert _data(anyio.run(scenario, "600"))["status"] == "request_in_progress"
    assert clock.mono - started == pytest.approx(5.0), "a larger wait is cut to ASSISTANT_TURN_WAIT_MAX_SECONDS"
    sleeps.clear()
    assert _data(anyio.run(scenario, None))["status"] == "request_in_progress" and sleeps == [], "no wait: one read"
    for bad in ("soon", "-1", "nan", "inf"):
        with pytest.raises(MobileRefusal) as refused:
            anyio.run(scenario, bad)
        assert refused.value.status_code == 417
    job_id = next(iter(store.jobs))
    store.jobs[job_id] = replace(store.jobs[job_id], state="delivered", answer_content=ANSWER, outcome="model")
    sleeps.clear()
    assert _data(anyio.run(scenario, "5"))["status"] == "answered" and sleeps == [], "a finished turn returns at once"


def test_the_long_poll_ceiling_is_a_typed_setting() -> None:
    assert AssistantMobileSettings.from_environment({}).turn_wait_max_seconds == 20.0
    assert AssistantMobileSettings.from_environment({"ASSISTANT_TURN_WAIT_MAX_SECONDS": "0"}).turn_wait_max_seconds == 0.0
    with pytest.raises(RuntimeError):
        AssistantMobileSettings.from_environment({"ASSISTANT_TURN_WAIT_MAX_SECONDS": "61"})


# -- the general (course-less) conversation (plan wave 3, 2026-11-10) -------------------


def _general_body(request_id: UUID | None = None, **overrides) -> bytes:
    body = {"question": "What is a mnemonic for the cranial nerves?", "request_id": str(request_id or uuid4()),
            **overrides}
    return json.dumps({key: value for key, value in body.items() if value is not None}).encode()


def test_a_question_without_course_goes_to_the_general_conversation_without_an_enrolment_read() -> None:
    from scr.shared.mobile_channel import mobile_general_channel_id

    enrollments = Enrollments(courses=())
    service, store, _ = _service(enrollments=enrollments)
    request_id = uuid4()
    selections = Selections()
    data = _data(_ask(service, _general_body(request_id), selections=selections))
    assert data["status"] == "answered" and data["course"] is None
    turn = store.turns[(USER, request_id)]
    assert turn.course is None and turn.channel_id == mobile_general_channel_id(SITE, USER)
    assert enrollments.calls == 0, "no course, no enrolment check"
    assert selections.calls == [], "material none searches nothing"
    [(source, selection)] = service.acceptor.accepted
    assert selection is None and source.conversation_channel_id == mobile_general_channel_id(SITE, USER)
    # Explicit material none and a conversation of its own.
    conversation = uuid4()
    other = uuid4()
    _ask(service, _general_body(other, material="none", conversation_id=str(conversation)))
    assert store.turns[(USER, other)].channel_id == mobile_general_channel_id(SITE, USER, str(conversation))
    assert len({mobile_general_channel_id(SITE, USER), mobile_general_channel_id(SITE, USER, str(conversation)),
                mobile_channel_id(SITE, USER, "general")}) == 3, "never the channel of a course named general"


def test_a_course_less_question_with_images_is_general_whatever_the_material() -> None:
    from scr.shared.mobile_channel import mobile_general_channel_id

    service, store, _ = _service(enrollments=Enrollments(courses=()))
    service.image_stager = stager = _Stager()
    request_id = uuid4()
    data = _data(anyio.run(lambda: service.ask(USER, _general_body(request_id, material="course"),
                                               selections=Selections(), images=(PNG,))))
    assert data["status"] == "answered" and data["course"] is None
    assert stager.staged == [(mobile_general_channel_id(SITE, USER), mobile_message_id(request_id), PNG)]


@pytest.mark.parametrize("overrides", [{"material": "course"}, {"material": "selection", "lessons": ["cornea"]},
                                       {"lesson": "cornea"}])
def test_a_course_less_question_that_needs_course_material_is_417(overrides) -> None:
    service, store, _ = _service()
    with pytest.raises(MobileRefusal) as refused:
        _ask(service, _general_body(**overrides))
    assert refused.value.status_code == 417 and "course is required" in refused.value.message
    assert store.turns == {}


def test_a_general_turn_replays_and_reads_like_any_other() -> None:
    service, store, _ = _service()
    request_id = uuid4()
    conversation = str(uuid4())
    first = _data(_ask(service, _general_body(request_id, conversation_id=conversation)))
    assert _data(_ask(service, _general_body(request_id, conversation_id=conversation))) == first
    assert len(service.acceptor.accepted) == 1
    for change in ({"course": COURSE}, {"conversation_id": None}):
        with pytest.raises(MobileRefusal) as refused:
            _ask(service, _general_body(request_id, **{"conversation_id": conversation, **change}))
        assert refused.value.status_code == 417, "a replay into another conversation is refused"
    read = _data(anyio.run(lambda: service.turn(USER, str(request_id), conversation_id=conversation)))
    assert read["course"] is None and read["status"] == "answered"
    with pytest.raises(MobileRefusal):
        anyio.run(lambda: service.turn(USER, str(request_id), conversation_id=str(uuid4())))


def test_general_turns_and_conversations_are_listed_apart_from_the_courses() -> None:
    service, store, clock = _service()
    in_course, general_default, general_new = uuid4(), uuid4(), uuid4()
    conversation = str(uuid4())
    _ask(service, _body(in_course))
    clock.now += timedelta(seconds=1)
    _ask(service, _general_body(general_default))
    clock.now += timedelta(seconds=1)
    _ask(service, _general_body(general_new, conversation_id=conversation))

    def page(**arguments):
        return _data(anyio.run(lambda: service.turns(USER, limit=None, before=None, **arguments)))

    assert len(page()["turns"]) == 3, "no filter: every turn, as before"
    assert [turn["request_id"] for turn in page(course=COURSE)["turns"]] == [str(in_course)]
    general = page(general="true")
    assert [turn["request_id"] for turn in general["turns"]] == [str(general_new), str(general_default)]
    assert general["course"] is None and general["conversation_id"] is None
    assert [turn["request_id"] for turn in page(conversation_id=conversation)["turns"]] == [str(general_new)]
    with pytest.raises(MobileRefusal):
        anyio.run(lambda: service.turns(USER, limit=None, before=str(in_course), general="true"))
    listed = _conversations(service, course=None)
    assert listed["course"] is None
    assert [(row["conversation_id"], row["turn_count"]) for row in listed["conversations"]] == [
        (conversation, 1), (None, 1)]
    assert [row["conversation_id"] for row in _conversations(service)["conversations"]] == [None]


# -- an image with no text (parity with Raven B1, 2026-11-10) -------------------------


def test_an_image_with_no_text_is_a_question_and_no_text_without_an_image_is_417() -> None:
    service, store, _ = _service()
    service.image_stager = stager = _Stager()
    request_id = uuid4()
    body = _general_body(request_id, question=None)
    data = _data(anyio.run(lambda: service.ask(USER, body, selections=Selections(), images=(PNG,))))
    assert data["status"] == "answered" and data["question"] == ""
    [(source, selection)] = service.acceptor.accepted
    assert source.content == "" and selection == ("images-only", (f"ref:{mobile_message_id(request_id)}:0",))
    # The digest binds the empty text: the same request_id with text is another question.
    again = _data(anyio.run(lambda: service.ask(USER, body, selections=Selections(), images=(PNG,))))
    assert again["turn_id"] == data["turn_id"] and len(service.acceptor.accepted) == 1
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: service.ask(USER, _general_body(request_id, question="Now with words"),
                                      selections=Selections(), images=(PNG,)))
    assert refused.value.status_code == 417
    for empty in (_general_body(question=None), _general_body(question=""), _body(question="")):
        with pytest.raises(MobileRefusal) as refused:
            _ask(service, empty)
        assert (refused.value.status_code, refused.value.message) == (417, "Invalid request.")
    assert len(store.turns) == 1 and len(stager.staged) == 1


# -- plan 2026-11-10 (phase 1): every refusal names a fixed reason ----------------


def _refusal_of(call) -> MobileRefusal | MobileUnavailable:
    with pytest.raises((MobileRefusal, MobileUnavailable)) as refused:
        call()
    return refused.value


def test_each_ask_refusal_names_its_fixed_reason() -> None:
    service, _, _ = _service(enrollments=Enrollments(courses=()))
    assert _refusal_of(lambda: _ask(service, _body())).reason == "not_enrolled"
    assert _refusal_of(lambda: _ask(service, b"{not json")).reason == "invalid_body"
    service, _, _ = _service(rate_limit_per_window=1)
    _ask(service, _body())
    assert _refusal_of(lambda: _ask(service, _body())).reason == "rate_limited"
    service, _, _ = _service()
    request_id = uuid4()
    _ask(service, _body(request_id))
    assert _refusal_of(lambda: _ask(service, _body(request_id, question="another"))).reason == "request_id_reused"
    service.image_stager = _Stager()
    too_many = lambda: anyio.run(lambda: service.ask(USER, _body(), selections=Selections(), images=(PNG,) * 5))  # noqa: E731
    assert _refusal_of(too_many).reason == "too_many_images"
    service.image_stager = _Stager(ValueError("not an image"))
    bad = lambda: anyio.run(lambda: service.ask(USER, _body(), selections=Selections(), images=(PNG,)))  # noqa: E731
    assert _refusal_of(bad).reason == "unsupported_image"
    service.image_stager = None
    assert _refusal_of(bad).reason == "images_not_configured"


def test_turn_and_list_refusals_name_their_fixed_reason() -> None:
    service, _, _ = _service()
    assert _refusal_of(lambda: anyio.run(lambda: service.turn(USER, str(uuid4())))).reason == "turn_not_found"
    assert _refusal_of(lambda: anyio.run(lambda: service.turn(USER, "x"))).reason == "invalid_request_id"
    assert _refusal_of(lambda: anyio.run(lambda: service.turn(USER, str(uuid4()), wait="soon"))).reason == "invalid_wait"
    turns = lambda **query: anyio.run(lambda: service.turns(USER, **{"limit": None, "before": None, **query}))  # noqa: E731
    assert _refusal_of(lambda: turns(limit="0")).reason == "invalid_limit"
    assert _refusal_of(lambda: turns(general="maybe")).reason == "invalid_flag"
    assert _refusal_of(lambda: turns(general="true", course=COURSE)).reason == "general_with_course"
    assert _refusal_of(lambda: turns(before=str(uuid4()))).reason == "invalid_cursor"


def test_a_refusal_reason_is_a_code_label_or_the_generic_one() -> None:
    assert MobileRefusal(417, "x", reason="Student Words!").reason == "refused"
    assert MobileUnavailable("x", reason="").reason == "unavailable"
    assert MobileRefusal(417, "x", reason="foreign_file").reason == "foreign_file"


def test_the_apps_request_id_rides_on_the_acceptance_line() -> None:
    """Plan 2026-11-10 (phase 1): ``client_request_id`` is bound while the job is accepted, only then."""

    from scr.observability import current_correlation_context

    store = Store()
    seen: list[dict] = []

    class Recording(Acceptor):
        async def accept(self, source, *, library_selection, question_quota=None):
            seen.append(dict(current_correlation_context()))
            return await super().accept(source, library_selection=library_selection, question_quota=question_quota)

    service, _, _ = _service(store, Recording(store))
    request_id = uuid4()
    _ask(service, _body(request_id))
    assert seen[0]["client_request_id"] == str(request_id)
    assert "client_request_id" not in current_correlation_context()


def test_client_request_fields_keep_only_an_opaque_id() -> None:
    from scr.integrations.assistant_mobile.service import client_request_fields

    request_id = uuid4()
    assert client_request_fields(request_id) == {"client_request_id": str(request_id)}
    assert client_request_fields("what is the cornea?") == {}
    assert client_request_fields(None) == {}


def test_image_replay_requires_identical_attachment_before_job_exists() -> None:
    service, store, _ = _service()
    service.image_stager = _Stager()
    request_id = uuid4()
    anyio.run(lambda: service.ask(USER, _body(request_id), selections=Selections(), images=(PNG,)))
    record = store.turns[(USER, request_id)]
    store.jobs.pop(record.job_id)
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: service.ask(USER, _body(request_id), selections=Selections()))
    assert refused.value.reason == "request_id_reused"
    assert record.job_id not in store.jobs


def test_turn_page_reads_jobs_and_citations_in_batches() -> None:
    service, store, _ = _service()
    _ask(service, _body(uuid4()))
    _ask(service, _body(uuid4()))
    calls = []
    def jobs(records):
        calls.append("jobs")
        return {record.job_id: store.job(record) for record in records}
    def citations(jobs):
        calls.append("citations")
        return {job: store.citations(job) for job in jobs}
    store.jobs_for_turns = jobs
    store.citations_for_jobs = citations
    anyio.run(lambda: service.turns(USER, limit=None, before=None))
    assert calls == ["jobs", "citations"]


def test_losing_an_image_insert_race_replays_with_the_same_images() -> None:
    service, store, _ = _service()
    service.image_stager = _Stager()
    request_id = uuid4()
    anyio.run(lambda: service.ask(USER, _body(request_id), selections=Selections(), images=(PNG,)))
    winner = store.turns.pop((USER, request_id))
    store.jobs.pop(winner.job_id)
    store.race = winner
    selections = Selections()
    anyio.run(lambda: service.ask(USER, _body(request_id), selections=selections, images=(PNG,)))
    assert selections.images == (f"ref:{mobile_message_id(request_id)}:0",)


def test_atomic_quota_is_passed_to_acceptance_without_a_separate_count(monkeypatch) -> None:
    from scr.DB.crud import StudentQuestionQuota
    service, store, clock = _service(rate_limit_per_window=2)
    seen = []
    original = service.acceptor.accept
    async def accept(source, *, library_selection, question_quota):
        seen.append(question_quota)
        return await original(source, library_selection=library_selection, question_quota=question_quota)
    service.acceptor.accept = accept
    monkeypatch.setattr(store, "count_since", lambda **kwargs: pytest.fail("non-atomic count"))
    _ask(service, _body())
    assert seen == [StudentQuestionQuota(
        since=clock.now - timedelta(seconds=service.settings.rate_window_seconds), limit=2)]
