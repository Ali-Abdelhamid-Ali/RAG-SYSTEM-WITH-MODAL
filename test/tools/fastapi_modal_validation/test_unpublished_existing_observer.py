from types import SimpleNamespace
import json
import pytest
from tools.fastapi_modal_validation import unpublished_existing_observer as o
from test.tools.fastapi_modal_validation.test_unpublished_no_context_probe import values


def test_diagnostic_reads_status_citations_callback_without_question_post(monkeypatch):
    current,terminal,answer,citations=values()
    # Unit fixture job identity is replaced by the observer's single fixed ID.
    terminal['job_id']=o.JOB;answer['id']=o.JOB
    terminal['updated_at']='2026-10-16T04:31:46Z'
    terminal['terminal'].update(fallback_status='no_context',finish_reason=None)
    monkeypatch.setattr(o.s,'answer_record',lambda *a:answer)
    monkeypatch.setattr(o.p,'verify_model_free',lambda *a:None)
    monkeypatch.setattr(o.p,'no_generation',lambda *a:None)
    monkeypatch.setattr(o.s,'auxiliary',lambda *a:[{'id':'summary','state':'delivered','attempts':1}])
    paths=[]
    def signed(client,path,*args,**kwargs):
        paths.append(path)
        assert path!='/v1/raven/jobs'
        value=terminal if path.endswith('/status') else citations if path.endswith('/citations') else {'message':{'callbacks':[{'job_id':o.JOB,'reply_sha256':answer['answer_sha256']}]}}
        return SimpleNamespace(status_code=200,json=lambda:value)
    monkeypatch.setattr(o.s,'signed',signed)
    result,_,_=o.diagnostic(object(),current,{})
    assert all(result['stages'].values()) and len(paths)==3


def test_diagnostic_stage_failure_outputs_no_exception_body():
    stages={}
    def fail():raise ValueError('secret-fake-token')
    o.check(stages,'fixed_gate',fail)
    assert stages=={'fixed_gate':False} and 'secret' not in str(stages)


def test_readonly_run_never_initial_submits_or_retries(monkeypatch,tmp_path):
    current,terminal,answer,citations=values()
    current.update(site='raven.localhost',channel='synthetic-assistant-20261016',question_message_id='synthetic-unpublished-no-context-r1-question')
    monkeypatch.setattr(o.s,'runtime_gate',lambda approved:None)
    monkeypatch.setattr(o.s,'fixture_read',lambda path:current)
    monkeypatch.setattr(o.s,'profile',lambda *a,**k:current)
    original={'state':'STARTING_ONE_NEW_PHASE5_NO_RETRY','job_id':o.JOB,'profile':o.p.UNPUBLISHED_PROFILE,'question_message_id':current['question_message_id']}
    monkeypatch.setattr(o,'pinned_json',lambda *a:original)
    monkeypatch.setattr(o.s,'control_state',lambda client:{'synthetic':True,'revision':5,'phase':'unpublished'})
    monkeypatch.setattr(o,'diagnostic',lambda *a:({'stages':{'aux_all_delivered':True}},answer,{}))
    monkeypatch.setattr(o.s,'snapshot',lambda f:{})
    monkeypatch.setattr(o.p,'empty_scope',lambda *a:{'active_published_count':0})
    monkeypatch.setattr(o.s.gateway_metrics,'snapshot',lambda:{'counters':{},'process_start_time_seconds':1})
    monkeypatch.setattr(o.p,'old_metadata',lambda f:{'state':'delivered','generation_started_at':'observed-old-model'})
    monkeypatch.setattr(o.s,'signed',lambda *a,**k:pytest.fail('no submit in readonly diagnostic'))
    class Client:
        def __enter__(self):return self
        def __exit__(self,*a):pass
    monkeypatch.setattr(o.httpx,'Client',lambda **k:Client())
    args=SimpleNamespace(owner_approved_live=True,fixture=tmp_path/'fixture',original=tmp_path/'original',
        original_sha256='a'*64,receipt=tmp_path/'read.json',finish_existing=False,repeat_existing=False)
    o.run(args)
    result=json.loads((tmp_path/'read.json.result.json').read_text())
    assert result['initial_question_submissions']==0 and result['status']=='EXISTING_PHASE5_DIAGNOSTIC_ONLY_NOT_ACCEPTANCE'
    assert result['old_job_metadata']['state']=='delivered'
