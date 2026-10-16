"""Finish only the already delivered fixed R3 job; never initial-submit/generate."""
import argparse
import hashlib
import json
from pathlib import Path
import time
import httpx
from . import scenario_acceptance as s

EXPECTED_JOB='536b2fe6-368d-5699-90e8-84e0d6cee342'
PROFILE='deleted_grounding_r3'


def pinned_json(path,digest):
    s.require(path.is_absolute() and not path.is_symlink() and path.stat().st_size<=16*1024*1024)
    raw=path.read_bytes();s.require(hashlib.sha256(raw).hexdigest()==digest)
    value=json.loads(raw);s.require(type(value)is dict);return value


def verify_existing(current,terminal,answer,citations):
    s.require(str(s.deterministic_job_id(current['site'],current['channel'],current['question_message_id']))==EXPECTED_JOB)
    s.require(terminal['job_id']==EXPECTED_JOB and terminal['status']=='delivered')
    s.require(answer['id']==EXPECTED_JOB and answer['state']=='delivered' and answer['internal_marker_absent'])
    s.require(answer['answer_sha256']==hashlib.sha256(answer['synthetic_answer'].encode()).hexdigest())
    s.verify_grounding_answer(PROFILE,answer,citations)


def observe(fixture,original,original_sha,receipt,approved,*,repeat_existing=False,before_snapshot=None,before_sha=None):
    s.runtime_gate(approved)
    reservation=pinned_json(original,original_sha)
    current=s.profile(fixture,'deleted',question_profile=PROFILE)
    s.require(reservation==dict(state='STARTING_NO_RETRY',action='question',stage='deleted',question_profile=PROFILE,
        question_message_id=current['question_message_id'],job_id=EXPECTED_JOB))
    s.require(receipt.is_absolute() and not receipt.exists() and not Path(str(receipt)+'.result.json').exists())
    prior=None
    if before_snapshot is not None:
        s.require(before_sha is not None);baseline_envelope=pinned_json(before_snapshot,before_sha)
        s.require(baseline_envelope['stage']=='deleted' and baseline_envelope['native_university'] is False)
        prior=baseline_envelope['snapshot'];s.require(type(prior)is dict)
        s.removed_grounding_resource_proof(prior)
    s.write_new(receipt,dict(state='STARTING_EXISTING_R3_OBSERVATION_NO_INITIAL_SUBMIT',job_id=EXPECTED_JOB,
        original_reservation_sha256=original_sha,repeat_existing_requested=repeat_existing))
    with httpx.Client(timeout=15,follow_redirects=False,trust_env=False)as client:
        s.require(s.control_state(client)['phase']=='deleted')
        locator=dict(owner_user_id=current['owner_user_id'],channel_id=current['channel'],question_message_id=current['question_message_id'],source_revision=0)
        def post(path,payload):return s.signed(client,path,payload,s.ServicePurpose.JOBS,owner=current['owner_user_id'],channel=current['channel'])
        response=post('/v1/raven/jobs/status',locator);s.require(response.status_code==200)
        terminal=s.RavenJobStatusResponse.model_validate(response.json()).model_dump(mode='json')
        response=post('/v1/raven/jobs/citations',locator);s.require(response.status_code==200)
        citations=s.RavenLibraryCitationsResponse.model_validate(response.json()).model_dump(mode='json')
        answer=s.answer_record(current,current['question_message_id']);verify_existing(current,terminal,answer,citations)
        followups=s.wait_followups(current)
        first=s.snapshot(fixture);s.removed_grounding_resource_proof(first)
        if prior is not None:s.require(prior==first)
        baseline=s.gateway_metrics.snapshot();repeated=None
        if repeat_existing:
            payload=dict(locator,question=current['question'],library_selection=dict(course_ref=s.canonical_lms_course_ref(fixture['course']),
                chapter_refs=[s.lms_node_alias('chapter',fixture['chapter'])],lesson_refs=[s.lms_node_alias('lesson',current['lesson'])],private_resource_ids=[]))
            s.RavenJobRequest.model_validate(payload)
            response=post('/v1/raven/jobs',payload);s.require(response.status_code in(200,202))
            repeated=s.RavenJobAccepted.model_validate(response.json()).model_dump(mode='json')
            s.require(repeated['job_id']==EXPECTED_JOB and repeated['source_revision']==0
                and repeated['reply_message_id']==str(s.deterministic_reply_id(current['site'],current['channel'],current['question_message_id'])))
            time.sleep(2)
        after=s.snapshot(fixture);gateway_after=s.gateway_metrics.snapshot();delta=s.gateway_metrics.delta(baseline,gateway_after)
        s.require(first==after and all(x==0 for x in delta.values()) and answer==s.answer_record(current,current['question_message_id']) and followups==s.auxiliary(current))
        response=s.signed(client,'/api/method/raven_chat_bridge.native_reader.validation_fixture_state',
            dict(owner_user_id=current['owner_user_id'],channel_id=current['channel']),s.ServicePurpose.NATIVE_READ,
            owner=current['owner_user_id'],channel=current['channel'],bridge=True)
        s.require(response.status_code==200)
        callbacks=[x for x in response.json()['message']['callbacks']if x['job_id']==EXPECTED_JOB]
        s.require(len(callbacks)==1 and callbacks[0]['reply_sha256']==answer['answer_sha256'])
    result=dict(schema='existing-grounding-r3-observation/1',job_id=EXPECTED_JOB,initial_job_submissions=0,
        repeat_existing_submissions=int(repeat_existing),original_driver_result_preserved=True,terminal=terminal,
        answer=answer,citations=citations,followups=followups,callbacks=callbacks,first=first,after=after,
        repeat_gateway_delta=delta,observation_document_work_delta=0,
        historical_phase4_snapshot_unchanged=prior is not None,historical_phase4_receipt_sha256=before_sha,
        native_university=False)
    s.write_new(Path(str(receipt)+'.result.json'),result);return result


def main(argv=None):
    p=argparse.ArgumentParser();p.add_argument('--fixture',type=Path,required=True);p.add_argument('--original',type=Path,required=True)
    p.add_argument('--original-sha256',required=True);p.add_argument('--receipt',type=Path,required=True)
    p.add_argument('--before-snapshot',type=Path);p.add_argument('--before-sha256');p.add_argument('--repeat-existing',action='store_true')
    p.add_argument('--owner-approved-live',action='store_true');a=p.parse_args(argv)
    try:
        observe(s.fixture_read(a.fixture),a.original,a.original_sha256,a.receipt,a.owner_approved_live,
            repeat_existing=a.repeat_existing,before_snapshot=a.before_snapshot,before_sha=a.before_sha256)
    except Exception as error:
        print(json.dumps(dict(status='STOP_NO_RETRY',error_type=type(error).__name__)));return 2
    print(json.dumps(dict(status='EXISTING_R3_OBSERVATION_PASS',job_id=EXPECTED_JOB)));return 0

if __name__=='__main__':raise SystemExit(main())
