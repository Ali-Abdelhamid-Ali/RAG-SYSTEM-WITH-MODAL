"""Terminal epochs cannot recreate subject rows through delayed producers."""
from uuid import uuid4
import pytest
from sqlalchemy import select
from scr.DB.crud.job_claim_fence import discover_candidates, lock_fenced_candidate
from scr.DB.models.identity_retirement_operation import IdentityRetirementSubject
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence
from scr.integrations.assistant_mobile.question_image_reservation import reserve_image
from scr.stores.access.retirement_operation import RetirementOperationConflict
import test_retirement_completion_tombstone as tombstone_fixture


def test_stale_candidate_and_image_reservation_leave_no_raw_subject():
    fixture = tombstone_fixture.CompletionTombstoneTest()
    fixture.setUp()
    try:
        RagChatJob.__table__.create(fixture.engine)
        QuestionImageReservation.__table__.create(fixture.engine)
        binding = fixture.binding
        job_id = uuid4()
        with fixture.sessions.begin() as session:
            session.add(RagChatJob(id=job_id, job_key=uuid4().hex, kind='answer',
                site=binding['site'], owner_user_id=binding['owner_user_id'],
                owner_identity_epoch=binding['identity_epoch'], channel_id='channel',
                question_message_id='question'))
        statement = select(RagChatJob).where(RagChatJob.id == job_id)
        with fixture.sessions.begin() as session:
            candidate = discover_candidates(session, statement, limit=1)[0]
            assert lock_fenced_candidate(session, statement, candidate) is None
        with pytest.raises(RetirementOperationConflict):
            with fixture.sessions.begin() as session:
                reserve_image(session, site=binding['site'], owner_user_id=binding['owner_user_id'],
                    identity_epoch=binding['identity_epoch'], evidence=QuestionImageEvidence('mobile:' + 'a' * 64, 'mobile:' + str(uuid4()), 0))
        with fixture.sessions() as session:
            assert session.scalar(select(IdentityRetirementSubject.owner_user_id)) is None
            assert session.scalar(select(QuestionImageReservation.id)) is None
            assert session.get(RagChatJob, job_id).lease_fence == 0
    finally:
        fixture.doCleanups()
