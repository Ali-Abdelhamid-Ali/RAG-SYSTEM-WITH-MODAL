"""Plan 2026-11-23, Part 3 (ب)2/(أ)3: one attempt shares its fresh identity, candidate check and mobile turns."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import anyio
import pytest

from scr.shared.job_attempt_memo import JobAttemptMemoSettings, job_attempt_scope
from scr.integrations.library_access import LibraryIdentityDenied
from scr.integrations.raven_job_service import _NativeLibraryActorResolver
from scr.stores.library.contracts import LibraryAccessDenied

OWNER = "student@example.invalid"


@dataclass(frozen=True)
class _Actor:
    owner_user_id: str
    courses: frozenset[str]

    def permits_course(self, course_ref: str) -> bool:
        return course_ref in self.courses


class _Identity:
    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def resolve_fresh(self, *, owner_user_id: str):
        self.calls += 1
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _resolver(identity: _Identity, seconds: float = 60.0) -> _NativeLibraryActorResolver:
    return _NativeLibraryActorResolver(
        identity_resolver=identity, expected_site="site.test",
        attempt_memo=JobAttemptMemoSettings(max_age_seconds=seconds),
    )


def _resolve(resolver, course: str = "course-a", owner: str = OWNER):
    return resolver.resolve_native_actor(owner_user_id=owner, site="site.test", channel_id="mobile:c", course_ref=course)


def test_one_attempt_resolves_the_identity_once() -> None:
    identity = _Identity(_Actor(OWNER, frozenset({"course-a", "course-b"})))
    resolver = _resolver(identity)
    with job_attempt_scope():
        _resolve(resolver, "course-a")
        _resolve(resolver, "course-b")
        _resolve(resolver, "course-a")
    assert identity.calls == 1


def test_every_course_is_still_checked_against_the_shared_identity() -> None:
    identity = _Identity(_Actor(OWNER, frozenset({"course-a"})))
    resolver = _resolver(identity)
    with job_attempt_scope():
        _resolve(resolver, "course-a")
        with pytest.raises(LibraryAccessDenied):
            _resolve(resolver, "course-b")


def test_outside_an_attempt_or_when_off_every_call_is_fresh() -> None:
    identity = _Identity(_Actor(OWNER, frozenset({"course-a"})))
    _resolve(_resolver(identity))
    _resolve(_resolver(identity))
    assert identity.calls == 2
    off = _resolver(identity, seconds=0)
    with job_attempt_scope():
        _resolve(off)
        _resolve(off)
    assert identity.calls == 4


def test_an_identity_older_than_the_bound_is_resolved_again() -> None:
    now = [100.0]
    identity = _Identity(_Actor(OWNER, frozenset({"course-a"})))
    resolver = _resolver(identity, seconds=30)
    with job_attempt_scope(clock=lambda: now[0]):
        _resolve(resolver)
        now[0] += 29
        _resolve(resolver)
        assert identity.calls == 1
        now[0] += 2
        _resolve(resolver)
    assert identity.calls == 2


def test_a_refusal_is_never_remembered() -> None:
    identity = _Identity(LibraryIdentityDenied("not enrolled"), _Actor(OWNER, frozenset({"course-a"})))
    resolver = _resolver(identity)
    with job_attempt_scope():
        with pytest.raises(LibraryAccessDenied):
            _resolve(resolver)
        _resolve(resolver)
    assert identity.calls == 2


def test_another_student_never_gets_this_identity() -> None:
    identity = _Identity(_Actor(OWNER, frozenset({"course-a"})), _Actor("other@example.invalid", frozenset({"course-a"})))
    resolver = _resolver(identity)
    with job_attempt_scope():
        _resolve(resolver)
        assert _resolve(resolver, owner="other@example.invalid").owner_user_id == "other@example.invalid"
    assert identity.calls == 2


def test_attempts_do_not_share_and_worker_threads_see_their_attempt() -> None:
    identity = _Identity(_Actor(OWNER, frozenset({"course-a"})))
    resolver = _resolver(identity)

    async def attempt() -> None:
        with job_attempt_scope():
            await anyio.to_thread.run_sync(_resolve, resolver)
            await anyio.to_thread.run_sync(_resolve, resolver)

    asyncio.run(attempt())
    asyncio.run(attempt())
    assert identity.calls == 2


def test_settings_are_bounded() -> None:
    assert JobAttemptMemoSettings.from_environment({}).max_age_seconds == 0
    assert JobAttemptMemoSettings.from_environment({"RAVEN_JOB_ATTEMPT_MEMO_SECONDS": "60"}).enabled
    for bad in ("-1", "301", "soon"):
        with pytest.raises(ValueError):
            JobAttemptMemoSettings.from_environment({"RAVEN_JOB_ATTEMPT_MEMO_SECONDS": bad})


class _Management:
    def __init__(self) -> None:
        self.calls = 0

    def has_search_candidates(self, **_kwargs) -> bool:
        self.calls += 1
        return True


@dataclass(frozen=True)
class _Entry:
    course_ref: str = "course-a"
    chapter_refs: tuple[str, ...] = ()
    lesson_refs: tuple[str, ...] = ()
    private_resource_ids: tuple[str, ...] = ()
    public_resource_ids: tuple[str, ...] = ()


def test_the_candidate_check_is_asked_once_per_attempt_and_per_selection() -> None:
    from scr.stores.library.retrieval_context import AuthorizedLibraryRetrievalService

    management = _Management()
    service = AuthorizedLibraryRetrievalService(
        management=management, search=object(), attempt_memo=JobAttemptMemoSettings(max_age_seconds=60),
    )
    actor = _Actor(OWNER, frozenset({"course-a"}))
    with job_attempt_scope():
        assert service.has_search_candidates(actor=actor, entry=_Entry())
        assert service.has_search_candidates(actor=actor, entry=_Entry())
        assert service.has_search_candidates(actor=actor, entry=_Entry(lesson_refs=("lesson-1",)))
    assert management.calls == 2
    service.has_search_candidates(actor=actor, entry=_Entry())
    assert management.calls == 3, "outside an attempt every check reads"


def test_mobile_history_reads_are_bounded_by_source_and_requested_window() -> None:
    """L2 replaces whole-conversation memo reads with bounded source queries."""
    from datetime import UTC, datetime
    from scr.integrations.assistant_mobile.channel import MobileTurnHistory
    from scr.stores.access import StudentAccessContext

    reads = []

    class _History(MobileTurnHistory):
        def _read_candidates(self, *, owner_user_id, site, channel_id, message_id, limit):
            reads.append((owner_user_id, channel_id, message_id, limit))
            return [self._candidate(owner_user_id, channel_id, datetime(2026, 1, 1, tzinfo=UTC),
                                   message_id, "question", datetime(2026, 1, 1, tzinfo=UTC), "user", 0)]

    history = _History(lambda: None, site="site.test", attempt_memo=JobAttemptMemoSettings(max_age_seconds=60))
    channel = "mobile:" + "a" * 64
    access = StudentAccessContext(user_id=OWNER, role="student", course_offering_ids=())
    with job_attempt_scope():
        source = history.resolve_verified_message(access=access, channel_id=channel, message_id="q1", expected_role="user")
        window = history.history_through_source(access=access, channel_id=channel, message_id="q1", limit=20)
        history.history_through_source(access=access, channel_id=channel, message_id="q2", limit=3)
    assert source.message_id == window[-1].message_id == "q1"
    assert reads == [(OWNER, channel, "q1", 1), (OWNER, channel, "q1", 20), (OWNER, channel, "q2", 3)]
