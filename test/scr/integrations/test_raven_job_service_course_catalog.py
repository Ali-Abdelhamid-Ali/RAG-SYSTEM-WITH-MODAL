"""The dispatcher's course catalog port and command routing (M13, T15), offline.

The end-to-end behaviour runs on MariaDB in ``test/api_flow/test_70_course_commands.py``.
Here: the composed resolver's denial and outage mapping, the assembler's
``course_catalog`` exposure, and which jobs the dispatcher treats as an
assistant turn -- with fakes, no database and no gateway.
"""
from __future__ import annotations

from test.scr.integrations.test_raven_job_service import _admitted_barrier

import asyncio
from types import SimpleNamespace

import pytest

from scr.DB.crud.jobs import ASSISTANT_TURN_ANSWER_REASON, ASSISTANT_TURN_IMAGE_REASON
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
    def __init__(self, *, withdrawn: bool = True) -> None:
        self.calls: list[str] = []
        self.withdrawn = withdrawn

    def selectable_courses(self, *, owner_user_id):
        self.calls.append("selectable")
        return OFFERED

    def plan_course_selection(self, *, owner_user_id, course_keys):
        self.calls.append("plan")
        if not self.withdrawn:
            # Everything still resolves: the dispatcher's own view of the
            # catalogue disagrees with what acceptance saw.
            return WholeCourseSelectionPlan(OFFERED, (), (object(),), False)
        return WholeCourseSelectionPlan((), tuple(course_keys), (), False)


def _turn(content: str, *, state: CourseSelectionState, selection_json: str | None = None, catalog=None,
          marker: str | None = None):
    catalog = catalog if catalog is not None else _Catalog()
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=None, chat_service=None, history_provider=None,
        native_store_factory=lambda: _Store(state), course_catalog=catalog,
    )
    job = SimpleNamespace(site="site.test", channel_id="dm-1", owner_user_id=STUDENT,
                          rag_library_selection_json=selection_json, answer_reason=marker)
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


CHOSEN = CourseSelectionState(menu=MENU.menu, selected=(ANATOMY,))


def test_a_question_whose_chosen_course_was_withdrawn_gets_the_notice() -> None:
    notice, catalog = _turn("What is the heart?", state=CHOSEN, marker=ASSISTANT_TURN_ANSWER_REASON)
    assert catalog.calls == ["plan"]
    assert "«Anatomy»" in notice.text and notice.state.selected == () and notice.clear_library_binding is True


def test_a_marked_question_is_never_answered_as_plain_chat() -> None:
    """Review fix: acceptance's decision is stored, not re-derived.

    The API accepted the question as an assistant turn (its library runtime
    could not scope the choice), while the worker's catalogue says every
    chosen course is fine.  The worker must still answer with a fixed line --
    returning ``None`` would answer from no course without saying so.
    """

    turn, catalog = _turn("What is the heart?", state=CHOSEN, marker=ASSISTANT_TURN_ANSWER_REASON,
                          catalog=_Catalog(withdrawn=False))
    assert turn is not None and turn.text == jobs.SELECTION_UNRESOLVED and turn.state is None
    assert catalog.calls == ["plan"]
    # The choice was cleared after acceptance: still a fixed line, not an answer.
    cleared, catalog = _turn("What is the heart?", state=MENU, marker=ASSISTANT_TURN_ANSWER_REASON)
    assert cleared is not None and catalog.calls == []
    # No catalogue in this worker: says so instead of answering.
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=None, chat_service=None, history_provider=None, native_store_factory=lambda: _Store(CHOSEN),
    )
    job = SimpleNamespace(site="site.test", channel_id="dm-1", owner_user_id=STUDENT,
                          rag_library_selection_json=None, answer_reason=ASSISTANT_TURN_ANSWER_REASON)
    turn = asyncio.run(handler._assistant_turn(job=job, access=None, source=SimpleNamespace(content="Why?")))
    assert turn.text == jobs.LIBRARY_UNAVAILABLE


def test_an_unmarked_question_keeps_the_scope_it_was_accepted_with() -> None:
    """The race: a course chosen only after this question was accepted."""

    turn, catalog = _turn("What is the heart?", state=CHOSEN)
    assert turn is None and catalog.calls == []


def test_an_image_sent_before_any_course_is_chosen_is_told_to_choose_one() -> None:
    turn, catalog = _turn("What is this?", state=MENU, marker=ASSISTANT_TURN_IMAGE_REASON)
    assert turn.text == jobs.IMAGE_NEEDS_COURSE and turn.state is None and catalog.calls == []
    # Chosen meanwhile: the image is still not read outside the scope it was
    # accepted with; the student is asked to send it again.
    again, _ = _turn("What is this?", state=CHOSEN, marker=ASSISTANT_TURN_IMAGE_REASON,
                     catalog=_Catalog(withdrawn=False))
    assert again.text == jobs.SELECTION_UNRESOLVED
    # A command sent with an image is still a command.
    assert "1. Anatomy" in _turn("/مواد", state=MENU, marker=ASSISTANT_TURN_IMAGE_REASON)[0].text


class _StopAfterTheColdGate(Exception):
    pass


@pytest.mark.parametrize(("marker", "waits"), [
    (None, True), ("model", True), (ASSISTANT_TURN_ANSWER_REASON, False), (ASSISTANT_TURN_IMAGE_REASON, False),
])
def test_a_marked_job_skips_the_cold_model_wait(monkeypatch, marker, waits) -> None:
    """Review fix: a fixed reply needs no GPU, so it never waits for one."""

    from uuid import uuid4

    monkeypatch.delenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", raising=False)
    dispatcher = jobs.RavenJobDispatcher(
        retirement_worker_barrier=_admitted_barrier(),
        session_factory=lambda: None, chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(), settings=jobs.RavenJobRuntimeSettings(),
        native_worker_store_factory=lambda: SimpleNamespace(), native_generation_handler=lambda _job: None,
        native_only=True,
    )
    deferred: list[object] = []

    async def repo_call(method: str, **kwargs):
        return False

    async def defer(job):
        deferred.append(job)
        return False

    async def enter_owner(owner):
        raise _StopAfterTheColdGate

    dispatcher._repo_call = repo_call  # type: ignore[method-assign]
    dispatcher._defer_for_cold_model = defer  # type: ignore[method-assign]
    dispatcher._enter_owner = enter_owner  # type: ignore[method-assign]
    job = SimpleNamespace(id=uuid4(), kind="answer", lease_fence=1, owner_user_id=STUDENT,
                          rag_library_selection_json=None, answer_reason=marker)
    with pytest.raises(_StopAfterTheColdGate):
        asyncio.run(dispatcher._run_claimed_generation_in_span(job))
    assert (deferred == [job]) is waits


# ---------------------------------------------------------------------------
# M13 T20 review fix: book availability is read without the menu's cut
# ---------------------------------------------------------------------------


class _BookCatalog(_Catalog):
    """Fifty-one books; the menu (``selectable_books``) is cut to fifty."""

    def __init__(self) -> None:
        super().__init__()
        from scr.stores.library.management import SelectableBook

        self.books = tuple(
            SelectableBook(f"book-{index:03d}", f"Book {index:03d}", ANATOMY, ANATOMY, "Anatomy")
            for index in range(51)
        )
        self.checked: list[tuple[str, ...]] = []

    def selectable_books(self, *, owner_user_id, course_keys):
        self.calls.append("books")
        return self.books[:50]

    def plan_book_selection(self, *, owner_user_id, book_refs):
        from scr.stores.library.management import BookSelectionPlan

        self.calls.append("plan_books")
        self.checked.append(tuple(book_refs))
        kept = tuple(book for book in self.books if book.ref in book_refs)
        return BookSelectionPlan(kept, tuple(ref for ref in book_refs if ref not in {b.ref for b in kept}), (), False)


def test_a_chosen_book_past_the_fiftieth_menu_line_is_kept_by_every_book_command() -> None:
    from scr.DB.schemas.course_selection import BookMenuEntry

    last = "book-050"
    state = CourseSelectionState(
        menu=MENU.menu, book_menu=(BookMenuEntry(last, "Book 050", ANATOMY),), books=(last,), numbers_for="books",
    )
    for content in ("/مادتي", "/كتب", "/مواد"):
        catalog = _BookCatalog()
        turn, _ = _turn(content, state=state, catalog=catalog)
        assert turn.state.books == (last,), content
        assert "مبقاش متاح" not in turn.text, content
        assert catalog.checked == [(last,)], content
    # A number of the older menu still chooses it.
    picked, _ = _turn("1", state=state, catalog=_BookCatalog())
    assert picked.state.books == (last,)
    # A catalog that cannot read availability refuses rather than dropping the choice.
    class _NoPlan(_BookCatalog):
        plan_book_selection = None

    refused, _ = _turn("/مادتي", state=state, catalog=_NoPlan())
    assert refused.text == jobs.LIBRARY_UNAVAILABLE and refused.state is None


# ---------------------------------------------------------------------------
# M13 F5 (T17 §9-ز): a course chosen by the LMS button is named, not «مادة»
# ---------------------------------------------------------------------------

#: What ``preselect_course`` stores: the choice, and no menu snapshot.
BUTTON_CHOSEN = CourseSelectionState(selected=(ANATOMY,))


class _TitledCatalog(_Catalog):
    """Anatomy left the student's menu; the library still knows its title."""

    def __init__(self, *, offered: tuple = ()) -> None:
        super().__init__()
        self.offered = offered
        self.titled: list[tuple[str, ...]] = []

    def selectable_courses(self, *, owner_user_id):
        self.calls.append("selectable")
        return self.offered

    def selectable_books(self, *, owner_user_id, course_keys):
        return ()

    def plan_book_selection(self, *, owner_user_id, book_refs):
        from scr.stores.library.management import BookSelectionPlan

        return BookSelectionPlan((), tuple(book_refs), (), False)

    def course_menu_titles(self, *, course_keys):
        self.calls.append("titles")
        self.titled.append(tuple(course_keys))
        return {ANATOMY: "  Anatomy\n(LMS) "}


def test_a_withdrawn_button_chosen_course_is_named_by_its_library_title() -> None:
    catalog = _TitledCatalog()
    listed, _ = _turn("/مواد", state=BUTTON_CHOSEN, catalog=catalog)
    assert "المادة «Anatomy (LMS)» مبقتش ضمن موادك" in listed.text and "«مادة»" not in listed.text
    assert catalog.titled == [(ANATOMY,)] and listed.state.selected == ()

    catalog = _TitledCatalog()
    shown, _ = _turn("/مادتي", state=BUTTON_CHOSEN, catalog=catalog)
    assert "«Anatomy (LMS)»" in shown.text

    catalog = _TitledCatalog()
    notice, _ = _turn("What is the heart?", state=BUTTON_CHOSEN, catalog=catalog, marker=ASSISTANT_TURN_ANSWER_REASON)
    assert "«Anatomy (LMS)»" in notice.text and "«مادة»" not in notice.text
    assert catalog.calls == ["plan", "titles"] and catalog.titled == [(ANATOMY,)]


def test_titles_are_read_only_for_chosen_courses_the_menu_cannot_name() -> None:
    # Still offered: the offered title names it, nothing is read.
    catalog = _TitledCatalog(offered=OFFERED)
    shown, _ = _turn("/مادتي", state=BUTTON_CHOSEN, catalog=catalog)
    assert "Anatomy" in shown.text and "titles" not in catalog.calls
    # Chosen from a listed menu: the snapshot names it, nothing is read.
    catalog = _TitledCatalog()
    listed, _ = _turn("/مواد", state=CHOSEN, catalog=catalog)
    assert "«Anatomy»" in listed.text and "titles" not in catalog.calls
    # A catalogue without the read (an older composition) still answers, as before.
    plain, _ = _turn("/مواد", state=BUTTON_CHOSEN, catalog=_Catalog(withdrawn=True))
    assert plain is not None


def test_the_resolver_reads_titles_without_an_identity_and_refuses_uncomposed() -> None:
    class _TitledManagement(_Management):
        def __init__(self) -> None:
            super().__init__()
            self.keys: list[tuple[str, ...]] = []

        def course_menu_titles(self, *, course_keys):
            self.keys.append(course_keys)
            return {ANATOMY: "Anatomy"}

    management = _TitledManagement()
    resolver = jobs._NativeLibraryActorResolver(
        identity_resolver=_Identity(LibraryIdentityDenied("enrolment ended")), expected_site="site.test",
        management=management,
    )
    assert resolver.course_menu_titles(course_keys=[ANATOMY]) == {ANATOMY: "Anatomy"}
    assert management.keys == [(ANATOMY,)] and management.actors == []
    bare = jobs._NativeLibraryActorResolver(identity_resolver=_Identity(None), expected_site="site.test")
    with pytest.raises(LibraryRetrievalUnavailable):
        bare.course_menu_titles(course_keys=(ANATOMY,))
