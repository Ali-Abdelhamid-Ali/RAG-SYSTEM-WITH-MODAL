"""Local SQL authorization and immutable selection; no providers or university data."""
from datetime import datetime, UTC
from types import SimpleNamespace
from uuid import uuid4
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource, RagLibraryVersion
from scr.DB.schemas.native_library import NativeLibraryCourseSelection, NativeLibrarySelection
from scr.integrations.raven_job_contract import RavenLibrarySelectionRequest
from scr.stores.library.contracts import LibraryActor, LibraryAccessDenied, canonical_lms_course_ref
from scr.stores.library.management import LibraryManagementService
from scr.stores.library.core import LibraryRepository
from scr.stores.library.lms_import import lms_node_alias

COURSE = canonical_lms_course_ref('synthetic-course-a')
OTHER = canonical_lms_course_ref('synthetic-course-b')
LESSON = lms_node_alias('lesson', 'synthetic-lesson-a')
SECOND = lms_node_alias('lesson', 'synthetic-lesson-b')
CHAPTER = lms_node_alias('chapter', 'synthetic-chapter-a')
ACTOR = LibraryActor('synthetic-student', frozenset(), frozenset({COURSE}))

@pytest.fixture
def local_library(monkeypatch):
    engine = create_engine('sqlite://')
    for model in (RagLibraryNode, RagLibraryResource, RagLibraryVersion):
        model.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as s:
        s.add(RagLibraryNode(source_system='lms', source_id='synthetic-course-a',
            source_context='LMS Course', local_alias='native-course-a', kind='course',
            title='Synthetic native course', course_ref=COURSE))
        parent = RagLibraryNode(id=uuid4(), source_system='lms', source_id='chapter-a',
            local_alias=CHAPTER, kind='chapter', title='Synthetic chapter', course_ref=COURSE)
        other_parent = RagLibraryNode(id=uuid4(), source_system='lms', source_id='chapter-b',
            local_alias='chapter-other', kind='chapter', title='Other chapter', course_ref=OTHER)
        s.add_all([parent, other_parent]);s.flush()
        s.add_all([RagLibraryNode(source_system='lms', source_id='synthetic-lesson-a' if alias == LESSON else 'synthetic-lesson-b', source_context='Course Lesson', local_alias=alias,
            kind='lesson', title='Synthetic lesson', parent_id=parent.id, course_ref=COURSE)
            for alias in (LESSON, SECOND)])
        s.add(RagLibraryNode(source_system='lms', source_id='foreign',local_alias='foreign-lesson',
            kind='lesson',title='Foreign',parent_id=other_parent.id,course_ref=OTHER))
        for name, lesson, chapter, scope, publication in (
            ('chosen', LESSON, CHAPTER, 'public', 'published'),
            ('sibling', SECOND, CHAPTER, 'public', 'published'),
            ('draft', LESSON, CHAPTER, 'public', 'draft'),
            ('wrong-parent', LESSON, 'chapter-other', 'public', 'published'),
            ('private-peer', LESSON, CHAPTER, 'private', 'published'),
        ):
            rid, vid = uuid4(), uuid4()
            s.add(RagLibraryResource(id=rid, scope=scope,owner_user_id='peer' if scope=='private' else None,
                course_ref=COURSE,chapter_ref=chapter,lesson_ref=lesson,title=name,
                publication_state=publication,active_version_id=vid,created_by_user_id='synthetic-staff',
                created_at=datetime.now(UTC),updated_at=datetime.now(UTC)))
            s.add(RagLibraryVersion(id=vid,resource_id=rid,version_number=1,state='active',
                original_retention='academic_ephemeral',created_by_user_id='synthetic-staff',
                created_at=datetime.now(UTC)))
    # Keep real SQL catalog/resource/version authorization. Only lease storage
    # is replaced: SQLite does not implement MariaDB's lease locking semantics.
    monkeypatch.setattr(LibraryRepository, 'acquire_search_lease', lambda *a, **kw: SimpleNamespace(id=uuid4()))
    monkeypatch.setattr(LibraryRepository, 'acquire_search_leases',
        lambda self, *, pairs, **kw: {resource_id: SimpleNamespace(id=uuid4()) for resource_id, _ in pairs})
    return LibraryManagementService(factory), factory

def test_lesson_snapshot_round_trip_keeps_legacy_bytes_and_digest():
    legacy=NativeLibrarySelection.from_values(course_ref=COURSE,chapter_refs=[CHAPTER])
    assert 'lesson_refs' not in legacy.canonical_json
    assert NativeLibrarySelection.from_canonical_json(legacy.canonical_json).digest == legacy.digest
    req=RavenLibrarySelectionRequest(course_ref=COURSE,lesson_refs=[LESSON])
    selected=NativeLibrarySelection.from_course_selections(course_selections=[
        NativeLibraryCourseSelection.from_values(course_ref=req.course_ref,lesson_refs=req.lesson_refs)])
    assert NativeLibrarySelection.from_canonical_json(selected.canonical_json)==selected
    assert selected.course_entries[0].lesson_refs == (LESSON,)
    assert selected.digest != legacy.digest

def test_sql_filters_lesson_not_sibling_private_draft_or_wrong_parent(local_library):
    service,factory=local_library
    selection=service.validate_native_raven_selection(actor=ACTOR,course_ref=COURSE,
        chapter_refs=[CHAPTER],private_resource_ids=[],lesson_refs=[LESSON])
    assert selection.course_entries[0].lesson_refs==(LESSON,)
    for _ in range(2):
        candidates=service.acquire_search_candidates(actor=ACTOR,course_ref=COURSE,holder='synthetic-job',
            chapter_refs=frozenset({CHAPTER}),private_resource_ids=frozenset(),lesson_refs=frozenset({LESSON}))
        with factory() as s:
            assert [s.get(RagLibraryResource,c.resource_id).title for c in candidates]==['chosen']

@pytest.mark.parametrize('lesson,chapters', [('foreign-lesson',[]), ('raw-LMS-name',[]),(LESSON,['chapter-other'])])
def test_foreign_raw_or_misparented_lesson_denied(local_library,lesson,chapters):
    service,_=local_library
    with pytest.raises(LibraryAccessDenied):
        service.validate_native_raven_selection(actor=ACTOR,course_ref=COURSE,
            chapter_refs=chapters,private_resource_ids=[],lesson_refs=[lesson])

def test_revoked_grant_or_deleted_lesson_denied_at_retrieval(local_library):
    service,factory=local_library
    with pytest.raises(LibraryAccessDenied):
        service.acquire_search_candidates(actor=LibraryActor('synthetic-student',frozenset(),frozenset()),
            course_ref=COURSE,holder='synthetic-job',chapter_refs=frozenset(),
            private_resource_ids=frozenset(),lesson_refs=frozenset({LESSON}))
    with factory.begin() as s:
        from sqlalchemy import delete
        s.execute(delete(RagLibraryNode).where(RagLibraryNode.local_alias==LESSON))
    with pytest.raises(LibraryAccessDenied):
        service.acquire_search_candidates(actor=ACTOR,course_ref=COURSE,holder='synthetic-job',
            chapter_refs=frozenset(),private_resource_ids=frozenset(),lesson_refs=frozenset({LESSON}))

def test_final_human_citations_keep_scientific_s1_and_known_page_metadata():
    from dataclasses import replace
    from scr.stores.library.retrieval_context import LibrarySource, apply_cited_sources_block
    from scr.DB.schemas.native_library import strip_cited_sources_block
    source=LibrarySource(label='S1',resource_id=uuid4(),version_id=uuid4(),course_ref=COURSE,
        chapter_ref=CHAPTER,scope='public',owner_user_id=None,point_id=uuid4(),
        native_lms_course_id='synthetic-course-a',native_lms_lesson_id='synthetic-lesson-a',
        collection_name='university_materials',chunk_index=0,page=3,score=.9,text='Synthetic text',
        text_digest='a'*64,source_name='synthetic-book.pdf',resource_title='كتاب اصطناعي',
        course_title='مقرر اصطناعي',chapter_title='فصل اصطناعي',lesson_title='درس اصطناعي',component='document')
    raw='S1 and S2 heart sounds. Evidence [S1].'
    rendered=apply_cited_sources_block(raw,sources=[source],cited_labels=['S1'])
    assert 'S1 and S2 heart sounds' in rendered and '[S1]' not in rendered
    # Book and page only (2026-11-01): the course, chapter and lesson are not shown.
    assert rendered.endswith('• {{1}}كتاب اصطناعي — ص 4') and 'Evidence {{1}}.' in rendered
    for title in ('مقرر اصطناعي','فصل اصطناعي','درس اصطناعي'):
        assert title not in rendered
    assert raw.endswith('[S1].')  # raw model string and immutable source label unchanged
    assert source.label=='S1'
    notes=replace(source,page=None,pages=(),component='notes',source_name='notes.txt')
    unknown=apply_cited_sources_block('Unknown [S99].',sources=[notes],cited_labels=[])
    assert unknown=='Unknown .' # no source invented and no internal token displayed
    text=apply_cited_sources_block('Notes [S1].',sources=[notes],cited_labels=['S1'])
    assert 'ص ' not in text and 'شريحة' not in text
    slides=replace(source,source_name='synthetic-slides.pptx',component='slides',page=6,pages=(6,))
    assert 'شريحة 7' in apply_cited_sources_block('Slide [S1].',sources=[slides],cited_labels=['S1'])
    assert '📚 المصادر' not in strip_cited_sources_block(rendered)

def test_repeated_question_only_embeds_query_and_reads_preindexed_version(local_library):
    from types import SimpleNamespace as _Embedding
    from scr.stores.library.search_pipeline import HybridLibrarySearchPipeline
    from scr.stores.library.qdrant import VECTOR_SIZE
    from sqlalchemy import event
    service,factory=local_library
    question='synthetic question about one selected lesson'
    calls=[]; reads=[]; sql=[]
    class QueryEmbedder:
        def embed_texts(self,texts,*,timeout_seconds=120):
            calls.extend(texts)
            assert texts==[question]  # no extracted document/chunks enter query provider
            return [_Embedding(dense=(0.25,)*VECTOR_SIZE,sparse_indices=(),sparse_values=())]
    class ReadOnlyQdrant:
        def search_authorized_versions(self,**kwargs):
            reads.append(kwargs)
            return []
    pipeline=HybridLibrarySearchPipeline(qdrant=ReadOnlyQdrant(),embedder=QueryEmbedder())
    engine=factory.kw['bind']
    def capture(_conn,_cursor,statement,*_):sql.append(statement)
    event.listen(engine,'before_cursor_execute',capture)
    for _ in range(2):
        candidates=service.acquire_search_candidates(actor=ACTOR,course_ref=COURSE,holder='synthetic-job',
            chapter_refs=frozenset(),private_resource_ids=frozenset(),lesson_refs=frozenset({LESSON}))
        assert len(candidates)==1
        pipeline.search(query=question,candidates=candidates,owner_user_id=ACTOR.owner_user_id)
    assert calls==[question,question] and len(reads)==2
    assert reads[0]['authorized_versions']==reads[1]['authorized_versions']
    assert not any(s.lstrip().upper().startswith(('INSERT','UPDATE','DELETE')) for s in sql)
    # This is local SQL + production search orchestration with read-only fake Qdrant,
    # not actual GPU/indexing proof; the authorized integration runner covers that.

def test_structured_ranges_render_human_but_free_text_medical_ranges_survive():
    import json
    from dataclasses import replace
    from scr.stores.library.answer_contract import parse_structured_answer, canonicalize_validated_citation_markers
    from scr.stores.library.retrieval_context import LibrarySource, apply_cited_sources_block
    source=LibrarySource(label='S1',resource_id=uuid4(),version_id=uuid4(),course_ref=COURSE,
        chapter_ref=CHAPTER,scope='public',owner_user_id=None,point_id=uuid4(),
        native_lms_course_id='synthetic-course-a',native_lms_lesson_id='synthetic-lesson-a',
        collection_name='university_materials',chunk_index=0,page=0,score=.9,text='Synthetic',
        text_digest='a'*64,source_name='one.pdf',resource_title='Book One',component='document')
    sources=[source,replace(source,label='S2',resource_title='Book Two',page=1,pages=(1,)),replace(source,label='S3',resource_title='Book Three',page=2,pages=(2,))]
    parsed=parse_structured_answer(json.dumps({'kind':'answer','text':'Evidence [S1-S3].','citations':['S1','S2','S3']}),sent_source_labels=('S1','S2','S3'))
    rendered=apply_cited_sources_block(canonicalize_validated_citation_markers(parsed.text,cited_labels=parsed.inline_citation_labels),sources=sources,cited_labels=parsed.inline_citation_labels)
    assert '[S' not in rendered
    assert all(title in rendered for title in ('Book One','Book Two','Book Three','ص 1','ص 2','ص 3'))
    assert parsed.text=='Evidence [S1-S3].' and parsed.inline_citation_labels==('S1','S2','S3')
    plain=apply_cited_sources_block('S1 and S2 sounds; roots [S2-S4]. Evidence [S1].',sources=sources,cited_labels=['S1'])
    assert 'S1 and S2 sounds; roots [S2-S4].' in plain
    assert '[S1]' not in plain

@pytest.mark.parametrize('marker',['[S1,S999]','[S1، S999]','[ S999 ]','[S01,S02]'])
def test_plain_mixed_unknown_groups_never_leak_or_invent_source(marker):
    from scr.stores.library.retrieval_context import apply_cited_sources_block
    rendered=apply_cited_sources_block('Claim '+marker+'.',sources=[],cited_labels=[])
    assert rendered=='Claim .'
    assert 'المصادر' not in rendered and 'S999' not in rendered
