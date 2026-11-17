"""Existing root identity and enum-only immutable SDK feedback, no network."""
from datetime import UTC,datetime
from types import SimpleNamespace
from uuid import UUID,uuid4
import copy,json
import pytest
from langsmith.utils import LangSmithNotFoundError
from scr.trace_langsmith import LangSmithTraceExporter,LangSmithSettings,build_langsmith_runs,job_root_run_id,StudentFeedbackRemoteConflict
from scr.trace_redaction import TraceRedactor
from scr.trace_export import build_job_trace
from test.scr.test_trace_export import record

OWNER=record().owner_user_id
KEY=b'k'*32
SETTINGS=SimpleNamespace(enabled=True,mode='identifiers_only',pseudonym_key=KEY)


def event():
    value=record()
    return dict(id=str(uuid4()),job_id=str(value.job_id),accepted_at=value.accepted_at,traceparent=value.traceparent,
        revision=1,rating='like',event_state='set',supersedes=None)

class Client:
    def __init__(self,e):
        self.project=uuid4();self.posts=[];self.feedback=None;self.ambiguous=False
        metadata=TraceRedactor.from_settings(SETTINGS).redact_attributes({'job_id':UUID(e['job_id'])})
        metadata['job_state']='delivered'
        metadata['student_pseudonym']=TraceRedactor.from_settings(SETTINGS).student_pseudonym(OWNER)
        self.root=dict(id=job_root_run_id(UUID(e['job_id']),e['traceparent'],e['accepted_at']),parent_run_id=None,session_id=self.project,extra={'metadata':metadata})
    def read_project(self,**kw):return dict(id=self.project)
    def read_run(self,*args,**kw):return self.root
    def read_feedback(self,id):
        if self.feedback is None:raise LangSmithNotFoundError('missing synthetic feedback')
        return self.feedback
    def create_feedback(self,**kwargs):
        self.posts.append(kwargs)
        self.feedback=dict(id=kwargs['feedback_id'],run_id=kwargs['run_id'],key=kwargs['key'],value=copy.deepcopy(kwargs['value']),score=None)
        if self.ambiguous:raise TimeoutError('SYNTHETIC PRIVATE ERROR')


def exporter(c):return LangSmithTraceExporter(LangSmithSettings(endpoint='https://api.smith.langchain.com',project='synthetic-owned',api_key='synthetic-private-key'),client_factory=lambda settings:c)

@pytest.mark.parametrize('traceparent',[None,'00-1234567890abcdef1234567890abcdef-1234567890abcdef-01'])
def test_identity_is_exactly_existing_langsmith_root_payload_with_microseconds(traceparent):
    from dataclasses import replace
    value=replace(record(),traceparent=traceparent,accepted_at=datetime(2026,10,16,2,3,4,987654,tzinfo=UTC))
    trace=TraceRedactor.from_settings(SETTINGS).redact_trace(build_job_trace(value))
    payload=build_langsmith_runs(trace,project_name='synthetic-owned')[0]
    assert payload['id']==job_root_run_id(value.job_id,traceparent,value.accepted_at)
    assert payload['id']==job_root_run_id(value.job_id,traceparent,value.accepted_at.replace(tzinfo=None))


def test_ambiguous_created_event_is_read_back_and_replay_never_creates_another():
    e=event();c=Client(e);c.ambiguous=True;x=exporter(c)
    x.deliver_student_feedback(e,SETTINGS,owner_user_id=OWNER);x.deliver_student_feedback(e,SETTINGS,owner_user_id=OWNER)
    assert len(c.posts)==1 and c.posts[0]['feedback_id']==UUID(e['id'])
    assert c.posts[0]['extend_trace_retention'] is False
    assert c.posts[0]['key']=='raven_student_feedback_event'and 'score'not in c.posts[0]
    assert c.posts[0]['value']==dict(revision=1,state='set',rating='like',supersedes=None)
    assert'PRIVATE'not in json.dumps(c.posts,default=str)

@pytest.mark.parametrize('field',['id','session_id','parent_run_id','job_id'])
def test_wrong_remote_root_project_parent_or_job_never_posts(field):
    e=event();c=Client(e)
    if field=='job_id':c.root['extra']['metadata']['job_id']=str(uuid4())
    else:c.root[field]=uuid4()
    with pytest.raises(StudentFeedbackRemoteConflict):exporter(c).deliver_student_feedback(e,SETTINGS,owner_user_id=OWNER)
    assert c.posts==[]


def test_conflicting_existing_feedback_is_not_overwritten():
    e=event();c=Client(e);x=exporter(c);x.deliver_student_feedback(e,SETTINGS,owner_user_id=OWNER)
    c.feedback['value']['rating']='dislike'
    with pytest.raises(StudentFeedbackRemoteConflict):x.deliver_student_feedback(e,SETTINGS,owner_user_id=OWNER)
    assert len(c.posts)==1


def test_clear_is_enum_tombstone_with_no_numeric_rating_or_score():
    e=event();e.update(revision=3,event_state='cleared',rating=None,supersedes=str(uuid4()))
    c=Client(e);exporter(c).deliver_student_feedback(e,SETTINGS,owner_user_id=OWNER)
    assert c.posts[0]['value']==dict(revision=3,state='cleared',rating=None,supersedes=e['supersedes'])
    assert'score'not in c.posts[0]and'comment'not in c.posts[0]and'correction'not in c.posts[0]


def test_scope_changes_for_project_endpoint_auth_key_and_pseudonym_key():
    e=event();c=Client(e);base=exporter(c).student_feedback_scope(SETTINGS)
    for settings in [LangSmithSettings(endpoint='https://api.smith.langchain.com',project='changed',api_key='synthetic-private-key'),LangSmithSettings(endpoint='https://example.invalid',project='synthetic-owned',api_key='synthetic-private-key'),LangSmithSettings(endpoint='https://api.smith.langchain.com',project='synthetic-owned',api_key='changed-key')]:
        assert LangSmithTraceExporter(settings,client_factory=lambda _:c).student_feedback_scope(SETTINGS)!=base
    assert exporter(c).student_feedback_scope(SimpleNamespace(pseudonym_key=b'z'*32))!=base


def test_real_installed_sdk_serializes_dictionary_event_without_score(monkeypatch):
    from langsmith import Client as ActualClient
    from langsmith.schemas import LangSmithInfo
    from requests import Response
    payloads=[]
    monkeypatch.setattr(ActualClient,'info',property(lambda _:LangSmithInfo(version='0.0.0',batch_ingest_config={})))
    def request(self,method,path,**kwargs):
        assert method=='POST'and path=='/feedback'
        payloads.append(json.loads(kwargs['request_kwargs']['data']));r=Response();r.status_code=200;r._content=b'{}';return r
    monkeypatch.setattr(ActualClient,'request_with_retries',request)
    client=ActualClient(api_url='https://example.invalid',api_key='synthetic-only',auto_batch_tracing=False)
    try:
        client.create_feedback(run_id=uuid4(),key='raven_student_feedback_event',value=dict(revision=3,state='cleared',rating=None,supersedes=None),feedback_id=uuid4(),session_id=str(uuid4()),stop_after_attempt=1)
    finally:client.close()
    assert len(payloads)==1 and'score'not in payloads[0]
    assert payloads[0]['value']==dict(revision=3,state='cleared',rating=None,supersedes=None)


def test_prechange_ast_generated_identity_fixtures_remain_exact():
    from pathlib import Path
    fixture=json.loads((Path(__file__).parent/'fixtures/student_feedback_root_identity_legacy.json').read_text())
    assert len(fixture['provenance'])==2
    for case in fixture['cases']:
        assert str(job_root_run_id(UUID(case['job_id']),case['traceparent'],datetime.fromisoformat(case['accepted_at'])))==case['root_run_id']


def test_sdk_feedback_exception_body_never_reaches_logs(monkeypatch,caplog):
    from langsmith import Client as ActualClient
    from langsmith.schemas import LangSmithInfo
    exporter(Client(event()))  # installs the narrow SDK feedback-error filter
    monkeypatch.setattr(ActualClient,'info',property(lambda _:LangSmithInfo(version='0.0.0',batch_ingest_config={})))
    def broken(self,*args,**kwargs):raise RuntimeError('SYNTHETIC_SECRET_CREDENTIAL_AND_DETAIL')
    monkeypatch.setattr(ActualClient,'request_with_retries',broken)
    client=ActualClient(api_url='https://example.invalid',api_key='synthetic-only',auto_batch_tracing=False)
    try:
        with pytest.raises(RuntimeError):client.create_feedback(run_id=uuid4(),session_id=str(uuid4()),key='raven_student_feedback_event',value={'state':'cleared'},feedback_id=uuid4(),stop_after_attempt=1)
    finally:client.close()
    assert 'SYNTHETIC_SECRET'not in caplog.text


@pytest.mark.parametrize('revision',[1.0,True])
def test_remote_event_revision_is_not_loosely_coerced(revision):
    e=event();c=Client(e);x=exporter(c);x.deliver_student_feedback(e,SETTINGS,owner_user_id=OWNER)
    c.feedback['value']['revision']=revision
    with pytest.raises(StudentFeedbackRemoteConflict):x.deliver_student_feedback(e,SETTINGS,owner_user_id=OWNER)
    assert len(c.posts)==1
