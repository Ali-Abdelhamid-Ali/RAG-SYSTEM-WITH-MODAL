import json
from copy import deepcopy
import pytest
from full_auth_double import auth_site, site  # noqa: F401


def response(s,request,outcome='accepted',*,code=None,retry=None):
    event=request.events[0]
    return s.full_control.models.FullResponse(contract='assistant-v2.1',profile='full-r1',domain='control.response',
        direction='rag-to-native',owner=request.owner,channel_id=request.channel_id,events=[],site=request.site,
        purpose=request.purpose,poll_nonce=request.poll_nonce,request_digest=s.full_control.rules.digest(request.model_dump(mode='json')),
        acks=[{'event_id':event.event_id,'idempotency_key':event.idempotency_key,'outcome':outcome,
            'refusal_code':code,'retry':retry or {'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False}}])


def test_outbox_claim_fence_duplicate_and_ack(auth_site):
    s=auth_site;s.full_browser.bootstrap(**s.args)
    c=s.full_control
    name,fence,request=c.claim()
    before=s.rows[s.full_sessions.EVENT][name]['event_json']
    assert c.claim() is None
    with pytest.raises(PermissionError):c.finish(name,fence+1,request,response(s,request))
    c.finish(name,fence,request,response(s,request))
    assert s.rows[s.full_sessions.EVENT][name]['state']=='acked'
    assert s.rows[s.full_sessions.EVENT][name]['event_json']==before
    assert c.claim() is None


def test_retry_keeps_event_bytes_and_stops_at_three_attempts(auth_site,monkeypatch):
    s=auth_site;s.full_browser.bootstrap(**s.args);c=s.full_control
    name,_,request=c.claim();saved=request.events[0].model_dump_json()
    for number in (1,2):
        monkeypatch.setattr(c.storage,'now_ms',lambda:10000+number*15001)
        next_name,fence,retry=c.claim()
        assert next_name==name and fence==number+1 and retry.events[0].model_dump_json()==saved
        assert retry.poll_nonce!=request.poll_nonce
    monkeypatch.setattr(c.storage,'now_ms',lambda:55003)
    assert c.claim() is None
    assert s.rows[s.full_sessions.EVENT][name]['state']=='dead-letter'


def test_expired_or_revoked_grant_never_emitted(auth_site,monkeypatch):
    s=auth_site;result=s.full_browser.bootstrap(**s.args).get_json()['message']
    monkeypatch.setattr(s.full_sessions.storage,'now_ms',lambda:70000)
    assert s.full_control.claim() is None
    assert next(iter(s.rows[s.full_sessions.EVENT].values()))['state']=='dead-letter'


def test_background_pump_transports_only_saved_authority_and_no_new_grant(auth_site,monkeypatch):
    s=auth_site;s.full_browser.bootstrap(**s.args)
    before=deepcopy(s.rows[s.full_sessions.GRANT]);s.f.local.request=None
    def exchange(request):return response(s,request)
    monkeypatch.setattr(s.full_control,'exchange',exchange)
    s.full_control.pump()
    assert len(s.rows[s.full_sessions.GRANT])==1
    grant=next(iter(s.rows[s.full_sessions.GRANT].values()))
    assert grant['authority_json']==next(iter(before.values()))['authority_json']
    assert grant['state']=='acked'
    with pytest.raises(PermissionError):s.full_sessions.current(create=True)


def test_unknown_domain_and_retargeted_payload_rejected(auth_site):
    s=auth_site;s.full_browser.bootstrap(**s.args)
    name=next(iter(s.rows[s.full_sessions.EVENT]))
    value=json.loads(s.rows[s.full_sessions.EVENT][name]['event_json'])
    value['payload']['owner']['owner_pseudonym']='foreign'
    s.rows[s.full_sessions.EVENT][name]['event_json']=json.dumps(value)
    with pytest.raises(PermissionError):s.full_control.claim()


def unavailable(s,request,*,remaining=2,delay=500):
    return response(s,request,'refused',code='unavailable',retry={
        'mode':'retry-identical-transport','remaining_attempts':remaining,
        'retry_after_ms':delay,'automatic_paid_dispatch':False})


def test_temporary_ack_obeys_delay_then_accepts_same_event_with_new_poll(auth_site,monkeypatch):
    s=auth_site;s.full_browser.bootstrap(**s.args);c=s.full_control
    name,fence,request=c.claim();saved=request.events[0].model_dump_json()
    c.finish(name,fence,request,unavailable(s,request,delay=500))
    row=s.rows[s.full_sessions.EVENT][name]
    assert row['state']=='pending' and row['lease_until_ms']==10500
    assert next(iter(s.rows[s.full_sessions.GRANT].values()))['state']=='pending'
    assert c.claim() is None
    monkeypatch.setattr(c.storage,'now_ms',lambda:10499)
    assert c.claim() is None
    monkeypatch.setattr(c.storage,'now_ms',lambda:10500)
    new_name,new_fence,retry=c.claim()
    assert new_name==name and new_fence>fence and retry.poll_nonce!=request.poll_nonce
    assert retry.events[0].model_dump_json()==saved
    with pytest.raises(PermissionError):c.finish(name,fence,request,response(s,request))
    assert s.rows[s.full_sessions.EVENT][name]['state']=='sending'
    c.finish(name,new_fence,retry,response(s,retry))
    assert s.rows[s.full_sessions.EVENT][name]['state']=='acked'


def test_remote_retry_allowance_only_tightens_local_three_slot_budget(auth_site,monkeypatch):
    s=auth_site;s.full_browser.bootstrap(**s.args);c=s.full_control
    name,fence,request=c.claim()
    c.finish(name,fence,request,unavailable(s,request,remaining=1,delay=0))
    assert s.rows[s.full_sessions.EVENT][name]['attempts']==2
    name,fence,request=c.claim()
    assert s.rows[s.full_sessions.EVENT][name]['attempts']==3
    c.finish(name,fence,request,unavailable(s,request,remaining=2,delay=0))
    assert s.rows[s.full_sessions.EVENT][name]['state']=='refused'
    assert next(iter(s.rows[s.full_sessions.GRANT].values()))['state']=='refused'
    assert c.claim() is None


@pytest.mark.parametrize('case',['expired-now','delay-crosses-expiry'])
def test_temporary_ack_never_extends_original_grant_deadline(auth_site,monkeypatch,case):
    s=auth_site;s.full_browser.bootstrap(**s.args);c=s.full_control
    if case=='expired-now':monkeypatch.setattr(c.storage,'now_ms',lambda:65000)
    name,fence,request=c.claim()
    row=s.rows[s.full_sessions.EVENT][name]
    deadline=row['expires_at_ms']
    if case=='expired-now':
        monkeypatch.setattr(c.storage,'now_ms',lambda:deadline)
    else:
        row['expires_at_ms']=10100
    c.finish(name,fence,request,unavailable(s,request,delay=500))
    assert s.rows[s.full_sessions.EVENT][name]['state']=='dead-letter'
    assert c.claim() is None


@pytest.mark.parametrize('mode,code',[('never','not-authorized'),('new-checkpoint','expired'),('dead-letter','unavailable')])
def test_unsupported_auth_retry_is_terminal_refusal(auth_site,mode,code):
    s=auth_site;s.full_browser.bootstrap(**s.args);c=s.full_control
    name,fence,request=c.claim()
    retry={'mode':mode,'remaining_attempts':1 if mode=='new-checkpoint' else 0,
        'retry_after_ms':0,'automatic_paid_dispatch':False}
    c.finish(name,fence,request,response(s,request,'refused',code=code,retry=retry))
    assert s.rows[s.full_sessions.EVENT][name]['state']=='refused'
    assert c.claim() is None


def test_duplicate_ack_success_is_terminal_and_old_worker_cannot_repeat(auth_site):
    s=auth_site;s.full_browser.bootstrap(**s.args);c=s.full_control
    name,fence,request=c.claim();ack=response(s,request,'duplicate')
    c.finish(name,fence,request,ack)
    assert s.rows[s.full_sessions.EVENT][name]['state']=='acked'
    with pytest.raises(PermissionError):c.finish(name,fence,request,ack)


@pytest.mark.parametrize('acknowledgement',['accepted','retry'])
def test_revoked_family_during_transport_cannot_restore_pending_event_or_grant(auth_site,acknowledgement):
    s=auth_site;receipt=s.full_browser.bootstrap(**s.args).get_json()['message'];c=s.full_control
    name,fence,request=c.claim()
    s.full_browser.logout(receipt['family_id'])
    ack=unavailable(s,request) if acknowledgement=='retry' else response(s,request)
    c.finish(name,fence,request,ack)
    assert s.rows[s.full_sessions.EVENT][name]['state']=='cancelled'
    assert next(iter(s.rows[s.full_sessions.GRANT].values()))['state']=='revoked'


def test_claim_and_finish_lock_family_before_event_and_grant_before_event(auth_site):
    s=auth_site;s.full_browser.bootstrap(**s.args);s.trace.clear()
    name,fence,request=s.full_control.claim()
    docs=[entry[1] for entry in s.trace if entry[0]=='doc']
    assert docs.index(s.full_sessions.SESSION)<docs.index(s.full_sessions.EVENT)
    reads=[entry for entry in s.trace if entry[0]=='full_values']
    assert reads[0]==('full_values',s.full_sessions.EVENT,False,('name','family_id'))
    s.trace.clear()
    s.full_control.finish(name,fence,request,response(s,request))
    docs=[entry[1] for entry in s.trace if entry[0]=='doc']
    assert docs.index(s.full_sessions.SESSION)<docs.index(s.full_sessions.GRANT)<docs.index(s.full_sessions.EVENT)


def test_claim_rechecks_deadline_after_waiting_on_family_lock(auth_site,monkeypatch):
    s=auth_site;s.full_browser.bootstrap(**s.args);c=s.full_control
    get_doc=s.f.get_doc
    def after_wait(doctype,*args,**kwargs):
        if doctype==s.full_sessions.SESSION:monkeypatch.setattr(c.storage,'now_ms',lambda:70000)
        return get_doc(doctype,*args,**kwargs)
    monkeypatch.setattr(s.f,'get_doc',after_wait)
    assert c.claim() is None
    assert next(iter(s.rows[s.full_sessions.EVENT].values()))['state']=='dead-letter'
