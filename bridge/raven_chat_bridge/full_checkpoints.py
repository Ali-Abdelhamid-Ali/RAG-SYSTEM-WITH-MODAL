"""Foreground native turn checkpoints: current C2/C3 + native source closure.

C5 deployment/readiness is deliberately unavailable. This module never wakes,
allocates, calls or retries a GPU; a typed denial is not an implemented C5 port.
"""
import base64
import hashlib
import json
import time
import uuid

import frappe

from . import storage, full_sessions, full_turns as turns, full_files
from . import full_native_control as control, v21_models as m, v21_rules as r


def _private(selection):
    return [{'resource_id':value.resource_id,'resource_version':value.resource_version}
        for value in selection.resources if isinstance(value,m.PrivateResource)]


def _routes(selection):
    return turns.routing([value.resource_id for value in selection.resources if isinstance(value,m.AcademicResource)])


def _route_turn(conversation_id,job_id):
    """Read an own pointer without a lock, then release before native Course."""
    storage.begin_fresh()
    found=control.rows(control.TURN,{'site':turns.config.site(),'conversation_id':conversation_id,'job_id':job_id},
        ['name','owner_digest','selection_json','image_bindings_json','native_message','trusted_ancestry_json'],1,lock=False)
    if len(found)!=1:control.deny()
    row=dict(found[0]);storage.release_connection()
    return row


def fresh(conversation_id,job_id):
    pointer=_route_turn(conversation_id,job_id)
    selection=m.Selection.model_validate_json(pointer['selection_json'])
    routes=_routes(selection)
    image_records=json.loads(pointer['image_bindings_json'])
    contents,images=turns.prepare_content(conversation_id,routes,[x['native_file'] for x in image_records],pointer['native_message'])
    trusted=r.parse_json(pointer['trusted_ancestry_json'].encode(),maximum_bytes=1048576)
    if type(trusted) is not dict or len(trusted)>100:control.deny()
    prior=[]
    storage.begin_fresh()
    for key,value in trusted.items():
        node=m.AncestorNode.model_validate(value)
        if key!=r.wire_digest(node.manifest):control.deny()
        found=control.rows(control.TURN,{'site':turns.config.site(),'owner_digest':pointer['owner_digest'],
            'job_id':node.manifest.binding.job_id},['job_id','binding_json','native_message','question_digest'],1,lock=False)
        if len(found)!=1 or m.Binding.model_validate_json(found[0]['binding_json'])!=node.manifest.binding:control.deny()
        question=next(dep for dep in node.manifest.dependencies if dep.kind=='question')
        if question.digest!=found[0]['question_digest']:control.deny()
        prior.append(found[0])
    storage.release_connection()
    started,wall,session,conversation=turns.phase(conversation_id,routes,prior_turns=prior)
    message,text,revision=turns._message(pointer['native_message'],conversation)
    selected=turns.validate_selection(routes,contents,images,_private(selection),session,conversation)
    if [value.model_dump(mode='json') for value in selected]!=[value.model_dump(mode='json') for value in selection.resources]:control.deny()
    doc=turns.current_turn(conversation_id,job_id,session)
    if (doc.name,doc.selection_json,doc.image_bindings_json,doc.trusted_ancestry_json)!=(
        pointer['name'],pointer['selection_json'],pointer['image_bindings_json'],pointer['trusted_ancestry_json']):control.deny()
    if (doc.source_revision,doc.question_digest,doc.question_bytes)!=(revision,hashlib.sha256(text.encode()).hexdigest(),len(text.encode())):control.deny()
    control.fresh_budget(started,wall,session)
    return doc,text,session,started,wall,images


def envelope(doc,text):
    value=m.NativeJobEnvelope(**control.F,domain='native.turn',authority=m.NativeTurnAuthority.model_validate_json(doc.authority_json),
        question=text,deadline_ms=doc.expires_at_ms)
    if r.wire_digest(value)!=doc.envelope_digest:control.deny()
    return value


def _denial(request,session,*,now,code):
    return m.CheckpointDecision(**control.F,domain='checkpoint.decision',compute_mode=request.compute_mode,
        checkpoint_id=request.checkpoint_id,binding=request.manifest.binding,stage=request.stage,payload_digest=request.payload_digest,
        dependency_hash=r.wire_digest(request.manifest),deployment_manifest_digest=r.wire_digest(request.manifest.deployments),
        outcome='deny',permit=None,code=code,retry={'mode':'never','remaining_attempts':0,'retry_after_ms':0,
            'automatic_paid_dispatch':False},decided_at_ms=now)


def _validate_request(doc,request,session,text):
    """Caller has primary native session and current source checks, not body ACL."""
    binding=m.Binding.model_validate_json(doc.binding_json)
    if request.manifest.binding!=binding or request.manifest.selection!=m.Selection.model_validate_json(doc.selection_json):control.deny()
    # Old submission epoch is provenance. Starts are nevertheless fenced by the
    # actual current family and the original pending-turn epoch, not a saved SID.
    if (doc.family_id,doc.session_epoch)!=(session.family_id,session.session_epoch):control.deny()
    if (request.current_session.owner,request.current_session.family_id,request.current_session.session_epoch)!=(
        session.owner,session.family_id,session.session_epoch):control.deny()
    if storage.now_ms()>=doc.expires_at_ms:control.deny()
    r.validate_manifest_turn(request.manifest,envelope(doc,text))
    trusted={key:m.AncestorNode.model_validate(value) for key,value in r.parse_json(doc.trusted_ancestry_json.encode()).items()}
    r.validate_checkpoint_request(request,now_ms=storage.now_ms(),current_epoch=session.session_epoch,
        family_revoked=False,trusted_ancestry_nodes=trusted)
    # C4b2 can certify only the immutable selection actually revalidated in this
    # phase. Additional historical source closure needs native selection before
    # turn freeze; never trust a body-declared wider memory/course grant.
    selected=request.manifest.selection.resources
    items=list(request.certificates.history)
    history_items=[item for certificate in items for item in certificate.items]
    history_items += [item for receipt in request.certificates.derivations for item in receipt.ancestors]
    if any(resource not in selected for item in history_items for resource in item.source_closure):control.deny()
    return binding,trusted


def checkpoint(doc,request,session,started,wall,text):
    binding,trusted=_validate_request(doc,request,session,text)
    now,end=control.fresh_budget(started,wall,session)
    # Every actual model role/invocation requires C5 trusted deployment and
    # readiness registry. No configuration flag can forge that missing port.
    paid=bool(request.required_roles) or request.stage in {'compute-start','generation','ingest','text-rerank'}
    if paid:
        decision=_denial(request,session,now=now,code='profile-disabled')
    else:
        permit=m.StagePermit(**control.F,domain='stage.permit',compute_mode=request.compute_mode,
            permit_id=str(uuid.uuid4()),checkpoint_id=request.checkpoint_id,binding=binding,current_session=session,
            stage=request.stage,payload_digest=request.payload_digest,dependency_hash=r.wire_digest(request.manifest),
            deployment_manifest_digest=r.wire_digest(request.manifest.deployments),required_roles=request.required_roles,
            issued_at_ms=now,start_before_ms=min(end,request.deadline_ms,doc.expires_at_ms),consumer=request.consumer,single_use=True)
        decision=m.CheckpointDecision(**control.F,domain='checkpoint.decision',compute_mode=request.compute_mode,
            checkpoint_id=request.checkpoint_id,binding=binding,stage=request.stage,payload_digest=request.payload_digest,
            dependency_hash=permit.dependency_hash,deployment_manifest_digest=permit.deployment_manifest_digest,
            outcome='allow',permit=permit,code=None,retry={'mode':'never','remaining_attempts':0,'retry_after_ms':0,
                'automatic_paid_dispatch':False},decided_at_ms=now)
    r.validate_checkpoint_decision(decision,request,now_ms=now,current_epoch=session.session_epoch,
        family_revoked=False,trusted_ancestry_nodes=trusted)
    control.fresh_budget(started,wall,session)
    return decision


def receive(doc,event,session,started,wall,text):
    payload=event.payload
    if isinstance(payload,m.CheckpointRequest):
        _validate_request(doc,payload,session,text)
        control.fresh_budget(started,wall,session)
        record,new=control.incoming(event,owner=session.owner,parent_kind='turn',parent_id=doc.name,
            deadline_ms=min(doc.expires_at_ms,payload.deadline_ms))
        # Store only the original request. A grant minted here would expire while
        # waiting for the next foreground poll. Duplicate input never remints it.
        if record.state not in {'pending','accepted'}:control.deny()
        return
    record,new=control.incoming(event,owner=session.owner,parent_kind='turn',parent_id=doc.name)
    if not new:
        if record.state=='accepted':return
        control.deny()
    if isinstance(payload,m.JobStatus):
        if payload.binding!=m.Binding.model_validate_json(doc.binding_json):control.deny()
        if doc.status_json:
            old=m.JobStatus.model_validate_json(doc.status_json)
            if payload.revision<=old.revision or (old.state in {'succeeded','failed','cancelled','uncertain'} and payload.state!=old.state):control.deny()
        if payload.updated_at_ms>storage.now_ms():control.deny()
        control.save(doc,status_json=payload.model_dump_json(),state=payload.state,revision=doc.revision+1)
    else:control.deny()
    control.save(record,state='accepted')


def _materialize_checkpoint(doc,text,session,started,wall):
    """At most one original pending request becomes an immutable event at send.

    No new authority on replay/expired transport: after this atomic journal/CAS,
    retries preserve the exact decision. The consumer still checks start_before
    immediately before action; transport ACK never proves a paid start.
    """
    pending=control.rows(control.DECISION,{'site':doc.site,'parent_kind':'turn','parent_id':doc.name,
        'record_kind':'incoming','state':'pending'},['name'],10)
    if not pending:return
    record=frappe.get_doc(control.DECISION,pending[0]['name'],for_update=True)
    if record.owner_digest!=r.wire_digest(session.owner):control.deny()
    request=m.CheckpointRequest.model_validate_json(record.event_json)
    if record.event_digest!=r.event_key(request):control.deny()
    if storage.now_ms()>=min(record.expires_at_ms,request.deadline_ms,doc.expires_at_ms):
        control.save(record,state='refused',safe_code='expired');return
    decision=checkpoint(doc,request,session,started,wall,text)
    control.enqueue(decision,owner=session.owner,family=session,parent_kind='turn',parent_id=doc.name,
        deadline_ms=min(doc.expires_at_ms,request.deadline_ms))
    control.save(record,state='accepted')
    control.fresh_budget(started,wall,session)


def _image_progress(doc,images,session,started,wall):
    cursor=r.parse_json(doc.image_cursor_json.encode(),maximum_bytes=32768)
    if cursor['image']>=len(images):return None
    now=storage.now_ms()
    if doc.lease_until_ms>now:return {'state':doc.state,'status':None,'transport_only':True,'api_admission':False}
    if cursor['attempts']>=3:
        control.save(doc,state='uncertain',revision=doc.revision+1,fence=doc.fence+1)
        return {'state':doc.state,'status':None,'transport_only':True,'api_admission':False}
    snapshot=images[cursor['image']];value=snapshot['resource'];index=cursor['part']
    chunk=snapshot['bytes'][index*524288:(index+1)*524288]
    binding=m.Binding.model_validate_json(doc.binding_json)
    transfer=storage.identity('full-image-transfer',doc.job_id,value.resource_id)
    part=m.NativeImagePart(**control.F,domain='native.image-part',binding=binding,resource=value,
        transfer_id=transfer,part_index=index,part_count=(value.byte_length+524287)//524288,offset=index*524288,
        byte_length=len(chunk),part_sha256=hashlib.sha256(chunk).hexdigest(),data_b64=base64.b64encode(chunk).decode())
    cursor['attempts']+=1
    control.save(doc,image_cursor_json=r.canonical_json(cursor).decode(),fence=doc.fence+1,
        lease_until_ms=min(now+30000,doc.expires_at_ms))
    original=(doc.name,doc.revision,doc.fence,session.family_id,session.session_epoch,r.wire_digest(part))
    receipt=control.image_part(part,contract_set_digest=turns.config.full_contract_set_digest(),
        before_send=lambda:control.fresh_budget(started,wall,session))
    current,text,fresh_session,fresh_started,fresh_wall,current_images=fresh(doc.conversation_id,doc.job_id)
    if (current.name,current.revision,current.fence,fresh_session.family_id,fresh_session.session_epoch)!=original[:5]:control.deny()
    if storage.now_ms()>=min(current.lease_until_ms,current.expires_at_ms):control.deny()
    current_cursor=r.parse_json(current.image_cursor_json.encode(),maximum_bytes=32768)
    if current_cursor!=cursor:control.deny()
    control.fresh_budget(fresh_started,fresh_wall,fresh_session)
    if receipt.outcome in {'accepted','duplicate'}:
        cursor['receipts'].append({'resource_id':value.resource_id,'part_index':index,'part_sha256':part.part_sha256})
        cursor['part']+=1;cursor['attempts']=0
        if cursor['part']==part.part_count:cursor['image']+=1;cursor['part']=0
        control.save(current,image_cursor_json=r.canonical_json(cursor).decode(),lease_until_ms=0)
    elif receipt.refusal_code=='unavailable' and receipt.retry.mode=='retry-identical-transport':
        cursor['attempts']=max(cursor['attempts'],3-receipt.retry.remaining_attempts)
        if cursor['attempts']>=3 or storage.now_ms()+receipt.retry.retry_after_ms>=current.expires_at_ms:
            control.save(current,state='uncertain',revision=current.revision+1,lease_until_ms=0,
                image_cursor_json=r.canonical_json(cursor).decode())
        else:
            control.save(current,image_cursor_json=r.canonical_json(cursor).decode(),
                lease_until_ms=storage.now_ms()+receipt.retry.retry_after_ms)
    else:control.save(current,state='failed',revision=current.revision+1,lease_until_ms=0)
    control.fresh_budget(fresh_started,fresh_wall,fresh_session)
    return {'state':current.state,'status':json.loads(current.status_json) if current.status_json else None,
        'handoff_state':current.handoff_state,'transport_only':True,'api_admission':False}


def progress(conversation_id,job_id):
    doc,text,session,started,wall,images=fresh(conversation_id,job_id)
    control.fresh_budget(started,wall,session)
    # Status/history remains durable, but an old login cannot revive a pending
    # turn or grant. A future result view has its own fresh ViewAuthority path.
    if (doc.family_id,doc.session_epoch)!=(session.family_id,session.session_epoch):
        if not doc.status_json:control.deny()
        return {'state':doc.state,'status':json.loads(doc.status_json),'transport_only':True}
    if storage.now_ms()>=doc.expires_at_ms:
        if doc.state in {'pending','queued','running'}:control.save(doc,state='cancelled',revision=doc.revision+1,fence=doc.fence+1)
        return {'state':doc.state,'status':json.loads(doc.status_json) if doc.status_json else None,'transport_only':True}
    if doc.state in {'succeeded','failed','cancelled','uncertain'}:
        return {'state':doc.state,'status':json.loads(doc.status_json) if doc.status_json else None,
            'handoff_state':doc.handoff_state,'transport_only':True,'api_admission':False}
    if doc.handoff_state=='accepted' and doc.state in {'pending','queued','running'}:
        image_result=_image_progress(doc,images,session,started,wall)
        if image_result is not None:return image_result
    candidates=control.rows(control.DECISION,{'site':doc.site,'parent_kind':'turn','parent_id':doc.name,
        'record_kind':'outgoing','state':['in',['pending','sending']]},['name'],10)
    if not candidates:
        _materialize_checkpoint(doc,text,session,started,wall)
        candidates=control.rows(control.DECISION,{'site':doc.site,'parent_kind':'turn','parent_id':doc.name,
            'record_kind':'outgoing','state':['in',['pending','sending']]},['name'],10)
    if not candidates:
        request=m.FullControl(**control.F,domain='control.full',direction='native-to-rag',site=doc.site,purpose='jobs',
            owner=session.owner,channel_id=m.Binding.model_validate_json(doc.binding_json).conversation.channel_id,
            poll_nonce=str(uuid.uuid4()),events=[])
        if doc.poll_attempts>=3 or doc.lease_until_ms>storage.now_ms():
            return {'state':doc.state,'status':json.loads(doc.status_json) if doc.status_json else None,'transport_only':True}
        control.save(doc,poll_attempts=doc.poll_attempts+1,fence=doc.fence+1,
            lease_until_ms=min(storage.now_ms()+30000,doc.expires_at_ms))
        claim_doc=None;fence=doc.fence
    else:
        claim_doc=frappe.get_doc(control.DECISION,candidates[0]['name'],for_update=True)
        if claim_doc.event_json:
            decoded=r.parse_json(claim_doc.event_json.encode())
            request=m.FullControl.model_validate({**control.F,'domain':'control.full','direction':'native-to-rag',
                'site':doc.site,'purpose':claim_doc.purpose,'owner':session.owner.model_dump(mode='json'),
                'channel_id':claim_doc.channel_id,'poll_nonce':'parse-only','events':[{'event_id':claim_doc.event_id,
                    'idempotency_key':claim_doc.event_digest,'payload':decoded}]})
            payload=request.events[0].payload
        else:payload=envelope(doc,text)
        attempt=control.claim(claim_doc,payload,session)
        if attempt is None:return {'state':doc.state,'status':None,'transport_only':True}
        fence,request=attempt
    control.fresh_budget(started,wall,session)
    original=(doc.name,doc.revision,session.family_id,session.session_epoch)
    response=control.exchange(request,before_send=lambda:control.fresh_budget(started,wall,session))
    current,current_text,current_session,current_started,current_wall,current_images=fresh(conversation_id,job_id)
    if (current.name,current.revision,current_session.family_id,current_session.session_epoch)!=original:control.deny()
    if claim_doc is not None:
        event=frappe.get_doc(control.DECISION,claim_doc.name,for_update=True)
        control.finish(event,fence,request,response,current_session)
        if isinstance(request.events[0].payload,m.NativeJobEnvelope) and event.state=='accepted':
            control.save(current,handoff_state='accepted',revision=current.revision+1)
    else:
        if current.fence!=fence or storage.now_ms()>=current.lease_until_ms:control.deny()
        control.save(current,lease_until_ms=0)
    control.fresh_budget(current_started,current_wall,current_session)
    for event in response.events:receive(current,event,current_session,current_started,current_wall,current_text)
    control.fresh_budget(current_started,current_wall,current_session)
    return {'state':current.state,'status':json.loads(current.status_json) if current.status_json else None,
        'handoff_state':current.handoff_state,'transport_only':True,'api_admission':False}
