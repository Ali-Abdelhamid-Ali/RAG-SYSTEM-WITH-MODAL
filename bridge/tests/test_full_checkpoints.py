"""Fresh native checkpoint closure; synthetic metadata is not compute readiness."""
import json
import pytest
from contracts.assistant_v21.goldens import fixtures as f
from full_checkpoint_double import checkpoint_site, sources_site, auth_site, site, prepare  # noqa: F401


def request_for(s,doc,session,*,stage='scope',window_ms=1000):
    m,r=s.c.m,s.c.r
    binding=m.Binding.model_validate_json(doc.binding_json)
    selection=m.Selection.model_validate_json(doc.selection_json)
    certificates=m.CertificateBundle(**s.c.F,domain='prompt.certificates',binding=binding,history=[],derivations=[])
    deployments=f.deployments();deployments['limits']=binding.limits.model_dump(mode='json')
    prompt=m.PromptManifest(**s.c.F,binding=binding,intent='text-answer',selection=selection,
        dependencies=[{'dependency_id':'native-question','kind':'question','digest':doc.question_digest,
            'version':binding.source_revision,'resource':None,'derived_from':[],'span':None}],citations=[],
        deployments=deployments,required_roles=['text-generation'],template_digest='a'*64,policy_digest='b'*64,
        assembled_prompt_digest='c'*64,consent_version=1,forget_revision=1,certificate_bundle_digest=r.wire_digest(certificates))
    return m.CheckpointRequest(**s.c.F,domain='checkpoint.request',certificates=certificates,staging_receipt=None,
        compute_receipt=None,payload_digest=None,checkpoint_id='synthetic-'+stage,manifest=prompt,current_session=session,
        stage=stage,required_roles=['embedding'] if stage=='ingest' else [],consumer='library-worker' if stage=='ingest' else 'runner',
        requested_at_ms=s.c.storage.now_ms(),deadline_ms=s.c.storage.now_ms()+window_ms,transport_attempt=1)


def test_actual_native_source_scope_can_issue_only_one_second_nonpaid_permit(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,_=prepare(s,monkeypatch)
    doc,text,session,started,wall,_=s.checkpoints.fresh(s.conversation_id,result['submit']['job_id'])
    request=request_for(s,doc,session)
    decision=s.checkpoints.checkpoint(doc,request,session,started,wall,text)
    assert decision.outcome=='allow' and decision.permit.required_roles==[]
    assert decision.permit.start_before_ms-decision.permit.issued_at_ms<=1000
    assert decision.permit.binding==request.manifest.binding and decision.permit.single_use


def test_ingest_checkpoint_is_typed_denial_until_real_c5_registry(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,_=prepare(s,monkeypatch)
    doc,text,session,started,wall,_=s.checkpoints.fresh(s.conversation_id,result['submit']['job_id'])
    request=request_for(s,doc,session,stage='ingest')
    decision=s.checkpoints.checkpoint(doc,request,session,started,wall,text)
    assert decision.outcome=='deny' and decision.permit is None and decision.code=='profile-disabled'
    assert not decision.retry.automatic_paid_dispatch and decision.retry.remaining_attempts==0


def test_body_session_cannot_replace_current_native_family(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,_=prepare(s,monkeypatch)
    doc,text,session,started,wall,_=s.checkpoints.fresh(s.conversation_id,result['submit']['job_id'])
    request=request_for(s,doc,session)
    other=session.model_copy(update={'family_id':'40000000-0000-4000-8000-000000000004'})
    forged=request.model_copy(update={'current_session':other})
    with pytest.raises(s.f.PermissionError):s.checkpoints.checkpoint(doc,forged,session,started,wall,text)


def test_checkpoint_current_question_digest_is_not_body_authority(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,_=prepare(s,monkeypatch)
    doc,text,session,started,wall,_=s.checkpoints.fresh(s.conversation_id,result['submit']['job_id'])
    request=request_for(s,doc,session);raw=request.model_dump(mode='json')
    raw['manifest']['dependencies'][0]['digest']='f'*64
    forged=s.c.m.CheckpointRequest.model_validate(raw)
    with pytest.raises(s.c.r.Refusal,match='manifest-question-digest'):
        s.checkpoints.checkpoint(doc,forged,session,started,wall,text)


def test_expired_original_authority_is_not_reminted_for_retry(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,_=prepare(s,monkeypatch)
    original=next(iter(s.rows[s.c.TURN].values()))['authority_json']
    monkeypatch.setattr(s.c.storage,'now_ms',lambda:40001)
    s.turns.poll(s.conversation_id,result['submit']['job_id'])
    assert next(iter(s.rows[s.c.TURN].values()))['authority_json']==original
    assert len(s.peer_calls)==2 and s.peer_calls[1].events==[]


def test_accepted_control_ack_does_not_claim_queued_job(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,_=prepare(s,monkeypatch)
    row=next(iter(s.rows[s.c.TURN].values()))
    assert row['handoff_state']=='accepted' and row['state']=='pending' and row['status_json']==''
    assert result['api_admission'] is False


def test_terminal_job_does_not_start_another_transport(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,_=prepare(s,monkeypatch)
    row=next(iter(s.rows[s.c.TURN].values()));row['state']='cancelled';s.f.db.commit()
    calls=len(s.peer_calls)
    answer=s.checkpoints.progress(s.conversation_id,result['submit']['job_id'])
    assert answer['state']=='cancelled' and len(s.peer_calls)==calls


def test_incoming_same_event_id_different_body_is_conflict(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,_=prepare(s,monkeypatch)
    doc,text,session,started,wall,_=s.checkpoints.fresh(s.conversation_id,result['submit']['job_id'])
    first=request_for(s,doc,session)
    e=s.c.m.ControlEvent(event_id='synthetic-checkpoint-event',idempotency_key=s.c.r.event_key(first),payload=first)
    s.c.incoming(e,owner=session.owner,parent_kind='turn',parent_id=doc.name)
    second=first.model_copy(update={'checkpoint_id':'different-checkpoint'})
    other=s.c.m.ControlEvent(event_id=e.event_id,idempotency_key=s.c.r.event_key(second),payload=second)
    with pytest.raises(s.f.PermissionError):s.c.incoming(other,owner=session.owner,parent_kind='turn',parent_id=doc.name)


def pending_request(s,monkeypatch):
    result,_=prepare(s,monkeypatch)
    doc,text,session,started,wall,_=s.checkpoints.fresh(s.conversation_id,result['submit']['job_id'])
    request=request_for(s,doc,session,window_ms=30000)
    event=s.c.m.ControlEvent(event_id='late-checkpoint',idempotency_key=s.c.r.event_key(request),payload=request)
    s.checkpoints.receive(doc,event,session,started,wall,text)
    s.f.db.commit()  # Native HTTP response that received the original checkpoint.
    return result,request,event


def decisions(s):
    return [row for row in s.rows[s.c.DECISION].values() if row['record_kind']=='outgoing'
        and row['event_json'] and s.c.r.parse_json(row['event_json'].encode())['domain']=='checkpoint.decision']


def test_checkpoint_allow_is_minted_at_send_after_delayed_foreground_poll(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,request,event=pending_request(s,monkeypatch)
    assert decisions(s)==[]  # No one-second permit journaled during the prior HTTP.
    monkeypatch.setattr(s.c.storage,'now_ms',lambda:12001)
    s.checkpoints.progress(s.conversation_id,result['submit']['job_id']);s.f.db.commit()
    outgoing=decisions(s);assert len(outgoing)==1
    value=s.c.m.CheckpointDecision.model_validate_json(outgoing[0]['event_json'])
    assert value.outcome=='allow' and value.permit.issued_at_ms==12001
    assert value.permit.issued_at_ms<=12001<value.permit.start_before_ms<=13001
    assert len(s.peer_calls)==2 and s.peer_calls[-1].events[0].payload==value
    assert outgoing[0]['state']=='accepted'
    # Exact replay of the incoming event never mints another decision.
    doc,text,session,started,wall,_=s.checkpoints.fresh(s.conversation_id,result['submit']['job_id'])
    s.checkpoints.receive(doc,event,session,started,wall,text)
    assert len(decisions(s))==1


def test_lost_ack_cannot_retry_expired_short_permit_or_reset_slots(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,request,event=pending_request(s,monkeypatch)
    now=[12001];monkeypatch.setattr(s.c.storage,'now_ms',lambda:now[0])
    peer=s.c.exchange
    def lost(request,**kwargs):
        peer(request,**kwargs)  # Named port commits the exact claim before HTTP.
        raise OSError('synthetic-uncertain-response')
    monkeypatch.setattr(s.c,'exchange',lost)
    with pytest.raises(OSError,match='^synthetic-uncertain-response$'):
        s.checkpoints.progress(s.conversation_id,result['submit']['job_id'])
    s.f.db.rollback()  # Failed native request preserves the committed sending claim.
    previous=dict(decisions(s)[0]);assert previous['attempts']==1 and previous['state']=='sending'
    now[0]=14002
    s.checkpoints.progress(s.conversation_id,result['submit']['job_id']);s.f.db.commit()
    current=decisions(s)[0]
    assert current['event_json']==previous['event_json'] and current['event_digest']==previous['event_digest']
    assert current['event_id']==previous['event_id'] and current['attempts']==1
    assert current['state']=='dead-letter' and current['safe_code']=='expired'
    assert len(s.peer_calls)==2 and len(decisions(s))==1


@pytest.mark.parametrize('case',['source','session','deadline'])
def test_delayed_checkpoint_cannot_materialize_after_source_or_authority_change(checkpoint_site,monkeypatch,case):
    s=checkpoint_site;result,request,event=pending_request(s,monkeypatch)
    now=40001 if case=='deadline' else 12001
    monkeypatch.setattr(s.c.storage,'now_ms',lambda:now)
    if case=='source':s.rows['Course Lesson']['L1']['body']='<p>Changed native content</p>'
    elif case=='session':s.rows['Sessions'].clear()
    s.f.db.commit()
    if case=='deadline':
        s.checkpoints.progress(s.conversation_id,result['submit']['job_id'])
        incoming=[row for row in s.rows[s.c.DECISION].values() if row['event_id']==event.event_id]
        assert len(incoming)==1 and incoming[0]['state']=='refused' and incoming[0]['safe_code']=='expired'
    else:
        with pytest.raises(s.f.PermissionError):s.checkpoints.progress(s.conversation_id,result['submit']['job_id'])
    assert decisions(s)==[]
    assert not any(isinstance(e.payload,s.c.m.CheckpointDecision) for call in s.peer_calls for e in call.events)


def test_same_checkpoint_cannot_be_reissued_under_a_new_event_id(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,request,event=pending_request(s,monkeypatch)
    doc,text,session,started,wall,_=s.checkpoints.fresh(s.conversation_id,result['submit']['job_id'])
    duplicate=s.c.m.ControlEvent(event_id='different-event-same-checkpoint',idempotency_key=event.idempotency_key,payload=request)
    with pytest.raises(s.f.PermissionError):s.checkpoints.receive(doc,duplicate,session,started,wall,text)
    assert decisions(s)==[]
