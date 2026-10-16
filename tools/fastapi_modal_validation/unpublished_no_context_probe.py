"""Bounded phase5 async model-free proof; old expired job is read-only evidence."""
import argparse
import hashlib
import json
from pathlib import Path
import time
from uuid import UUID
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session
from scr.DB.models.rag_chat_job import RagChatJob
from scr.stores.library.retrieval_context import no_context_response
from . import scenario_acceptance as s
from .scenario_profiles import UNPUBLISHED_PROFILE

OLD_JOB=UUID('8eb4e99c-b1dd-523b-a460-4b924cf30777')
OLD_MESSAGE='synthetic-scenario-unpublished-question'


def old_metadata(fixture):
    engine=s.engine_owned()
    try:
        with Session(engine) as session:
            cols=('id','state','failure_kind','accepted_at','completed_at','generation_started_at','attempts')
            row=session.execute(select(*(getattr(RagChatJob,k) for k in cols)).where(
                RagChatJob.id==OLD_JOB,RagChatJob.kind=='answer',RagChatJob.site==fixture['site'],
                RagChatJob.owner_user_id==fixture['owner_user_id'],RagChatJob.channel_id==fixture['channel'],
                RagChatJob.question_message_id==OLD_MESSAGE)).mappings().one()
            result={k:str(v) if v is not None and k in ('id','accepted_at','completed_at','generation_started_at') else v for k,v in row.items()}
            session.rollback();return result
    finally:engine.dispose()


def no_generation(fixture,job_id):
    engine=s.engine_owned()
    try:
        with Session(engine) as session:
            row=session.execute(select(RagChatJob.generation_started_at,RagChatJob.answer_reason).where(
                RagChatJob.id==UUID(job_id),RagChatJob.site==fixture['site'],
                RagChatJob.owner_user_id==fixture['owner_user_id'],RagChatJob.channel_id==fixture['channel'],
                RagChatJob.kind=='answer')).one()
            s.require(row.generation_started_at is None and row.answer_reason=='no_context')
            session.rollback()
    finally:engine.dispose()


def empty_scope(before,fixture):
    lesson=s.lms_node_alias('lesson',s.NEW_LESSON)
    relevant=[r for r in before['resources']if r['lesson_ref']==lesson]
    s.require(bool(relevant) and all(r['scope']=='public' and r['course_ref']==s.canonical_lms_course_ref(fixture['course'])
        and r['publication_state']!='published' and r['active_version_id'] is None for r in relevant))
    return {'lesson_ref':lesson,'resources':[r['id'] for r in relevant],'active_published_count':0}


def verify_model_free(current,terminal,answer,citations):
    expected=str(s.deterministic_job_id(current['site'],current['channel'],current['question_message_id']))
    s.require(terminal['job_id']==expected and terminal['status']=='delivered'
        and terminal.get('terminal',{}).get('outcome')=='no_context')
    decision=answer['decision']
    s.require(answer['id']==expected and answer['state']=='delivered'
        and answer['synthetic_answer']==no_context_response(language='en')
        and answer['answer_sha256']==hashlib.sha256(answer['synthetic_answer'].encode()).hexdigest()
        and answer['sources']==[] and answer['internal_marker_absent']
        and decision['outcome']=='no_context' and decision['source_count']==0
        and decision['valid_citation_count']==0 and decision['unknown_citation_count']==0)
    s.require(citations['state']=='available' and citations['citations']==[])


def run(args):
    s.runtime_gate(args.owner_approved_live);fixture=s.fixture_read(args.fixture)
    s.require(args.receipt.is_absolute() and not args.receipt.exists())
    previous=old_metadata(fixture)
    if args.action=='old-only':
        s.write_new(args.receipt,{'status':'OLD_JOB_METADATA_ONLY_NOT_DENIAL_PROOF','old':previous,'new_submissions':0})
        return
    s.require(previous['state'] in ('failed','delivered','cancelled'))
    current=s.profile(fixture,'unpublished',question_profile=UNPUBLISHED_PROFILE)
    s.assert_own_channel_ready(current)
    aux_before=s.auxiliary(current);s.require(all(r['state']=='delivered' for r in aux_before))
    before=s.snapshot(fixture);proof=empty_scope(before,fixture)
    s.require(not s.answer_exists(current,current['question_message_id']))
    job_id=str(s.deterministic_job_id(current['site'],current['channel'],current['question_message_id']))
    s.require(job_id!=str(OLD_JOB))
    with httpx.Client(timeout=15,trust_env=False,follow_redirects=False) as client:
        s.require(s.control_state(client)=={'synthetic':True,'revision':5,'phase':'unpublished'})
        identity=s.signed(client,'/api/method/raven_chat_bridge.native_reader.library_identity',
            {'owner_user_id':current['owner_user_id']},s.ServicePurpose.NATIVE_READ,
            owner=current['owner_user_id'],bridge=True)
        s.require(identity.status_code==200)
        actor=identity.json()['message']
        s.require(actor['owner_user_id']==current['owner_user_id'] and actor['enabled'] is True
            and actor['has_student_record'] is True and 'Student' in actor['roles']
            and fixture['course'] in actor['lms_course_ids'])
        s.assert_own_channel_ready(current)
        counters=s.gateway_metrics.snapshot()
        s.write_new(args.receipt,{'state':'STARTING_ONE_NEW_PHASE5_NO_RETRY','profile':UNPUBLISHED_PROFILE,
            'job_id':job_id,'question_message_id':current['question_message_id'],'old':previous,'empty_scope':proof})
        locator={key:current[key]for key in ('owner_user_id','channel','question_message_id')}
        locator['channel_id']=locator.pop('channel');locator['source_revision']=0
        payload=dict(locator,question=current['question'],library_selection={'course_ref':s.canonical_lms_course_ref(fixture['course']),
            'chapter_refs':[s.lms_node_alias('chapter',fixture['chapter'])],
            'lesson_refs':[s.lms_node_alias('lesson',s.NEW_LESSON)],'private_resource_ids':[]})
        s.RavenJobRequest.model_validate(payload)
        def post(path,value):return s.signed(client,path,value,s.ServicePurpose.JOBS,owner=current['owner_user_id'],channel=current['channel'])
        response=post('/v1/raven/jobs',payload);s.require(response.status_code in (200,202))
        receipt=s.RavenJobAccepted.model_validate(response.json()).model_dump(mode='json')
        s.require(receipt['job_id']==job_id)
        def status(timeout):
            r=s.signed(client,'/v1/raven/jobs/status',locator,s.ServicePurpose.JOBS,owner=current['owner_user_id'],channel=current['channel'],timeout=timeout)
            s.require(r.status_code==200);return s.RavenJobStatusResponse.model_validate(r.json()).model_dump(mode='json')
        terminal=s.wait_question_terminal(status)
        response=post('/v1/raven/jobs/citations',locator);s.require(response.status_code==200)
        citations=s.RavenLibraryCitationsResponse.model_validate(response.json()).model_dump(mode='json')
        answer=s.answer_record(current,current['question_message_id']);verify_model_free(current,terminal,answer,citations)
        no_generation(current,job_id)
        s.require(s.auxiliary(current)==aux_before)
        first=s.snapshot(fixture);s.require(first==before)
        first_counters=s.gateway_metrics.snapshot();s.require(all(v==0 for v in s.gateway_metrics.delta(counters,first_counters).values()))
        # Explicit exact duplicate follows proven delivery only; never retry an uncertain POST.
        response=post('/v1/raven/jobs',payload);s.require(response.status_code in (200,202))
        repeated=s.RavenJobAccepted.model_validate(response.json()).model_dump(mode='json')
        s.require(all(repeated[k]==receipt[k]for k in ('job_id','reply_message_id','source_revision')))
        time.sleep(2)
        after=s.snapshot(fixture);end=s.gateway_metrics.snapshot()
        s.require(before==first==after and s.answer_record(current,current['question_message_id'])==answer and s.auxiliary(current)==aux_before)
        delta=s.gateway_metrics.delta(counters,end);s.require(all(v==0 for v in delta.values()))
        callback=s.signed(client,'/api/method/raven_chat_bridge.native_reader.validation_fixture_state',
            {'owner_user_id':current['owner_user_id'],'channel_id':current['channel']},s.ServicePurpose.NATIVE_READ,
            owner=current['owner_user_id'],channel=current['channel'],bridge=True)
        s.require(callback.status_code==200)
        callbacks=[r for r in callback.json()['message']['callbacks']if r['job_id']==job_id]
        s.require(len(callbacks)==1 and callbacks[0]['reply_sha256']==answer['answer_sha256'])
        s.write_new(Path(str(args.receipt)+'.result.json'),{'status':'PHASE5_MODEL_FREE_NO_CONTEXT_PASS','job_id':job_id,
            'old_job_observation':previous,'terminal':terminal,'answer':answer,'citations':citations,'callback':callbacks[0],
            'before':before,'after':after,'gateway_before':counters,'gateway_first':first_counters,'gateway_after':end,
            'gateway_all_delta':delta,'document_work_delta':0,'exact_duplicate_upstream_delta':0,'native_university':False})


def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=('old-only','new-once'))
    p.add_argument('--fixture',type=Path,required=True);p.add_argument('--receipt',type=Path,required=True)
    p.add_argument('--owner-approved-live',action='store_true');a=p.parse_args()
    try:run(a);print(json.dumps({'status':'PROBE_COMPLETE','action':a.action,'native_university':False}));return 0
    except Exception as error:print(json.dumps({'status':'STOP_NO_RETRY','error_type':type(error).__name__}));return 2
if __name__=='__main__':raise SystemExit(main())
