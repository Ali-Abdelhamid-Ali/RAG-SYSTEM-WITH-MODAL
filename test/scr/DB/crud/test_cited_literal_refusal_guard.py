"""Exercise actual repository validation before any DB call, never a mock persist."""
from uuid import uuid4
import pytest
from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.schemas.native_library import NativeAnswerDecision
from scr.stores.library.answer_contract import CITED_LITERAL_REFUSALS,is_canonical_cited_literal_refusal
from scr.stores.access import StudentAccessContext


def decision(**changes):
    value=dict(outcome='outside_sources',finish_reason='stop',citation_status='missing',valid_citation_count=0,unknown_citation_count=0,source_count=1,threshold_status='not_configured',post_processing_status='vector_baseline',query_status='deterministic_baseline',fallback_status='none',prompt_version='raven-native-library-answer-v8',cited_sentence_count=0,answer_sentence_count=2,sentence_count_overflow=False)
    return NativeAnswerDecision(**(value|changes))


@pytest.mark.parametrize('language',['en','ar'])
def test_actual_repository_allows_only_fixed_v8_refusal_to_reach_lease_guard(language,monkeypatch):
    repository=RagChatJobRepository(None);seen=[]
    class LeaseReached(Exception):pass
    def lease(**kwargs):seen.append(kwargs);raise LeaseReached()
    monkeypatch.setattr(repository,'_active_lease',lease)
    with pytest.raises(LeaseReached):repository.persist_native_answer_if_fenced(job_id=uuid4(),lease_fence=1,access=StudentAccessContext('synthetic.student@example.invalid','student',()),content=CITED_LITERAL_REFUSALS[language],answer_decision=decision())
    assert len(seen)==1 and seen[0]['state']=='generating'

@pytest.mark.parametrize('version',['v5','v6','v7'])
def test_exact_refusal_does_not_weaken_legacy_declaration_policy(version):
    with pytest.raises(ValueError,match='must open with its declaration'):
        RagChatJobRepository(None).persist_native_answer_if_fenced(job_id=uuid4(),lease_fence=1,access=StudentAccessContext('synthetic.student@example.invalid','student',()),content=CITED_LITERAL_REFUSALS['en'],answer_decision=decision(prompt_version='raven-native-library-answer-'+version))

@pytest.mark.parametrize('content',['An arbitrary uncited answer.',' '+CITED_LITERAL_REFUSALS['en'],CITED_LITERAL_REFUSALS['en']+' Extra claim.'])
def test_v8_arbitrary_or_modified_unprefixed_text_still_rejected_before_db(content):
    with pytest.raises(ValueError,match='must open with its declaration'):
        RagChatJobRepository(None).persist_native_answer_if_fenced(job_id=uuid4(),lease_fence=1,access=StudentAccessContext('synthetic.student@example.invalid','student',()),content=content,answer_decision=decision())


def test_no_source_general_knowledge_path_cannot_use_refusal_exception():
    value=decision(source_count=0,citation_status='not_applicable',fallback_status='no_context')
    assert not is_canonical_cited_literal_refusal(CITED_LITERAL_REFUSALS['en'],prompt_version=value.prompt_version,outcome=value.outcome,source_count=value.source_count,valid_citation_count=value.valid_citation_count,cited_sentence_count=value.cited_sentence_count)
