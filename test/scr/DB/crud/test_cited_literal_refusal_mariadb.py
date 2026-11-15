"""Real disposable MariaDB fence/persist/readback; never touches runtime jobs."""
from hashlib import sha256
from uuid import uuid4
import pytest
from sqlalchemy.orm import Session
from scr.DB.crud.jobs import RagChatJobRepository,JobLeaseLost
from scr.DB.models import RagChatJob
from scr.stores.library.answer_contract import CITED_LITERAL_REFUSALS
from scr.stores.access import StudentAccessContext
from test.scr.DB.crud.test_cited_literal_refusal_guard import decision

@pytest.mark.non_rag_mariadb
@pytest.mark.parametrize('language',['en','ar'])
def test_owned_new_fenced_job_persists_canonical_refusal_without_model_or_delivery(migrated_native_schema,language):
    access=StudentAccessContext('synthetic.student@example.invalid','student',(),identity_epoch='a'*64)
    key=uuid4();site='synthetic-literal-persistence.test';channel='literal-refusal-'+key.hex;source='source-'+key.hex
    question='Synthetic repository representation check; no model is called.'
    content=CITED_LITERAL_REFUSALS[language];value=decision()
    assert str(key)!='50cb4f58-6539-55f8-9067-b1cc880d4d88'
    with Session(migrated_native_schema)as session:
        repository=RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(access=access,job_id=key,site=site,channel_id=channel,question_message_id=source,source_revision=0,question=question,question_digest=sha256(question.encode()).hexdigest(),raven_reply_message_id=None,global_queue_limit=100,owner_queue_limit=100)
        claim=repository.claim_next_generation(lease_seconds=30,native_only=True)
        assert claim is not None and claim.id==key
        repository.mark_generation_started(job_id=key,lease_fence=claim.lease_fence)
        with pytest.raises(JobLeaseLost):repository.persist_native_answer_if_fenced(job_id=key,lease_fence=claim.lease_fence+1,access=access,content=content,answer_decision=value)
        repository.persist_native_answer_if_fenced(job_id=key,lease_fence=claim.lease_fence,access=access,content=content,answer_decision=value)
        session.commit()
    with Session(migrated_native_schema)as session:
        row=session.get(RagChatJob,key)
        assert row is not None and row.state=='answered'and row.answer_content==content
        assert row.answer_content_digest==sha256(content.encode()).hexdigest()
        assert row.answer_decision_json==value.canonical_json and row.failure_kind is None and row.lease_expires_at is None
        assert(row.site,row.owner_user_id,row.channel_id,row.question_message_id)==(site,access.user_id,channel,source)
        session.rollback()
