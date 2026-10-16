from types import SimpleNamespace
import pytest
from tools.fastapi_modal_validation import unpublished_no_context_probe as p
from tools.fastapi_modal_validation.scenario_profiles import profile,question_for_message,UNPUBLISHED_PROFILE

FIX={'site':'raven.localhost','owner_user_id':'a','channel':'own','lesson':'old','chapter':'chapter','course':'course','question_message_id':'initial'}

def test_profile_phase5_only_and_disabled_fixture_rejects():
    current=profile(FIX,'unpublished',question_profile=UNPUBLISHED_PROFILE)
    assert current['question_message_id']=='synthetic-unpublished-no-context-r1-question'
    assert current['question_message_id']!='synthetic-scenario-unpublished-question'
    assert question_for_message(FIX,current['question_message_id'],enabled=False)is None
    assert question_for_message(FIX,current['question_message_id'],enabled=True)==current
    for stage in ('deleted','revoked','baseline'):
        with pytest.raises(ValueError):profile(FIX,stage,question_profile=UNPUBLISHED_PROFILE)
    with pytest.raises(ValueError):profile(FIX,'unpublished',question_profile=UNPUBLISHED_PROFILE,second=True)


def values():
    current=profile(FIX,'unpublished',question_profile=UNPUBLISHED_PROFILE)
    job=str(p.s.deterministic_job_id(current['site'],current['channel'],current['question_message_id']))
    text=p.no_context_response(language='en')
    terminal={'job_id':job,'status':'delivered','terminal':{'outcome':'no_context'}}
    answer={'id':job,'state':'delivered','synthetic_answer':text,'answer_sha256':p.hashlib.sha256(text.encode()).hexdigest(),
        'sources':[],'internal_marker_absent':True,'decision':{'outcome':'no_context','source_count':0,'valid_citation_count':0,'unknown_citation_count':0}}
    return current,terminal,answer,{'state':'available','citations':[]}


def test_delivered_empty_available_citations_is_model_free_contract():
    p.verify_model_free(*values())

@pytest.mark.parametrize('bad',['pending','model','cited','invented'])
def test_pending_or_model_or_unverified_text_is_not_denial_proof(bad):
    c,t,a,ci=values()
    if bad=='pending':t['status']='pending'
    elif bad=='model':a['decision']['outcome']='model'
    elif bad=='cited':a['sources']=[{'cited':True}]
    else:a['synthetic_answer']='invented'
    with pytest.raises(Exception):p.verify_model_free(c,t,a,ci)


def test_old_only_never_calls_http_or_submits(monkeypatch,tmp_path):
    monkeypatch.setattr(p.s,'runtime_gate',lambda approved:None)
    monkeypatch.setattr(p.s,'fixture_read',lambda path:FIX)
    monkeypatch.setattr(p,'old_metadata',lambda fixture:{'state':'failed','failure_kind':'native_library_e2e_deadline_exceeded'})
    monkeypatch.setattr(p.httpx,'Client',lambda **kwargs:pytest.fail('no HTTP in old-only'))
    output=tmp_path/'old.json'
    p.run(SimpleNamespace(owner_approved_live=True,fixture=tmp_path/'fixture',receipt=output,action='old-only'))
    result=p.json.loads(output.read_text())
    assert result['new_submissions']==0 and result['status']=='OLD_JOB_METADATA_ONLY_NOT_DENIAL_PROOF'
