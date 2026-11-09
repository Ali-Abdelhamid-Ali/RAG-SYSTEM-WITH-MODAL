"""The LMS course button's choice, on the real MariaDB head (M13, T16).

``RagChatJobRepository.preselect_course`` writes one chosen course to the
assistant DM's ``conversation_state`` row -- the column the chat commands of
T15 use -- and ``inherit_course_selection`` copies it, once, into a new AI
thread of that DM on the thread's first acceptance.  ``clear_preselected_course``
forgets it (the button pressed on a page that is no course), and a ``/الغاء``
typed in the DM clears it with ``clear_parent``.
"""
from __future__ import annotations

from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models import UserMemoryFact
from scr.DB.schemas.course_selection import BookMenuEntry, CourseMenuEntry, CourseSelectionState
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
    # Student-modes plan 2026-11-09: the thread answers from exactly what the
    # DM chose (its whole state is copied, lessons, files and books included).
    assert inherited.selected == (ANATOMY,)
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


def _accept(session: Session, channel: str, question: str = "What is the brachial plexus?") -> None:
    job_id = uuid4()
    RagChatJobRepository(session).accept_native_answer_in_transaction(
        access=ACCESS, job_id=job_id, site=SITE, channel_id=channel,
        question_message_id=f"source-{job_id.hex}", source_revision=1, question=question,
        question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
        global_queue_limit=100, owner_queue_limit=100,
    )


def _inherit(engine, thread: str, dm: str, *, clear_parent: bool = False) -> CourseSelectionState:
    with Session(engine) as session, session.begin():
        return RagChatJobRepository(session).inherit_course_selection(
            access=ACCESS, site=SITE, channel_id=thread, parent_channel_id=dm, clear_parent=clear_parent,
        )


def test_a_cancelled_inherited_choice_is_not_inherited_again_on_a_root_edit(migrated_native_schema) -> None:
    """Review finding: ``/الغاء`` in a thread with no menu stores NULL.

    The root message's first acceptance inherited the DM's course and created
    the thread's job.  ``/الغاء`` then stored the empty state (SQL NULL, no
    menu).  Editing the root accepts it again; the thread must stay empty.
    """

    dm, thread = f"dm-{uuid4().hex}", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, CourseSelectionState(selected=(ANATOMY,)))
    assert _inherit(migrated_native_schema, thread, dm) == CourseSelectionState(selected=(ANATOMY,))
    with Session(migrated_native_schema) as session, session.begin():
        _accept(session, thread)
        _set(session, thread, CourseSelectionState())
        assert _state(session, thread).rag_library_course_selection is None
    assert _inherit(migrated_native_schema, thread, dm) == CourseSelectionState()
    assert _load(migrated_native_schema, thread) == CourseSelectionState()
    # The DM's own choice is untouched by the thread.
    assert _load(migrated_native_schema, dm) == CourseSelectionState(selected=(ANATOMY,))


def test_a_thread_that_already_holds_a_job_is_never_seeded(migrated_native_schema) -> None:
    dm, thread = f"dm-{uuid4().hex}", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        _accept(session, thread)
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, CourseSelectionState(selected=(ANATOMY,)))
    assert _inherit(migrated_native_schema, thread, dm) == CourseSelectionState()
    with Session(migrated_native_schema) as session:
        state = _state(session, thread)
        assert state is None or state.rag_library_course_selection is None


def test_a_retried_first_acceptance_keeps_the_inherited_choice(migrated_native_schema) -> None:
    dm, thread = f"dm-{uuid4().hex}", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, CourseSelectionState(selected=(ANATOMY,)))
    for _ in range(2):  # the acceptance failed after the copy and was retried
        assert _inherit(migrated_native_schema, thread, dm) == CourseSelectionState(selected=(ANATOMY,))


def test_clear_forgets_the_button_choice_and_keeps_the_menu_and_binding(migrated_native_schema) -> None:
    dm, thread = f"dm-{uuid4().hex}", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, CourseSelectionState(menu=MENU, selected=(ANATOMY,)))
        state = _state(session, dm)
        state.rag_library_course_ref = ANATOMY
        state.rag_library_selection_scope_digest = "d" * 64
    for _ in range(2):  # idempotent
        with Session(migrated_native_schema) as session, session.begin():
            cleared = RagChatJobRepository(session).clear_preselected_course(access=ACCESS, site=SITE, channel_id=dm)
        assert cleared == CourseSelectionState(menu=MENU, selected=())
    with Session(migrated_native_schema) as session:
        state = _state(session, dm)
        assert (state.rag_library_course_ref, state.rag_library_selection_scope_digest) == (ANATOMY, "d" * 64)
    # A new thread now inherits nothing.
    assert _inherit(migrated_native_schema, thread, dm) == CourseSelectionState()
    # Clearing a conversation with no state row creates none.
    fresh = f"dm-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        assert RagChatJobRepository(session).clear_preselected_course(
            access=ACCESS, site=SITE, channel_id=fresh,
        ) == CourseSelectionState()
        assert _state(session, fresh) is None


def test_cancel_typed_in_the_dm_clears_the_dm_after_the_copy(migrated_native_schema) -> None:
    """Review finding: the DM's choice stuck to every new thread.

    ``/الغاء`` sent in the DM is the root of a new thread: that thread gets
    the course (its reply names what was cancelled) and the DM forgets it, so
    the next thread starts with nothing.
    """

    dm = f"dm-{uuid4().hex}"
    first, second = f"thread-{uuid4().hex}", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, CourseSelectionState(selected=(ANATOMY,)))
    assert _inherit(migrated_native_schema, first, dm, clear_parent=True) == CourseSelectionState(selected=(ANATOMY,))
    assert _load(migrated_native_schema, dm) == CourseSelectionState()
    assert _inherit(migrated_native_schema, second, dm) == CourseSelectionState()
    with pytest.raises(ValueError):
        _inherit(migrated_native_schema, second, dm, clear_parent="yes")  # type: ignore[arg-type]


BOOK = "00000000-0000-4000-8000-0000000000b1"
BOOK_MENU = (BookMenuEntry(BOOK, "Gray's Anatomy", ANATOMY),)


def test_the_button_drops_chosen_books_and_keeps_both_menus(migrated_native_schema) -> None:
    """Wave C2b integration (T16 x T20): a button choice never keeps another course's books.

    ``/كتب`` books narrow the chosen courses (``resolve_saved_book_selection``
    answers from exactly those books), so a course the button picks must drop
    them, as ``/مادة`` does; ``clear`` must forget them, as ``/الغاء`` does.
    The menu snapshots and what a bare number means are kept.
    """

    dm = f"dm-{uuid4().hex}"
    shown = CourseSelectionState(
        menu=MENU, selected=(ANATOMY,), book_menu=BOOK_MENU, books=(BOOK,), numbers_for="books",
    )
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, shown)
    with Session(migrated_native_schema) as session, session.begin():
        chosen = RagChatJobRepository(session).preselect_course(
            access=ACCESS, site=SITE, channel_id=dm, course_key=PHYSIOLOGY,
        )
    expected = CourseSelectionState(menu=MENU, selected=(PHYSIOLOGY,), book_menu=BOOK_MENU, numbers_for="books")
    assert chosen == expected
    assert _load(migrated_native_schema, dm) == expected

    # Books alone (no course chosen) are still a choice ``clear`` forgets.
    with Session(migrated_native_schema) as session, session.begin():
        _set(session, dm, CourseSelectionState(menu=MENU, book_menu=BOOK_MENU, books=(BOOK,), numbers_for="books"))
    with Session(migrated_native_schema) as session, session.begin():
        cleared = RagChatJobRepository(session).clear_preselected_course(access=ACCESS, site=SITE, channel_id=dm)
    expected = CourseSelectionState(menu=MENU, book_menu=BOOK_MENU, numbers_for="books")
    assert cleared == expected
    assert _load(migrated_native_schema, dm) == expected
