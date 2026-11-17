"""B9 (release 2026-11-08): the answer that waits for the files sent with its question.

The pure decision (``scr/integrations/pending_file_wait.py``), the
dispatcher-side wait (``NativeRavenJobGenerationHandler._await_pending_files``
over ``RavenJobDispatcher.wait_in_queue``), the library adapter
(``_NativeLibraryActorResolver.pending_file_state``) and acceptance (422).
"""

from __future__ import annotations

from test.scr.integrations.test_raven_job_service import _admitted_barrier

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

import scr.integrations.raven_job_service as jobs
from scr.DB.crud.jobs import ClaimedRagChatJob, PreDispatchRescheduleResult
from scr.DB.schemas.native_library import NativeLibraryCourseSelection, NativeLibrarySelection
from scr.DB.schemas.pending_files import encode_pending_file_keys
from scr.integrations.answer_queue_wait import AnswerQueueWaitSettings
from scr.integrations.pending_file_wait import PendingFileState, PendingFilesDecision, pending_files_decision
from scr.integrations.raven_job_contract import (
    FAILURE_NOTICE_FILE_STAGING,
    FAILURE_NOTICE_GENERAL,
    canonical_question_digest,
    failure_notice_text,
)
from scr.integrations.raven_job_service import RavenJobDispatcher, RavenJobRuntimeSettings

KEYS = ("raven-file-message-0001", "raven-file-message-0002")
COURSE = "course/" + "c" * 64
OWN = UUID("00000000-0000-4000-8000-0000000000a1")
FIRST, SECOND = UUID("00000000-0000-4000-8000-0000000000b1"), UUID("00000000-0000-4000-8000-0000000000b2")
QUESTION = "what do my notes say about glaucoma?"


# -- the pure decision --

def test_every_file_ready_gives_their_resource_ids_in_send_order() -> None:
    states = [PendingFileState("ready", SECOND), PendingFileState("ready", FIRST), PendingFileState("ready", SECOND)]
    assert pending_files_decision(states) == PendingFilesDecision("ready", (SECOND, FIRST))


@pytest.mark.parametrize("states", [
    [PendingFileState("ready", FIRST), None],  # not staged yet (or unreadable)
    [PendingFileState("processing", FIRST), PendingFileState("ready", SECOND)],
    [PendingFileState("ready", None)],  # ready without a resource is not usable yet
])
def test_a_file_not_ready_yet_waits(states) -> None:
    assert pending_files_decision(states).outcome == "wait"


def test_one_refused_file_fails_the_question_even_while_another_indexes() -> None:
    states = [PendingFileState("processing", FIRST), PendingFileState("failed", SECOND), None]
    assert pending_files_decision(states) == PendingFilesDecision("failed")
    with pytest.raises(ValueError):
        pending_files_decision([])


# -- the dispatcher side --

class _Readiness:
    def __init__(self) -> None:
        self.calls: list[bool] = []

    async def state(self, *, require_verified: bool = False) -> str:
        self.calls.append(require_verified)
        return "starting"


class _Files:
    def __init__(self, *states, error: BaseException | None = None) -> None:
        self.states = dict(zip(KEYS, states))
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def pending_file_state(self, *, owner_user_id: str, idempotency_key: str):
        self.calls.append((owner_user_id, idempotency_key))
        if self.error is not None:
            raise self.error
        return self.states.get(idempotency_key)


def _selection() -> NativeLibrarySelection:
    return NativeLibrarySelection.from_course_selections(course_selections=(
        NativeLibraryCourseSelection.from_values(course_ref=COURSE, chapter_refs=("academic:files",),
                                                 private_resource_ids=(OWN,)),
    ))


def _job(*, waited_seconds: float = 20.0, keys=KEYS) -> ClaimedRagChatJob:
    accepted = datetime.now(UTC) - timedelta(seconds=waited_seconds)
    selection = _selection()
    return ClaimedRagChatJob(
        id=uuid4(), kind="answer", owner_identity_epoch="a" * 64, owner_user_id="student-a", site="raven.localhost", channel_id="dm-a",
        question_message_id="q-1", source_revision=0, question=QUESTION,
        question_digest=canonical_question_digest(QUESTION), request_id=None, trace_id=None, traceparent=None,
        rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest,
        rag_library_selection_version=1, chat_id=None, reply_message_id=None, state="processing", attempts=1,
        pre_dispatch_retry_count=0, first_pre_dispatch_at=accepted, lease_fence=4,
        lease_expires_at=datetime.now(UTC) + timedelta(seconds=60), accepted_at=accepted,
        summary_coalesce_version=0, pending_file_keys_json=encode_pending_file_keys(keys),
    )


def _wired(files, *, max_wait: float = 480.0):
    """A handler attached to its dispatcher; every repository call is recorded."""

    readiness = _Readiness()
    leases: list[object] = []

    class Leases:
        async def acquire(self, **kwargs):
            leases.append(kwargs)
            return None  # channel busy: the run stops right after the hook

    chat = SimpleNamespace(
        _leases=Leases(), _llm=object(),
        _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"),
    )
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None, chat_service=chat, history_provider=SimpleNamespace(),
        native_store_factory=lambda: SimpleNamespace(), pending_files=files,
    )
    dispatcher = RavenJobDispatcher(
        retirement_worker_barrier=_admitted_barrier(),
        session_factory=lambda: None, chat_service=SimpleNamespace(_llm=object()), delivery_client=SimpleNamespace(),
        settings=RavenJobRuntimeSettings(queue_wait=AnswerQueueWaitSettings(max_wait_seconds=max_wait, poll_seconds=5.0)),
        native_worker_store_factory=lambda: SimpleNamespace(), native_generation_handler=handler,
        native_only=True, model_readiness=readiness,
    )
    handler.attach_preview_dispatcher(dispatcher)
    calls: list[tuple[str, dict]] = []
    previews: list[tuple[str, str | None]] = []

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))
        return PreDispatchRescheduleResult.REQUEUED if method.startswith("reschedule") else None

    async def native_call(method: str, **kwargs):
        assert method == "reconcile_native_persisted_answer"
        return False

    handler._repo_call = repo_call  # type: ignore[method-assign]
    handler._native_call = native_call  # type: ignore[method-assign]
    dispatcher._repo_call = repo_call  # type: ignore[method-assign]
    dispatcher._schedule_job_preview = lambda job, event, **kwargs: previews.append((event, kwargs.get("state")))  # type: ignore[method-assign]
    return SimpleNamespace(handler=handler, dispatcher=dispatcher, readiness=readiness, calls=calls,
                           previews=previews, leases=leases)


def test_a_question_waiting_for_nothing_passes_untouched() -> None:
    wired = _wired(_Files())
    job = replace(_job(), pending_file_keys_json=None)
    assert asyncio.run(wired.handler._await_pending_files(job)) is job
    assert wired.calls == []


@pytest.mark.parametrize("files", [
    _Files(PendingFileState("processing", FIRST), PendingFileState("ready", SECOND)),
    _Files(PendingFileState("ready", FIRST)),  # the second key is not staged yet
    _Files(error=RuntimeError("library outage")),  # an unreadable state waits too
])
def test_a_file_still_indexing_requeues_the_answer_without_asking_the_gpu(files) -> None:
    wired = _wired(files)
    job = _job()
    asyncio.run(wired.handler._generate_answer(job))
    assert [method for method, _ in wired.calls] == ["reschedule_pre_dispatch"]
    kwargs = wired.calls[0][1]
    assert (kwargs["failure_kind"], kwargs["counts_as_provider_rejection"]) == ("file_staging", False)
    assert kwargs["delay_seconds"] == pytest.approx(20.0, abs=1.0)  # the shared doubling backoff
    # No readiness probe, no "starting" notice, no channel lease.
    assert wired.readiness.calls == [] and wired.previews == [] and wired.leases == []
    assert files.calls[0] == ("student-a", KEYS[0])


def test_ready_files_widen_the_selection_under_the_fence_and_the_answer_continues() -> None:
    files = _Files(PendingFileState("ready", FIRST), PendingFileState("ready", SECOND))
    wired = _wired(files)
    job = _job()
    asyncio.run(wired.handler._generate_answer(job))
    methods = [method for method, _ in wired.calls]
    assert methods == ["widen_pending_file_selection_if_fenced", "reschedule_pre_dispatch"]
    widen = wired.calls[0][1]
    assert (widen["job_id"], widen["lease_fence"], widen["expected_selection_digest"]) == (
        job.id, 4, job.rag_library_selection_digest)
    widened = widen["selection"]
    # Student-modes plan 2026-11-09: exactly the files sent with the question.
    assert set(widened.course_selections[0].private_resource_ids) == {str(FIRST), str(SECOND)}
    # Past the hook: the channel lease was asked for (busy here), with no GPU probe before it.
    assert len(wired.leases) == 1 and wired.calls[1][1]["failure_kind"] == "channel_busy"
    assert wired.readiness.calls == []
    continued = asyncio.run(_continued(wired, job))
    assert continued.pending_file_keys_json is None
    assert continued.rag_library_selection_json == widened.canonical_json
    # The retrieval's own check (json against digest) accepts the widened job.
    assert NativeLibrarySelection.from_canonical_json(continued.rag_library_selection_json).digest == (
        continued.rag_library_selection_digest)


async def _continued(wired, job):
    return await wired.handler._await_pending_files(job)


def test_a_refused_file_fails_the_question_with_its_fixed_notice() -> None:
    wired = _wired(_Files(PendingFileState("ready", FIRST), PendingFileState("failed")))
    job = _job()
    asyncio.run(wired.handler._generate_answer(job))
    assert wired.calls == [("fail_pre_dispatch", {"job_id": job.id, "lease_fence": 4,
                                                  "failure_kind": "file_staging_failed"})]
    assert wired.leases == [] and wired.readiness.calls == []
    assert failure_notice_text("file_staging_failed") == FAILURE_NOTICE_FILE_STAGING
    assert failure_notice_text("file_staging") == FAILURE_NOTICE_GENERAL


def test_past_the_queue_deadline_a_file_still_indexing_fails_the_question() -> None:
    wired = _wired(_Files(PendingFileState("processing", FIRST), PendingFileState("processing", SECOND)))
    job = _job(waited_seconds=481.0)
    assert asyncio.run(wired.handler._await_pending_files(job)) is None
    assert wired.calls == [("fail_pre_dispatch", {"job_id": job.id, "lease_fence": 4, "failure_kind": "file_staging"})]
    assert wired.previews == [("failed", "failed")] and wired.readiness.calls == []


def test_a_waiting_question_without_the_library_port_fails_instead_of_waiting() -> None:
    wired = _wired(None)
    job = _job()
    assert asyncio.run(wired.handler._await_pending_files(job)) is None
    assert [(method, kwargs["failure_kind"]) for method, kwargs in wired.calls] == [("fail_pre_dispatch", "file_staging")]


def test_a_file_wait_never_makes_the_next_readiness_probe_demand_proof() -> None:
    """``file_staging`` is kept across claims but is not a model wait (no verified-ready demand)."""

    wired = _wired(_Files())
    job = SimpleNamespace(id=uuid4(), kind="answer", lease_fence=2, owner_user_id="student-a",
                          accepted_at=datetime.now(UTC), first_pre_dispatch_at=datetime.now(UTC),
                          failure_kind="file_staging")
    assert asyncio.run(wired.dispatcher._defer_for_cold_model(job)) is True  # starting: a model wait now
    assert wired.readiness.calls == [False]


# -- the library adapter --

class _Management:
    def __init__(self, state) -> None:
        self.state = state

    def student_file_state_by_key(self, *, actor, idempotency_key):
        assert actor.owner_user_id == "student-a" and idempotency_key == KEYS[0]
        return self.state


class _Identity:
    def __init__(self, *, denied: bool = False) -> None:
        self.denied = denied

    def resolve(self, *, owner_user_id):
        if self.denied:
            return SimpleNamespace(owner_user_id="someone-else")
        return SimpleNamespace(owner_user_id=owner_user_id)


@pytest.mark.parametrize(("stored", "expected"), [
    (None, None),
    (SimpleNamespace(status="processing", resource_id=None), PendingFileState("processing", None)),
    (SimpleNamespace(status="ready", resource_id=FIRST), PendingFileState("ready", FIRST)),
    (SimpleNamespace(status="failed", resource_id=FIRST), PendingFileState("failed", FIRST)),
    (SimpleNamespace(status="deleting", resource_id=FIRST), PendingFileState("failed", FIRST)),
])
def test_the_resolver_reads_the_students_own_file_state(stored, expected) -> None:
    resolver = jobs._NativeLibraryActorResolver(identity_resolver=_Identity(), expected_site="raven.localhost",
                                                management=_Management(stored))
    assert resolver.pending_file_state(owner_user_id="student-a", idempotency_key=KEYS[0]) == expected


def test_a_denied_identity_can_use_no_file() -> None:
    resolver = jobs._NativeLibraryActorResolver(identity_resolver=_Identity(denied=True),
                                                expected_site="raven.localhost", management=_Management(None))
    assert resolver.pending_file_state(owner_user_id="student-a", idempotency_key=KEYS[0]) == PendingFileState("failed")


# -- acceptance --

def _accept(monkeypatch, selection: NativeLibrarySelection, tmp_path, request):
    from fastapi import FastAPI

    import scr.integrations.raven_chat_service as service
    from scr.integrations.raven_job_contract import RavenJobRequest
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from test.scr.integrations.test_raven_chat_service import _chat_settings, _install_test_admission

    now = datetime(2026, 11, 8, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost", conversation_channel_id="dm-a",
        message_channel_id="dm-a", source_title=None, channel_created_at=now, channel_last_activity_at=now,
        last_activity_is_creation_fallback=False, message_id="q-1", content=QUESTION, message_created_at=now,
        role="user", source_key="a" * 64, source_revision=0,
    )
    accepted: list[dict] = []

    class Lifecycle:
        def resolve_question(self, **kwargs):
            return source

        async def accept_verified_source(self, source_arg, **kwargs):
            accepted.append(kwargs)
            return "accepted"

    async def resolve(request, **kwargs):
        return selection

    monkeypatch.setattr(service, "resolve_native_library_selection", resolve)
    app = FastAPI()
    app.state.raven_chat_settings = _chat_settings()
    app.state.raven_native_job_lifecycle = Lifecycle()
    _install_test_admission(app, monkeypatch, tmp_path, request)
    payload = RavenJobRequest(
        owner_user_id="student-a", channel_id="dm-a", question_message_id="q-1", question=QUESTION,
        library_selection={"course_ref": COURSE}, pending_file_keys=KEYS,
    )
    result = asyncio.run(service.accept_native_job(payload, SimpleNamespace(app=app)))
    return result, accepted


def test_acceptance_passes_the_keys_with_one_chosen_course(monkeypatch, tmp_path, request) -> None:
    result, accepted = _accept(monkeypatch, _selection(), tmp_path, request)
    assert result == "accepted"
    assert accepted == [{"library_selection": _selection(), "pending_file_keys": KEYS}]


def test_acceptance_with_files_and_two_chosen_courses_is_refused_422(monkeypatch, tmp_path, request) -> None:
    from fastapi import HTTPException

    two = NativeLibrarySelection.from_course_selections(course_selections=tuple(
        NativeLibraryCourseSelection.from_values(course_ref=course) for course in (COURSE, "course/" + "d" * 64)))
    with pytest.raises(HTTPException) as error:
        _accept(monkeypatch, two, tmp_path, request)
    assert (error.value.status_code, error.value.detail) == (422, "pending_files_need_one_course")
