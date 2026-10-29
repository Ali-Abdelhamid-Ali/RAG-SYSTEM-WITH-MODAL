"""Root-only real project job probe: signed API, scoped SQL/Qdrant and fixture callback."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit
from . import gateway_metrics
from .validate import PROJECT, Refused, require, write_new
from scr.DB.models import RagLibraryResource,RagLibraryVersion,RagLibraryJob
from scr.DB.models.rag_chat_job import RagChatJob
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias
from scr.shared.service_auth import ServiceAuthSettings,ServicePurpose,sign_service_request
from scr.integrations.raven_job_contract import RavenJobRequest, deterministic_job_id, deterministic_reply_id

def target_url(env,host,default):
    value=os.getenv(env,default).rstrip('/');p=urlsplit(value)
    require(p.scheme=='http' and p.hostname in host and not p.username and not p.password and not p.query and not p.fragment and p.path=='')
    return value

def scoped_snapshot(fixture):
    """No global database count and no writes. Fail before connecting to an unexpected target."""
    require(os.getenv('VALIDATION_PROJECT')==PROJECT)
    from sqlalchemy import create_engine,select
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import Session
    url=make_url(os.environ['DATABASE_URL'])
    require(url.drivername=='mysql+pymysql' and url.host=='mariadb' and url.database==os.environ['VALIDATION_DATABASE'] and url.database=='rag_fastapi_modal_20261016')
    engine=create_engine(url,pool_size=1,max_overflow=0,connect_args={'connect_timeout':5})
    course=canonical_lms_course_ref(fixture['course']);lesson=lms_node_alias('lesson',fixture['lesson'])
    try:
        with Session(engine) as session:
            resources=session.scalars(select(RagLibraryResource).where(RagLibraryResource.course_ref==course,RagLibraryResource.lesson_ref==lesson).order_by(RagLibraryResource.id).limit(9)).all();require(0<len(resources)<9)
            ids=[r.id for r in resources]
            versions=session.scalars(select(RagLibraryVersion).where(RagLibraryVersion.resource_id.in_(ids)).order_by(RagLibraryVersion.id).limit(17)).all();require(len(versions)<17)
            jobs=session.scalars(select(RagLibraryJob).where(RagLibraryJob.resource_id.in_(ids)).order_by(RagLibraryJob.id).limit(33)).all();require(len(jobs)<33)
            answers=session.scalars(select(RagChatJob).where(RagChatJob.site==fixture['site'],RagChatJob.owner_user_id==fixture['owner_user_id'],RagChatJob.channel_id==fixture['channel'],RagChatJob.question_message_id==fixture['question_message_id'],RagChatJob.kind=='answer').limit(3)).all();require(len(answers)<3)
            state={'resources':[{'id':str(r.id),'active_version_id':str(r.active_version_id) if r.active_version_id else None,'publication_state':r.publication_state,'component':r.component} for r in resources],
                   'versions':[{'id':str(v.id),'resource_id':str(v.resource_id),'state':v.state,'index_profile':v.index_profile} for v in versions],
                   'index_jobs':[{'id':str(j.id),'version_id':str(j.version_id),'kind':j.kind,'state':j.state,'attempts':j.attempts} for j in jobs],
                   'answer_jobs':[{'id':str(j.id),'state':j.state,'attempts':j.attempts,'request_id':j.request_id,'trace_id':j.trace_id,'answer_reason':j.answer_reason,'answer_decision_json':j.answer_decision_json,'answer_sha256':j.answer_content_digest,'reply_message_id':str(j.reply_message_id) if j.reply_message_id else None,'raven_reply_message_id':j.raven_reply_message_id} for j in answers]}
            require(all(r['publication_state']=='published' and r['active_version_id'] for r in state['resources']))
            session.rollback()
    finally:engine.dispose()
    from qdrant_client import QdrantClient,models
    qurl=target_url('RAVEN_LIBRARY_QDRANT_URL',{'qdrant'},'http://qdrant:6333')
    q=QdrantClient(url=qurl,timeout=5,api_key=os.getenv('RAVEN_LIBRARY_QDRANT_API_KEY') or None)
    profiles={v['index_profile'] for v in state['versions'] if v['id'] in {r['active_version_id'] for r in state['resources']}}
    state['qdrant_points']={}
    try:
        for profile,collection in [('dense-v1','university_materials'),('hybrid-v1','university_materials_hybrid_v1')]:
            if profile not in profiles:continue
            f=models.Filter(must=[models.FieldCondition(key='resource_id',match=models.MatchAny(any=[str(x) for x in ids]))])
            state['qdrant_points'][collection]=q.count(collection_name=collection,count_filter=f,exact=True).count
        require(bool(state['qdrant_points']) and all(n>0 for n in state['qdrant_points'].values()))
    finally:q.close()
    return state

def auxiliary_state(fixture):
    """Only native title/summary jobs for this owned synthetic channel, cap four."""
    from sqlalchemy import create_engine,select
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import Session
    require(os.getenv('VALIDATION_PROJECT')==PROJECT)
    url=make_url(os.environ['DATABASE_URL'])
    require(url.drivername=='mysql+pymysql' and url.host=='mariadb' and url.database==os.environ['VALIDATION_DATABASE'] and url.database=='rag_fastapi_modal_20261016')
    engine=create_engine(url,pool_size=1,max_overflow=0,connect_args={'connect_timeout':5})
    try:
        with Session(engine) as session:
            rows=session.scalars(select(RagChatJob).where(RagChatJob.site==fixture['site'],RagChatJob.owner_user_id==fixture['owner_user_id'],RagChatJob.channel_id==fixture['channel'],RagChatJob.kind.in_(['title','summary'])).order_by(RagChatJob.id).limit(5)).all()
            require(len(rows)<5)
            value=[{'id':str(row.id),'kind':row.kind,'state':row.state,'attempts':row.attempts,'request_id':row.request_id} for row in rows]
            session.rollback();return value
    finally:engine.dispose()

def wait_auxiliary(fixture,poll_seconds,max_polls):
    for _ in range(max_polls):
        rows=auxiliary_state(fixture)
        if rows and all(row['state']=='delivered' for row in rows):
            require(any(row['kind']=='summary' for row in rows));return rows
        require(not any(row['state'] in ('failed','uncertain') for row in rows))
        time.sleep(poll_seconds)
    raise Refused()

def document_work(snapshot):
    return {k:snapshot[k] for k in ('resources','versions','index_jobs','qdrant_points')}

def run(fixture,receipt:Path,approved:bool,poll_seconds=2,max_polls=300,*,original_reservation=None,repeat_existing=False,original_sha256=None):
    require(approved and 1<=poll_seconds<=20 and 1<=max_polls<=300)
    require(os.getenv('VALIDATION_EXCLUSIVE_GATEWAY')=='true')
    require(not Path(str(receipt)+'.result.json').exists())
    expected_job=str(deterministic_job_id(fixture['site'],fixture['channel'],fixture['question_message_id']))
    expected_reply=str(deterministic_reply_id(fixture['site'],fixture['channel'],fixture['question_message_id']))
    recovering=original_reservation is not None
    original_sha=None
    if recovering:
        original_raw=Path(original_reservation).read_bytes();require(len(original_raw)<=1048576)
        require(isinstance(original_sha256,str) and len(original_sha256)==64 and hashlib.sha256(original_raw).hexdigest()==original_sha256)
        original=json.loads(original_raw)
        require(set(original)=={'state','run_id','before'} and original['state']=='STARTING_NO_RETRY' and original['run_id']==fixture['run_id'])
        before=original['before'];require(isinstance(before,dict) and before.get('answer_jobs')==[])
        document_work(before)  # Original scoped snapshot is retained, never reconstructed.
        current=scoped_snapshot(fixture)
        require(len(current['answer_jobs'])==1 and current['answer_jobs'][0]['id']==expected_job and current['answer_jobs'][0].get('reply_message_id') is None and current['answer_jobs'][0].get('raven_reply_message_id') in (None,expected_reply))
        require(document_work(before)==document_work(current))
        original_sha=hashlib.sha256(original_raw).hexdigest()
        write_new(receipt,{'state':'STARTING_EXISTING_OBSERVATION_NO_NEW_QUESTION','run_id':fixture['run_id'],'original_reservation_sha256':original_sha,'original_before':before,'repeat_existing_requested':repeat_existing})
    else:
        require(not repeat_existing)
        before=scoped_snapshot(fixture)  # Only a real indexed and published fixture can start a paid job.
        require(not before['answer_jobs'])
        write_new(receipt,{'state':'STARTING_NO_RETRY','run_id':fixture['run_id'],'before':before})
    import httpx
    auth=ServiceAuthSettings.from_environment();require(auth.mode=='signed')
    base=target_url('VALIDATION_API_URL',{'api','127.0.0.1','localhost'},'http://api:8000')
    bridge=target_url('VALIDATION_BRIDGE_URL',{'bridge-fixture'},'http://bridge-fixture:8080')
    observations=[]
    def post(client,url,payload,purpose,effective=None):
        body=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode()
        headers=sign_service_request(settings=auth,purpose=purpose,site=fixture['site'],method='POST',transport_url=url,body=body,owner_user_id=fixture['owner_user_id'],channel_id=fixture['channel'],effective_authority=effective)
        started=time.monotonic();r=client.post(url,content=body,headers=headers)
        observations.append({'timestamp':datetime.now(timezone.utc).isoformat(),'status':r.status_code,'elapsed_seconds':time.monotonic()-started,'response_sha256':hashlib.sha256(r.content).hexdigest()})
        require(r.status_code in (200,202));return r.json()
    payload={'owner_user_id':fixture['owner_user_id'],'channel_id':fixture['channel'],
             'question_message_id':fixture['question_message_id'],'question':fixture['question'],'source_revision':0,
             'library_selection':{'course_ref':canonical_lms_course_ref(fixture['course']),
             'chapter_refs':[lms_node_alias('chapter',fixture['chapter'])],
             'lesson_refs':[lms_node_alias('lesson',fixture['lesson'])],'private_resource_ids':[]}}
    RavenJobRequest.model_validate(payload)  # No guessed alternate API payload.
    locator={k:payload[k] for k in ('owner_user_id','channel_id','question_message_id','source_revision')}
    with httpx.Client(timeout=15,follow_redirects=False) as client:
        aux_before=auxiliary_state(fixture)
        if recovering:
            gateway_before=None  # Original attempt did not persist this observation.
            accepted={'job_id':expected_job,'reply_message_id':expected_reply}
        else:
            require(not aux_before)
            gateway_before=gateway_metrics.snapshot()
            accepted=post(client,base+'/v1/raven/jobs',payload,ServicePurpose.JOBS)
            require(accepted['job_id']==expected_job and accepted['reply_message_id']==expected_reply)
        terminal=None
        for _ in range(max_polls):
            status=post(client,base+'/v1/raven/jobs/status',locator,ServicePurpose.JOBS)
            require(status['job_id']==accepted['job_id'])
            if status['status'] in ('delivered','failed','uncertain','cancelled'):
                terminal=status;break
            time.sleep(poll_seconds)
        require(terminal is not None and terminal['status']=='delivered')
        # This must be a model answer using indexed retrieval, never the fixed no_context path.
        require(terminal.get('terminal',{}).get('outcome')=='model' and terminal['terminal'].get('fallback_status') not in ('no_context','clarification'))
        citations=post(client,base+'/v1/raven/jobs/citations',locator,ServicePurpose.JOBS)
        require(citations.get('state')=='available' and any(type(c.get('page_number_zero_based')) is int and c['page_number_zero_based']>=0 for c in citations.get('citations',[])))
        aux_first=wait_auxiliary(fixture,poll_seconds,max_polls)
        first=scoped_snapshot(fixture)
        gateway_first=gateway_metrics.snapshot()
        repeated_requested=not recovering or repeat_existing
        if repeated_requested:
            repeated=post(client,base+'/v1/raven/jobs',payload,ServicePurpose.JOBS)
            require(repeated['job_id']==accepted['job_id'] and repeated['reply_message_id']==accepted['reply_message_id'])
            time.sleep(poll_seconds)
        after=scoped_snapshot(fixture)
        aux_after=auxiliary_state(fixture)
        require(aux_first==aux_after)
        gateway_after=gateway_metrics.snapshot()
        callback=post(client,bridge+'/api/method/raven_chat_bridge.native_reader.validation_fixture_state',{'owner_user_id':fixture['owner_user_id'],'channel_id':fixture['channel']},ServicePurpose.NATIVE_READ,effective=fixture['site'])
    repeat_counters=gateway_metrics.delta(gateway_first,gateway_after)
    require(all(value==0 for value in repeat_counters.values()))
    require(document_work(before)==document_work(first)==document_work(after))
    require(first['answer_jobs']==after['answer_jobs'] and len(after['answer_jobs'])==1)
    delivered=callback.get('message',{}).get('callbacks',[])
    require(sum(x['job_id']==accepted['job_id'] for x in delivered)==1)
    result={'schema':'fastapi-modal-synthetic-job-observation/1','run_id':fixture['run_id'],'native_university':False,
            'job_id':accepted['job_id'],'terminal':terminal,'citations':citations,'before':before,'after':after,
            'callback_metadata':delivered,'http':observations,'repeat_same_job':True if repeated_requested else None,
            'recovery_existing_only':recovering,'initial_question_posted_by_this_run':not recovering,
            'original_reservation_sha256':original_sha,'repeat_requested':repeated_requested,
            'document_index_work_delta':0,'repeat_answer_job_attempt_delta':0 if repeated_requested else None,
            'gateway_before':gateway_before,'gateway_first':gateway_first,'gateway_after':gateway_after,
            'initial_job_gateway_delta':gateway_metrics.delta(gateway_before,gateway_first) if gateway_before is not None else 'NOT_RECORDED_BY_ORIGINAL_ATTEMPT',
            'repeat_gateway_delta':repeat_counters if repeated_requested else None,'repeat_upstream_dispatch_delta':0 if repeated_requested else None,
            'auxiliary_before':aux_before,'auxiliary_first':aux_first,'auxiliary_after':aux_after,
            'auxiliary_accounting':'native summary must finish before repeat baseline; initial job gateway delta includes any actual summary calls',
            'counter_scope':'exclusive owned gateway process, no concurrent calls; process restart or decreasing counter denies proof',
            'synthetic_bridge_fixture_only':True,'actual_models':'Requires separate model/dispatcher receipts; not inferred from fixture'}
    write_new(Path(str(receipt)+'.result.json'),result)
    return result
