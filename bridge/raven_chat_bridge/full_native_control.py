"""Full native metadata transport/ledgers, independent of the C2 auth outbox.

No authority is obtained from a stored SID or an HTTP body. Callers supply fresh
native gates before and after HTTP. No compute/readiness implementation is here.
"""
import json
import secrets
import time
from urllib.parse import urlsplit

import frappe
from werkzeug.wrappers import Response

from . import config, storage, service_auth, full_file_transport as transport
from . import v21_models as m, v21_rules as r

TURN = 'Assistant Full Turn'
DECISION = 'Assistant Full Decision'
PRIVATE = 'Assistant Full Private Resource'
DIRTY = 'Assistant Full Academic Dirty'
OWN = frozenset({TURN, DECISION, PRIVATE, DIRTY})
TERMINAL = frozenset({'accepted', 'refused', 'cancelled', 'dead-letter'})
OUTBOUND = frozenset({'native.turn', 'stage.permit', 'checkpoint.decision', 'private.upload',
    'private.ownership-ack', 'private.ingest-decision', 'resource.forget', 'private.reuse', 'private.file-read'})
INBOUND = frozenset({'checkpoint.request', 'job.status', 'private.storage-receipt', 'private.ready',
    'private.ingest-request', 'academic.cleanup-receipt', 'academic.index-ready'})
F = {'contract':'assistant-v2.1', 'profile':'full-r1'}


def deny(code='unavailable'):
    raise frappe.PermissionError('Full native operation unavailable')


def enabled():
    if not config.full_native_adapters_enabled():deny()


def reply(value):
    if hasattr(value, 'model_dump'):value=value.model_dump(mode='json')
    return Response(r.canonical_json({'message':value}),content_type='application/json',
        headers={'Cache-Control':'no-store','Pragma':'no-cache','X-Content-Type-Options':'nosniff'})


def rows(doctype, filters, fields, cap=20, *, lock=True, order_by=None):
    if doctype not in OWN or type(cap) is not int or not 1<=cap<=100:deny()
    if type(fields) is not list or not fields or len(fields)!=len(set(fields)) or len(fields)>40:deny()
    found=frappe.db.get_values(doctype,filters=filters,fieldname=fields,as_dict=True,
        for_update=lock,cache=False,order_by=order_by,limit=cap+1)
    if len(found)>cap:deny()
    return found


def save(doc, **values):
    for key,value in values.items():setattr(doc,key,value)
    with storage.trusted():doc.save(ignore_permissions=True)
    return doc


def fresh_budget(started, wall, session):
    now=storage.now_ms()
    if (time.monotonic()-started>=1 or not wall<=now<wall+1000
            or now>=session.expires_at_ms):deny()
    return now,min(wall+1000,session.expires_at_ms)



def short_permit(payload):
    if isinstance(payload,m.StagePermit):return payload
    if isinstance(payload,(m.CheckpointDecision,m.PrivateIngestDecision)) and payload.outcome=='allow':return payload.permit
    return None


def require_live_grants(request):
    # The event may remain journaled for delivery/ACK correlation for longer,
    # but its short start grant must NEVER leave in a stale retry envelope.
    now=storage.now_ms()
    for event in request.events:
        permit=short_permit(event.payload)
        if permit is not None and not permit.issued_at_ms<=now<permit.start_before_ms:deny('expired')


def exchange(request, *, before_send=None, producer_registry_authorized=False):
    """Single attempt, actual SDK nonce/signature/replay, commits before HTTP.

    Only this new negotiated extension uses SAME-PURPOSE response signatures.
    Old A0/C2/C4b1 result-write control is unchanged. No fallback or invented principal.
    Producer MUST sign its response with a NEW nonce; body.poll_nonce echoes only
    the request nonce. Reusing that nonce hits the committed self-check replay row.
    """
    enabled()
    contract_digest=config.full_native_extension_digest()
    if type(request) is not m.FullControl or request.direction!='native-to-rag' or request.site!=config.site():deny()
    if any(event.payload.domain not in OUTBOUND for event in request.events):deny()
    body=r.canonical_json(request.model_dump(mode='json'))
    if len(body)>transport.CAP:deny()
    url=config.backend_url()+'/v2/bridge/control'
    core=service_auth._core();target=urlsplit(url)
    facts=core.ServiceAuthRequest(method='POST',scheme='https',authority=target.netloc,
        path=target.path,query='',headers={},body=body)
    headers=core.sign_http_request(facts,key=service_auth.settings(request.purpose).signing_key(
        purpose=service_auth.service_purpose(request.purpose),site=request.site),
        owner_user_id=request.owner.owner_pseudonym if request.owner else None,
        channel_id=request.channel_id,nonce=request.poll_nonce)
    headers['Content-Type']='application/json'
    # Actual self verification checks caps/path/nonce/owner/purpose before send.
    verified=transport._verify('POST',url,body,headers,request.purpose,owner_bound=request.owner is not None)
    r.validate_resource_lifecycle_control(request,principal=transport.sdk_principal(verified),
        registered_owner=request.owner,expected_direction='native-to-rag',
        negotiated_contract_set_digest=contract_digest,expected_contract_set_digest=config.full_contract_set_digest())
    if before_send is not None:before_send()
    require_live_grants(request)  # Also after signing/self-verification, immediately before HTTP.
    storage.release_connection()
    # Commit/close can consume the remaining send window; recheck clocks only.
    if before_send is not None:before_send()
    require_live_grants(request)
    try:status,raw,response_headers=transport._http('POST',url,body,headers,transport.CAP)
    finally:storage.begin_fresh()
    actual=transport._verify('POST',url,raw,response_headers,request.purpose,owner_bound=request.owner is not None)
    storage.release_connection()  # Persist verified nonce BEFORE typed parsing/fresh Source/CAS.
    response=m.FullResponse.model_validate(r.parse_json(raw))
    r.validate_response(response,request,body)
    projection=m.FullControl(**F,domain='control.full',direction=response.direction,site=response.site,purpose=response.purpose,
        owner=response.owner,channel_id=response.channel_id,poll_nonce=response.poll_nonce,events=response.events)
    r.validate_resource_lifecycle_control(projection,principal=transport.sdk_principal(actual),registered_owner=request.owner,
        expected_direction='rag-to-native',negotiated_contract_set_digest=contract_digest,
        expected_contract_set_digest=config.full_contract_set_digest(),producer_registry_authorized=producer_registry_authorized)
    if status!=200 or any(event.payload.domain not in INBOUND for event in response.events):deny()
    for event in response.events:
        if event.idempotency_key!=r.event_key(event.payload):deny()
    storage.release_connection()  # Commit SDK replay nonce before a caller begins a fresh native phase.
    return response


def image_part(part, *, contract_set_digest, before_send=None):
    """NativeImagePart only; private originals never use this port."""
    enabled()
    config.full_native_extension_digest()
    if type(part) is not m.NativeImagePart or part.resource.site!=config.site():deny()
    r.validate_native_file_part(part)
    body=r.canonical_json(part.model_dump(mode='json'))
    if len(body)>transport.CAP:deny()
    path=f'/v2/bridge/files/full-r1/images/{part.transfer_id}/parts/{part.part_index}'
    url=config.backend_url()+path;nonce=secrets.token_hex(24)
    core=service_auth._core();target=urlsplit(url)
    facts=core.ServiceAuthRequest(method='PUT',scheme='https',authority=target.netloc,path=path,query='',headers={},body=body)
    owner=part.binding.conversation.owner
    headers=core.sign_http_request(facts,key=service_auth.settings('library').signing_key(
        purpose=service_auth.service_purpose('library'),site=owner.site),owner_user_id=owner.owner_pseudonym,
        channel_id=part.binding.conversation.channel_id,nonce=nonce)
    headers['Content-Type']='application/json'
    verified=transport._verify('PUT',url,body,headers,'library',owner_bound=True)
    if before_send is not None:before_send()
    storage.release_connection()
    if before_send is not None:before_send()  # Temporal-only check after commit/close.
    try:status,raw,response_headers=transport._http('PUT',url,body,headers,transport.RECEIPT_CAP)
    finally:storage.begin_fresh()
    actual=transport._verify('PUT',url,raw,response_headers,'library',owner_bound=True)
    storage.release_connection()  # Typed refusal cannot roll a verified response nonce back.
    receipt=m.NativeImagePartReceipt.model_validate(r.parse_json(raw,maximum_bytes=transport.RECEIPT_CAP))
    r.validate_native_part_receipt(receipt,part,request_body=body,request_method='PUT',request_path=path,request_nonce=nonce,
        request_principal=transport.sdk_principal(verified),response_principal=transport.sdk_principal(actual),
        registered_binding=part.binding,negotiated_contract_set_digest=contract_set_digest,
        expected_contract_set_digest=config.full_contract_set_digest())
    if status!=200:deny()
    storage.release_connection()
    return receipt


def enqueue(payload, *, owner, family, parent_kind, parent_id, deadline_ms):
    """Persist metadata only. Native turn text is reconstructed, never journaled."""
    if payload.domain not in OUTBOUND or parent_kind not in {'turn','private'}:deny()
    key=r.event_key(payload);event_id=storage.identity('full-native-event',config.site(),key)
    name=storage.identity('full-native-decision',config.site(),'outgoing',event_id)
    found=rows(DECISION,{'name':name},['name'],1)
    if found:
        doc=frappe.get_doc(DECISION,name,for_update=True)
        if doc.event_digest!=key or doc.parent_id!=parent_id:deny()
        return doc
    channel=payload.authority.binding.conversation.channel_id if isinstance(payload,m.NativeJobEnvelope) else (
        payload.binding.conversation.channel_id if hasattr(payload,'binding') else owner.parent_channel_id)
    return storage.insert(DECISION,name,site=config.site(),owner_json=owner.model_dump_json(),owner_digest=r.wire_digest(owner),
        family_id=family.family_id,session_epoch=family.session_epoch,channel_id=channel,record_kind='outgoing',
        event_id=event_id,event_digest=key,event_json='' if isinstance(payload,m.NativeJobEnvelope) else payload.model_dump_json(),
        parent_kind=parent_kind,parent_id=parent_id,purpose=m.PURPOSE_BY_DOMAIN[payload.domain],direction='native-to-rag',
        state='pending',attempts=0,fence=0,lease_until_ms=0,next_eligible_ms=0,expires_at_ms=deadline_ms,safe_code='',response_json='',claim_family_id='',claim_session_epoch=0)


def claim(doc, payload, session):
    """Caller already holds fresh User/Session/Source/parent before Decision."""
    now=storage.now_ms()
    if (doc.site,doc.owner_digest,doc.event_digest)!=(session.owner.site,r.wire_digest(session.owner),r.event_key(payload)):deny()
    durable=isinstance(payload,(m.PrivateOwnershipAck,m.ResourceTombstone)) and doc.parent_kind=='private'
    if not durable and (doc.family_id,doc.session_epoch)!=(session.family_id,session.session_epoch):deny()
    if doc.state in TERMINAL:return None
    permit=short_permit(payload)
    if permit is not None and not permit.issued_at_ms<=now<permit.start_before_ms:
        save(doc,state='dead-letter',lease_until_ms=0,safe_code='expired',fence=doc.fence+1)
        return None  # No rewrite/remint of event bytes or reset of original slots.
    if doc.state not in {'pending','sending'} or doc.lease_until_ms>now or doc.next_eligible_ms>now:return None
    if doc.attempts>=3 or now>=doc.expires_at_ms:
        save(doc,state='dead-letter',lease_until_ms=0);return None
    save(doc,state='sending',attempts=doc.attempts+1,fence=doc.fence+1,lease_until_ms=min(doc.expires_at_ms,now+30000),
        claim_family_id=session.family_id,claim_session_epoch=session.session_epoch)
    event=m.ControlEvent(event_id=doc.event_id,idempotency_key=doc.event_digest,payload=payload)
    request=m.FullControl(**F,domain='control.full',direction='native-to-rag',site=doc.site,purpose=doc.purpose,
        owner=session.owner,channel_id=doc.channel_id,poll_nonce=secrets.token_hex(24),events=[event])
    return doc.fence,request


def finish(doc, fence, request, response, session):
    """Fresh parent/session checks precede this Event CAS. No locks over HTTP."""
    now=storage.now_ms()
    if (doc.owner_digest,doc.claim_family_id,doc.claim_session_epoch)!=(r.wire_digest(session.owner),session.family_id,session.session_epoch):deny()
    if doc.state!='sending' or doc.fence!=fence or now>=min(doc.expires_at_ms,doc.lease_until_ms):deny()
    if request.events[0].event_id!=doc.event_id or request.events[0].idempotency_key!=doc.event_digest:deny()
    ack=response.acks[0]
    if ack.outcome in {'accepted','duplicate'}:
        save(doc,state='accepted',lease_until_ms=0,response_json=response.model_dump_json());return
    if ack.refusal_code=='unavailable' and ack.retry.mode=='retry-identical-transport':
        floor=max(doc.attempts,3-ack.retry.remaining_attempts)
        if floor<3 and now+ack.retry.retry_after_ms<doc.expires_at_ms:
            save(doc,state='pending',attempts=floor,next_eligible_ms=now+ack.retry.retry_after_ms,lease_until_ms=0);return
    save(doc,state='refused',lease_until_ms=0,safe_code=ack.refusal_code or 'unavailable')


def incoming(event, *, owner, parent_kind, parent_id, deadline_ms=None):
    """Durable same-ID/different-body rejection; called AFTER fresh parent checks."""
    if event.payload.domain not in INBOUND or r.event_key(event.payload)!=event.idempotency_key:deny()
    # A checkpoint has one causal request/decision, even under a different event
    # ID. The old event ID uniqueness remains independently enforced below.
    checkpoint=isinstance(event.payload,m.CheckpointRequest)
    name=(storage.identity('full-native-checkpoint',config.site(),r.wire_digest(owner),parent_id,event.payload.checkpoint_id)
        if checkpoint else storage.identity('full-native-decision',config.site(),'incoming',event.event_id))
    event_rows=rows(DECISION,{'site':config.site(),'record_kind':'incoming','event_id':event.event_id},['name'],1)
    if event_rows and event_rows[0]['name']!=name:deny()
    existing=rows(DECISION,{'name':name},['name'],1)
    if existing:
        doc=frappe.get_doc(DECISION,name,for_update=True)
        if (doc.event_id,doc.event_digest,doc.parent_kind,doc.parent_id)!=(event.event_id,event.idempotency_key,parent_kind,parent_id):deny()
        if deadline_ms is not None and doc.expires_at_ms!=deadline_ms:deny()
        return doc,False
    expires=storage.now_ms()+300000 if deadline_ms is None else deadline_ms
    if type(expires) is not int or not storage.now_ms()<expires<=storage.now_ms()+300000:deny()
    doc=storage.insert(DECISION,name,site=config.site(),owner_json=owner.model_dump_json(),owner_digest=r.wire_digest(owner),
        family_id='',session_epoch=0,channel_id=owner.parent_channel_id,record_kind='incoming',event_id=event.event_id,
        event_digest=event.idempotency_key,event_json=event.payload.model_dump_json(),parent_kind=parent_kind,parent_id=parent_id,
        direction='rag-to-native',purpose=m.PURPOSE_BY_DOMAIN[event.payload.domain],state='pending',attempts=0,fence=0,
        lease_until_ms=0,next_eligible_ms=0,expires_at_ms=expires,safe_code='',response_json='',claim_family_id='',claim_session_epoch=0)
    return doc,True


def validate_ledger(doc):
    """Bounded metadata registry; DocType's generic read/write guard remains closed."""
    before=doc.get_doc_before_save()
    if doc.doctype not in OWN or doc.site!=config.site():deny()
    for field in ('fence','revision','attempts','lease_until_ms','next_eligible_ms','expires_at_ms'):
        value=doc.get(field)
        if value is not None and (type(value) is not int or not 0<=value<2**63):deny()
    if doc.doctype==DECISION:
        if doc.record_kind not in {'incoming','outgoing'} or doc.parent_kind not in {'turn','private'}:deny()
        if doc.state not in {'pending','sending','accepted','refused','cancelled','dead-letter'} or not 0<=doc.attempts<=3:deny()
        if doc.state=='sending' and (doc.attempts<1 or doc.fence<1 or not 0<doc.lease_until_ms<=doc.expires_at_ms):deny()
        for field in ('event_json','response_json'):
            value=doc.get(field) or ''
            if type(value) is not str or len(value.encode())>1048576:deny()
        if before:
            immutable=('site','owner_json','owner_digest','family_id','session_epoch','channel_id','record_kind','event_id',
                'event_digest','event_json','parent_kind','parent_id','purpose','direction','expires_at_ms')
            if any(doc.get(key)!=before.get(key) for key in immutable) or doc.attempts<before.attempts or doc.fence<before.fence:deny()
            if before.state in TERMINAL and doc.state!=before.state:deny()
