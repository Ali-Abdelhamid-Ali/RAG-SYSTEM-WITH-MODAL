"""Existing fixed phase5 terminal diagnostic/finish; no initial question submission."""
import argparse
import hashlib
import json
from pathlib import Path
import time
import httpx
from . import scenario_acceptance as s
from . import unpublished_no_context_probe as p
from .grounding_r3_observer import pinned_json

JOB='539c59a1-7b08-5ae2-bf15-9c629400fa2c'
GATEWAY_BEFORE_SHA='0cf4a3c22c8920e74add887e8e98c00f6712a991fc6ea7f272aa63075cc59f5b'


def check(stages,name,callback):
    try:callback();stages[name]=True
    except Exception:stages[name]=False


def diagnostic(client,current,fixture):
    locator={'owner_user_id':current['owner_user_id'],'channel_id':current['channel'],
        'question_message_id':current['question_message_id'],'source_revision':0}
    def post(path,value):return s.signed(client,path,value,s.ServicePurpose.JOBS,owner=current['owner_user_id'],channel=current['channel'])
    response=post('/v1/raven/jobs/status',locator);s.require(response.status_code==200)
    terminal=s.RavenJobStatusResponse.model_validate(response.json()).model_dump(mode='json')
    response=post('/v1/raven/jobs/citations',locator);s.require(response.status_code==200)
    citations=s.RavenLibraryCitationsResponse.model_validate(response.json()).model_dump(mode='json')
    answer=s.answer_record(current,current['question_message_id'])
    stages={}
    check(stages,'model_free_terminal_answer_citations',lambda:p.verify_model_free(current,terminal,answer,citations))
    check(stages,'generation_never_started',lambda:p.no_generation(current,JOB))
    rows=s.auxiliary(current)
    stages['aux_all_delivered']=all(r['state']=='delivered' for r in rows)
    callback=s.signed(client,'/api/method/raven_chat_bridge.native_reader.validation_fixture_state',
        {'owner_user_id':current['owner_user_id'],'channel_id':current['channel']},s.ServicePurpose.NATIVE_READ,
        owner=current['owner_user_id'],channel=current['channel'],bridge=True)
    s.require(callback.status_code==200)
    callbacks=[r for r in callback.json()['message']['callbacks']if r['job_id']==JOB]
    stages['callback_exact_hash']=len(callbacks)==1 and callbacks[0]['reply_sha256']==answer['answer_sha256']
    summary={'job_id':JOB,'terminal':terminal,'citations':citations,'answer_sha256':answer['answer_sha256'],
        'answer_characters':len(answer['synthetic_answer']),'decision':answer['decision'],'source_count':len(answer['sources']),
        'auxiliary':rows,'callbacks':callbacks,'stages':stages}
    return summary,answer,locator


def run(args):
    s.runtime_gate(args.owner_approved_live);fixture=s.fixture_read(args.fixture)
    current=s.profile(fixture,'unpublished',question_profile=p.UNPUBLISHED_PROFILE)
    s.require(str(s.deterministic_job_id(current['site'],current['channel'],current['question_message_id']))==JOB)
    original=pinned_json(args.original,args.original_sha256)
    s.require(original.get('state')=='STARTING_ONE_NEW_PHASE5_NO_RETRY' and original.get('job_id')==JOB
        and original.get('profile')==p.UNPUBLISHED_PROFILE and original.get('question_message_id')==current['question_message_id'])
    s.require(args.receipt.is_absolute() and not args.receipt.exists())
    s.write_new(args.receipt,{'state':'EXISTING_PHASE5_OBSERVATION_NO_INITIAL_POST','job_id':JOB,
        'original_sha256':args.original_sha256,'finish_requested':args.finish_existing,'repeat_requested':args.repeat_existing})
    with httpx.Client(timeout=15,trust_env=False,follow_redirects=False)as client:
        s.require(s.control_state(client)=={'synthetic':True,'revision':5,'phase':'unpublished'})
        result,answer,locator=diagnostic(client,current,fixture)
        snapshot=s.snapshot(fixture);result['empty_scope']=p.empty_scope(snapshot,fixture)
        result['gateway']=s.gateway_metrics.snapshot();result['old_job_metadata']=p.old_metadata(fixture)
        result['original_attempt_result']='FAIL_PRESERVED_NOT_REPLACED'
        if args.finish_existing:
            s.require(args.gateway_before is not None and args.gateway_before_sha256 is not None
                and args.documents_before is not None and args.documents_before_sha256 is not None)
            s.require(args.gateway_before_sha256==GATEWAY_BEFORE_SHA)
            baseline=pinned_json(args.gateway_before,args.gateway_before_sha256)
            s.require(baseline.get('exit_code')==0 and baseline.get('at_utc')=='2026-10-16T04:25:10.634243+00:00'
                and baseline.get('result',{}).get('status')=='READ_ONLY_PRE_RELOAD_DIAGNOSIS')
            counters=baseline['result']['gateway']
            before_doc=pinned_json(args.documents_before,args.documents_before_sha256)
            s.require(before_doc.get('stage')=='unpublished' and before_doc.get('native_university') is False)
            s.require(before_doc['snapshot']==snapshot)
            s.require(all(result['stages'].values()))
            delta=s.gateway_metrics.delta(counters,result['gateway']);s.require(all(v==0 for v in delta.values()))
            result['gateway_historical_before']=counters;result['historical_gateway_delta']=delta
            aux_before=result['auxiliary'];counter_before=result['gateway']
            if args.repeat_existing:
                payload=dict(locator,question=current['question'],library_selection={'course_ref':s.canonical_lms_course_ref(fixture['course']),
                    'chapter_refs':[s.lms_node_alias('chapter',fixture['chapter'])],
                    'lesson_refs':[s.lms_node_alias('lesson',s.NEW_LESSON)],'private_resource_ids':[]})
                response=s.signed(client,'/v1/raven/jobs',payload,s.ServicePurpose.JOBS,owner=current['owner_user_id'],channel=current['channel'])
                s.require(response.status_code in(200,202))
                receipt=s.RavenJobAccepted.model_validate(response.json()).model_dump(mode='json')
                s.require(receipt['job_id']==JOB and receipt['reply_message_id']==str(s.deterministic_reply_id(current['site'],current['channel'],current['question_message_id'])) and receipt['source_revision']==0)
                time.sleep(2)
                result['confirmed_exact_duplicate']=receipt
            after=s.snapshot(fixture);end=s.gateway_metrics.snapshot()
            s.require(after==snapshot and s.auxiliary(current)==aux_before and s.answer_record(current,current['question_message_id'])==answer)
            repeat=s.gateway_metrics.delta(counter_before,end);s.require(all(v==0 for v in repeat.values()))
            result.update(status='EXISTING_PHASE5_FINISH_PASS',gateway_after=end,repeat_gateway_delta=repeat,
                document_work_delta=0,before_documents=snapshot,after_documents=after)
        else:
            s.require(not args.repeat_existing)
            result['status']='EXISTING_PHASE5_DIAGNOSTIC_ONLY_NOT_ACCEPTANCE'
        result.update(native_university=False,initial_question_submissions=0)
        s.write_new(Path(str(args.receipt)+'.result.json'),result)


def main():
    q=argparse.ArgumentParser();q.add_argument('--fixture',type=Path,required=True)
    q.add_argument('--original',type=Path,required=True);q.add_argument('--original-sha256',required=True)
    q.add_argument('--receipt',type=Path,required=True);q.add_argument('--owner-approved-live',action='store_true')
    q.add_argument('--finish-existing',action='store_true');q.add_argument('--repeat-existing',action='store_true')
    q.add_argument('--gateway-before',type=Path);q.add_argument('--gateway-before-sha256')
    q.add_argument('--documents-before',type=Path);q.add_argument('--documents-before-sha256');args=q.parse_args()
    try:run(args);print(json.dumps({'status':'EXISTING_OBSERVATION_COMPLETE','job_id':JOB}));return 0
    except Exception as error:print(json.dumps({'status':'STOP_NO_RETRY','error_type':type(error).__name__}));return 2
if __name__=='__main__':raise SystemExit(main())
