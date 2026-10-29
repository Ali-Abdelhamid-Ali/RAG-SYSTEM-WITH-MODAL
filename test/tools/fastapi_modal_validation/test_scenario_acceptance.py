"""Offline probe guards and actual request schemas; no runtime acceptance claim."""
import copy
import json
from pathlib import Path
import httpx
import pytest
from tools.fastapi_modal_validation import scenario_acceptance as s,validate as v
from scr.shared.service_auth import ServiceAuthSettings,ServiceKey,ServicePurpose
from scr.integrations.raven_job_contract import RavenJobRequest


def row(source,id='resource',version='version'):
    return {'id':id,'lms_source_key':source,'active_version_id':version,'publication_state':'published'}


def state(rows):
    return {'resources':rows,'versions':[{'id':r['active_version_id'],'resource_id':r['id'],'text_digest':'a','indexed_text_digest':'a','original_digest':'a','index_profile':'hybrid-v1','manifest':None} for r in rows],
        'jobs':[{'id':'job-'+r['id'],'resource_id':r['id'],'attempts':1} for r in rows],
        'points':[{'resource_id':r['id'],'version_id':r['active_version_id'],'count':1} for r in rows]}


def test_changed_stage_refuses_document_work_for_unchanged_resource(monkeypatch):
    base=state([row('File:'+s.BASE_FILE,'unchanged','v1'),row('File:'+s.NEW_FILE,'changed','v2')])
    after=copy.deepcopy(base);after['resources'][1]['active_version_id']='v3';after['versions'][1].update(id='v3',original_digest='b');after['points'][1]['version_id']='v3'
    monkeypatch.setattr(s,'assert_published',lambda st,key,**kw:(st['resources'][1],st['versions'][1]))
    assert s.compare(base,after,'changed')['unchanged_resources_document_work_equal']
    after['jobs'][0]['attempts']=2
    with pytest.raises(v.Refused):s.compare(base,after,'changed')


def test_delete_stage_never_counts_still_published_target_as_invalidated():
    base=state([row('File:'+s.NEW_FILE)])
    with pytest.raises(v.Refused):s.compare(base,base,'deleted')
    after=copy.deepcopy(base);after['resources'][0].update(publication_state='withdrawn',active_version_id=None)
    assert s.compare(base,after,'deleted')['no_physical_purge_claim']


def test_semantic_gate_requires_real_multichunk_provenance_not_pdf_label():
    data=state([row('File:'+s.MULTICHUNK_FILE)])
    with pytest.raises(v.Refused):s.assert_published(data,'File:'+s.MULTICHUNK_FILE,multichunk=True)


def test_owned_db_guard_refuses_foreign_before_any_connection(monkeypatch):
    monkeypatch.setenv('VALIDATION_PROJECT',s.PROJECT);monkeypatch.setenv('VALIDATION_DATABASE','rag_fastapi_modal_20261016')
    monkeypatch.setenv('DATABASE_URL','mysql+pymysql://synthetic:unused@foreign-db/other_database')
    monkeypatch.setattr(s,'create_engine',lambda *a,**kw:pytest.fail('unexpected engine creation'))
    with pytest.raises(v.Refused):s.engine_owned()


def test_notice_signed_actual_schema_has_sync_owner_and_no_channel(monkeypatch):
    from scr.integrations.lms_contract import LmsSyncNotice
    auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='api:8000',keys=(ServiceKey('notice-key',ServicePurpose.LIBRARY_ADMIN,'raven.localhost',b'n'*32),),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
    monkeypatch.setenv('VALIDATION_NOTICE_KEY_ID','notice-key');monkeypatch.setenv('VALIDATION_FIXTURE_CONTROL_KEY_ID','controller-key')
    monkeypatch.setattr(ServiceAuthSettings,'from_environment',lambda:auth)
    seen=[]
    def handler(request):
        assert request.url.path=='/v1/admin/lms-sync/notify' and 'signature' in request.headers
        notice=LmsSyncNotice.model_validate_json(request.content);seen.append(notice)
        assert notice.doctype=='File' and notice.event=='update' and notice.name==s.NEW_FILE
        from urllib.parse import unquote
        assert unquote(request.headers['x-chat-owner'])=='synthetic-lms-sync@service.invalid'
        assert request.headers['x-raven-channel']==''
        return httpx.Response(202,json={'accepted':True})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert s.notify(client,'changed',{'lesson':'unused'})['native_hook_delivery'] is False
    assert len(seen)==1


def test_question_uses_catalog_aliases_current_version_and_stable_repeat(tmp_path,monkeypatch):
    bundle=tmp_path/'bundle';v.offline(bundle,'synthetic-question');f=v.fixture_read(bundle/'fixture.json')
    from tools.fastapi_modal_validation.bridge_fixture import catalog
    from tools.fastapi_modal_validation.fixture_scenarios import NEW_LESSON
    page=catalog(f);extra=dict(page['items'][-1],name=NEW_LESSON);page['items'].append(extra)
    snapshot=state([row('File:'+s.NEW_FILE,'r1','v1')])
    auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='api:8000',keys=tuple(ServiceKey('synthetic-'+p.value,p,'raven.localhost',b'n'*32) for p in (ServicePurpose.JOBS,ServicePurpose.CHAT_METADATA,ServicePurpose.NATIVE_READ)),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
    monkeypatch.setattr(ServiceAuthSettings,'from_environment',lambda:auth)
    monkeypatch.setattr(s,'snapshot',lambda *a:snapshot)
    monkeypatch.setattr(s,'assert_published',lambda *a,**kw:(snapshot['resources'][0],snapshot['versions'][0]))
    monkeypatch.setattr(s.gateway_metrics,'snapshot',lambda:{'process_start_time_seconds':1,'counters':{}})
    follow=[{'id':'summary','state':'delivered','attempts':1}]
    monkeypatch.setattr(s,'wait_followups',lambda *a:follow);monkeypatch.setattr(s,'auxiliary',lambda *a:follow)
    evidence={'internal_marker_absent':True,'sources':[{'resource_id':'r1','version_id':'v1','cited':True}]}
    monkeypatch.setattr(s,'answer_exists',lambda *a:False)
    monkeypatch.setattr(s,'answer_record',lambda *a:evidence);monkeypatch.setattr(s.time,'sleep',lambda _:None)
    seen=[]
    prof=s.profile(f,'changed')
    job=str(s.deterministic_job_id(f['site'],f['channel'],prof['question_message_id']))
    reply=str(s.deterministic_reply_id(f['site'],f['channel'],prof['question_message_id']))
    def handler(request):
        payload=json.loads(request.content)
        if request.url.path.endswith('lms_catalog'):return httpx.Response(200,json={'message':page})
        if request.url.path.endswith('/jobs'):
            parsed=RavenJobRequest.model_validate(payload);seen.append(parsed)
            assert parsed.library_selection.lesson_refs==[s.lms_node_alias('lesson',NEW_LESSON)]
            return httpx.Response(202,json={'job_id':job,'reply_message_id':reply,'status':'pending','source_revision':0})
        if request.url.path.endswith(('/status','/citations')):
            import asyncio
            from scr.shared.service_auth import ServiceAuthRequest,verify_http_request
            class Replay:
                async def consume(self,**kw):return True
            verified=asyncio.run(verify_http_request(ServiceAuthRequest(request.method,'http','api:8000',request.url.path,'',dict(request.headers),request.content),settings=auth,purpose=ServicePurpose.JOBS,expected_site=f['site'],replay_store=Replay(),require_owner_channel=True))
            assert verified.owner_user_id==f['owner_user_id']
            if request.url.path.endswith('/status'):return httpx.Response(200,json={'job_id':job,'status':'delivered','updated_at':'2026-10-16T00:00:00Z','terminal':{'outcome':'model','finish_reason':'stop','fallback_status':'none'}})
            return httpx.Response(200,json={'state':'available','citations':[{'label':'S1','title':'SYNTHETIC PDF','page_number_zero_based':0,'rank':1,'scope':'public'}]})
        if request.url.path.endswith('validation_fixture_state'):return httpx.Response(200,json={'message':{'callbacks':[{'job_id':job}]}})
        raise AssertionError('unexpected path')
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result=s.question(client,f,'changed')
    assert result['exact_duplicate_upstream_delta']==0 and len(seen)==2
    # Public citations deliberately do not expose resource/version IDs; proof comes from scoped SQL provenance.
    evidence['sources'][0]['version_id']='old-version'
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(v.Refused):s.question(client,f,'changed')


def test_foreign_private_selection_uses_valid_b_source_and_refuses_non_acl_errors(tmp_path,monkeypatch):
    bundle=tmp_path/'bundle';v.offline(bundle,'synthetic-private-deny');f=v.fixture_read(bundle/'fixture.json')
    from tools.fastapi_modal_validation.bridge_fixture import catalog
    from tools.fastapi_modal_validation.scenario_profiles import SECOND_OWNER,SECOND_CHANNEL
    auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='api:8000',keys=tuple(ServiceKey('synthetic-'+p.value,p,'raven.localhost',b'n'*32) for p in (ServicePurpose.JOBS,ServicePurpose.NATIVE_READ)),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
    monkeypatch.setattr(ServiceAuthSettings,'from_environment',lambda:auth)
    resource='00000000-0000-4000-8000-000000000001'
    data=state([row(None,resource,'v1')])
    monkeypatch.setattr(s,'snapshot',lambda *a:data);monkeypatch.setattr(s,'answer_exists',lambda *a:False)
    monkeypatch.setattr(s,'assert_published',lambda *a,**kw:(data['resources'][0],data['versions'][0]))
    monkeypatch.setattr(s.gateway_metrics,'snapshot',lambda:{'process_start_time_seconds':1,'counters':{}})
    status={'code':403};calls=[]
    def handler(request):
        if request.url.path.endswith('lms_catalog'):return httpx.Response(200,json={'message':catalog(f)})
        assert request.url.path=='/v1/raven/jobs'
        value=RavenJobRequest.model_validate_json(request.content);calls.append(value)
        assert value.owner_user_id==SECOND_OWNER and value.channel_id==SECOND_CHANNEL
        assert str(value.library_selection.private_resource_ids[0])==resource
        return httpx.Response(status['code'],json={'detail':'forbidden'})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert s.question(client,f,'baseline',private_resource=resource,second=True)['denied_status']==403
    status['code']=422 # A malformed request is not evidence of ownership denial.
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(v.Refused):s.question(client,f,'baseline',private_resource=resource,second=True)
    assert len(calls)==2


def test_actual_private_publication_state_is_private_not_public():
    data=state([dict(row(None),scope='private',publication_state='private')])
    r,_=s.assert_published(data,private_resource='resource')
    assert r['publication_state']=='private'
    data['resources'][0]['publication_state']='published'
    with pytest.raises(v.Refused):s.assert_published(data,private_resource='resource')


@pytest.mark.parametrize('current',[
    {'id':'old','state':'completed','created_at':'2026-10-16T00:02:00','completed_at':'2026-10-16T00:03:00'},
    {'id':'new','state':'completed','created_at':'2026-10-16T00:00:00','completed_at':'2026-10-16T00:03:00'},
])
def test_repeat_proof_cannot_reuse_old_job_or_older_job(current):
    previous={'id':'old','state':'completed','completed_at':'2026-10-16T00:01:00'}
    with pytest.raises(v.Refused):s.assert_new_completed_sync(previous,current)
    with pytest.raises(v.Refused):s.assert_new_completed_sync(None,current)


def test_repeat_proof_requires_distinct_later_completed_job():
    s.assert_new_completed_sync({'id':'old','state':'completed','completed_at':'2026-10-16T00:01:00'},
        {'id':'new','state':'completed','created_at':'2026-10-16T00:01:00','completed_at':'2026-10-16T00:02:00'})


@pytest.mark.parametrize('stage',['unpublished','revoked'])
@pytest.mark.parametrize('status',[409,422])
def test_negative_stage_conflict_or_schema_error_is_not_acl_proof(tmp_path,monkeypatch,stage,status):
    bundle=tmp_path/'bundle';v.offline(bundle,'synthetic-stage-deny');f=v.fixture_read(bundle/'fixture.json')
    from tools.fastapi_modal_validation.bridge_fixture import catalog
    auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='api:8000',keys=tuple(ServiceKey('synthetic-'+p.value,p,'raven.localhost',b'n'*32) for p in (ServicePurpose.JOBS,ServicePurpose.NATIVE_READ)),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
    monkeypatch.setattr(ServiceAuthSettings,'from_environment',lambda:auth)
    monkeypatch.setattr(s,'snapshot',lambda *a:state([]));monkeypatch.setattr(s,'answer_exists',lambda *a:False)
    monkeypatch.setattr(s.gateway_metrics,'snapshot',lambda:{'process_start_time_seconds':1,'counters':{}})
    def handler(request):
        if request.url.path.endswith('lms_catalog'):return httpx.Response(200,json={'message':catalog(f)})
        assert request.url.path=='/v1/raven/jobs'
        return httpx.Response(status,json={'detail':'synthetic error'})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(v.Refused):s.question(client,f,stage)
