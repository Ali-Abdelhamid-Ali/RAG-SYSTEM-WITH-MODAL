"""Harness through actual pre-parse auth middleware and actual public DTOs.
SQL/Qdrant/replay persistence are explicit doubles; no real network or models.
"""
import hashlib
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch
import httpx
import pytest
from fastapi import FastAPI
from scr.integrations.service_auth import SignedServiceAuthMiddleware
from scr.integrations.raven_chat_service import RavenJobStatusRequest,RavenJobStatusResponse,RavenLibraryCitationsResponse
from scr.integrations.raven_job_contract import RavenJobAccepted
from scr.shared.service_auth import ServiceAuthSettings,ServiceKey,ServicePurpose,sign_service_request,MAX_SIGNED_BODY_BYTES
from tools.fastapi_modal_validation import job_probe as j,validate as v

@pytest.mark.parametrize('mode',['new','observe-existing','repeat-existing'])
def test_harness_actual_middleware_requires_jobs_and_recovery_never_initial_posts(tmp_path,monkeypatch,mode):
    bundle=tmp_path/'bundle';v.offline(bundle,'synthetic-http-contract');fixture=v.fixture_read(bundle/'fixture.json')
    job=str(j.deterministic_job_id(fixture['site'],fixture['channel'],fixture['question_message_id']))
    reply=str(j.deterministic_reply_id(fixture['site'],fixture['channel'],fixture['question_message_id']))
    auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='api:8000',keys=tuple(ServiceKey('synthetic-'+p.value,p,fixture['site'],b'k'*32) for p in [ServicePurpose.JOBS,ServicePurpose.CHAT_METADATA,ServicePurpose.NATIVE_READ]),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
    class Replay:
        async def consume(self,**kwargs):return True
    app=FastAPI();app.state.raven_service_auth_settings=auth;app.state.raven_service_auth_replay_store=Replay();app.state.raven_chat_settings=N(site=fixture['site'],service_token='s'*32)
    app.add_middleware(SignedServiceAuthMiddleware,maximum_bytes=MAX_SIGNED_BODY_BYTES)
    paths=[]
    @app.post('/v1/raven/jobs',response_model=RavenJobAccepted)
    async def submit(payload:dict):
        paths.append('/jobs');return dict(job_id=job,reply_message_id=reply,status='delivered',source_revision=0)
    @app.post('/v1/raven/jobs/status',response_model=RavenJobStatusResponse)
    async def status(payload:RavenJobStatusRequest):
        paths.append('/status');return dict(job_id=job,status='delivered',updated_at='2026-10-16T00:00:00Z',terminal={'outcome':'model','finish_reason':'stop','fallback_status':'none'})
    @app.post('/v1/raven/jobs/citations',response_model=RavenLibraryCitationsResponse)
    async def citations(payload:RavenJobStatusRequest):
        paths.append('/citations');return {'citations':[{'label':'S1','title':'SYNTHETIC PDF','rank':1,'scope':'public','page_number_zero_based':0}]}
    @app.post('/api/method/raven_chat_bridge.native_reader.validation_fixture_state')
    async def callback(payload:dict):return {'message':{'callbacks':[{'job_id':job,'attempts':1}]}}
    Client=httpx.Client
    def forward(request):
        async def invoke():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
                response=await client.post(str(request.url),content=request.content,headers=request.headers)
                return httpx.Response(response.status_code,headers=response.headers,content=response.content)
        return asyncio.run(invoke())
    transport=httpx.MockTransport(forward)
    # Prove the old purpose is denied by the actual middleware before handlers.
    with Client(transport=transport) as client:
        for suffix in ['status','citations']:
            url='http://api:8000/v1/raven/jobs/'+suffix
            payload={'owner_user_id':fixture['owner_user_id'],'channel_id':fixture['channel'],'question_message_id':fixture['question_message_id'],'source_revision':0}
            body=json.dumps(payload).encode();headers=sign_service_request(settings=auth,purpose=ServicePurpose.CHAT_METADATA,site=fixture['site'],method='POST',transport_url=url,body=body,owner_user_id=fixture['owner_user_id'],channel_id=fixture['channel'])
            assert client.post(url,content=body,headers=headers).status_code==401
    assert paths==[]
    before={'resources':[{'id':'r','active_version_id':'v','publication_state':'published'}],'versions':[{'id':'v'}],'index_jobs':[{'id':'index1','attempts':1}],'qdrant_points':{'university_materials':2},'answer_jobs':[]}
    after={**before,'answer_jobs':[{'id':job,'state':'delivered','attempts':1,'reply_message_id':None,'raven_reply_message_id':reply}]}
    summary=[{'id':'summary','kind':'summary','state':'delivered','attempts':1}]
    kwargs={};snapshots=[before,after,after];aux=[[],summary,summary]
    if mode!='new':
        original=tmp_path/'original.json';v.write_new(original,{'state':'STARTING_NO_RETRY','run_id':fixture['run_id'],'before':before})
        kwargs={'original_reservation':original,'repeat_existing':mode=='repeat-existing','original_sha256':hashlib.sha256(original.read_bytes()).hexdigest()};snapshots=[after,after,after];aux=[summary,summary,summary]
    monkeypatch.setenv('VALIDATION_EXCLUSIVE_GATEWAY','true')
    with patch.object(j,'scoped_snapshot',side_effect=snapshots),patch.object(j,'auxiliary_state',side_effect=aux),patch.object(j.gateway_metrics,'snapshot',return_value={'process_start_time_seconds':1,'counters':{}}),patch.object(ServiceAuthSettings,'from_environment',return_value=auth),patch.object(httpx,'Client',side_effect=lambda **kw:Client(transport=transport,**kw)),patch.object(j.time,'sleep'):
        result=j.run(fixture,tmp_path/'new-observation.json',True,**kwargs)
    assert paths.count('/jobs')=={'new':2,'observe-existing':0,'repeat-existing':1}[mode]
    assert '/status' in paths and '/citations' in paths
    assert result['initial_question_posted_by_this_run']==(mode=='new')
    assert result['repeat_requested']==(mode!='observe-existing')
    if mode!='new':assert result['initial_job_gateway_delta']=='NOT_RECORDED_BY_ORIGINAL_ATTEMPT'
    assert result['citations']['state']=='available' # Actual DTO default serialization.
    if mode=='observe-existing':assert result['repeat_same_job'] is None and result['repeat_upstream_dispatch_delta'] is None

def test_recovery_wrong_original_hash_denies_before_any_current_db_or_http(tmp_path,monkeypatch):
    bundle=tmp_path/'bundle';v.offline(bundle,'synthetic-wrong-proof');fixture=v.fixture_read(bundle/'fixture.json')
    original=tmp_path/'original.json';v.write_new(original,{'state':'STARTING_NO_RETRY','run_id':fixture['run_id'],'before':{'answer_jobs':[]}})
    monkeypatch.setenv('VALIDATION_EXCLUSIVE_GATEWAY','true')
    with patch.object(j,'scoped_snapshot') as snapshot:
        with pytest.raises(v.Refused):j.run(fixture,tmp_path/'new.json',True,original_reservation=original,original_sha256='0'*64)
        snapshot.assert_not_called()
    assert not (tmp_path/'new.json').exists()
