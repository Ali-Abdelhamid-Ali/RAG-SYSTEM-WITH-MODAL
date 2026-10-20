"""Shipped SDK crypto, same-purpose Full native extension and durable nonce boundary.

Only HTTP/key-file inputs are ports. No fake verifier, core or SDKPrincipal.
Ephemeral synthetic secrets are generated inside the reviewed Compose test run.
"""
import asyncio
import hashlib
import secrets
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError
from full_checkpoint_double import checkpoint_site, sources_site, auth_site, site  # noqa: F401
from test_full_academic_transport_sdk import PeerReplay, signature_nonce


@pytest.fixture
def native_crypto(checkpoint_site,monkeypatch):
    s=checkpoint_site;c=s.c;t=c.transport;core=c.service_auth._core()
    purposes=('jobs','library','library-admin','chat-metadata','result-write')
    keys={purpose:core.ServiceKey(key_id='synthetic-native-'+purpose,secret=secrets.token_bytes(32),
        site=s.f.local.site,purpose=core.ServicePurpose(purpose),status='active') for purpose in purposes}
    settings={purpose:core.ServiceAuthSettings(mode='signed',environment='production',authority='rag.invalid',
        keys=(key,),replay_redis_url='redis://unused-synthetic.invalid/0') for purpose,key in keys.items()}
    monkeypatch.setattr(c.service_auth,'settings',lambda purpose:settings[purpose])
    return NS(s=s,c=c,t=t,core=core,keys=keys,settings=settings,replay=PeerReplay(),
        http_calls=0,peer_verified=0,responses_signed=0,mutation=None,responses=[],request_nonces=[],response_nonces=[])


def request(w,purpose='jobs'):
    owner=None if purpose=='library-admin' else w.c.m.Owner.model_validate(w.s.owner)
    return w.c.m.FullControl(**w.c.F,domain='control.full',direction='native-to-rag',site=w.s.f.local.site,
        purpose=purpose,owner=owner,channel_id=None if owner is None else owner.parent_channel_id,
        poll_nonce=secrets.token_hex(24),events=[])


def peer(w,monkeypatch):
    def http(method,url,body,headers,cap):
        w.http_calls+=1;assert method=='POST' and cap==1048576
        target=urlsplit(url);parsed=w.c.r.parse_json(body);purpose=parsed['purpose']
        sent_headers=dict(headers);path=target.path;sent_body=body
        if w.mutation=='request-path':path+='/foreign'
        elif w.mutation=='request-body':sent_body+=b' '
        elif w.mutation=='request-nonce':
            key=next(k for k in sent_headers if k.lower()=='signature-input')
            old=signature_nonce(w.core,sent_headers);sent_headers[key]=sent_headers[key].replace(old,'different-request-nonce')
        facts=w.core.ServiceAuthRequest(method=method,scheme='https',authority=target.netloc,path=path,query='',headers=sent_headers,body=sent_body)
        principal=asyncio.run(w.core.verify_http_request(facts,settings=w.settings[purpose],purpose=w.core.ServicePurpose(purpose),
            expected_site=w.s.f.local.site,replay_store=w.replay,require_owner_channel=purpose!='library-admin'))
        w.peer_verified+=1
        req=w.c.m.FullControl.model_validate(parsed);nonce=signature_nonce(w.core,headers)
        assert nonce==req.poll_nonce
        w.request_nonces.append(nonce)
        value=w.c.m.FullResponse(**w.c.F,domain='control.response',direction='rag-to-native',site=req.site,purpose=req.purpose,
            owner=req.owner,channel_id=req.channel_id,poll_nonce=req.poll_nonce,request_digest=hashlib.sha256(body).hexdigest(),
            events=[],acks=[{'event_id':event.event_id,'idempotency_key':event.idempotency_key,'outcome':'accepted',
                'refusal_code':None,'retry':{'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False}}
                for event in req.events]).model_dump(mode='json')
        if w.mutation=='echo-nonce':value['poll_nonce']='wrong-correlation-nonce'
        elif w.mutation=='digest':value['request_digest']='f'*64
        elif w.mutation=='site':value['site']='foreign.invalid'
        elif w.mutation=='valid-foreign-site':
            value['site']='foreign.invalid';value['owner']['site']='foreign.invalid'
        elif w.mutation=='wrong-type':value['domain']='job.status'
        elif w.mutation=='ack':value['acks']=[{'event_id':'unsolicited','idempotency_key':'f'*64,'outcome':'accepted',
            'refusal_code':None,'retry':{'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False}}]
        raw=w.c.r.canonical_json(value)
        if w.mutation=='duplicate-json':raw=b'{"contract":"assistant-v2.1",'+raw[1:]
        response_purpose='result-write' if w.mutation=='purpose' else purpose
        owner=principal.owner_user_id;channel=principal.channel_id
        if w.mutation=='owner':owner='foreign-owner'
        if w.mutation=='channel':channel='foreign-channel'
        response_path=target.path+'/foreign' if w.mutation=='path' else target.path
        authority='foreign.invalid' if w.mutation=='authority' else target.netloc
        response_nonce=nonce if w.mutation=='response-request-nonce' else secrets.token_hex(24)
        response_facts=w.core.ServiceAuthRequest(method=method,scheme='https',authority=authority,path=response_path,query='',headers={},body=raw)
        signed=w.core.sign_http_request(response_facts,key=w.keys[response_purpose],owner_user_id=owner,channel_id=channel,nonce=response_nonce)
        w.responses_signed+=1;w.response_nonces.append(response_nonce)
        if w.mutation=='body':raw+=b' '
        if w.mutation=='duplicate-header':
            key=next(k for k in signed if k.lower()=='signature');signed[key.swapcase()]=signed[key]
        if w.mutation=='replay':raw,signed=w.responses[0]
        w.responses.append((raw,signed));return 200,raw,signed
    monkeypatch.setattr(w.t,'_http',http)


@pytest.mark.parametrize('purpose',['jobs','library','library-admin','chat-metadata'])
def test_actual_sdk_full_native_same_purpose_and_independent_response_nonce(native_crypto,monkeypatch,purpose):
    w=native_crypto;peer(w,monkeypatch);req=request(w,purpose)
    response=w.c.exchange(req)
    assert response.poll_nonce==req.poll_nonce and response.purpose==purpose
    assert w.request_nonces[0]!=w.response_nonces[0]
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(1,1,1)
    assert len(w.s.f.db.durable[w.c.storage.INBOX])==2
    assert w.core.__name__=='raven_service_auth.service_auth'


@pytest.mark.parametrize('mutation,expected',[
    ('request-path','invalid HTTP message signature'),('request-body','content digest mismatch'),
    ('request-nonce','invalid HTTP message signature'),('purpose','service claims are out of scope'),
    ('path','invalid HTTP message signature'),('authority','invalid HTTP message signature'),
    ('body','content digest mismatch'),('response-request-nonce','replayed service request')])
def test_actual_sdk_crypto_failures_reach_target_phase(native_crypto,monkeypatch,mutation,expected):
    w=native_crypto;w.mutation=mutation;peer(w,monkeypatch)
    with pytest.raises(w.core.ServiceAuthError) as caught:w.c.exchange(request(w))
    assert str(caught.value)==expected
    assert (w.http_calls,w.peer_verified,w.responses_signed)==((1,0,0) if mutation.startswith('request-') else (1,1,1))
    assert not w.s.rows[w.c.DECISION]


@pytest.mark.parametrize('mutation,code',[('echo-nonce','response-mismatch'),('digest','response-mismatch'),
    ('valid-foreign-site','response-mismatch'),('owner','principal-mismatch'),('channel','principal-mismatch'),
    ('duplicate-json','duplicate-key'),('ack','ack-mismatch')])
def test_signed_bad_typed_response_keeps_nonce_but_never_ack(native_crypto,monkeypatch,mutation,code):
    w=native_crypto;w.mutation=mutation;peer(w,monkeypatch)
    with pytest.raises(w.c.r.Refusal) as caught:w.c.exchange(request(w))
    assert caught.value.args==(code,)
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(1,1,1)
    w.c.storage.begin_fresh()
    assert len(w.s.rows[w.c.storage.INBOX])==2
    assert w.s.rows[w.c.storage.INBOX]==w.s.f.db.durable[w.c.storage.INBOX]
    assert not w.s.rows[w.c.DECISION]


def test_signed_wrong_model_keeps_verified_nonce_before_validation_failure(native_crypto,monkeypatch):
    w=native_crypto;w.mutation='wrong-type';peer(w,monkeypatch)
    with pytest.raises(ValidationError):w.c.exchange(request(w))
    w.s.f.db.rollback()
    assert len(w.s.rows[w.c.storage.INBOX])==2 and not w.s.rows[w.c.DECISION]
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(1,1,1)


def test_actual_sdk_response_replay_rejected_with_fresh_second_request(native_crypto,monkeypatch):
    w=native_crypto;peer(w,monkeypatch);w.c.exchange(request(w));w.mutation='replay'
    with pytest.raises(w.core.ServiceAuthError,match='^replayed service request$'):w.c.exchange(request(w))
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(2,2,2)
    assert len(w.s.f.db.durable[w.c.storage.INBOX])==3


def test_duplicate_case_headers_refused_before_sdk_map_can_merge(native_crypto,monkeypatch):
    w=native_crypto;w.mutation='duplicate-header';peer(w,monkeypatch)
    with pytest.raises(ValueError,match='^academic_transport_duplicate_header$'):w.c.exchange(request(w))
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(1,1,1)


def test_unnegotiated_native_extension_fails_before_http(native_crypto,monkeypatch):
    w=native_crypto;peer(w,monkeypatch)
    w.s.f.conf['assistant_full_native_negotiated_contract_set_digest']='b'*64
    with pytest.raises(w.s.f.ValidationError,match='^Full native extension not negotiated$'):w.c.exchange(request(w))
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(0,0,0)


def test_verified_response_nonce_survives_stale_local_event_fence(native_crypto,monkeypatch):
    w=native_crypto;peer(w,monkeypatch);req=request(w);response=w.c.exchange(req)
    # Durable local fence refusal is separate from authenticated peer response.
    _,session=w.s.full_sessions.current(create=False)
    doc=NS(owner_digest=w.c.r.wire_digest(session.owner),claim_family_id=session.family_id,
        claim_session_epoch=session.session_epoch,state='sending',fence=2,expires_at_ms=20000,lease_until_ms=20000)
    with pytest.raises(w.s.f.PermissionError):w.c.finish(doc,1,req,response,session)
    w.c.storage.begin_fresh()
    assert len(w.s.rows[w.c.storage.INBOX])==2 and not w.s.rows[w.c.DECISION]


@pytest.mark.parametrize('kind',['academic','native-image'])
def test_actual_part_nonce_survives_signed_model_refusal_and_rollback(native_crypto,monkeypatch,kind):
    from test_full_academic_transport_sdk import bind_parts,part_for
    w=native_crypto;w.s.f.conf['assistant_full_academic_transport_enabled']=True
    w.sent=[];w.mutation='wrong-type';bind_parts(w,monkeypatch)
    with pytest.raises(ValidationError):
        if kind=='academic':w.t.put_part(part_for(w,'academic'),contract_set_digest='a'*64)
        else:w.c.image_part(part_for(w,'image'),contract_set_digest='a'*64)
    w.c.storage.begin_fresh()
    assert len(w.s.rows[w.c.storage.INBOX])==2
    assert w.s.rows[w.c.storage.INBOX]==w.s.f.db.durable[w.c.storage.INBOX]
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(1,1,1)
    assert not w.s.rows[w.c.DECISION]


def test_actual_image_part_request_and_response_use_real_owner_library_purpose(native_crypto,monkeypatch):
    from test_full_academic_transport_sdk import bind_parts,part_for
    w=native_crypto;w.sent=[];bind_parts(w,monkeypatch)
    receipt=w.c.image_part(part_for(w,'image'),contract_set_digest='a'*64)
    assert receipt.outcome=='accepted' and not receipt.index_ready and not receipt.original_complete
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(1,1,1)
    assert len(w.s.f.db.durable[w.c.storage.INBOX])==2


def test_signed_site_owner_inconsistency_is_model_refusal_after_actual_crypto(native_crypto,monkeypatch):
    w=native_crypto;w.mutation='site';peer(w,monkeypatch)
    with pytest.raises(ValidationError) as caught:w.c.exchange(request(w))
    errors=caught.value.errors(include_input=False,include_url=False)
    assert len(errors)==1 and errors[0]['type']=='value_error' and errors[0]['msg']=='Value error, owner_scope_missing'
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(1,1,1)
    w.c.storage.begin_fresh()
    assert len(w.s.rows[w.c.storage.INBOX])==2 and not w.s.rows[w.c.DECISION]


def test_actual_sdk_selfcheck_never_sends_expired_short_grant(native_crypto,monkeypatch):
    from contracts.assistant_v21.goldens import fixtures as f
    w=native_crypto;peer(w,monkeypatch);_,session=w.s.full_sessions.current(create=False)
    binding=f.binding();binding['conversation']['owner']=session.owner.model_dump(mode='json')
    binding['submission_session_epoch']=session.session_epoch
    binding=w.c.m.Binding.model_validate(binding)
    permit=w.c.m.StagePermit(**w.c.F,domain='stage.permit',permit_id='synthetic-expired-scope',checkpoint_id='expired-scope',
        binding=binding,current_session=session,stage='scope',payload_digest=None,dependency_hash='a'*64,
        deployment_manifest_digest='b'*64,required_roles=[],issued_at_ms=10000,start_before_ms=10001,consumer='runner',single_use=True)
    event=w.c.m.ControlEvent(event_id='expired-scope-event',idempotency_key=w.c.r.event_key(permit),payload=permit)
    req=w.c.m.FullControl(**w.c.F,domain='control.full',direction='native-to-rag',site=session.owner.site,purpose='jobs',
        owner=session.owner,channel_id=binding.conversation.channel_id,poll_nonce=secrets.token_hex(24),events=[event])
    monkeypatch.setattr(w.c.storage,'now_ms',lambda:10001)
    with pytest.raises(w.s.f.PermissionError):w.c.exchange(req)
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(0,0,0)


@pytest.mark.parametrize('expired_window',['grant','phase'])
def test_actual_sdk_commit_close_expiry_prevents_send_without_remint(native_crypto,monkeypatch,expired_window):
    from contracts.assistant_v21.goldens import fixtures as f
    w=native_crypto;peer(w,monkeypatch);family,session=w.s.full_sessions.current(create=False)
    binding=f.binding();binding['conversation']['owner']=session.owner.model_dump(mode='json')
    binding['submission_session_epoch']=session.session_epoch
    binding=w.c.m.Binding.model_validate(binding)
    permit=w.c.m.StagePermit(**w.c.F,domain='stage.permit',permit_id='release-window',checkpoint_id='release-window',
        binding=binding,current_session=session,stage='scope',payload_digest=None,dependency_hash='a'*64,
        deployment_manifest_digest='b'*64,required_roles=[],issued_at_ms=10000,start_before_ms=11000,
        consumer='runner',single_use=True)
    event=w.c.m.ControlEvent(event_id='release-window-event',idempotency_key=w.c.r.event_key(permit),payload=permit)
    req=w.c.m.FullControl(**w.c.F,domain='control.full',direction='native-to-rag',site=session.owner.site,purpose='jobs',
        owner=session.owner,channel_id=binding.conversation.channel_id,poll_nonce=secrets.token_hex(24),events=[event])
    original=w.c.r.canonical_json(req.model_dump(mode='json'))
    doc=w.c.enqueue(permit,owner=session.owner,family=family,parent_kind='turn',parent_id='release-window',deadline_ms=20000)
    doc.state='sending';doc.fence=1;doc.save(ignore_permissions=True)
    clock={'now':10000,'mono':0.0};released=[]
    monkeypatch.setattr(w.c.storage,'now_ms',lambda:clock['now'])
    monkeypatch.setattr(w.c.time,'monotonic',lambda:clock['mono'])
    release=w.c.storage.release_connection
    def commit_close():
        release();released.append(True)
        clock['now']=11000 if expired_window=='grant' else 10001
        clock['mono']=0.0 if expired_window=='grant' else 1.0
    monkeypatch.setattr(w.c.storage,'release_connection',commit_close)
    with pytest.raises(w.s.f.PermissionError):
        w.c.exchange(req,before_send=lambda:w.c.fresh_budget(0.0,10000,session))
    assert released==[True]
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(0,0,0)
    assert w.c.r.canonical_json(req.model_dump(mode='json'))==original
    assert permit.issued_at_ms==10000 and permit.start_before_ms==11000
    assert len(w.s.f.db.durable[w.c.storage.INBOX])==1
    assert w.s.f.db.durable[w.c.DECISION][doc.name]['state']=='sending'
    assert w.s.f.db.durable[w.c.DECISION][doc.name]['fence']==1
