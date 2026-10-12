"""The dispatcher's course catalog port and command routing (M13, T15), offline.

The end-to-end behaviour runs on MariaDB in ``test/api_flow/test_70_course_commands.py``.
Here: the composed resolver's denial and outage mapping, the assembler's
``course_catalog`` exposure, and which jobs the dispatcher treats as an
assistant turn -- with fakes, no database and no gateway.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from scr.DB.schemas.course_selection import CourseMenuEntry, CourseSelectionState
from scr.integrations import raven_job_service as jobs
from scr.integrations.library_access import LibraryIdentityDenied, LibraryIdentityUnavailable
from scr.stores.library.contracts import LibraryActor
from scr.stores.library.management import SelectableCourse, WholeCourseSelectionPlan
from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable, NativeLibraryContextAssembler

STUDENT = "student@example.invalid"
ANATOMY = "lms-course/" + "a" * 64
OFFERED = (SelectableCourse(ANATOMY, "Anatomy", (ANATOMY,), 2),)


class _Identity:
    def __init__(self, outcome) -> None:
        self.outcome = outcome

    def resolve(self, *, owner_user_id: str):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class _Management:
    def __init__(self) -> None:
        self.actors: list[LibraryActor] = []

    def list_selectable_courses(self, *, actor):
        self.actors.append(actor)
        return OFFERED

    def plan_whole_course_selection(self, *, actor, course_keys):
        self.actors.append(actor)
        offered = {course.ref for course in OFFERED if course.ref in actor.allowed_course_refs}
        return WholeCourseSelectionPlan(
            tuple(course for course in OFFERED if course.ref in offered),
            tuple(key for key in course_keys if key not in offered), (), False,
        )


def _resolver(outcome) -> tuple[jobs._NativeLibraryActorResolver, _Management]:
    management = _Management()
    return jobs._NativeLibraryActorResolver(
        identity_resolver=_Identity(outcome), expected_site="site.test", management=management,
    ), management


def test_the_catalog_offers_through_fresh_identity_and_offers_nothing_when_denied() -> None:
    actor = LibraryActor(STUDENT, frozenset(), frozenset({ANATOMY}))
    resolver, management = _resolver(actor)
    assert resolver.selectable_courses(owner_user_id=STUDENT) == OFFERED
    assert management.actors == [actor]
    denied, management = _resolver(LibraryIdentityDenied("no student role"))
    assert denied.selectable_courses(owner_user_id=STUDENT) == ()
    assert management.actors == []
    # A denied identity keeps none of its chosen courses.
    plan = denied.plan_course_selection(owner_user_id=STUDENT, course_keys=(ANATOMY,))
    assert plan.dropped_refs == (ANATOMY,) and management.actors[0].allowed_course_refs == frozenset()
    # Another owner's actor is never used.
    impostor, _ = _resolver(LibraryActor("someone.else@example.invalid", frozenset(), frozenset({ANATOMY})))
    assert impostor.selectable_courses(owner_user_id=STUDENT) == ()


def test_an_identity_outage_is_retryable_and_an_uncomposed_catalog_refuses() -> None:
    outage, _ = _resolver(LibraryIdentityUnavailable("bridge down"))
    with pytest.raises(LibraryRetrievalUnavailable):
        outage.selectable_courses(owner_user_id=STUDENT)
    bare = jobs._NativeLibraryActorResolver(identity_resolver=_Identity(None), expected_site="site.test")
    with pytest.raises(LibraryRetrievalUnavailable):
        bare.selectable_courses(owner_user_id=STUDENT)


def test_the_assembler_exposes_only_a_resolver_that_lists_courses() -> None:
    with_catalog, _ = _resolver(None)
    assembler = NativeLibraryContextAssembler(actor_resolver=with_catalog, retrieval=object())
    assert assembler.course_catalog is with_catalog
    plain = NativeLibraryContextAssembler(actor_resolver=SimpleNamespace(resolve_native_actor=None), retrieval=object())
    assert plain.course_catalog is None


class _Store:
    def __init__(self, state: CourseSelectionState) -> None:
        self.state = state

    def load_course_selection(self, **_kwargs):
        return self.state


class _Catalog:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def selectable_courses(self, *, owner_user_id):
        self.calls.append("selectable")
        return OFFERED

    def plan_course_selection(self, *, owner_user_id, course_keys):
        self.calls.append("plan")
        return WholeCourseSelectionPlan((), tuple(course_keys), (), False)


def _turn(content: str, *, state: CourseSelectionState, selection_json: str | None = None, catalog=None):
    catalog = catalog if catalog is not None else _Catalog()
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=None, chat_service=None, history_provider=None,
        native_store_factory=lambda: _Store(state), course_catalog=catalog,
    )
    job = SimpleNamespace(site="site.test", channel_id="dm-1", owner_user_id=STUDENT,
                          rag_library_selection_json=selection_json)
    turn = asyncio.run(handler._assistant_turn(job=job, access=None, source=SimpleNamespace(content=content)))
    return turn, catalog


MENU = CourseSelectionState(menu=(CourseMenuEntry(ANATOMY, "Anatomy"),))


def test_which_messages_the_dispatcher_answers_itself() -> None:
    listed, catalog = _turn("/مواد", state=CourseSelectionState())
    assert "1. Anatomy" in listed.text and catalog.calls == ["selectable"]
    # A slash command is a command even under a bridge-sent selection.
    assert _turn("/مادتي", state=MENU, selection_json="{}")[0] is not None
    # Bare numbers: only with no bridge selection and once a menu exists.
    assert _turn("1", state=CourseSelectionState())[0] is None
    assert _turn("1", state=MENU, selection_json="{}")[0] is None
    assert _turn("1", state=MENU)[0].state.selected == (ANATOMY,)
    # An ordinary question with nothing chosen, or under a selection: answered as before.
    question, catalog = _turn("What is the heart?", state=MENU)
    assert question is None and catalog.calls == []
    assert _turn("What is the heart?", state=CourseSelectionState(menu=MENU.menu, selected=(ANATOMY,)),
                 selection_json="{}")[0] is None


def test_a_question_whose_chosen_course_was_withdrawn_gets_the_notice() -> None:
    chosen = CourseSelectionState(menu=MENU.menu, selected=(ANATOMY,))
    notice, catalog = _turn("What is the heart?", state=chosen)
    assert catalog.calls == ["plan"]
    assert "«Anatomy»" in notice.text and notice.state.selected == () and notice.clear_library_binding is True


def test_without_a_library_the_commands_say_so() -> None:
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=None, chat_service=None, history_provider=None,
        native_store_factory=lambda: _Store(MENU),
    )
    job = SimpleNamespace(site="site.test", channel_id="dm-1", owner_user_id=STUDENT, rag_library_selection_json=None)
    turn = asyncio.run(handler._assistant_turn(job=job, access=None, source=SimpleNamespace(content="/مواد")))
    assert turn.text == jobs.LIBRARY_UNAVAILABLE and turn.state is None
