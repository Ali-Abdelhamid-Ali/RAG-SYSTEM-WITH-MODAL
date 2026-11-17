"""Actual durable staging rechecks authorization after writing and on replay."""
import pytest
from uuid import UUID
from sqlalchemy import select,func
from scr.integrations.library_api import LibraryApiService
from scr.stores.library.contracts import LibraryAccessDenied,LibraryActor
from scr.DB.models.rag_library import RagLibraryJob,RagLibraryVersion,RagLibraryResource
from test.scr.integrations.test_library_api import runtime, _epoch


def arguments(actor):
    return dict(actor=actor,scope='private',course_ref='course/hash',chapter_ref=None,
        title='private',filename='notes.txt',content_type='text/plain',content=b'private notes',
        idempotency_key='browser-private-stage-proof')


def test_revocation_after_original_write_leaves_no_version_or_job(runtime):
    actor=LibraryActor('student',frozenset(),frozenset({'course/hash'}), identity_epoch=_epoch('student'))
    seen=[]; checks=[]
    def revoke():
        # The first check passes; the grant changes only after durable bytes exist.
        files = list(runtime.original_store._root.rglob('notes.txt'))
        checks.append(bool(files))
        if files:
            seen.extend(files)
            raise LibraryAccessDenied('revoked')
        return actor
    with pytest.raises(LibraryAccessDenied):
        LibraryApiService(runtime).stage_file(**arguments(actor),authorize_before_stage=revoke)
    assert checks == [False, True]
    assert seen
    with runtime.session_factory() as session:
        for model in (RagLibraryJob,RagLibraryVersion,RagLibraryResource):
            assert session.scalar(select(func.count()).select_from(model))==0
    assert all(not path.exists() for path in seen)
    remaining = [path for path in runtime.original_store._root.rglob('*') if path.is_file()]
    assert len(remaining) == 1
    assert remaining[0].parent == runtime.original_store._root / '.locks'
    assert remaining[0].suffix == '.lock'
    assert str(UUID(remaining[0].stem)) == remaining[0].stem


def test_replay_rechecks_course_grant_and_never_adds_another_job(runtime):
    actor=LibraryActor('student',frozenset(),frozenset({'course/hash'}), identity_epoch=_epoch('student'));service=LibraryApiService(runtime)
    accepted=service.stage_file(**arguments(actor),authorize_before_stage=lambda:actor)
    revoked=LibraryActor('student',frozenset(),frozenset({'another-course'}), identity_epoch=_epoch('student'))
    with pytest.raises(LibraryAccessDenied):
        service.stage_file(**arguments(actor),authorize_before_stage=lambda:revoked)
    with runtime.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(RagLibraryJob))==1
        assert session.get(RagLibraryJob,accepted.job_id).state=='pending'
