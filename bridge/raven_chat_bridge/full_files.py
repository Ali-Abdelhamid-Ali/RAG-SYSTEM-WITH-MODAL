"""Durable private originals live only in ownRAG; native ledgers contain metadata.

Seven-RPC scope uses private_reuse as foreground resource progress, never a fake
chat/job. No scheduler or saved SID can supply student authority.
"""
import time
import uuid

import frappe

from . import config, storage, full_sessions, personal_conversations as conversations
from . import full_native_control as control, v21_models as m, v21_rules as r

PRIVATE=control.PRIVATE


def _current():
    control.enabled()
    started,wall=time.monotonic(),storage.now_ms()
    storage.begin_fresh()
    _,session=full_sessions.current(create=False)
    return started,wall,session


def owned(resource_id,version,session,*,allow_forgotten=False):
    try:uuid.UUID(resource_id)
    except (ValueError,TypeError,AttributeError):control.deny()
    if type(version) is not int or version<1:control.deny()
    found=control.rows(PRIVATE,{'name':resource_id,'site':session.owner.site,'native_owner':frappe.session.user,
        'owner_digest':r.wire_digest(session.owner),'resource_version':version},['name'],1)
    if len(found)!=1:control.deny()
    doc=frappe.get_doc(PRIVATE,resource_id,for_update=True)
    if (doc.site,doc.native_owner,doc.owner_digest,doc.resource_version)!=(
        session.owner.site,frappe.session.user,r.wire_digest(session.owner),version):control.deny()
    if doc.state=='forgotten' and not allow_forgotten:control.deny()
    return doc


def resource(doc):
    if not doc.resource_json:control.deny()
    value=m.PrivateResource.model_validate_json(doc.resource_json)
    if (value.site,value.resource_id,value.resource_version)!=(doc.site,doc.name,doc.resource_version):control.deny()
    return value


def _bound_receipts(doc):
    storage_receipt=m.PrivateStorageReceipt.model_validate_json(doc.storage_json)
    ack=m.PrivateOwnershipAck.model_validate_json(doc.ack_json)
    r.validate_ownership_ack(ack,storage_receipt)
    return storage_receipt,ack


@frappe.whitelist(methods=['POST'])
def private_intent(conversation_id,expected_sha256,expected_bytes,request_id):
    started,wall,session=_current()
    conversation=m.Conversation.model_validate(conversations.projection(conversation_id))
    if conversation.owner!=session.owner:control.deny()
    try:
        uuid.UUID(request_id)
        if str(uuid.UUID(request_id))!=request_id:control.deny()
    except (ValueError,TypeError,AttributeError):control.deny()
    key=storage.identity('full-private-intent',session.owner.site,r.wire_digest(session.owner),request_id)
    digest=r.digest([conversation_id,expected_sha256,expected_bytes,request_id])
    old=control.rows(PRIVATE,{'site':config.site(),'request_key':key},['name'],1)
    if old:
        doc=owned(old[0]['name'],1,session)
        if doc.request_digest!=digest or doc.state!='pending' or storage.now_ms()>=doc.upload_expires_at_ms:control.deny()
        intent=m.PrivateUploadIntent.model_validate_json(doc.intent_json)
        if (intent.session.family_id,intent.session.session_epoch)!=(session.family_id,session.session_epoch):control.deny()
        # An acknowledged intent is already registered. An HTTP replay must not
        # consume the independent ingestion/status polling budget.
        registered=control.rows(control.DECISION,{'site':doc.site,'parent_kind':'private','parent_id':doc.name,
            'record_kind':'outgoing','event_digest':r.event_key(intent)},['state'],1)
        if len(registered)!=1:control.deny()
        if registered[0]['state']=='accepted':
            control.fresh_budget(started,wall,session)
            return control.reply(intent)
        storage.release_connection()
        _progress(doc,session)
        _require_intent_accepted(doc.name,intent)
        return control.reply(intent)
    now,end=control.fresh_budget(started,wall,session)
    resource_id,upload_id=str(uuid.uuid4()),str(uuid.uuid4())
    intent=m.PrivateUploadIntent(**control.F,domain='private.upload',owner=session.owner,session=session,
        upload_id=upload_id,resource_id=resource_id,resource_version=1,authority_id=str(uuid.uuid4()),
        media_type='application/pdf',expected_sha256=expected_sha256,expected_bytes=expected_bytes,
        max_parts=(expected_bytes+1048575)//1048576 if type(expected_bytes) is int else 0,part_bytes=1048576,
        issued_at_ms=now,expires_at_ms=min(session.expires_at_ms,now+300000),original_authority='own-rag-encrypted-original')
    control.fresh_budget(started,wall,session)
    doc=storage.insert(PRIVATE,resource_id,site=session.owner.site,native_owner=frappe.session.user,
        owner_json=session.owner.model_dump_json(),owner_digest=r.wire_digest(session.owner),resource_version=1,
        request_key=key,request_digest=digest,upload_id=upload_id,
        ingest_id=storage.reference_id('full-private-ingest',session.owner.site,upload_id,resource_id,1),intent_json=intent.model_dump_json(),
        resource_json='',storage_json='',ack_json='',ready_json='',tombstone_json='',state='pending',
        revision=1,fence=0,created_at_ms=now,upload_expires_at_ms=intent.expires_at_ms,expires_at_ms=now+300000,
        poll_attempts=0,lease_until_ms=0,claim_family_id='',claim_session_epoch=0,safe_code='',forget_deadline_ms=0)
    control.enqueue(intent,owner=session.owner,family=session,parent_kind='private',parent_id=doc.name,deadline_ms=intent.expires_at_ms)
    storage.release_connection()
    _progress(doc,session)
    _require_intent_accepted(doc.name,intent)
    # Transport ACK permits delivery of the registered intent; it is not storage,
    # extraction, indexing, a ready artifact, or an upload's completion receipt.
    return control.reply(intent)


def _require_intent_accepted(resource_id,intent):
    started,wall,session=_current();doc=owned(resource_id,intent.resource_version,session)
    found=control.rows(control.DECISION,{'site':doc.site,'parent_kind':'private','parent_id':doc.name,
        'event_digest':r.event_key(intent),'record_kind':'outgoing'},['state'],1)
    if len(found)!=1 or found[0]['state']!='accepted' or storage.now_ms()>=intent.expires_at_ms:control.deny()
    control.fresh_budget(started,wall,session)


def receive(doc,event,session):
    """Only called after actual SDK response verification and fresh current owner."""
    payload=event.payload
    record,new=control.incoming(event,owner=session.owner,parent_kind='private',parent_id=doc.name)
    if not new:
        if record.state=='accepted':return
        if record.state in control.TERMINAL:control.deny()
    if isinstance(payload,m.PrivateStorageReceipt):
        intent=m.PrivateUploadIntent.model_validate_json(doc.intent_json)
        r.validate_storage_receipt(payload,intent)
        if doc.storage_json and m.PrivateStorageReceipt.model_validate_json(doc.storage_json)!=payload:control.deny()
        if doc.state not in {'pending','stored','ingesting','ready'}:control.deny()
        ack=m.PrivateOwnershipAck(**control.F,domain='private.ownership-ack',owner=session.owner,upload_id=doc.upload_id,
            resource_id=doc.name,resource_version=doc.resource_version,storage_receipt_id=payload.storage_receipt_id,
            storage_receipt_digest=r.wire_digest(payload),native_ownership_ack_id=storage.identity('private-owner-ack',doc.name,doc.resource_version),
            accepted=True,code=None)
        value=m.PrivateResource(kind='private',site=doc.site,owner_pseudonym=session.owner.owner_pseudonym,
            ownership_version=session.owner.ownership_version,resource_id=doc.name,resource_version=doc.resource_version,
            original_sha256=payload.original_sha256,media_type=payload.media_type,byte_length=payload.byte_length,
            page_count=payload.page_count,storage_receipt_id=payload.storage_receipt_id,
            original_authority='own-rag-encrypted-original',native_ownership_ack_id=ack.native_ownership_ack_id)
        if doc.state=='pending':
            control.save(doc,state='stored',storage_json=payload.model_dump_json(),ack_json=ack.model_dump_json(),
                resource_json=value.model_dump_json(),revision=doc.revision+1,poll_attempts=0)
        control.enqueue(ack,owner=session.owner,family=session,parent_kind='private',parent_id=doc.name,deadline_ms=doc.expires_at_ms)
    elif isinstance(payload,m.PrivateReady):
        if doc.state not in {'stored','ingesting','ready'} or payload.resource!=resource(doc):control.deny()
        storage_receipt,ack=_bound_receipts(doc)
        r.validate_private_ready(payload,ack=ack,storage_receipt=storage_receipt)
        if doc.ready_json and m.PrivateReady.model_validate_json(doc.ready_json)!=payload:control.deny()
        # A Ready signed by a receiver is not C5 physical proof. Activation stays
        # closed until the later trusted producer registry exists.
        control.save(record,state='refused',safe_code='profile-disabled')
        return
    elif isinstance(payload,m.PrivateIngestRequest):
        if doc.state=='ready' or payload.resource!=resource(doc) or payload.ingest_id!=doc.ingest_id:control.deny()
        if payload.original_deadline_ms!=doc.expires_at_ms or payload.requested_at_ms<doc.created_at_ms:control.deny()
        if (payload.owner,payload.family_id,payload.session_epoch,payload.upload_id)!=(
            session.owner,session.family_id,session.session_epoch,doc.upload_id):control.deny()
        storage_receipt,ack=_bound_receipts(doc)
        if payload.storage_receipt_digest!=r.wire_digest(storage_receipt) or payload.ownership_ack_digest!=r.wire_digest(ack):control.deny()
        # No default deployment registry/readiness flag. This is a real typed
        # denial, not a manufactured successful ingest or alternate allocation.
        decision=m.PrivateIngestDecision(**control.F,domain='private.ingest-decision',owner=session.owner,
            family_id=session.family_id,session_epoch=session.session_epoch,resource=payload.resource,ingest_id=payload.ingest_id,
            checkpoint_id=payload.checkpoint_id,request_digest=r.wire_digest(payload),stage=payload.stage,
            outcome='deny',permit=None,code='profile-disabled',retry={'mode':'never','remaining_attempts':0,
                'retry_after_ms':0,'automatic_paid_dispatch':False},decided_at_ms=storage.now_ms())
        r.validate_private_ingest_decision(decision,payload,now_ms=storage.now_ms())
        control.enqueue(decision,owner=session.owner,family=session,parent_kind='private',parent_id=doc.name,
            deadline_ms=min(doc.expires_at_ms,payload.deadline_ms))
        control.save(doc,state='ingesting',revision=doc.revision+1,poll_attempts=0,safe_code='profile-disabled')
    else:control.deny()
    control.save(record,state='accepted')


def _progress(doc,session,*,forget=False):
    """At most one transport per foreground POST; never a paid retry loop."""
    identity,version=doc.name,doc.resource_version
    started,wall,current=_current()
    if (current.family_id,current.session_epoch)!=(session.family_id,session.session_epoch):control.deny()
    session=current;doc=owned(identity,version,session,allow_forgotten=forget)
    original=(doc.name,doc.resource_version,doc.revision,doc.fence,session.family_id,session.session_epoch)
    now=storage.now_ms()
    deadline=doc.forget_deadline_ms if forget else doc.expires_at_ms
    if now>=deadline:
        if not forget:control.save(doc,state='expired',safe_code='deadline')
        return
    if doc.state in {'ready','expired','failed','uncertain'} or (doc.state=='forgotten' and not forget):return
    candidates=control.rows(control.DECISION,{'site':doc.site,'parent_kind':'private','parent_id':doc.name,
        'record_kind':'outgoing','state':['in',['pending','sending']]},['name'],10)
    attempt=None
    if candidates:
        event=frappe.get_doc(control.DECISION,candidates[0]['name'],for_update=True)
        if not event.event_json:control.deny()
        decoded=r.parse_json(event.event_json.encode())
        payload=m.FullControl.model_validate({**control.F,'domain':'control.full','direction':'native-to-rag',
            'site':doc.site,'purpose':event.purpose,'owner':session.owner.model_dump(mode='json'),
            'channel_id':session.owner.parent_channel_id,'poll_nonce':'parse-only',
            'events':[{'event_id':event.event_id,'idempotency_key':event.event_digest,'payload':decoded}]}).events[0].payload
        attempt=control.claim(event,payload,session)
        if attempt is None:return
        fence,request=attempt
    else:
        if forget:return  # Acknowledged forget is not a reason to poll ingestion again.
        if doc.lease_until_ms>now:return
        if doc.poll_attempts>=3:
            control.save(doc,state='uncertain',safe_code='budget');return
        control.save(doc,poll_attempts=doc.poll_attempts+1,fence=doc.fence+1,lease_until_ms=min(now+30000,doc.expires_at_ms),
            claim_family_id=session.family_id,claim_session_epoch=session.session_epoch)
        original=(doc.name,doc.resource_version,doc.revision,doc.fence,session.family_id,session.session_epoch)
        request=m.FullControl(**control.F,domain='control.full',direction='native-to-rag',site=doc.site,purpose='library',
            owner=session.owner,channel_id=session.owner.parent_channel_id,poll_nonce=str(uuid.uuid4()),events=[])
    response=control.exchange(request,before_send=lambda:control.fresh_budget(started,wall,session))  # commits/releases all native locks
    started,wall,current=_current()
    fresh=owned(original[0],original[1],current,allow_forgotten=forget)
    if (current.family_id,current.session_epoch)!=(original[4],original[5]) or fresh.revision!=original[2]:control.deny()
    if attempt:
        event=frappe.get_doc(control.DECISION,event.name,for_update=True)
        control.finish(event,fence,request,response,current)
    else:
        if (fresh.fence,fresh.claim_family_id,fresh.claim_session_epoch)!=(original[3],current.family_id,current.session_epoch):control.deny()
        if storage.now_ms()>=min(fresh.lease_until_ms,fresh.expires_at_ms):control.deny()
        control.save(fresh,lease_until_ms=0)
    control.fresh_budget(started,wall,current)
    for incoming in response.events:receive(fresh,incoming,current)
    control.fresh_budget(started,wall,current)
    storage.release_connection()


@frappe.whitelist(methods=['POST'])
def private_reuse(resource_id,version):
    started,wall,session=_current();doc=owned(resource_id,version,session)
    control.fresh_budget(started,wall,session)
    if doc.state not in {'ready','forgotten','expired','failed','uncertain'}:
        _progress(doc,session)
        started,wall,session=_current();doc=owned(resource_id,version,session)
    authority=None
    if doc.state=='ready':
        ready=m.PrivateReady.model_validate_json(doc.ready_json);storage_receipt,ack=_bound_receipts(doc)
        now,end=control.fresh_budget(started,wall,session)
        authority=m.PrivateReuseAuthority(**control.F,domain='private.reuse',current_session=session,resource=resource(doc),
            artifact_fingerprint=ready.artifact_fingerprint,derivative_generation=ready.derivative_generation,
            authority_id=str(uuid.uuid4()),issued_at_ms=now,expires_at_ms=end,ingest_again=False,embed_again=False)
        r.validate_private_reuse(authority,ready,now_ms=now,current_epoch=session.session_epoch,family_revoked=False,
            ack=ack,storage_receipt=storage_receipt)
    control.fresh_budget(started,wall,session)
    return control.reply({'state':doc.state,'authority':authority.model_dump(mode='json') if authority else None})


@frappe.whitelist(methods=['POST'])
def private_read(resource_id,version):
    started,wall,session=_current();doc=owned(resource_id,version,session)
    if doc.state not in {'stored','ingesting','ready','expired','failed','uncertain'}:control.deny()
    _bound_receipts(doc)
    now,end=control.fresh_budget(started,wall,session)
    authority=m.FileReadAuthority(**control.F,domain='private.file-read',current_session=session,resource=resource(doc),
        authority_id=str(uuid.uuid4()),issued_at_ms=now,expires_at_ms=end,download_intent='original-pdf')
    return control.reply(authority)


@frappe.whitelist(methods=['POST'])
def private_forget(resource_id,version,request_id):
    started,wall,session=_current()
    # Forgotten records remain owner-visible only for exact idempotent requests.
    if type(version) is not int or version<1:control.deny()
    try:
        if str(uuid.UUID(resource_id))!=resource_id:control.deny()
    except (ValueError,TypeError,AttributeError):control.deny()
    doc=owned(resource_id,version,session,allow_forgotten=True)
    try:
        if str(uuid.UUID(request_id))!=request_id:control.deny()
    except (ValueError,TypeError,AttributeError):control.deny()
    if doc.state=='forgotten':
        value=m.ResourceTombstone.model_validate_json(doc.tombstone_json)
        if value.revocation_id!=storage.identity('private-forget',doc.name,version,request_id):control.deny()
        control.fresh_budget(started,wall,session)
        storage.release_connection()
        _progress(doc,session,forget=True)
        return control.reply({'tombstone':value.model_dump(mode='json'),'cleanup':'pending'})
    now,end=control.fresh_budget(started,wall,session)
    value=m.ResourceTombstone(**control.F,domain='resource.forget',owner=session.owner,resource_id=doc.name,
        resource_version=version,generation=doc.revision+1,revocation_id=storage.identity('private-forget',doc.name,version,request_id),
        forget_revision=doc.revision+1,effective_at_ms=now,scope='resource-and-descendants')
    control.save(doc,state='forgotten',tombstone_json=value.model_dump_json(),revision=doc.revision+1,fence=doc.fence+1,
        lease_until_ms=0,forget_deadline_ms=now+300000)
    for item in control.rows(control.DECISION,{'site':doc.site,'parent_kind':'private','parent_id':doc.name,
            'record_kind':'outgoing','state':['in',['pending','sending']]},['name'],100):
        prior=frappe.get_doc(control.DECISION,item['name'],for_update=True)
        control.save(prior,state='cancelled',fence=prior.fence+1,lease_until_ms=0)
    control.enqueue(value,owner=session.owner,family=session,parent_kind='private',parent_id=doc.name,deadline_ms=now+300000)
    storage.release_connection()
    _progress(doc,session,forget=True)
    return control.reply({'tombstone':value.model_dump(mode='json'),'cleanup':'pending'})


def validate_private(doc):
    control.validate_ledger(doc)
    owner=m.Owner.model_validate_json(doc.owner_json)
    intent=m.PrivateUploadIntent.model_validate_json(doc.intent_json)
    if (doc.site,doc.owner_digest,doc.name,doc.resource_version,doc.upload_id,doc.created_at_ms,doc.upload_expires_at_ms)!=(
        owner.site,r.wire_digest(owner),intent.resource_id,intent.resource_version,intent.upload_id,intent.issued_at_ms,intent.expires_at_ms):control.deny()
    if intent.owner!=owner or doc.expires_at_ms!=doc.created_at_ms+300000:control.deny()
    if doc.state not in {'pending','stored','ingesting','ready','expired','failed','uncertain','forgotten'}:control.deny()
    for key in ('resource_version','revision','poll_attempts','upload_expires_at_ms','forget_deadline_ms'):
        if type(doc.get(key)) is not int or not 0<=doc.get(key)<2**63:control.deny()
    if doc.resource_version<1 or doc.revision<1 or not 0<=doc.poll_attempts<=3:control.deny()
    if doc.resource_json:
        value=resource(doc);receipt,ack=_bound_receipts(doc)
        r.validate_storage_receipt(receipt,intent)
        if (value.owner_pseudonym,value.ownership_version,value.original_sha256,value.byte_length,value.page_count,
            value.storage_receipt_id,value.native_ownership_ack_id)!=(owner.owner_pseudonym,owner.ownership_version,
            receipt.original_sha256,receipt.byte_length,receipt.page_count,receipt.storage_receipt_id,ack.native_ownership_ack_id):control.deny()
    if doc.state in {'stored','ingesting','ready'} and not doc.resource_json:control.deny()
    if doc.state=='ready':
        ready=m.PrivateReady.model_validate_json(doc.ready_json)
        if ready.resource!=resource(doc):control.deny()
        receipt,ack=_bound_receipts(doc);r.validate_private_ready(ready,ack=ack,storage_receipt=receipt)
    if doc.state=='forgotten':
        tombstone=m.ResourceTombstone.model_validate_json(doc.tombstone_json)
        if (tombstone.owner,tombstone.resource_id,tombstone.resource_version)!=(owner,doc.name,doc.resource_version):control.deny()
    before=doc.get_doc_before_save()
    if before:
        immutable=('site','native_owner','owner_json','owner_digest','resource_version','request_key','request_digest',
            'upload_id','ingest_id','intent_json','created_at_ms','upload_expires_at_ms','expires_at_ms')
        if any(doc.get(key)!=before.get(key) for key in immutable):control.deny()
        for key in ('resource_json','storage_json','ack_json','ready_json','tombstone_json'):
            if before.get(key) and doc.get(key)!=before.get(key):control.deny()
        transitions={'pending':{'pending','stored','expired','failed','uncertain','forgotten'},
            'stored':{'stored','ingesting','expired','failed','uncertain','forgotten'},
            'ingesting':{'ingesting','ready','expired','failed','uncertain','forgotten'},'ready':{'ready','forgotten'},
            'expired':{'expired','forgotten'},'failed':{'failed','forgotten'},'uncertain':{'uncertain','forgotten'},'forgotten':{'forgotten'}}
        if doc.state not in transitions.get(before.state,set()) or doc.revision<before.revision or doc.fence<before.fence:control.deny()
