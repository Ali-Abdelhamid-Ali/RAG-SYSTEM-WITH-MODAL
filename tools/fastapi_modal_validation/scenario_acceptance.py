"""Root-only stage probes: signed HTTP plus bounded read-only owned SQL/Qdrant.

No queue bypass, publication SQL, automatic sync, model retry, or University URL.
Every mutating HTTP probe reserves a fresh receipt before its first request.
"""
from __future__ import annotations
import argparse
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from uuid import UUID
import httpx
from sqlalchemy import create_engine,select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from qdrant_client import QdrantClient,models
from scr.DB.models import RagLibraryResource,RagLibraryVersion,RagLibraryJob
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retrieval_result import RetrievalResult
from scr.integrations.lms_contract import LmsCatalogPage,LmsSyncNotice
from scr.integrations.raven_job_contract import RavenJobRequest,RavenJobAccepted,deterministic_job_id,deterministic_reply_id
from scr.integrations.raven_chat_service import RavenJobStatusResponse,RavenLibraryCitationsResponse
from scr.shared.service_auth import ServiceAuthSettings,ServicePurpose,sign_service_request
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias
from scr.stores.library.chunk_provenance import read_chunk_semantic_metadata
from .validate import require,write_new,fixture_read,isolated_runtime,PROJECT
from .fixture_scenarios import PHASES,CONTROL_OWNER,CONTROL_PATH,BASE_FILE,MULTICHUNK_FILE,NEW_FILE,NEW_LESSON
from .scenario_profiles import profile,SECOND_OWNER,GROUNDING_PROFILES,GROUNDING_NEGATIVE_PROFILES,GROUNDING_REFUSAL
from . import gateway_metrics

API='http://api:8000';BRIDGE='http://bridge-fixture:8080'
QUESTION_DEADLINE_SECONDS=900
QUESTION_MAX_POLLS=450
QUESTION_POLL_SECONDS=2
REMOVED_GROUNDING_RESOURCE='cd7fc464-21f0-4f66-83a9-255907cd3336'
COLLECTIONS={'public':{'dense-v1':'university_materials','hybrid-v1':'university_materials_hybrid_v1'},
             'private':{'dense-v1':'student_materials','hybrid-v1':'student_materials_hybrid_v1'}}


def runtime_gate(approved):
    require(approved);isolated_runtime()
    require(os.getenv('VALIDATION_API_URL')==API and os.getenv('VALIDATION_BRIDGE_URL')==BRIDGE)
    require(os.getenv('VALIDATION_EXCLUSIVE_GATEWAY')=='true')
    require(os.getenv('RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS')=='0')


def signed(client,path,payload,purpose,*,owner,channel=None,bridge=False,method='POST',raw=None,headers=None,key_id=None,timeout=None):
    auth=ServiceAuthSettings.from_environment();require(auth.mode=='signed' and auth.environment=='isolated')
    url=(BRIDGE if bridge else API)+path
    body=raw if raw is not None else json.dumps(payload,separators=(',',':')).encode()
    hs=sign_service_request(settings=auth,purpose=purpose,key_id=key_id,site='raven.localhost',method=method,transport_url=url,body=body,owner_user_id=owner,channel_id=channel,effective_authority='raven.localhost' if bridge else None)
    hs.update(headers or {})
    return client.request(method,url,content=body,headers=hs,**({}if timeout is None else {"timeout":timeout}))


def control_state(client):
    key_id=os.environ.get('VALIDATION_FIXTURE_CONTROL_KEY_ID','');require(bool(key_id))
    r=signed(client,CONTROL_PATH,{'owner_user_id':CONTROL_OWNER},ServicePurpose.LIBRARY_ADMIN,owner=CONTROL_OWNER,bridge=True,key_id=key_id)
    require(r.status_code==200);s=r.json()
    require(set(s)=={'synthetic','revision','phase'} and s['synthetic'] is True and type(s['revision']) is int
            and 0<=s['revision']<len(PHASES) and PHASES[s['revision']]==s['phase'])
    return s


def engine_owned():
    require(os.getenv('VALIDATION_PROJECT')==PROJECT)
    url=make_url(os.environ['DATABASE_URL'])
    require(url.drivername=='mysql+pymysql' and url.host=='mariadb' and url.database=='rag_fastapi_modal_20261016'
            and os.getenv('VALIDATION_DATABASE')==url.database)
    return create_engine(url,pool_size=1,max_overflow=0,connect_args={'connect_timeout':5})


def manifest_summary(raw):
    if raw is None:return None
    require(isinstance(raw,str) and len(raw.encode())<=4*1024*1024)
    value=json.loads(raw);records=value.get('chunks');require(isinstance(records,list) and len(records)<=32)
    chunks=[]
    for row in records:
        require(isinstance(row,dict))
        semantic=read_chunk_semantic_metadata(row)
        pages=row.get('pages')
        if pages is None:pages=[] if row.get('page') is None else [row['page']]
        require(isinstance(pages,list) and all(type(p) is int and 0<=p<=2 for p in pages))
        chunks.append({'index':row.get('index'),'pages':pages,'token_count':semantic.token_count,
            'chunking':semantic.chunking,'chunking_fingerprint':semantic.chunking_fingerprint})
    return {'sha256':hashlib.sha256(raw.encode()).hexdigest(),'format':value.get('format'),'chunks':chunks}


def snapshot(fixture,private_resource=None):
    """Only public resources under exact course+two lesson aliases, or one owned private ID."""
    engine=engine_owned();course=canonical_lms_course_ref(fixture['course'])
    try:
        with Session(engine) as s:
            query=select(RagLibraryResource).where(RagLibraryResource.course_ref==course)
            if private_resource is None:
                query=query.where(RagLibraryResource.scope=='public',RagLibraryResource.lesson_ref.in_(
                    [lms_node_alias('lesson',fixture['lesson']),lms_node_alias('lesson',NEW_LESSON)]))
            else:
                target=UUID(str(private_resource));query=query.where(RagLibraryResource.scope=='private',RagLibraryResource.owner_user_id==fixture['owner_user_id'],RagLibraryResource.id==target)
            resources=s.scalars(query.order_by(RagLibraryResource.id).limit(9)).all();require(len(resources)<9)
            ids=[r.id for r in resources]
            versions=s.scalars(select(RagLibraryVersion).where(RagLibraryVersion.resource_id.in_(ids)).order_by(RagLibraryVersion.id).limit(33)).all() if ids else []
            jobs=s.scalars(select(RagLibraryJob).where(RagLibraryJob.resource_id.in_(ids)).order_by(RagLibraryJob.id).limit(65)).all() if ids else []
            require(len(versions)<33 and len(jobs)<65)
            result={'resources':[{'id':str(r.id),'scope':r.scope,'owner_user_id':r.owner_user_id,'course_ref':r.course_ref,'lesson_ref':r.lesson_ref,'lms_source_key':r.lms_source_key,'source_digest':r.source_digest,'publication_state':r.publication_state,'active_version_id':str(r.active_version_id) if r.active_version_id else None} for r in resources],
                'versions':[{'id':str(v.id),'resource_id':str(v.resource_id),'state':v.state,'original_digest':v.original_digest,'text_digest':v.text_digest,'indexed_text_digest':v.indexed_text_digest,'index_profile':v.index_profile,'manifest':manifest_summary(v.extraction_manifest)} for v in versions],
                'jobs':[{'id':str(j.id),'resource_id':str(j.resource_id),'version_id':str(j.version_id),'kind':j.kind,'state':j.state,'attempts':j.attempts} for j in jobs]}
            s.rollback()
    finally:engine.dispose()
    require(os.environ.get('RAVEN_LIBRARY_QDRANT_URL')=='http://qdrant:6333')
    q=QdrantClient(url='http://qdrant:6333',timeout=5,api_key=os.getenv('RAVEN_LIBRARY_QDRANT_API_KEY') or None)
    points=[]
    try:
        for v in result['versions']:
            r=next(row for row in result['resources'] if row['id']==v['resource_id'])
            collection=COLLECTIONS[r['scope']][v['index_profile']]
            f=models.Filter(must=[models.FieldCondition(key='resource_id',match=models.MatchValue(value=r['id'])),models.FieldCondition(key='version_id',match=models.MatchValue(value=v['id']))])
            if r['scope']=='private':f.must.append(models.FieldCondition(key='owner_user_id',match=models.MatchValue(value=fixture['owner_user_id'])))
            count=q.count(collection_name=collection,count_filter=f,exact=True).count;require(count<=32)
            points.append({'collection':collection,'resource_id':r['id'],'version_id':v['id'],'count':count})
    finally:q.close()
    result['points']=points
    return result


def assert_published(state,source_key=None,*,private_resource=None,multichunk=False):
    rows=[r for r in state['resources'] if (r['lms_source_key']==source_key if source_key else r['id']==str(private_resource))]
    require(len(rows)==1);r=rows[0];require(r['publication_state']==('private' if r.get('scope')=='private' else 'published') and bool(r['active_version_id']))
    v=next(v for v in state['versions'] if v['id']==r['active_version_id'])
    require(v['text_digest'] and v['text_digest']==v['indexed_text_digest'])
    points=[p for p in state['points'] if p['version_id']==v['id']];require(len(points)==1 and points[0]['count']>0)
    if multichunk:
        m=v['manifest'];require(m and 2<=len(m['chunks'])<=32 and points[0]['count']==len(m['chunks']))
        require(all(c['chunking'] and c['chunking']['algorithm']=='langchain-experimental-semantic-v1' for c in m['chunks']))
        require(all(c['chunking']['tokenizer_revision']=='5617a9f61b028005a4858fdac845db406aefb181' for c in m['chunks']))
        require(set(p for c in m['chunks'] for p in c['pages'])=={0,1,2})
    return r,v


def compare(before,after,stage):
    """Evidence of unchanged material from durable versions/jobs, never a gateway-count guess."""
    allowed={'multichunk':{'File:'+MULTICHUNK_FILE},'new_ids':{'File:'+NEW_FILE,'Course Lesson:'+NEW_LESSON+':body'},
        'changed':{'File:'+NEW_FILE},'deleted':{'File:'+NEW_FILE},'unpublished':{'Course Lesson:'+NEW_LESSON+':body','File:'+NEW_FILE},'revoked':set()}[stage]
    def stable(s):
        rs=[r for r in s['resources'] if r['lms_source_key'] not in allowed];ids={r['id'] for r in rs}
        return {'resources':rs,'versions':[v for v in s['versions'] if v['resource_id'] in ids],
            'jobs':[j for j in s['jobs'] if j['resource_id'] in ids],'points':[p for p in s['points'] if p['resource_id'] in ids]}
    require(stable(before)==stable(after))
    if stage=='multichunk':assert_published(after,'File:'+MULTICHUNK_FILE,multichunk=True)
    if stage in ('new_ids','changed'):assert_published(after,'File:'+NEW_FILE,multichunk=True)
    if stage=='changed':
        old=assert_published(before,'File:'+NEW_FILE)[1];new=assert_published(after,'File:'+NEW_FILE)[1]
        require(old['id']!=new['id'] and old['original_digest']!=new['original_digest'])
    if stage in ('deleted','unpublished'):
        for r in after['resources']:
            if r['lms_source_key'] in allowed:require(r['publication_state']!='published' or not r['active_version_id'])
    return {'unchanged_resources_document_work_equal':True,'stage':stage,'no_physical_purge_claim':True}


def notify(client,stage,fixture):
    spec={'multichunk':('Course Lesson',fixture['lesson'],'update'),'new_ids':('Course Lesson',NEW_LESSON,'insert'),
        'changed':('File',NEW_FILE,'update'),'deleted':('File',NEW_FILE,'delete'),'unpublished':('Course Lesson',NEW_LESSON,'delete')}
    require(stage in spec);doctype,name,event=spec[stage]
    notice=LmsSyncNotice(doctype=doctype,name=name,event=event,modified='2026-10-16T00:10:00Z')
    key_id=os.getenv('VALIDATION_NOTICE_KEY_ID','');require(bool(key_id) and key_id!=os.getenv('VALIDATION_FIXTURE_CONTROL_KEY_ID'))
    r=signed(client,'/v1/admin/lms-sync/notify',notice.model_dump(mode='json'),ServicePurpose.LIBRARY_ADMIN,owner='synthetic-lms-sync@service.invalid',key_id=key_id)
    require(r.status_code==202 and r.json()=={'accepted':True})
    return {'accepted':True,'means':'durable queued acceptance only','native_hook_delivery':False}


def sync_completed(job_id):
    target=UUID(str(job_id));engine=engine_owned()
    try:
        with Session(engine) as s:
            job=s.get(RagLibraryJob,target)
            require(job is not None and job.kind=='lms_sync' and job.resource_id is None and job.version_id is None
                and job.state=='completed' and job.completed_at is not None)
            value={'id':str(job.id),'state':job.state,'attempts':job.attempts,
                'created_at':job.created_at.isoformat(),'completed_at':job.completed_at.isoformat()}
            s.rollback();return value
    finally:engine.dispose()


def assert_new_completed_sync(previous,current):
    require(isinstance(previous,dict) and previous.get('state')=='completed' and current.get('state')=='completed'
        and current.get('id')!=previous.get('id'))
    before_end=datetime.fromisoformat(previous['completed_at']);after_start=datetime.fromisoformat(current['created_at'])
    require(before_end.tzinfo==after_start.tzinfo and after_start>=before_end)


def auxiliary(fixture):
    engine=engine_owned()
    try:
        with Session(engine) as s:
            rows=s.scalars(select(RagChatJob).where(RagChatJob.site==fixture['site'],RagChatJob.owner_user_id==fixture['owner_user_id'],RagChatJob.channel_id==fixture['channel'],RagChatJob.kind.in_(['title','summary'])).order_by(RagChatJob.id).limit(17)).all();require(len(rows)<17)
            result=[{'id':str(r.id),'state':r.state,'attempts':r.attempts} for r in rows];s.rollback();return result
    finally:engine.dispose()


def wait_followups(fixture):
    for _ in range(90):
        rows=auxiliary(fixture)
        require(not any(r['state'] in ('failed','uncertain') for r in rows))
        if rows and all(r['state']=='delivered' for r in rows):return rows
        time.sleep(2)
    raise ValueError('followup_not_drained')


def answer_exists(fixture,message_id):
    engine=engine_owned()
    try:
        with Session(engine) as s:
            ids=s.scalars(select(RagChatJob.id).where(RagChatJob.site==fixture['site'],RagChatJob.owner_user_id==fixture['owner_user_id'],RagChatJob.channel_id==fixture['channel'],RagChatJob.question_message_id==message_id,RagChatJob.kind=='answer').limit(2)).all()
            require(len(ids)<2);s.rollback();return bool(ids)
    finally:engine.dispose()


def answer_record(fixture,message_id):
    engine=engine_owned()
    try:
        with Session(engine) as s:
            rows=s.scalars(select(RagChatJob).where(RagChatJob.site==fixture['site'],RagChatJob.owner_user_id==fixture['owner_user_id'],RagChatJob.channel_id==fixture['channel'],RagChatJob.question_message_id==message_id,RagChatJob.kind=='answer').limit(2)).all();require(len(rows)==1)
            row=rows[0];text=row.answer_content or '';require(len(text.encode())<=262144)
            value={'id':str(row.id),'state':row.state,'attempts':row.attempts,'answer_sha256':row.answer_content_digest,
                'internal_marker_absent':re.search(r'\[\s*S[0-9]+(?:\s*[,،-]\s*S?[0-9]+)*\s*\]',text) is None,
                'synthetic_answer':text,
                'decision':json.loads(row.answer_decision_json)if row.answer_decision_json else None,
                'changed_symbol_M100_mentioned':'M100' in text,'old_symbol_K100_mentioned':'K100' in text,
                'expected_revision_1_mentioned':bool(re.search(r'\b(?:revision|Revision)\s*1\b',text))}
            evidence=s.scalars(select(RetrievalResult).where(RetrievalResult.raven_site==fixture['site'],RetrievalResult.raven_owner_user_id==fixture['owner_user_id'],RetrievalResult.raven_channel_id==fixture['channel'],RetrievalResult.raven_query_message_id==message_id).order_by(RetrievalResult.selected_rank).limit(33)).all()
            require(len(evidence)<33)
            value['sources']=[{'resource_id':str(x.rag_library_resource_id),'version_id':str(x.rag_library_version_id),'rank':x.selected_rank,'page':x.rag_library_page,'scope':x.rag_library_scope,'cited':x.cited} for x in evidence]
            s.rollback();return value
    finally:engine.dispose()


def wait_question_terminal(read_status):
    deadline=time.monotonic()+QUESTION_DEADLINE_SECONDS
    for _ in range(QUESTION_MAX_POLLS):
        remaining=deadline-time.monotonic()
        if remaining<=0:break
        state=read_status(min(15,remaining))
        if state['status']in ('delivered','failed','uncertain','cancelled'):
            require(state['status']=='delivered');return state
        remaining=deadline-time.monotonic()
        if remaining>0:time.sleep(min(QUESTION_POLL_SECONDS,remaining))
    require(False)  # Preserve reservation: no submit, retry or new ID here.


def removed_grounding_resource_proof(before):
    rows=[r for r in before['resources']if r['id']==REMOVED_GROUNDING_RESOURCE]
    require(len(rows)==1 and rows[0]['lms_source_key']=='File:'+NEW_FILE)
    require(rows[0]['publication_state']!='published' or not rows[0]['active_version_id'])


def verify_grounding_answer(name,answer,citations):
    require(name in GROUNDING_PROFILES)
    if name in GROUNDING_NEGATIVE_PROFILES:
        require(answer['synthetic_answer']==GROUNDING_REFUSAL)
        require(citations['state']=='available' and citations['citations']==[])
        require(not any(row['cited']or row['resource_id']==REMOVED_GROUNDING_RESOURCE for row in answer['sources']))
        require(answer['decision']['valid_citation_count']==0 and answer['decision']['outcome']=='outside_sources')
    elif name=='multichunk_grounding_r1':
        text=answer['synthetic_answer']
        require(re.search(r'\brevision\s*0\b',text,re.I)is not None and 'K100'in text and 'M100'not in text)
        require(citations['state']=='available' and bool(citations['citations']) and answer['internal_marker_absent'])
        require('📚'in text and re.search(r'(?:ص|صفحة|page|p\.)\s*[0-9٠-٩]',text,re.I)is not None)


def assert_own_channel_ready(fixture):
    """Bounded read only; do not spend acceptance time behind an older answer.

    Matches the native generation barrier including persisted-but-undelivered
    answers. Existing failed/delivered jobs and their notice callbacks do not
    block generation. No waiting, resolving, mutation or retry occurs here.
    """
    engine=engine_owned()
    try:
        with Session(engine) as session:
            blocked=session.scalar(select(RagChatJob.id).where(
                RagChatJob.site==fixture['site'],
                RagChatJob.owner_user_id==fixture['owner_user_id'],
                RagChatJob.channel_id==fixture['channel'],
                RagChatJob.kind=='answer',
                RagChatJob.state.in_(('pending','processing','generating','uncertain','answered','delivering')),
            ).limit(1))
            session.rollback()
            require(blocked is None)
    finally:
        engine.dispose()


def question(client,fixture,stage,*,private_resource=None,second=False,question_profile=None):
    current=profile(fixture,stage,second=second,private=private_resource is not None,question_profile=question_profile)
    before=snapshot(fixture,private_resource)
    if question_profile=='deleted_grounding_r3':assert_own_channel_ready(current)
    if question_profile in GROUNDING_NEGATIVE_PROFILES:removed_grounding_resource_proof(before)
    catalogue=signed(client,'/api/method/raven_chat_bridge.lms_read.lms_catalog',
        {'owner_user_id':'synthetic-lms-sync@service.invalid','cursor':None},ServicePurpose.NATIVE_READ,
        owner='synthetic-lms-sync@service.invalid',bridge=True)
    require(catalogue.status_code==200)
    nodes=LmsCatalogPage.model_validate(catalogue.json()['message']);require(nodes.next_cursor is None and len(nodes.items)<=4)
    if stage!='unpublished' or private_resource is not None:
        by_name={n.name:n for n in nodes.items}
        require(by_name[fixture['chapter']].parent==fixture['course'] and by_name[current['lesson']].parent==fixture['chapter'])
    source_key='File:'+NEW_FILE if stage in ('new_ids','changed') else 'File:'+MULTICHUNK_FILE
    if private_resource:resource,version=assert_published(before,private_resource=private_resource,multichunk=True)
    elif question_profile=='multichunk_grounding_r1' or stage not in ('deleted','unpublished','revoked'):resource,version=assert_published(before,source_key,multichunk=True)
    else:resource=version=None
    course=canonical_lms_course_ref(fixture['course'])
    selection={'course_ref':course,'chapter_refs':[],'lesson_refs':[],'private_resource_ids':[str(private_resource)]} if private_resource else {
        'course_ref':course,'chapter_refs':[lms_node_alias('chapter',fixture['chapter'])],
        'lesson_refs':[lms_node_alias('lesson',current['lesson'])],'private_resource_ids':[]}
    payload={'owner_user_id':current['owner_user_id'],'channel_id':current['channel'],
        'question_message_id':current['question_message_id'],'question':current['question'],'source_revision':0,'library_selection':selection}
    RavenJobRequest.model_validate(payload)
    locator={k:payload[k] for k in ('owner_user_id','channel_id','question_message_id','source_revision')}
    def post(path,value,purpose,timeout=None):return signed(client,path,value,purpose,owner=current['owner_user_id'],channel=current['channel'],timeout=timeout)
    require(not answer_exists(current,current['question_message_id']))
    counters=gateway_metrics.snapshot()
    accepted=post('/v1/raven/jobs',payload,ServicePurpose.JOBS)
    probe_scope={'site':current['site'],'owner_user_id':current['owner_user_id'],'channel_id':current['channel'],
        'question_message_id':current['question_message_id'],'resource_scope':'private' if private_resource else 'public','synthetic':True}
    if second or stage in ('unpublished','revoked'):
        require(accepted.status_code in (403,404));after=snapshot(fixture,private_resource);require(after==before)
        gateway_after=gateway_metrics.snapshot();dispatch_delta=gateway_metrics.delta(counters,gateway_after)
        require(all(v==0 for v in dispatch_delta.values()))
        return {'denied_status':accepted.status_code,'model_dispatch_delta':0,'document_work_delta':0,
            'probe_scope':probe_scope,'before':before,'after':after,'gateway_before':counters,
            'gateway_after':gateway_after,'gateway_delta':dispatch_delta}
    require(accepted.status_code in (200,202));receipt=RavenJobAccepted.model_validate(accepted.json()).model_dump(mode='json')
    require(receipt['job_id']==str(deterministic_job_id(current['site'],current['channel'],current['question_message_id']))
        and receipt['reply_message_id']==str(deterministic_reply_id(current['site'],current['channel'],current['question_message_id'])))
    def read_status(timeout):
        r=post('/v1/raven/jobs/status',locator,ServicePurpose.JOBS,timeout=timeout);require(r.status_code==200)
        state=RavenJobStatusResponse.model_validate(r.json()).model_dump(mode='json');require(state['job_id']==receipt['job_id'])
        return state
    terminal=wait_question_terminal(read_status)
    r=post('/v1/raven/jobs/citations',locator,ServicePurpose.JOBS);require(r.status_code==200);citations=RavenLibraryCitationsResponse.model_validate(r.json()).model_dump(mode='json')
    answer=answer_record(current,current['question_message_id']);require(answer['internal_marker_absent'])
    if stage=='deleted' and question_profile!='multichunk_grounding_r1':
        forbidden={r['id'] for r in before['resources'] if r['lms_source_key']=='File:'+NEW_FILE}
        if question_profile in GROUNDING_NEGATIVE_PROFILES:
            forbidden={REMOVED_GROUNDING_RESOURCE}
            verify_grounding_answer(question_profile,answer,citations)
        require(not any(c['resource_id'] in forbidden for c in answer['sources']))
    else:
        require(terminal.get('terminal',{}).get('outcome')=='model' and citations.get('state')=='available')
        require(any(c['resource_id']==resource['id'] and c['version_id']==version['id'] and c['cited'] for c in answer['sources']))
        require(any(type(c.get('page_number_zero_based')) is int and 0<=c['page_number_zero_based']<=2
            or isinstance(c.get('page_numbers_zero_based'),list) and c['page_numbers_zero_based'] and all(type(p) is int and 0<=p<=2 for p in c['page_numbers_zero_based'])
            for c in citations.get('citations',[])))
        active={r['id']:r['active_version_id'] for r in before['resources'] if r['publication_state'] in ('published','private')}
        require(all(active.get(c['resource_id'])==c['version_id'] for c in answer['sources']))
    if question_profile=='multichunk_grounding_r1':verify_grounding_answer(question_profile,answer,citations)
    followups=wait_followups(current);first=snapshot(fixture,private_resource);first_counter=gateway_metrics.snapshot()
    require(answer==answer_record(current,current['question_message_id']))
    again=post('/v1/raven/jobs',payload,ServicePurpose.JOBS);require(again.status_code in (200,202))
    repeated=RavenJobAccepted.model_validate(again.json()).model_dump(mode='json')
    require(all(repeated[k]==receipt[k] for k in ('job_id','reply_message_id','source_revision')))
    time.sleep(2)
    after=snapshot(fixture,private_resource)
    require(before==first==after and followups==auxiliary(current)
        and answer==answer_record(current,current['question_message_id']))
    gateway_after=gateway_metrics.snapshot();repeat_delta=gateway_metrics.delta(first_counter,gateway_after)
    require(all(v==0 for v in repeat_delta.values()))
    callback=signed(client,'/api/method/raven_chat_bridge.native_reader.validation_fixture_state',
        {'owner_user_id':current['owner_user_id'],'channel_id':current['channel']},ServicePurpose.NATIVE_READ,
        owner=current['owner_user_id'],channel=current['channel'],bridge=True)
    require(callback.status_code==200 and any(row['job_id']==receipt['job_id'] for row in callback.json()['message']['callbacks']))
    return {'question_profile':question_profile,'job_id':receipt['job_id'],'terminal':terminal,'citations':citations,'answer':answer,
        'document_work_delta':0,'exact_duplicate_upstream_delta':0,'followups':followups,
        'probe_scope':probe_scope,'before':before,'first':first,'after':after,
        'gateway_before':counters,'gateway_first':first_counter,'gateway_after':gateway_after,
        'initial_gateway_delta':gateway_metrics.delta(counters,first_counter),'repeat_gateway_delta':repeat_delta,
        'changed_answer_semantics':'ROOT_REVIEW_REQUIRED; active version citation is required, text semantics not inferred from nonempty',
        'native_university':False}


def main(argv=None):
    p=argparse.ArgumentParser();p.add_argument('action',choices=['snapshot','notice','verify','verify-repeat','question'])
    p.add_argument('--fixture',type=Path,required=True);p.add_argument('--stage',choices=PHASES,required=True)
    p.add_argument('--question-profile',choices=GROUNDING_PROFILES)
    p.add_argument('--receipt',type=Path,required=True);p.add_argument('--before',type=Path);p.add_argument('--sync-job-id');p.add_argument('--owner-approved-live',action='store_true')
    a=p.parse_args(argv)
    try:
        runtime_gate(a.owner_approved_live);fixture=fixture_read(a.fixture);require(a.receipt.is_absolute())
        require(a.question_profile is None or(a.action=='question'and a.stage=='deleted'))
        if a.question_profile=='deleted_grounding_r3':
            assert_own_channel_ready(profile(fixture,a.stage,question_profile=a.question_profile))
        reservation={'state':'STARTING_NO_RETRY','action':a.action,'stage':a.stage,'question_profile':a.question_profile}
        if a.question_profile is not None:
            selected=profile(fixture,a.stage,question_profile=a.question_profile)
            reservation.update(question_message_id=selected['question_message_id'],
                job_id=str(deterministic_job_id(selected['site'],selected['channel'],selected['question_message_id'])))
        write_new(a.receipt,reservation)
        with httpx.Client(timeout=15,follow_redirects=False,trust_env=False) as client:
            require(control_state(client)['phase']==a.stage)
            if a.action!='snapshot':require(a.stage!='baseline')
            if a.action=='notice':result=notify(client,a.stage,fixture)
            elif a.action=='question':result=question(client,fixture,a.stage,question_profile=a.question_profile)
            else:
                current=snapshot(fixture);result={'snapshot':current,'stage':a.stage,'native_university':False,'gateway':gateway_metrics.snapshot()}
                if a.action in ('verify','verify-repeat'):
                    require(a.before is not None and a.sync_job_id is not None)
                    result['sync_completed']=sync_completed(a.sync_job_id)
                    require(all(j['state'] in ('completed','cancelled') for j in current['jobs']))
                    previous=json.loads(a.before.read_text())
                    require(previous.get('native_university') is False)
                    result['gateway_delta']=gateway_metrics.delta(previous['gateway'],result['gateway'])
                    if a.action=='verify-repeat':
                        assert_new_completed_sync(previous.get('sync_completed'),result['sync_completed'])
                        require(previous['stage']==a.stage and previous['snapshot']==current
                            and all(value==0 for value in result['gateway_delta'].values()))
                        result['comparison']={'duplicate_sync_document_work_delta':0,'model_upstream_dispatch_delta':0}
                    else:
                        require(previous['stage']==PHASES[PHASES.index(a.stage)-1])
                        result['comparison']=compare(previous['snapshot'],current,a.stage)
            write_new(Path(str(a.receipt)+'.result.json'),result)
        print(json.dumps({'status':'PROBE_COMPLETE','stage':a.stage,'action':a.action,'native_university':False}));return 0
    except Exception as error:
        print(json.dumps({'status':'STOP_NO_RETRY','error_type':type(error).__name__}));return 2

if __name__=='__main__':raise SystemExit(main())
