"""The LMS course button's choice, on the real MariaDB head (M13, T16).

``RagChatJobRepository.preselect_course`` writes one chosen course to the
assistant DM's ``conversation_state`` row -- the column the chat commands of
T15 use -- and ``inherit_course_selection`` copies it, once, into a new AI
thread of that DM that never stored a choice of its own.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models import UserMemoryFact
from scr.DB.schemas.course_selection import CourseMenuEntry, CourseSelectionState
from scr.integrations.raven_native_source import deterministic_native_conversation_state_id
from scr.stores.access.backend_client import StudentAccessContext

pytestmark = pytest.mark.non_rag_mariadb

ACCESS = StudentAccessContext("synthetic.preselect@example.invalid", "student", ())
OTHER = StudentAccessContext("synthetic.other@example.invalid", "student", ())
SITE = "synthetic-preselect.test"
ANATOMY = "lms-course/" + "a" * 64
PHYSIOLOGY = "lms-course/" + "b" * 64
MENU = (CourseMenuEntry(ANATOMY, "علم التشريح"), CourseMenuEntry(PHYSIOLOGY, "Physiology"))


def _state(session: Session, channel: str, *, owner: str = ACCESS.user_id) -> UserMemoryFact | None:
    return session.scalar(select(UserMemoryFact).where(
        UserMemoryFact.record_type == "conversation_state",
        UserMemoryFact.raven_site == SITE,
        UserMemoryFact.raven_channel_id == channel,
        UserMemoryFact.user_id == owner,
    ))


def _set(session: Session, channel: str, selection: CourseSelectionState, *, access=ACCESS) -> None:
    ChatMemoryRepository(session).set_course_selection(
        access=access, state_id=deterministic_native_conversation_state_id(SITE, channel), site=SITE,
        channel_id=channel, selection=selection, clear_library_binding=False,
    )


def _load(engine, channel: str, *, access=ACCESS) -> CourseSelectionState:
    with Session(engine) as session:
        return RagChatJobRepository(session).load_course_selection(access=access, site=SITE, channel_id=channel)


def test_the_button_chooses_one_course_and_keeps_the_menu(migrated_native_schema) -> None:
    dm = f"dm-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        chosen = RagChatJobRepository(session).preselect_course(
            access=ACCESS, site=SITE, channel_id=dm, course_key=ANATOMY,
        )
    assert chosen == CourseSelectionState(selected=(ANATOMY,))
    assert _load(migrated_native_schema, dm) == chosen

    # A menu the student was shown keeps its numbers; the choice is replaced.
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, CourseSelectionState(menu=MENU, selected=(ANATOMY,)))
    for _ in range(2):  # idempotent
        with Session(migrated_native_schema) as session, session.begin():
            RagChatJobRepository(session).preselect_course(
                access=ACCESS, site=SITE, channel_id=dm, course_key=PHYSIOLOGY,
            )
        assert _load(migrated_native_schema, dm) == CourseSelectionState(menu=MENU, selected=(PHYSIOLOGY,))
    # Another student's conversation of the same name is untouched.
    assert _load(migrated_native_schema, dm, access=OTHER) == CourseSelectionState()


def test_the_button_leaves_the_material_binding_alone(migrated_native_schema) -> None:
    thread = f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, thread, CourseSelectionState(selected=(ANATOMY,)))
        state = _state(session, thread)
        state.rag_library_course_ref = ANATOMY
        state.rag_library_selection_scope_digest = "d" * 64
        state.rag_library_selection_version = 1
    with Session(migrated_native_schema) as session, session.begin():
        RagChatJobRepository(session).preselect_course(
            access=ACCESS, site=SITE, channel_id=thread, course_key=PHYSIOLOGY,
        )
    with Session(migrated_native_schema) as session:
        state = _state(session, thread)
        assert (state.rag_library_course_ref, state.rag_library_selection_scope_digest,
                state.rag_library_selection_version) == (ANATOMY, "d" * 64, 1)
        assert CourseSelectionState.from_json(state.rag_library_course_selection).selected == (PHYSIOLOGY,)


def test_a_new_thread_inherits_the_dm_choice_once(migrated_native_schema) -> None:
    dm, thread = f"dm-{uuid4().hex}", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, CourseSelectionState(menu=MENU, selected=(ANATOMY,)))
    with Session(migrated_native_schema) as session, session.begin():
        inherited = RagChatJobRepository(session).inherit_course_selection(
            access=ACCESS, site=SITE, channel_id=thread, parent_channel_id=dm,
        )
    # Only the choice is copied: the thread was shown no menu, so a bare
    # number sent there is still a question.
    assert inherited == CourseSelectionState(selected=(ANATOMY,))
    assert _load(migrated_native_schema, thread) == inherited

    # The thread's own later choice wins over a later DM choice.
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, thread, CourseSelectionState(menu=MENU, selected=()))
        _set(session, dm, CourseSelectionState(selected=(PHYSIOLOGY,)))
    with Session(migrated_native_schema) as session, session.begin():
        kept = RagChatJobRepository(session).inherit_course_selection(
            access=ACCESS, site=SITE, channel_id=thread, parent_channel_id=dm,
        )
    assert kept == CourseSelectionState(menu=MENU, selected=())


def test_nothing_is_inherited_from_an_empty_dm_or_another_student(migrated_native_schema) -> None:
    dm, thread = f"dm-{uuid4().hex}", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        assert RagChatJobRepository(session).inherit_course_selection(
            access=ACCESS, site=SITE, channel_id=thread, parent_channel_id=dm,
        ) == CourseSelectionState()
        # No state row is created just to look.
        assert _state(session, thread) is None
    # The other student's DM of the same name chose a course; A's thread does not see it.
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, CourseSelectionState(selected=(ANATOMY,)), access=OTHER)
    with Session(migrated_native_schema) as session, session.begin():
        assert RagChatJobRepository(session).inherit_course_selection(
            access=ACCESS, site=SITE, channel_id=thread, parent_channel_id=dm,
        ) == CourseSelectionState()
    # A conversation that is its own parent just reads its state.
    with Session(migrated_native_schema) as session, session.begin():
        assert RagChatJobRepository(session).inherit_course_selection(
            access=OTHER, site=SITE, channel_id=dm, parent_channel_id=dm,
        ) == CourseSelectionState(selected=(ANATOMY,))
