"""Actual shipped SDK request/response crypto; only HTTP and key-file inputs are doubles."""
import asyncio
import hashlib
import secrets
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError
from contracts.assistant_v21.goldens import academic_extension_vectors as x
from full_academic_outbox_double import academic_site, sources_site, auth_site, site, confirm  # noqa: F401


class PeerReplay:
    def __init__(self):self.seen=set()
    async def consume(self,*,key,ttl_seconds):
        assert ttl_seconds>0
        if key in self.seen:return False
        self.seen.add(key);return True


@pytest.fixture
def crypto(academic_site,monkeypatch):
    s=academic_site;t=s.transport;core=t.service_auth._core()
    keys={purpose:core.ServiceKey(key_id='public-synthetic-'+purpose,secret=secrets.token_bytes(32),
        site=s.f.local.site,purpose=core.ServicePurpose(purpose),status='active')
        for purpose in ('library','library-admin','result-write','jobs')}
    settings={purpose:core.ServiceAuthSettings(mode='signed',environment='production',authority='rag.invalid',
        keys=(key,),replay_redis_url='redis://unused-synthetic.invalid/0') for purpose,key in keys.items()}
    monkeypatch.setattr(t.service_auth,'settings',lambda purpose:settings[purpose])
    return NS(s=s,t=t,core=core,keys=keys,settings=settings,replay=PeerReplay(),sent=[],responses=[],mutation=None,http_calls=0,peer_verified=0,responses_signed=0)


def signature_nonce(core,headers):
    value=core.http_sfv.Dictionary()
    value.parse(next(v for k,v in headers.items() if k.lower()=='signature-input').encode())
    return next(iter(value.values())).params['nonce']


def bind_parts(w,monkeypatch):
    def http(method,url,body,request_headers,cap):
        w.http_calls+=1
        assert method=='PUT' and cap==16384
        parsed=urlsplit(url);purpose='library-admin' if '/academic/' in parsed.path else 'library'
        headers=dict(request_headers);received_path=parsed.path;received_body=body
        if w.mutation=='request-path':received_path+='/other'
        if w.mutation=='request-body':received_body+=b' '
        if w.mutation=='request-nonce':
            key=next(key for key in headers if key.lower()=='signature-input')
            old=signature_nonce(w.core,headers);headers[key]=headers[key].replace(old,'synthetic-retargeted-nonce')
        facts=w.core.ServiceAuthRequest(method=method,scheme='https',authority=parsed.netloc,
            path=received_path,query='',headers=headers,body=received_body)
        actual=asyncio.run(w.core.verify_http_request(facts,settings=w.settings[purpose],
            purpose=w.core.ServicePurpose(purpose),expected_site=w.s.f.local.site,replay_store=w.replay,
            require_owner_channel=purpose=='library'))
        w.peer_verified+=1
        kind='academic' if purpose=='library-admin' else 'question-image'
        part=w.t.rules.parse_file_part(received_body,kind=kind)
        assert actual.purpose.value==purpose
        if purpose=='library':
            assert (actual.owner_user_id,actual.channel_id)==(part.binding.conversation.owner.owner_pseudonym,part.binding.conversation.channel_id)
        else:assert (actual.owner_user_id,actual.channel_id)==(None,None)
        nonce=signature_nonce(w.core,headers)
        value=dict(contract='assistant-v2.1',profile='full-r1',site=part.resource.site,transfer_id=part.transfer_id,
            part_index=part.part_index,part_count=part.part_count,resource_digest=w.t.rules.wire_digest(part.resource),
            part_sha256=part.part_sha256,byte_length=part.byte_length,request_digest=hashlib.sha256(received_body).hexdigest(),
            request_nonce=nonce,outcome='accepted',refusal_code=None,
            retry={'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False},
            persisted=True,original_complete=False,native_ack=False,index_ready=False,
            domain='academic.part-receipt' if purpose=='library-admin' else 'native.image-part-receipt')
        if purpose=='library':value['binding_digest']=w.t.rules.wire_digest(part.binding)
        if w.mutation=='nonce':value['request_nonce']='other-request-nonce'
        if w.mutation=='digest':value['request_digest']='f'*64
        if w.mutation=='site':value['site']='foreign.invalid'
        if w.mutation=='part-index':value['part_index']+=1
        if w.mutation=='index-ready':value['index_ready']=True
        if w.mutation=='wrong-type':value['domain']='job.status'
        raw=w.t.rules.canonical_json(value)
        if w.mutation=='duplicate-json':raw=b'{"contract":"assistant-v2.1",'+raw[1:]
        if w.mutation=='invalid-utf8':raw=b'\xff'
        if w.mutation=='oversize':raw=b' '*16385
        response_purpose='jobs' if w.mutation=='purpose' else purpose
        response_path=parsed.path+'/other' if w.mutation=='path' else parsed.path
        owner,channel=actual.owner_user_id,actual.channel_id
        if w.mutation=='owner':owner,channel='forged-owner','forged-channel'
        if w.mutation=='channel':owner,channel=owner or 'forged-owner','forged-channel'
        response_facts=w.core.ServiceAuthRequest(method=method,scheme='https',authority=parsed.netloc,
            path=response_path,query='',headers={},body=raw)
        signed=w.core.sign_http_request(response_facts,key=w.keys[response_purpose],owner_user_id=owner,
            channel_id=channel,nonce=secrets.token_hex(24))
        w.responses_signed+=1
        if w.mutation=='body':raw+=b' '
        if w.mutation=='duplicate-header':
            key=next(key for key in signed if key.lower()=='signature')
            signed[key.upper() if key!=key.upper() else key.lower()]=signed[key]
        if w.mutation=='replay':raw,signed=w.responses[0]
        w.sent.append(facts);w.responses.append((raw,signed))
        if len(raw)>cap:raise ValueError('academic_transport_response_limit')
        return 200,raw,signed
    monkeypatch.setattr(w.t,'_http',http)


def part_for(w,kind):
    raw=x.parts()[0 if kind=='academic' else 1].model_dump(mode='json')
    # Copy synthetic fixtures into this named native site's authority; immutable
    # canonical goldens are not edited and no transport site guard is bypassed.
    def local(value):
        if type(value) is dict:return {k:w.s.f.local.site if k=='site' else local(v) for k,v in value.items()}
        if type(value) is list:return [local(v) for v in value]
        return value
    raw=local(raw)
    return (w.t.models.AcademicFilePart if kind=='academic' else w.t.models.NativeImagePart).model_validate(raw)


@pytest.mark.parametrize('kind',['academic','image'])
def test_actual_sdk_parts_request_and_response_same_real_library_purpose(crypto,monkeypatch,kind):
    w=crypto;bind_parts(w,monkeypatch);part=part_for(w,kind)
    receipt=w.t.put_part(part,contract_set_digest='a'*64)
    assert receipt.outcome=='accepted' and not receipt.original_complete and not receipt.native_ack and not receipt.index_ready
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(1,1,1)
    assert len(w.sent)==1 and len(w.s.rows[w.s.storage.INBOX])==2  # signed request self-check + actual response replay
    assert w.core.__name__.startswith('raven_service_auth')
    # Replay fails in the actual SDK peer, not a fake verifier.
    with pytest.raises(w.core.ServiceAuthError,match='^replayed service request$'):
        asyncio.run(w.core.verify_http_request(w.sent[0],settings=w.settings['library-admin' if kind=='academic' else 'library'],
            purpose=w.core.ServicePurpose('library-admin' if kind=='academic' else 'library'),expected_site=w.s.f.local.site,
            replay_store=w.replay,require_owner_channel=kind=='image'))


@pytest.mark.parametrize('kind',['academic','image'])
@pytest.mark.parametrize('mutation',['request-path','request-body','request-nonce','nonce','digest','site','part-index',
    'index-ready','wrong-type','duplicate-json','invalid-utf8','oversize','purpose','path','owner','channel','body','duplicate-header'])
def test_actual_signed_parts_refuse_crypto_scope_and_receipt_mutations(crypto,monkeypatch,kind,mutation):
    w=crypto;w.mutation=mutation;bind_parts(w,monkeypatch)
    sdk_messages={
        'request-path':{'invalid HTTP message signature'},
        'request-body':{'content digest mismatch'},
        'request-nonce':{'invalid HTTP message signature'},
        'purpose':{'service claims are out of scope'},
        'path':{'invalid HTTP message signature'},
        'body':{'content digest mismatch'},
}
    refusal_codes={'nonce':'native-part-receipt-binding','digest':'native-part-receipt-binding',
        'site':'native-part-receipt-binding','owner':'native-part-principal','channel':'native-part-principal',
        'duplicate-json':'duplicate-key','invalid-utf8':'invalid-json'}
    if mutation in sdk_messages:
        with pytest.raises(w.core.ServiceAuthError) as caught:
            w.t.put_part(part_for(w,kind),contract_set_digest='a'*64)
        assert str(caught.value) in sdk_messages[mutation]
    elif mutation in refusal_codes:
        with pytest.raises(w.t.rules.Refusal) as caught:
            w.t.put_part(part_for(w,kind),contract_set_digest='a'*64)
        assert caught.value.args==(refusal_codes[mutation],)
    elif mutation in {'oversize','duplicate-header'}:
        expected='academic_transport_response_limit' if mutation=='oversize' else 'academic_transport_duplicate_header'
        with pytest.raises(ValueError,match='^'+expected+'$'):
            w.t.put_part(part_for(w,kind),contract_set_digest='a'*64)
    else:
        with pytest.raises(ValidationError) as caught:
            w.t.put_part(part_for(w,kind),contract_set_digest='a'*64)
        errors=caught.value.errors(include_input=False,include_url=False)
        if mutation=='part-index':assert any(e['msg']=='Value error, part_position' for e in errors)
        else:
            field='index_ready' if mutation=='index-ready' else 'domain'
            assert any(e['loc']==(field,) and e['type']=='literal_error' for e in errors)
    # A pre-HTTP site/cap refusal can NEVER satisfy these security controls.
    assert w.http_calls==1
    request_mutation=mutation.startswith('request-')
    assert (w.peer_verified,w.responses_signed)==((0,0) if request_mutation else (1,1))
    sdk_or_cap=mutation in sdk_messages or mutation in {'oversize','duplicate-header'}
    assert len(w.s.rows[w.s.storage.INBOX])==(1 if sdk_or_cap else 2)


def test_actual_response_nonce_replay_is_not_accepted_under_new_request(crypto,monkeypatch):
    w=crypto;bind_parts(w,monkeypatch);part=part_for(w,'academic')
    w.t.put_part(part,contract_set_digest='a'*64)
    w.mutation='replay'
    with pytest.raises(w.core.ServiceAuthError,match='^replayed service request$'):w.t.put_part(part,contract_set_digest='a'*64)
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(2,2,2)


def test_actual_control_response_keeps_result_write_purpose_and_exact_ack(crypto,monkeypatch):
    w=crypto;s=w.s;confirm(s)
    raw=next(iter(s.rows[s.outbox.EVENT].values()))
    event=w.t.models.ControlEvent.model_validate_json(raw['event_json'])
    request=w.t.models.FullControl(contract='assistant-v2.1',profile='full-r1',domain='control.full',
        site=s.f.local.site,purpose='library-admin',owner=None,channel_id=None,direction='native-to-rag',
        poll_nonce=secrets.token_hex(24),events=[event])
    def http(method,url,request_body,request_headers,cap):
        w.http_calls+=1
        parsed=urlsplit(url)
        facts=w.core.ServiceAuthRequest(method=method,scheme='https',authority=parsed.netloc,path=parsed.path,query='',
            headers=request_headers,body=request_body)
        actual=asyncio.run(w.core.verify_http_request(facts,settings=w.settings['library-admin'],purpose=w.core.ServicePurpose.LIBRARY_ADMIN,
            expected_site=s.f.local.site,replay_store=w.replay,require_owner_channel=False))
        assert (actual.owner_user_id,actual.channel_id)==(None,None)
        w.peer_verified+=1
        parsed_request=w.t.rules.parse_control(request_body)
        value=w.t.models.FullResponse(contract='assistant-v2.1',profile='full-r1',domain='control.response',
            site=request.site,purpose='library-admin',owner=None,channel_id=None,direction='rag-to-native',
            poll_nonce=parsed_request.poll_nonce,request_digest=hashlib.sha256(request_body).hexdigest(),events=[],
            acks=[dict(event_id=event.event_id,idempotency_key=event.idempotency_key,outcome='accepted',refusal_code=None,
                retry={'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False})])
        body=w.t.rules.canonical_json(value.model_dump(mode='json'))
        facts=w.core.ServiceAuthRequest(method=method,scheme='https',authority=parsed.netloc,path=parsed.path,query='',headers={},body=body)
        headers=w.core.sign_http_request(facts,key=w.keys['result-write'],owner_user_id=None,channel_id=None,nonce=secrets.token_hex(24))
        w.responses_signed+=1
        assert len(body)<=cap
        return 200,body,headers
    monkeypatch.setattr(w.t,'_http',http)
    assert w.t.control(request).acks[0].outcome=='accepted'
    assert (w.http_calls,w.peer_verified,w.responses_signed)==(1,1,1)
    assert len(s.rows[s.storage.INBOX])==1
