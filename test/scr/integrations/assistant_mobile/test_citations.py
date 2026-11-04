"""``MobileTurnCitationReader``: a delivered turn's displayed citations (moved from ``store.py`` in review-fix-a)."""

from __future__ import annotations

from uuid import uuid4

from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource
from scr.DB.models.retrieval_result import RetrievalResult
from scr.integrations.assistant_mobile.citations import MobileTurnCitationReader
from scr.integrations.assistant_mobile.service import TurnCitationReader
from scr.integrations.assistant_mobile.store import MobileTurnStore
from scr.shared.mobile_channel import mobile_message_id
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias
from test.scr.integrations.assistant_mobile.test_store import COURSE, SITE, USER, _job, _record, sessions  # noqa: F401


def test_the_reader_is_the_services_citation_port(sessions) -> None:
    assert isinstance(MobileTurnCitationReader(sessions), TurnCitationReader)


def test_citations_are_the_cited_published_rows_with_their_lms_names(sessions) -> None:
    store = MobileTurnStore(sessions)
    reader = MobileTurnCitationReader(sessions)
    record = _record()
    course_ref = canonical_lms_course_ref(COURSE)
    lesson_alias = lms_node_alias("lesson", "cornea")
    with sessions() as session, session.begin():
        session.add(_job(record))
        session.add(RagLibraryNode(source_system="lms", source_id=COURSE, local_alias=lms_node_alias("course", COURSE),
                                   kind="course", title="Eye anatomy", course_ref=course_ref))
        session.add(RagLibraryNode(source_system="lms", source_id="cornea", local_alias=lesson_alias, kind="lesson",
                                   title="Cornea", course_ref=course_ref))
        resources = []
        for title, state, lesson in (("Cornea notes", "published", lesson_alias), ("Withdrawn", "withdrawn", None),
                                     ("Book", "published", None)):
            resource = RagLibraryResource(scope="public", course_ref=course_ref, title=title, publication_state=state,
                                          lesson_ref=lesson, created_by_user_id="m")
            session.add(resource)
            resources.append(resource)
        session.flush()
        for rank, (resource, cited) in enumerate(zip(resources + [resources[0]], (True, True, True, False)), start=1):
            session.add(RetrievalResult(
                id=uuid4(), raven_owner_user_id=USER, raven_site=SITE, raven_channel_id=record.channel_id,
                raven_query_message_id=mobile_message_id(record.request_id), raven_source_revision=0,
                raven_provenance_key=f"{rank:064d}", rag_library_resource_id=resource.id, retrieval_request_id=uuid4(),
                provider="qdrant", collection_name="c", chunk_id=f"chunk-{rank}", selected_rank=rank, cited=cited,
            ))
    job = store.job(record)
    rows = reader.citations(job)
    assert [(row.rank, row.title, row.course, row.lesson) for row in rows] == [
        (1, "Cornea notes", COURSE, "cornea"),
        (3, "Book", COURSE, None),
    ]


def test_a_cited_private_file_shows_to_its_owner_only(sessions) -> None:
    """The asker's own file is a displayed citation; another user's never is."""

    store = MobileTurnStore(sessions)
    reader = MobileTurnCitationReader(sessions)
    record = _record()
    course_ref = canonical_lms_course_ref(COURSE)
    with sessions() as session, session.begin():
        session.add(_job(record))
        session.add(RagLibraryNode(source_system="lms", source_id=COURSE, local_alias=lms_node_alias("course", COURSE),
                                   kind="course", title="Eye anatomy", course_ref=course_ref))
        resources = []
        for title, owner, state in (("WHO World report on vision", USER, "private"),
                                    ("Someone else's notes", "other@example.invalid", "private"),
                                    ("My withdrawn file", USER, "deletion_pending")):
            resource = RagLibraryResource(scope="private", owner_user_id=owner, course_ref=course_ref, title=title,
                                          publication_state=state, created_by_user_id=owner)
            session.add(resource)
            resources.append(resource)
        session.flush()
        for rank, resource in enumerate(resources, start=1):
            session.add(RetrievalResult(
                id=uuid4(), raven_owner_user_id=USER, raven_site=SITE, raven_channel_id=record.channel_id,
                raven_query_message_id=mobile_message_id(record.request_id), raven_source_revision=0,
                raven_provenance_key=f"{rank:064d}", rag_library_resource_id=resource.id, retrieval_request_id=uuid4(),
                provider="qdrant", collection_name="c", chunk_id=f"chunk-{rank}", selected_rank=rank, cited=True,
            ))
    rows = reader.citations(store.job(record))
    assert [(row.rank, row.title, row.course, row.lesson) for row in rows] == [
        (1, "WHO World report on vision", COURSE, None),
    ]


def test_a_private_row_carries_its_file_id_and_no_lesson() -> None:
    from types import SimpleNamespace

    from scr.integrations.assistant_mobile.citations import _citation_row

    file_id = uuid4()
    row = SimpleNamespace(selected_rank=1, id=file_id, scope="private", title="Mine", course_ref="c1", lesson_ref=None)
    cited = _citation_row(row, courses={"c1": "eye-anatomy"}, lessons={}, chapters={})
    assert (cited.file_id, cited.course, cited.lesson, cited.chapter_number) == (str(file_id), "eye-anatomy", None, None)


def test_an_lms_lesson_row_carries_its_name_and_positions() -> None:
    from types import SimpleNamespace

    from scr.integrations.assistant_mobile.citations import _citation_row

    chapter = uuid4()
    lesson = SimpleNamespace(local_alias="l1", source_id="cornea", sort_order=3, parent_id=chapter)
    row = SimpleNamespace(selected_rank=1, id=uuid4(), scope="public", title="Book", course_ref="c1", lesson_ref="l1")
    cited = _citation_row(row, courses={"c1": "eye-anatomy"}, lessons={"l1": lesson}, chapters={chapter: 2})
    assert (cited.file_id, cited.lesson, cited.chapter_number, cited.lesson_number) == (None, "cornea", 2, 3)
