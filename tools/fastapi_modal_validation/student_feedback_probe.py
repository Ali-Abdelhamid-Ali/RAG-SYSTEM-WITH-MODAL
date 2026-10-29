"""Root-only existing delivered-job feedback acceptance; never submits a question.

No SDK writes, model calls, raw student text, or automatic PATCH retry.
"""
from __future__ import annotations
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
from scr.DB.models.student_feedback_event import StudentFeedbackEvent
from scr.integrations.raven_job_contract import deterministic_reply_id
from scr.integrations.raven_persistence import RavenPersistenceAdapter,RavenPersistenceSettings
from scr.shared.service_auth import ServicePurpose
from scr.trace_redaction import TraceExportSettings,TraceRedactor
from scr.trace_langsmith import LangSmithSettings,_default_client,job_root_run_id
from .scenario_acceptance import runtime_gate,engine_owned,signed
from .validate import require,write_new,fixture_read

JOB=UUID('e54bd3ea-871f-5f8a-827b-ef5ca62417e1')
ROOT=UUID('01a14270-15b3-7d83-9d35-25e449e251a6')
PROJECT='rag-synthetic-grounding-20261016'
KEY='raven_student_feedback_event'


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),default=str).encode()).hexdigest()


def get(obj,name):
    return obj.get(name) if isinstance(obj,dict) else getattr(obj,name,None)


def root_proof(client,settings,trace,job):
    require(settings.project==PROJECT)
    project=client.read_project(project_name=PROJECT);pid=get(project,'id');require(pid is not None)
    root=client.read_run(ROOT,project_id=pid)
    meta=(get(root,'extra') or {}).get('metadata',{})
    redactor=TraceRedactor.from_settings(trace)
    require(str(get(root,'id'))==str(ROOT) and get(root,'parent_run_id') is None
            and str(get(root,'session_id'))==str(pid)
            and meta.get('job_id')==redactor.redact_attributes({'job_id':JOB}).get('job_id')
            and meta.get('student_pseudonym')==redactor.student_pseudonym(job['owner_user_id'])
            and meta.get('student_pseudonym') is not None and meta.get('job_state')=='delivered')
    return {'root_id':str(ROOT),'project_id':str(pid),'inputs_sha256':digest(get(root,'inputs')),
            'outputs_sha256':digest(get(root,'outputs'))}


def job_metadata(engine,fixture):
    cols=('id','owner_user_id','site','channel_id','kind','chat_id','state','accepted_at',
          'traceparent','question_message_id','source_revision','raven_reply_message_id')
    with Session(engine) as session:
        row=session.execute(select(*(getattr(RagChatJob,k) for k in cols)).where(RagChatJob.id==JOB)).mappings().one()
        job=dict(row);session.rollback()
    require(job['owner_user_id']==fixture['owner_user_id'] and job['site']==fixture['site']
            and job['channel_id']==fixture['channel'] and job['state']=='delivered'
            and job['kind']=='answer' and job['chat_id'] is None)
    require(str(job['raven_reply_message_id'])==str(deterministic_reply_id(job['site'],job['channel_id'],job['question_message_id'],job['source_revision'])))
    require(job_root_run_id(JOB,job['traceparent'],job['accepted_at'])==ROOT)
    return job


def events(engine):
    cols=('id','revision','rating','event_state','supersedes','status','failure_code')
    with Session(engine) as session:
        rows=[dict(r) for r in session.execute(select(*(getattr(StudentFeedbackEvent,k) for k in cols))
                .where(StudentFeedbackEvent.job_id==JOB).order_by(StudentFeedbackEvent.revision).limit(5)).mappings()]
        session.rollback()
    require(len(rows)<5)
    return rows


def value_for(row):
    return {'revision':row['revision'],'state':row['event_state'],'rating':row['rating'],'supersedes':row['supersedes']}


def feedback_proof(client,row):
    remote=client.read_feedback(UUID(row['id']));value=get(remote,'value')
    require(str(get(remote,'id'))==row['id'] and str(get(remote,'run_id'))==str(ROOT)
            and get(remote,'key')==KEY and type(value) is dict and type(value.get('revision')) is int
            and value==value_for(row) and get(remote,'score') is None)
    return {'id':row['id'],'revision':row['revision'],'state':row['event_state'],
            'rating':row['rating'],'supersedes':row['supersedes'],'value_sha256':digest(value),'score_absent':True}


def receipt_proof(path,sha):
    require(path.is_absolute() and path.is_file() and not path.is_symlink() and path.stat().st_size<1024*1024)
    raw=path.read_bytes();require(hashlib.sha256(raw).hexdigest()==sha)
    obj=json.loads(raw)
    require(obj.get('schema')=='raven-langsmith-export-attempt/1'
            and obj.get('root_run_id')==str(ROOT) and obj.get('job_id')==str(JOB)
            and obj.get('state')=='prepared' and obj.get('completeness',{}).get('complete') is True)
    return {'sha256':sha,'prepared_only':True}


def mutate(client,path,rating,job):
    response=signed(client,path,{'feedback':rating},ServicePurpose.CHAT_METADATA,
                    owner=job['owner_user_id'],channel=job['channel_id'],method='PATCH')
    require(response.status_code==200 and response.json()=={'status':'updated'})


def run(args):
    runtime_gate(args.approved)
    require(args.output.is_absolute() and args.output.parent.is_dir() and not args.output.exists())
    fixture=fixture_read(args.fixture)
    receipt=receipt_proof(args.trace_receipt,args.trace_receipt_sha256)
    trace=TraceExportSettings.from_environment();require(trace.enabled)
    settings=LangSmithSettings.from_environment(trace);require(settings.project==PROJECT)
    sdk=_default_client(settings);engine=engine_owned()
    try:
        job=job_metadata(engine,fixture);require(events(engine)==[])
        before=root_proof(sdk,settings,trace,job)
        chat=RavenPersistenceAdapter(settings=RavenPersistenceSettings(site=job['site'])).chat_id_for_channel(job['channel_id'])
        path=f'/v1/chats/{chat}/messages/{job["raven_reply_message_id"]}/feedback'
        write_new(args.output,{'state':'STARTED_NO_AUTOMATIC_RETRY','job_id':str(JOB),'root':before,'prepared_receipt':receipt})
        results=[]
        with httpx.Client(timeout=15,trust_env=False,follow_redirects=False) as client:
            for revision,rating in enumerate(('like','dislike',None),1):
                marker=Path(str(args.output)+f'.step{revision}.started.json')
                write_new(marker,{'revision':revision,'rating':rating,'state':'PATCH_MAY_COMMIT'})
                mutate(client,path,rating,job)
                for _ in range(120):
                    rows=events(engine);require(len(rows)<=revision)
                    if len(rows)==revision:
                        row=rows[-1]
                        require(row['revision']==revision and row['rating']==rating and row['event_state']==('cleared' if rating is None else 'set')
                                and row['supersedes']==(results[-1]['id'] if results else None))
                        require(row['status']!='blocked')
                        if row['status']=='delivered':break
                    time.sleep(2)
                else:require(False)
                result=feedback_proof(sdk,row)
                # Explicit duplicate only after proven first commit/delivery; never an unknown-outcome retry.
                mutate(client,path,rating,job);require(events(engine)==rows)
                results.append(result)
                write_new(Path(str(args.output)+f'.step{revision}.delivered.json'),result)
        after=root_proof(sdk,settings,trace,job);require(before==after)
        result={'status':'PASS_EXISTING_JOB_FEEDBACK_ONLY','job_id':str(JOB),'root':after,
                'events':results,'current_revision':3,'current_state':'cleared','patches':6,
                'sdk_writes':0,'model_calls':0,'native_ui_proven':False}
        write_new(Path(str(args.output)+'.result.json'),result)
        return result
    finally:
        engine.dispose()
        close=getattr(sdk,'close',None)
        if callable(close):close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--approved',action='store_true');parser.add_argument('--fixture',type=Path,required=True)
    parser.add_argument('--trace-receipt',type=Path,required=True);parser.add_argument('--trace-receipt-sha256',required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    try:print(json.dumps(run(args),sort_keys=True))
    except Exception:
        print(json.dumps({'status':'STOP_NO_RETRY','job_id':str(JOB),'error':'acceptance_not_proven'}));raise SystemExit(2)

if __name__=='__main__':main()
