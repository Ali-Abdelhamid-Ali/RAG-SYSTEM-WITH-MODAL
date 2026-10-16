"""Actual durable staging rechecks authorization after writing and on replay."""
import pytest
from sqlalchemy import select,func
from scr.integrations.library_api import LibraryApiService
from scr.stores.library.contracts import LibraryAccessDenied,LibraryActor
from scr.DB.models.rag_library import RagLibraryJob,RagLibraryVersion,RagLibraryResource
from test.scr.integrations.test_library_api import runtime


def arguments(actor):
    return dict(actor=actor,scope='private',course_ref='course/hash',chapter_ref=None,
        title='private',filename='notes.txt',content_type='text/plain',content=b'private notes',
        idempotency_key='browser-private-stage-proof')


def test_revocation_after_original_write_leaves_no_version_or_job(runtime):
    actor=LibraryActor('student',frozenset(),frozenset({'course/hash'}));seen=[]
    def revoke():
        # The authorization boundary runs after the durable original exists.
        seen.extend(runtime.original_store._root.rglob('notes.txt'))
        raise LibraryAccessDenied('revoked')
    with pytest.raises(LibraryAccessDenied):
        LibraryApiService(runtime).stage_file(**arguments(actor),authorize_before_stage=revoke)
    assert seen
    with runtime.session_factory() as session:
        for model in (RagLibraryJob,RagLibraryVersion,RagLibraryResource):
            assert session.scalar(select(func.count()).select_from(model))==0
    assert not any(path.is_file() for path in runtime.original_store._root.rglob('*'))


def test_replay_rechecks_course_grant_and_never_adds_another_job(runtime):
    actor=LibraryActor('student',frozenset(),frozenset({'course/hash'}));service=LibraryApiService(runtime)
    accepted=service.stage_file(**arguments(actor),authorize_before_stage=lambda:actor)
    revoked=LibraryActor('student',frozenset(),frozenset({'another-course'}))
    with pytest.raises(LibraryAccessDenied):
        service.stage_file(**arguments(actor),authorize_before_stage=lambda:revoked)
    with runtime.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(RagLibraryJob))==1
        assert session.get(RagLibraryJob,accepted.job_id).state=='pending'
