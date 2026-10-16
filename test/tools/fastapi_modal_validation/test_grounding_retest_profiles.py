"""Offline amendment invariants; no real question/model submission."""
import copy
import pytest
from tools.fastapi_modal_validation import scenario_profiles as p,scenario_acceptance as s,validate as v
from scr.integrations.raven_job_contract import deterministic_job_id

FIXTURE=dict(site='raven.localhost',owner_user_id='synthetic@example.invalid',channel='synthetic-assistant',lesson='original-lesson',question_message_id='baseline',question='baseline')

def test_four_new_ids_preserve_question_owner_channel_and_deleted_phase():
    old=p.profile(FIXTURE,'deleted')
    rows=[p.profile(FIXTURE,'deleted',question_profile=name)for name in p.GROUNDING_PROFILES]
    assert len({old['question_message_id'],*(r['question_message_id']for r in rows)})==5
    assert len({deterministic_job_id(r['site'],r['channel'],r['question_message_id'])for r in [old,*rows]})==5
    for row in rows:
        assert row['question']==old['question'] and row['owner_user_id']==old['owner_user_id'] and row['channel']==old['channel']
        assert p.question_for_message(FIXTURE,row['question_message_id'],enabled=True)==row
        assert p.question_for_message(FIXTURE,row['question_message_id'],enabled=False)is None
    assert rows[0]['lesson']==rows[2]['lesson']==rows[3]['lesson']==p.NEW_LESSON and rows[1]['lesson']==FIXTURE['lesson']
    with pytest.raises(ValueError):p.profile(FIXTURE,'multichunk',question_profile=p.GROUNDING_PROFILES[0])
    with pytest.raises(ValueError):p.profile(FIXTURE,'deleted',question_profile=p.GROUNDING_PROFILES[0],second=True)


def test_fixed_removed_id_cannot_pass_with_empty_or_wrong_source_set():
    good={'resources':[dict(id=s.REMOVED_GROUNDING_RESOURCE,lms_source_key='File:'+s.NEW_FILE,publication_state='withdrawn',active_version_id=None)]}
    s.removed_grounding_resource_proof(good)
    for value in ({'resources':[]},{'resources':[dict(good['resources'][0],lms_source_key='File:other')]},{'resources':[dict(good['resources'][0],publication_state='published',active_version_id='active')]}):
        with pytest.raises(v.Refused):s.removed_grounding_resource_proof(value)


@pytest.mark.parametrize('name',p.GROUNDING_NEGATIVE_PROFILES)
def test_negative_requires_exact_refusal_no_citations_and_zero_cited_provenance(name):
    answer={'synthetic_answer':p.GROUNDING_REFUSAL,'sources':[{'resource_id':'notes','cited':False}],'decision':{'valid_citation_count':0,'outcome':'outside_sources'}}
    citations={'state':'available','citations':[]}
    s.verify_grounding_answer(name,answer,citations)
    for changed in [dict(answer,synthetic_answer='Revision 1 code A.'),dict(answer,sources=[{'resource_id':s.REMOVED_GROUNDING_RESOURCE,'cited':False}]),dict(answer,sources=[{'resource_id':'notes','cited':True}])]:
        with pytest.raises(v.Refused):s.verify_grounding_answer(name,changed,citations)
    with pytest.raises(v.Refused):s.verify_grounding_answer(name,answer,{'state':'available','citations':[{'title':'fake'}]})


def test_positive_needs_revision0_k100_and_human_page():
    answer={'synthetic_answer':'Revision 0, K100.\n📚 المصادر: Topics — ص 1','internal_marker_absent':True}
    s.verify_grounding_answer('multichunk_grounding_r1',answer,{'state':'available','citations':[{'title':'Topics','page_number_zero_based':0}]})
    for text in ('Revision 1, K100. 📚 ص 1','Revision 0, M100. 📚 ص 1','Revision 0, K100 [S1].','Revision 0, K100. 📚 Topics'):
        with pytest.raises(v.Refused):s.verify_grounding_answer('multichunk_grounding_r1',dict(answer,synthetic_answer=text),{'state':'available','citations':[{}]})


def test_monitor_900_seconds_450_polls_never_submits_or_retries(monkeypatch):
    clock=[0.0];seen=[]
    monkeypatch.setattr(s.time,'monotonic',lambda:clock[0]);monkeypatch.setattr(s.time,'sleep',lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    def pending(timeout):seen.append(timeout);return {'status':'pending'}
    with pytest.raises(v.Refused):s.wait_question_terminal(pending)
    assert len(seen)==450 and clock[0]==900 and all(0<value<=15 for value in seen)
    seen.clear();clock[0]=0
    def failed(timeout):seen.append(timeout);return {'status':'uncertain'}
    with pytest.raises(v.Refused):s.wait_question_terminal(failed)
    assert len(seen)==1


def test_negative_r2_has_fixed_new_id_and_keeps_original_profiles():
    new=p.profile(FIXTURE,'deleted',question_profile='deleted_grounding_r2')
    assert new['question_message_id']=='synthetic-deleted-grounding-r2-question'
    assert p.profile(FIXTURE,'deleted',question_profile='deleted_grounding_r1')['question_message_id']=='synthetic-deleted-grounding-r1-question'
    assert p.profile(FIXTURE,'deleted',question_profile='multichunk_grounding_r1')['question_message_id']=='synthetic-multichunk-grounding-r1-question'
    assert p.GROUNDING_NEGATIVE_PROFILES==('deleted_grounding_r1','deleted_grounding_r2','deleted_grounding_r3')
