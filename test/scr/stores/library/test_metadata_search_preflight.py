"""Real owned SQL predicates without leases, content, vectors or provider calls."""
from uuid import uuid4
import pytest
from sqlalchemy import create_engine,event,select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.base import Base
from scr.DB.models.rag_library import RagLibraryNode,RagLibraryResource,RagLibraryVersion,RagLibrarySearchLease
from scr.stores.library.management import LibraryManagementService
from scr.stores.library.contracts import LibraryActor,LibraryAccessDenied

@pytest.mark.parametrize('scope,published,owner,expected',[('public',True,None,True),('public',False,None,False),('private',True,'a',True),('private',True,'b','deny')])
def test_real_metadata_search_availability_no_leases_or_text(scope,published,owner,expected):
    engine=create_engine('sqlite://')
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine);course='course/'+'a'*64
    with factory.begin() as s:
        s.add(RagLibraryNode(source_system='lms',source_id='chapter',local_alias='chapter:a',kind='chapter',title='Chapter',course_ref=course))
        resource=RagLibraryResource(id=uuid4(),scope=scope,owner_user_id=owner,course_ref=course,chapter_ref='chapter:a',title='Book',created_by_user_id='a',publication_state='published' if published else 'unpublished')
        s.add(resource);s.flush()
        version=RagLibraryVersion(id=uuid4(),resource_id=resource.id,version_number=1,state='active',original_retention='retain',created_by_user_id='a',extracted_text='DO NOT READ CONTENT')
        s.add(version);s.flush();resource.active_version_id=version.id;rid=resource.id
    statements=[]
    event.listen(engine,'before_cursor_execute',lambda conn,cursor,statement,parameters,context,many:statements.append(statement))
    service=LibraryManagementService(factory);actor=LibraryActor('a',frozenset(),frozenset({course}))
    args=dict(actor=actor,course_ref=course,chapter_refs=frozenset({'chapter:a'}) if scope=='public' else frozenset(),private_resource_ids=frozenset({rid}) if scope=='private' else frozenset())
    if expected=='deny':
        with pytest.raises(LibraryAccessDenied):service.has_search_candidates(**args)
    else:assert service.has_search_candidates(**args)is expected
    assert all('extracted_text' not in sql.lower() and not sql.lstrip().upper().startswith(('INSERT','UPDATE','DELETE')) for sql in statements)
    with factory() as s:assert s.scalars(select(RagLibrarySearchLease)).all()==[]
    engine.dispose()
