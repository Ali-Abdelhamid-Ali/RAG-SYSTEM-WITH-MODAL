"""The inbox's composition root: acceptance through ``accept_native_job``, jobs through the repository (WS2)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import HTTPException

import scr.integrations.frappe_rest.inbox_runtime as runtime
from scr.DB.schemas.course_selection import CourseSelectionState
from scr.integrations.frappe_rest.composition import RavenIntegration
from scr.integrations.frappe_rest.inbox import (
    FileCourse,
    FileStaging,
    FileState,
    InboxFileIntake,
    InboxQuestion,
    InboxQuestionAcceptor,
)
from scr.integrations.library_api import ResolvedLibraryActor, StudentFileState
from scr.integrations.raven_job_contract import RavenJobAccepted, deterministic_job_id, deterministic_reply_id
from scr.stores.library.contracts import LibraryNotFound, canonical_lms_course_ref
from scr.stores.library.management import SelectableCourse
from test.scr.integrations.frappe_rest._fake_frappe import CHANNEL, STUDENT, FakeFrappe

QUESTION = InboxQuestion(owner_user_id=STUDENT, channel_id=CHANNEL, message_id="q1", source_revision=0,
                         question="ما هو القلب؟", image_attachment_ids=("img1", "img2"))


def _configured_state(**values):
    """Unit seam only: the poller owns the actual subject lease in integration tests."""
    return SimpleNamespace(retirement_http_configured=True, retirement_http_barrier=object(),
                           account_epoch_evidence=SimpleNamespace(account_evidence=lambda _: None), **values)


def _accept(monkeypatch, outcome):
    seen: list = []

    async def fake_accept(payload, request):
        seen.append((payload, request))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(runtime, "accept_native_job", fake_accept)
    return seen


def test_the_acceptor_calls_the_existing_use_case_with_the_app_and_the_contract_payload(monkeypatch) -> None:
    reply = uuid4()
    seen = _accept(monkeypatch, RavenJobAccepted(job_id=uuid4(), reply_message_id=reply, status="pending"))
    app = SimpleNamespace(state=_configured_state(marker="the-app"))
    acceptor = runtime.NativeJobInboxAcceptor(app)
    assert isinstance(acceptor, InboxQuestionAcceptor)
    result = anyio.run(acceptor.accept, QUESTION)
    assert (result.outcome, result.reply_key, result.job_state) == ("accepted", str(reply), "pending")
    payload, request = seen[0]
    assert (payload.owner_user_id, payload.channel_id, payload.question_message_id, payload.source_revision,
            payload.question, payload.attachment_ids, payload.library_selection) == (
        STUDENT, CHANNEL, "q1", 0, "ما هو القلب؟", ("img1", "img2"), None)
    # Only the application crosses: no header, client or body of any caller.
    assert request.app is app and len(request.headers) == 0 and request.client is None


@pytest.mark.parametrize(("error", "outcome", "retry"), [
    (HTTPException(404, "not_found"), "skipped", 1),
    (HTTPException(409, "native_source_conflict"), "skipped", 1),
    (HTTPException(422, "invalid_job"), "skipped", 1),
    (HTTPException(503, "job_queue_full", headers={"Retry-After": "4"}), "retry", 4),
    (HTTPException(503, "native_source_unavailable", headers={"Retry-After": "x"}), "retry", 1),
])
def test_the_use_cases_refusals_map_to_skip_or_retry(monkeypatch, error, outcome, retry) -> None:
    _accept(monkeypatch, error)
    result = anyio.run(runtime.NativeJobInboxAcceptor(SimpleNamespace(state=_configured_state())).accept, QUESTION)
    assert (result.outcome, result.retry_after_seconds) == (outcome, retry)
    assert result.reason == error.detail


def test_a_question_the_contract_refuses_is_skipped_without_calling_the_use_case(monkeypatch) -> None:
    seen = _accept(monkeypatch, AssertionError("not called"))
    long = InboxQuestion(owner_user_id=STUDENT, channel_id=CHANNEL, message_id="q1", source_revision=-1, question="x")
    result = anyio.run(runtime.NativeJobInboxAcceptor(SimpleNamespace(state=_configured_state())).accept, long)
    assert result.outcome == "skipped" and seen == []


class _Repository:
    calls: list = []

    def __init__(self, session) -> None:
        self.session = session

    def list_open_native_answers(self, **kwargs):
        _Repository.calls.append(("list", kwargs))
        return [SimpleNamespace(job_id=UUID(int=7), owner_user_id=STUDENT, site="raven.localhost", channel_id=CHANNEL,
                                question_message_id="q1", source_revision=3, state="pending", failure_kind=None)]

    def list_silent_native_failures(self, **kwargs):
        _Repository.calls.append(("silent", kwargs))
        return [SimpleNamespace(job_id=UUID(int=8), owner_user_id=STUDENT, site="raven.localhost", channel_id=CHANNEL,
                                question_message_id="q2", source_revision=0, state="failed", failure_kind="cancelled")]

    def list_native_answers_waiting_for_model(self, **kwargs):
        _Repository.calls.append(("waiting", kwargs))
        return [SimpleNamespace(job_id=UUID(int=9), owner_user_id=STUDENT, site="raven.localhost", channel_id=CHANNEL,
                                question_message_id="q3", source_revision=1, state="pending",
                                failure_kind="model_cold_start")]

    def is_waiting_for_model(self, **kwargs):
        _Repository.calls.append(("still_waiting", kwargs))
        return True

    #: R5: what the rate-limit check reads.
    recent = 0
    exists = False

    def answer_job_exists(self, **kwargs):
        _Repository.calls.append(("exists", kwargs))
        return _Repository.exists

    def count_student_questions_since(self, **kwargs):
        _Repository.calls.append(("count", kwargs))
        return _Repository.recent

    def cancel_native_answer_for_deleted_source(self, **kwargs):
        _Repository.calls.append(("cancel", kwargs))
        return True


def test_the_jobs_adapter_reads_open_answers_with_their_reply_key_and_cancels_in_a_transaction(monkeypatch) -> None:
    monkeypatch.setattr(runtime, "RagChatJobRepository", _Repository)
    _Repository.calls = []
    began: list[bool] = []

    class _Session:
        @contextmanager
        def begin(self):
            began.append(True)
            yield

    @contextmanager
    def factory():
        yield _Session()

    adapter = runtime.NativeAnswerJobsAdapter(factory, site="raven.localhost")
    before = datetime(2026, 10, 29, tzinfo=UTC)
    [job] = adapter.list_open(accepted_before=before, limit=5)
    assert job.reply_key == str(deterministic_reply_id("raven.localhost", CHANNEL, "q1", 3))
    assert (job.job_id, job.source_revision, job.state) == (str(UUID(int=7)), 3, "pending")
    assert adapter.cancel_for_deleted_question(job_id=job.job_id) is True
    [silent] = adapter.list_silent_failures(completed_after=before, limit=3)
    assert (silent.state, silent.reply_key) == ("failed", str(deterministic_reply_id("raven.localhost", CHANNEL, "q2", 0)))
    assert _Repository.calls == [
        ("list", {"site": "raven.localhost", "accepted_before": before, "limit": 5}),
        ("cancel", {"job_id": UUID(int=7)}),
        ("silent", {"site": "raven.localhost", "completed_after": before, "limit": 3}),
    ]
    assert began == [True]


def test_the_jobs_adapter_lists_answers_waiting_for_a_cold_model(monkeypatch) -> None:
    """B3: the waiting answers carry their ``failure_kind`` and reply key; the re-check is one read."""

    monkeypatch.setattr(runtime, "RagChatJobRepository", _Repository)
    _Repository.calls = []

    @contextmanager
    def factory():
        yield SimpleNamespace()

    adapter = runtime.NativeAnswerJobsAdapter(factory, site="raven.localhost")
    [job] = adapter.list_waiting_for_model(limit=4)
    assert (job.job_id, job.failure_kind, job.state) == (str(UUID(int=9)), "model_cold_start", "pending")
    assert job.reply_key == str(deterministic_reply_id("raven.localhost", CHANNEL, "q3", 1))
    assert adapter.is_waiting_for_model(job_id=job.job_id) is True
    assert _Repository.calls == [("waiting", {"site": "raven.localhost", "limit": 4}),
                                 ("still_waiting", {"job_id": UUID(int=9)})]


# -- R5: one question limit across both channels -------------------------------


def _limited_app():
    @contextmanager
    def factory():
        yield SimpleNamespace()

    return SimpleNamespace(state=_configured_state(
        raven_chat_settings=SimpleNamespace(site="raven.localhost"), raven_chat_session_factory=factory))


NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)


def _limited(monkeypatch, *, recent: int, exists: bool = False):
    monkeypatch.setattr(runtime, "RagChatJobRepository", _Repository)
    _Repository.calls, _Repository.recent, _Repository.exists = [], recent, exists
    return runtime.NativeJobInboxAcceptor(
        _limited_app(), rate_limit=runtime.QuestionRateLimitSettings(limit_per_window=10, window_seconds=300),
        clock=lambda: NOW,
    )


def test_a_question_at_the_limit_is_skipped_with_the_limit_notice_and_never_accepted(monkeypatch) -> None:
    seen = _accept(monkeypatch, AssertionError("not called"))
    acceptor = _limited(monkeypatch, recent=10)
    result = anyio.run(acceptor.accept, QUESTION)
    assert (result.outcome, result.reason, result.status) == ("skipped", "rate_limited", 429)
    assert result.notice == "وصلت لحد الأسئلة: 10 أسئلة كل 5 دقايق. استنى شوية وابعت تاني."
    assert seen == []
    job_id = runtime.deterministic_job_id("raven.localhost", CHANNEL, "q1", 0)
    assert _Repository.calls == [
        ("exists", {"job_id": job_id}),
        ("count", {"owner_user_id": STUDENT, "since": datetime(2026, 11, 5, 11, 55, tzinfo=UTC)}),
    ]


def test_a_question_under_the_limit_is_accepted(monkeypatch) -> None:
    reply = uuid4()
    seen = _accept(monkeypatch, RavenJobAccepted(job_id=uuid4(), reply_message_id=reply, status="pending"))
    result = anyio.run(_limited(monkeypatch, recent=9).accept, QUESTION)
    assert result.outcome == "accepted" and len(seen) == 1


def test_a_re_read_question_whose_job_exists_is_never_refused(monkeypatch) -> None:
    """After a restart the rescan re-reads accepted questions: they are not new questions."""

    reply = uuid4()
    seen = _accept(monkeypatch, RavenJobAccepted(job_id=uuid4(), reply_message_id=reply, status="pending"))
    result = anyio.run(_limited(monkeypatch, recent=50, exists=True).accept, QUESTION)
    assert result.outcome == "accepted" and len(seen) == 1
    assert [name for name, _ in _Repository.calls] == ["exists"]


def test_a_course_command_is_not_counted(monkeypatch) -> None:
    reply = uuid4()
    seen = _accept(monkeypatch, RavenJobAccepted(job_id=uuid4(), reply_message_id=reply, status="pending"))
    command = InboxQuestion(owner_user_id=STUDENT, channel_id=CHANNEL, message_id="q9", source_revision=0,
                            question="/مواد")
    result = anyio.run(_limited(monkeypatch, recent=50).accept, command)
    assert result.outcome == "accepted" and len(seen) == 1 and _Repository.calls == []


def test_an_unreadable_count_retries_the_question_later(monkeypatch) -> None:
    _accept(monkeypatch, AssertionError("not called"))
    acceptor = _limited(monkeypatch, recent=0)

    def broken(self, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(_Repository, "count_student_questions_since", broken)
    result = anyio.run(acceptor.accept, QUESTION)
    assert (result.outcome, result.reason) == ("retry", "rate_count_unavailable")


def test_the_inbox_reads_the_limit_once_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW", "3")
    monkeypatch.setenv("RAVEN_STUDENT_RATE_WINDOW_SECONDS", "120")
    app = SimpleNamespace(state=_configured_state(
        raven_chat_settings=SimpleNamespace(site="raven.localhost"), raven_chat_session_factory=lambda: None,
    ))
    integration = RavenIntegration(mode="rest", rest_client=FakeFrappe().client())
    monkeypatch.setattr(integration, "admission_identity_client", integration.rest_client)
    built = runtime.build_raven_inbox(app, integration=integration, owner="inbox-test")
    assert built.poller._acceptor._rate_limit == runtime.QuestionRateLimitSettings(3, 120)
    given = runtime.QuestionRateLimitSettings(5, 60)
    built = runtime.build_raven_inbox(app, integration=integration, owner="inbox-test", rate_limit=given)
    assert built.poller._acceptor._rate_limit is given


def test_the_inbox_is_wired_only_in_rest_mode_and_only_on_a_started_app(monkeypatch) -> None:
    with pytest.raises(RuntimeError, match="rest"):
        runtime.build_raven_inbox(SimpleNamespace(state=SimpleNamespace()), integration=RavenIntegration(mode="legacy_bridge"))
    integration = RavenIntegration(mode="rest", rest_client=FakeFrappe().client())
    monkeypatch.setattr(integration, "admission_identity_client", integration.rest_client)
    with pytest.raises(RuntimeError, match="native chat runtime"):
        runtime.build_raven_inbox(SimpleNamespace(state=SimpleNamespace()), integration=integration)
    app = SimpleNamespace(state=_configured_state(
        raven_chat_settings=SimpleNamespace(site="raven.localhost"), raven_chat_session_factory=lambda: None,
    ))
    built = runtime.build_raven_inbox(app, integration=integration, owner="inbox-test")
    assert built.poller.publisher is not None and built.service is not None


def test_a_question_is_answered_in_the_dm_when_its_job_already_exists_there(monkeypatch) -> None:
    """2026-11-09: ``NativeAnsweredQuestions`` looks up the deterministic job id of the DM question."""

    monkeypatch.setattr(runtime, "RagChatJobRepository", _Repository)
    _Repository.calls, _Repository.exists = [], True

    @contextmanager
    def factory():
        yield SimpleNamespace()

    answered = runtime.NativeAnsweredQuestions(factory, site="raven.localhost")
    assert answered.answered_in(channel_id=CHANNEL, message_id="q1", source_revision=2) is True
    assert _Repository.calls == [("exists", {"job_id": deterministic_job_id("raven.localhost", CHANNEL, "q1", 2)})]


# -- W6 (2026-11-05): threads and student files -----------------------------------

THREAD_QUESTION = InboxQuestion(owner_user_id=STUDENT, channel_id="thread-1", message_id="t1", source_revision=0,
                                question="سؤال في الخيط", parent_channel_id=CHANNEL)


def _app(**state):
    return SimpleNamespace(state=SimpleNamespace(
        raven_chat_settings=SimpleNamespace(site="raven.localhost"), raven_chat_session_factory="factory", **state,
    ))


def test_a_thread_question_passes_its_proven_parent_to_the_use_case(monkeypatch) -> None:
    order: list = []
    monkeypatch.setattr(runtime, "inherit_native_course_selection",
                        lambda factory, **kwargs: order.append(("inherit", factory, kwargs)) or CourseSelectionState())
    reply = uuid4()

    async def fake_accept(payload, request, **kwargs):
        order.append(("accept", payload.channel_id, kwargs))
        return RavenJobAccepted(job_id=uuid4(), reply_message_id=reply, status="pending")

    monkeypatch.setattr(runtime, "accept_native_job", fake_accept)
    app = _app(retirement_http_configured=True, retirement_http_barrier=object())
    result = anyio.run(runtime.NativeJobInboxAcceptor(app).accept, THREAD_QUESTION)
    assert result.outcome == "accepted"
    assert order == [("accept", "thread-1", {"parent_channel_id": CHANNEL})]
    # A DM question is not seeded.
    order.clear()
    anyio.run(runtime.NativeJobInboxAcceptor(app).accept, QUESTION)
    assert [step[0] for step in order] == ["accept"]


def test_an_unavailable_store_retries_the_thread_question(monkeypatch) -> None:
    def broken(factory, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(runtime, "inherit_native_course_selection", broken)
    _accept(monkeypatch, AssertionError("not called"))
    result = anyio.run(runtime.NativeJobInboxAcceptor(_app()).accept, THREAD_QUESTION)
    assert result.outcome == "retry"


def _intake(monkeypatch, *, selected=("lms-key",), lines=(), stage=None, state=None, actor_error=None):
    monkeypatch.setattr(runtime, "load_native_course_selection",
                        lambda factory, **kwargs: CourseSelectionState(selected=tuple(selected)))
    monkeypatch.setattr(runtime, "inherit_native_course_selection",
                        lambda factory, **kwargs: CourseSelectionState(selected=tuple(selected)))

    async def resolve(request, *, owner_user_id):
        if actor_error is not None:
            raise actor_error
        return ResolvedLibraryActor(actor="actor", runtime="runtime")

    monkeypatch.setattr(runtime, "resolve_library_actor_for_owner", resolve)

    class _Service:
        def __init__(self, library_runtime) -> None:
            self.management = SimpleNamespace(list_selectable_courses=lambda actor: tuple(lines))

    class _Files:
        calls: list = []

        def __init__(self, library_runtime) -> None:
            pass

        def stage(self, **kwargs):
            _Files.calls.append(kwargs)
            if isinstance(stage, Exception):
                raise stage
            return stage

        def state_by_key(self, **kwargs):
            if isinstance(state, Exception):
                raise state
            return state

    monkeypatch.setattr(runtime, "LibraryApiService", _Service)
    monkeypatch.setattr(runtime, "StudentFiles", _Files)
    return runtime.LibraryInboxFileIntake(_app(rag_library_runtime="runtime")), _Files


def _line(ref="lms-key", *, lms_course="cardio", course_refs=("course/1",)):
    return SelectableCourse(ref=ref, title="Cardio", course_refs=course_refs, chapter_count=1, lms_course=lms_course)


def test_the_intake_resolves_exactly_one_chosen_course_like_the_mobile_menu(monkeypatch) -> None:
    intake, _ = _intake(monkeypatch, lines=(_line(),))
    assert isinstance(intake, InboxFileIntake)
    course = anyio.run(lambda: intake.course(owner_user_id=STUDENT, channel_id=CHANNEL, parent_channel_id=None))
    assert course == FileCourse("chosen", canonical_lms_course_ref("cardio"))
    intake, _ = _intake(monkeypatch, lines=(_line(lms_course=None),))
    assert anyio.run(lambda: intake.course(owner_user_id=STUDENT, channel_id=CHANNEL, parent_channel_id=None)) == \
        FileCourse("chosen", "course/1")
    for kwargs, outcome in (
        ({"selected": ()}, "none"), ({"selected": ("a", "b")}, "many"), ({"lines": ()}, "none"),
        ({"lines": (_line(lms_course=None, course_refs=("c/1", "c/2")),)}, "many"),
        ({"actor_error": HTTPException(403)}, "denied"), ({"actor_error": HTTPException(503)}, "retry"),
    ):
        intake, _ = _intake(monkeypatch, **{"lines": (_line(),), **kwargs})
        got = anyio.run(lambda: intake.course(owner_user_id=STUDENT, channel_id="t", parent_channel_id=CHANNEL))
        assert got.outcome == outcome, kwargs
    assert anyio.run(lambda: runtime.LibraryInboxFileIntake(_app()).course(
        owner_user_id=STUDENT, channel_id=CHANNEL, parent_channel_id=None)) == FileCourse("retry")


def test_the_intake_stages_a_private_file_with_its_type_and_maps_refusals(monkeypatch) -> None:
    intake, files = _intake(monkeypatch, stage="accepted")
    files.calls = []
    result = anyio.run(lambda: intake.stage(owner_user_id=STUDENT, course_ref="course/1", filename="a.pdf",
                                            content=b"%PDF-", idempotency_key="raven-0123456789"))
    assert result == FileStaging("accepted")
    assert files.calls[0]["content_type"] == "application/pdf" and files.calls[0]["idempotency_key"] == "raven-0123456789"
    assert anyio.run(lambda: intake.stage(owner_user_id=STUDENT, course_ref="c", filename="a.zip", content=b"x",
                                          idempotency_key="raven-0123456789")) == FileStaging("refused", "unsupported")
    for error, expected in ((HTTPException(400), FileStaging("refused", "unsupported")),
                            (LibraryNotFound("x"), FileStaging("refused", "failed")),
                            (HTTPException(503), FileStaging("retry"))):
        intake, _ = _intake(monkeypatch, stage=error)
        assert anyio.run(lambda: intake.stage(owner_user_id=STUDENT, course_ref="c", filename="a.txt", content=b"x",
                                              idempotency_key="raven-0123456789")) == expected


@pytest.mark.parametrize(("state", "expected"), [
    (None, FileState("missing")),
    (StudentFileState("processing"), FileState("processing")),
    (StudentFileState("ready"), FileState("ready")),
    (StudentFileState("failed", "no_context"), FileState("failed", "no_text")),
    (StudentFileState("failed", "worker_failure"), FileState("failed", "failed")),
    (RuntimeError("down"), FileState("retry")),
])
def test_the_intake_reads_the_state_under_the_key(monkeypatch, state, expected) -> None:
    intake, _ = _intake(monkeypatch, state=state)
    assert anyio.run(lambda: intake.state(owner_user_id=STUDENT, idempotency_key="raven-0123456789")) == expected
