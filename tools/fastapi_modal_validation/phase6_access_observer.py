"""Root-only bounded phase5 baseline/phase6 reads; never advances or submits jobs."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session
from scr.DB.models.rag_library import RagLibraryJob,RagLibraryResource
from . import scenario_acceptance as s
from .scenario_profiles import SECOND_OWNER
from .grounding_r3_observer import pinned_json

JOB='651062bb-90a8-44dd-87f8-71615b5eb9c4'
RESOURCE='f37225f5-7f63-421d-83ea-446d8b63bd75'


def identity(client,fixture,owner,*,revoked):
    response=s.signed(client,'/api/method/raven_chat_bridge.native_reader.library_identity',
        {'owner_user_id':owner},s.ServicePurpose.NATIVE_READ,owner=owner,bridge=True)
    s.require(response.status_code==200)
    data=response.json()['message']
    s.require(data['owner_user_id']==owner and data['enabled'] is True and data['has_student_record'] is True and 'Student' in data['roles'])
    s.require(data['lms_course_ids']==[] if revoked else fixture['course'] in data['lms_course_ids'])
    return {'enabled_student':True,'has_current_course_grant':not revoked,'identity_http_status':200}


def library_read(client,path,owner):
    return s.signed(client,path,None,s.ServicePurpose.LIBRARY,owner=owner,method='GET',raw=b'')


def read_access(client,fixture,*,revoked):
    owner=fixture['owner_user_id'];course=s.canonical_lms_course_ref(fixture['course'])
    result={'a_identity':identity(client,fixture,owner,revoked=revoked),
        'b_identity':identity(client,fixture,SECOND_OWNER,revoked=False)}
    tree='/v1/data/library/tree?'+urlencode({'course_ref':course})
    files='/v1/data/my-files?'+urlencode({'course_ref':course,'limit':8})
    process='/v1/processes/'+JOB
    a_tree=library_read(client,tree,owner);a_files=library_read(client,files,owner);a_job=library_read(client,process,owner)
    if revoked:s.require((a_tree.status_code,a_files.status_code,a_job.status_code)==(403,403,403))
    else:
        s.require((a_tree.status_code,a_files.status_code,a_job.status_code)==(200,200,200))
        page=a_files.json();s.require(page.get('next_cursor') is None and len(page['items'])<8
            and any(item['file_id']==RESOURCE for item in page['items']))
        status=a_job.json();s.require(status['job_id']==JOB and status['subject_id']==RESOURCE and status['status']=='completed')
    b_files=library_read(client,files,SECOND_OWNER);b_job=library_read(client,process,SECOND_OWNER)
    s.require(b_files.status_code==200 and b_job.status_code==403)
    page=b_files.json();s.require(page.get('next_cursor') is None and len(page['items'])<8
        and all(item['file_id']!=RESOURCE for item in page['items']))
    result.update(a_tree_status=a_tree.status_code,a_files_status=a_files.status_code,a_process_status=a_job.status_code,
        b_files_status=b_files.status_code,b_process_status=b_job.status_code,b_listing_excludes_a_private=True)
    return result


def owned_private_binding(fixture):
    engine=s.engine_owned()
    try:
        with Session(engine)as session:
            row=session.execute(select(RagLibraryJob.id,RagLibraryJob.state,RagLibraryJob.resource_id,
                RagLibraryResource.scope,RagLibraryResource.owner_user_id,RagLibraryResource.course_ref)
                .join(RagLibraryResource,RagLibraryResource.id==RagLibraryJob.resource_id)
                .where(RagLibraryJob.id==UUID(JOB),RagLibraryResource.id==UUID(RESOURCE))).one()
            s.require(str(row.resource_id)==RESOURCE and row.state=='completed' and row.scope=='private'
                and row.owner_user_id==fixture['owner_user_id'] and row.course_ref==s.canonical_lms_course_ref(fixture['course']))
            session.rollback()
    finally:engine.dispose()


def observe(args):
    s.runtime_gate(args.owner_approved_live);fixture=s.fixture_read(args.fixture)
    s.require(args.receipt.is_absolute() and not args.receipt.exists())
    baseline=None
    if args.action=='after':
        s.require(args.baseline is not None and args.baseline_sha256 is not None)
        baseline=pinned_json(args.baseline,args.baseline_sha256)
        s.require(baseline.get('schema')=='phase6-access-baseline/1' and baseline.get('synthetic') is True
            and baseline.get('phase')=='unpublished' and baseline.get('revision')==5
            and baseline.get('private_job_id')==JOB and baseline.get('private_resource_id')==RESOURCE)
    owned_private_binding(fixture)
    s.assert_own_channel_ready(fixture)
    aux=s.auxiliary(fixture);s.require(all(row['state']=='delivered' for row in aux))
    s.write_new(args.receipt,{'state':'STARTED_READS_ONLY_NO_CONTROL_NO_QUESTION_POST','action':args.action,
        'private_job_id':JOB,'private_resource_id':RESOURCE})
    with httpx.Client(timeout=15,trust_env=False,follow_redirects=False)as client:
        state=s.control_state(client);revoked=args.action=='after'
        s.require(state=={'synthetic':True,'revision':6 if revoked else 5,'phase':'revoked' if revoked else 'unpublished'})
        counters=s.gateway_metrics.snapshot()
        access=read_access(client,fixture,revoked=revoked)
        public=s.snapshot(fixture);private=s.snapshot(fixture,RESOURCE)
        end=s.gateway_metrics.snapshot();within=s.gateway_metrics.delta(counters,end)
        s.require(all(v==0 for v in within.values()) and s.auxiliary(fixture)==aux)
        result={'schema':'phase6-access-baseline/1' if not revoked else 'phase6-access-after/1',
            'synthetic':True,'native_university':False,'phase':state['phase'],'revision':state['revision'],
            'private_job_id':JOB,'private_resource_id':RESOURCE,'access':access,
            'public':public,'private':private,'gateway':end,'read_window_gateway_delta':within,
            'question_submissions':0,'control_advances':0,'historical_citations_denial_claimed':False}
        if baseline is not None:
            s.require(public==baseline['public'] and private==baseline['private'])
            delta=s.gateway_metrics.delta(baseline['gateway'],end);s.require(all(v==0 for v in delta.values()))
            result.update(status='PHASE6_READ_ACCESS_PASS',gateway_before=baseline['gateway'],gateway_all_delta=delta,
                document_work_delta=0,baseline_sha256=args.baseline_sha256)
        else:result['status']='PHASE5_PRE_CONTROL_BASELINE_PASS'
        s.write_new(Path(str(args.receipt)+'.result.json'),result)


def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=('baseline','after'))
    p.add_argument('--fixture',type=Path,required=True);p.add_argument('--receipt',type=Path,required=True)
    p.add_argument('--baseline',type=Path);p.add_argument('--baseline-sha256');p.add_argument('--owner-approved-live',action='store_true')
    args=p.parse_args()
    try:observe(args);print(json.dumps({'status':'READ_OBSERVATION_COMPLETE','action':args.action,'native_university':False}));return 0
    except Exception as error:print(json.dumps({'status':'STOP_NO_RETRY','error_type':type(error).__name__}));return 2
if __name__=='__main__':raise SystemExit(main())
