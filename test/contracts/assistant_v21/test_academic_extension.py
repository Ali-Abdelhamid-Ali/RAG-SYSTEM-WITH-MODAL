"""Pure additive security contracts; synthetic trusted contexts are not C5 proof."""
from copy import deepcopy
import hashlib

import pytest
from pydantic import ValidationError

from contracts.assistant_v21 import models as m
from contracts.assistant_v21 import rules as r
from contracts.assistant_v21.goldens import fixtures as f
from contracts.assistant_v21.goldens import academic_extension_vectors as x

SET_DIGEST='a'*64


def principal(site,purpose,owner=None,channel=None):
    return m.SDKPrincipal(site=site,purpose=purpose,owner_pseudonym=owner,channel_id=channel)


def part_context(part):
    academic=type(part) is m.AcademicFilePart
    claim=principal(part.resource.site,'library-admin') if academic else principal(
        part.resource.site,'library',part.binding.conversation.owner.owner_pseudonym,part.binding.conversation.channel_id)
    return dict(request_body=r.canonical_json(part.model_dump(mode='json')),request_method='PUT',
        request_path=f'/v2/bridge/files/full-r1/{"academic" if academic else "images"}/{part.transfer_id}/parts/{part.part_index}',
        request_nonce='synthetic-authenticated-nonce',request_principal=claim,response_principal=claim,
        registered_binding=None if academic else part.binding,
        negotiated_contract_set_digest=SET_DIGEST,expected_contract_set_digest=SET_DIGEST)


def service_context(value):
    return dict(principal=principal(value.site,'library-admin'),trusted_catalog=x.catalog(),
        trusted_deployments=x.deployments(),expected_ingest_id=value.ingest_id,
        original_deadline_ms=value.original_deadline_ms,source_observation_digest=value.source_observation_digest,
        transfer_manifest_digest=value.transfer_manifest_digest,now_ms=f.NOW,
        negotiated_contract_set_digest=SET_DIGEST,expected_contract_set_digest=SET_DIGEST,
        source_current=True,service_registry_authorized=True,c5_activation_authorized=True,
        used_checkpoint=False,paid_started=False,trusted_ready=None)


def ready(value):
    return {'site':value.site,'ingest_id':value.ingest_id,'resource_digest':r.wire_digest(value.resource),
        'transfer_manifest_digest':value.transfer_manifest_digest,'deployment_manifest_digest':value.deployment_manifest_digest,
        'compute_permit_id':value.compute_permit_id,'allocation_handle_digest':value.allocation_handle_digest,
        'ready_receipt_digest':value.ready_receipt_digest,'issued_at_ms':f.NOW,'expires_at_ms':f.NOW+1000,
        'origin':'C5-trusted-owned-ready-registry','state':'ready-owned-before-embedding','paid_invocation_started':False}


@pytest.mark.parametrize('kind',[0,1])
@pytest.mark.parametrize('outcome',['accepted','duplicate','refused'])
def test_part_receipt_exact_binding_and_no_implicit_ready(kind,outcome):
    part=x.parts()[kind];raw=x.receipt(part).model_dump(mode='json');raw['outcome']=outcome
    if outcome=='refused':raw.update(persisted=False,refusal_code='unavailable')
    receipt=type(x.receipt(part)).model_validate(raw)
    assert r.validate_native_part_receipt(receipt,part,**part_context(part))==outcome
    assert not receipt.original_complete and not receipt.native_ack and not receipt.index_ready


@pytest.mark.parametrize('kind',[0,1])
@pytest.mark.parametrize('field,value',[
    ('site','foreign.example'),('transfer_id','foreign-transfer'),('part_index',1),('part_count',2),
    ('resource_digest','b'*64),('part_sha256','b'*64),('byte_length',1),('request_digest','b'*64),
    ('request_nonce','foreign-nonce'),('original_complete',True),('native_ack',True),('index_ready',True),
    ('persisted',False),('refusal_code','conflict'),('owner',{'forged':True}),('binding',{'forged':True})])
def test_part_receipt_mutations_fail(kind,field,value):
    part=x.parts()[kind];raw=x.receipt(part).model_dump(mode='json');raw[field]=value
    with pytest.raises((ValidationError,r.Refusal)):
        receipt=type(x.receipt(part)).model_validate(raw)
        r.validate_native_part_receipt(receipt,part,**part_context(part))


@pytest.mark.parametrize('kind',[0,1])
@pytest.mark.parametrize('case',['method','path','nonce','raw-digest','noncanonical','oversize','request-principal',
    'response-principal','wrong-purpose','owner-on-admin','missing-image-owner','wrong-channel','unnegotiated','wrong-kind','unregistered-binding'])
def test_part_original_sdk_claims_raw_bytes_and_path_are_required(kind,case):
    part=x.parts()[kind];receipt=x.receipt(part);ctx=part_context(part)
    if case=='method':ctx['request_method']='POST'
    if case=='path':ctx['request_path']+='/other'
    if case=='nonce':ctx['request_nonce']='other-nonce'
    if case=='raw-digest':ctx['request_body']=ctx['request_body'].replace(b'synthetic',b'foreign',1)
    if case=='noncanonical':ctx['request_body']=ctx['request_body']+b'\n'
    if case=='oversize':ctx['request_body']=b' '*1048577
    if case in {'request-principal','response-principal'}:
        field=case.replace('-','_');ctx[field]=principal('foreign.example',ctx[field].purpose)
    if case=='wrong-purpose':ctx['request_principal']=principal(part.resource.site,'jobs')
    if case=='owner-on-admin':ctx['response_principal']=principal(part.resource.site,'library-admin','forged-owner','forged-channel')
    if case=='missing-image-owner':ctx['response_principal']=principal(part.resource.site,'library')
    if case=='wrong-channel':ctx['response_principal']=principal(part.resource.site,'library','forged-owner','forged-channel')
    if case=='unnegotiated':ctx['negotiated_contract_set_digest']=None
    if case=='wrong-kind':receipt=x.receipt(x.parts()[1-kind])
    if case=='unregistered-binding':ctx['registered_binding']=m.Binding.model_validate(f.binding()) if kind==0 else None
    with pytest.raises(r.Refusal):r.validate_native_part_receipt(receipt,part,**ctx)


@pytest.mark.parametrize('flag',['source_current','service_registry_authorized','c5_activation_authorized'])
def test_service_authority_closed_without_each_trusted_port(flag):
    value=x.request();ctx=service_context(value);ctx[flag]=False
    with pytest.raises(r.Refusal,match='academic-service-closed'):r.validate_academic_checkpoint_request(value,**ctx)


def test_default_service_context_never_mints_or_starts():
    value=x.request();ctx=service_context(value)
    for field in ('source_current','service_registry_authorized','c5_activation_authorized'):ctx.pop(field)
    with pytest.raises(r.Refusal):r.validate_academic_service_start(x.permit(value),value,**ctx)


@pytest.mark.parametrize('field,value',[
    ('owner',f.owner()),('binding',f.binding()),('session',f.session()),('service_identity','student'),
    ('activation','enabled'),('site','foreign.example'),('required_roles',['rerank']),('consumer','runner'),
    ('automatic_paid_dispatch',True),('transport_attempt',4),('readiness_origin','browser'),
    ('deadline_ms',f.NOW),('original_deadline_ms',f.NOW+300001),('ready_receipt_digest',f.D)])
def test_service_models_reject_owner_shaped_identity_and_invalid_authority(field,value):
    raw=x.request().model_dump(mode='json');raw[field]=value
    with pytest.raises(ValidationError):m.AcademicCheckpointRequest.model_validate(raw)


@pytest.mark.parametrize('field',['catalog_event_id','catalog_digest','source_observation_digest','transfer_manifest_digest',
    'ingest_id','original_deadline_ms','deployment_manifest_digest'])
def test_recomputed_service_request_cannot_replace_trusted_bindings(field):
    original=x.request();ctx=service_context(original);raw=original.model_dump(mode='json')
    if field=='ingest_id':raw[field]=f.V
    elif field=='catalog_event_id':raw[field]='foreign-catalog'
    elif field=='original_deadline_ms':raw[field]+=1
    else:raw[field]='c'*64
    with pytest.raises((ValidationError,r.Refusal)):
        value=m.AcademicCheckpointRequest.model_validate(raw)
        r.validate_academic_checkpoint_request(value,**ctx)


@pytest.mark.parametrize('case',['resource-version','placement','source-kind','deployment-model','deployment-role','another-site'])
def test_new_digests_do_not_override_catalog_or_deployment_registry(case):
    original=x.request();raw=original.model_dump(mode='json');ctx=service_context(original)
    if case=='resource-version':raw['resource']['resource_version']+=1
    if case=='placement':raw['resource']['placement_id']='another-placement'
    if case=='source-kind':raw['resource']['source_kind']='native-lesson-text'
    if case=='deployment-model':raw['deployments']['roles'][0]['model_digest']='c'*64
    if case=='deployment-role':raw['deployments']['roles'][0]['role']='rerank'
    if case=='another-site':raw['site']='foreign.example';raw['resource']['site']='foreign.example'
    with pytest.raises((ValidationError,r.Refusal)):
        raw['deployment_manifest_digest']=r.wire_digest(m.DeploymentManifest.model_validate(raw['deployments']))
        value=m.AcademicCheckpointRequest.model_validate(raw)
        r.validate_academic_checkpoint_request(value,**ctx)


@pytest.mark.parametrize('stage',['compute-start','embedding'])
def test_service_comparison_positive_only_with_explicit_synthetic_trusted_context(stage):
    value=x.request(stage);ctx=service_context(value)
    if stage=='embedding':ctx['trusted_ready']=ready(value)
    r.validate_academic_checkpoint_request(value,**ctx)
    r.validate_academic_checkpoint_decision(x.decision(value),value,now_ms=f.NOW)
    r.validate_academic_service_start(x.permit(value),value,**ctx)
    # This does not allocate, invoke, consume a permit or certify actual C5 readiness.
    assert value.activation=='requires-C5-activation'


@pytest.mark.parametrize('field,value',[
    ('used_checkpoint',True),('paid_started',True),('now_ms',f.NOW+1000),
    ('expected_ingest_id',f.V),('original_deadline_ms',f.NOW+30001),
    ('source_observation_digest','c'*64),('transfer_manifest_digest','c'*64),
    ('negotiated_contract_set_digest','c'*64),('expected_contract_set_digest',None)])
def test_service_replay_expiry_deadline_and_negotiation_fail_closed(field,value):
    request=x.request();ctx=service_context(request);ctx[field]=value
    with pytest.raises(r.Refusal):r.validate_academic_service_start(x.permit(request),request,**ctx)


@pytest.mark.parametrize('case',['missing','body-digest-only','wrong-ingest','wrong-resource','wrong-transfer','wrong-pins',
    'wrong-compute-permit','wrong-handle','wrong-digest','untrusted-origin','already-invoked','int-false','future','expired','extended','extra'])
def test_embedding_requires_exact_fresh_owned_readiness_not_body_claim(case):
    value=x.request('embedding');ctx=service_context(value);proof=ready(value)
    if case=='missing':proof=None
    elif case=='body-digest-only':proof={'ready_receipt_digest':value.ready_receipt_digest}
    elif case=='wrong-ingest':proof['ingest_id']=f.V
    elif case=='wrong-resource':proof['resource_digest']='c'*64
    elif case=='wrong-transfer':proof['transfer_manifest_digest']='c'*64
    elif case=='wrong-pins':proof['deployment_manifest_digest']='c'*64
    elif case=='wrong-compute-permit':proof['compute_permit_id']='other-permit'
    elif case=='wrong-handle':proof['allocation_handle_digest']='c'*64
    elif case=='wrong-digest':proof['ready_receipt_digest']='c'*64
    elif case=='untrusted-origin':proof['origin']='browser-body'
    elif case=='already-invoked':proof['paid_invocation_started']=True
    elif case=='int-false':proof['paid_invocation_started']=0
    elif case=='future':proof['issued_at_ms']=f.NOW+1
    elif case=='expired':proof['expires_at_ms']=f.NOW
    elif case=='extended':proof['expires_at_ms']=f.NOW+1001
    elif case=='extra':proof['owner']=f.owner()
    ctx['trusted_ready']=proof
    with pytest.raises(r.Refusal):r.validate_academic_service_start(x.permit(value),value,**ctx)


@pytest.mark.parametrize('field,value',[
    ('site','foreign.example'),('ingest_id',f.V),('checkpoint_id','other-checkpoint'),('request_digest','c'*64),
    ('stage','embedding'),('decided_at_ms',f.NOW-1),('code','conflict'),('outcome','deny')])
def test_service_decision_exact_request_and_deny_no_permit(field,value):
    request=x.request();raw=x.decision(request).model_dump(mode='json');raw[field]=value
    with pytest.raises((ValidationError,r.Refusal)):
        decision=m.AcademicCheckpointDecision.model_validate(raw)
        r.validate_academic_checkpoint_decision(decision,request,now_ms=f.NOW)


def test_deny_response_is_not_a_service_permit_and_has_no_paid_retry():
    raw=x.decision().model_dump(mode='json');raw.update(outcome='deny',permit=None,code='profile-disabled')
    decision=m.AcademicCheckpointDecision.model_validate(raw)
    r.validate_academic_checkpoint_decision(decision,x.request(),now_ms=f.NOW)
    assert decision.permit is None and decision.retry.automatic_paid_dispatch is False
    raw['retry']={'mode':'retry-identical-transport','remaining_attempts':1,'retry_after_ms':1,'automatic_paid_dispatch':False}
    with pytest.raises(ValidationError):m.AcademicCheckpointDecision.model_validate(raw)


@pytest.mark.parametrize('field,value',[
    ('resource',f.academic()),('catalog_digest','c'*64),('source_observation_digest','c'*64),
    ('transfer_manifest_digest','c'*64),('deployment_manifest_digest','c'*64),('original_deadline_ms',f.NOW+30001),
    ('start_before_ms',f.NOW+1001),('single_use',False),('owner',f.owner())])
def test_permit_changes_rejected_even_with_recomputed_request_hash(field,value):
    request=x.request();raw=x.permit(request).model_dump(mode='json');raw[field]=value
    raw['request_digest']=r.wire_digest(request)
    with pytest.raises((ValidationError,r.Refusal)):
        permit=m.AcademicServicePermit.model_validate(raw)
        r.validate_academic_service_start(permit,request,**service_context(request))


def control(payload,direction):
    event=m.ControlEvent(event_id='synthetic-service-event',idempotency_key=r.event_key(payload),payload=payload)
    return m.FullControl(**f.F,domain='control.full',site=payload.site,purpose='library-admin',owner=None,
        channel_id=None,direction=direction,poll_nonce='synthetic-poll',events=[event])


def test_service_control_registry_ownerless_and_direction_strict():
    request=x.request();decision=x.decision(request)
    outbound=control(decision,'native-to-rag');inbound=control(request,'rag-to-native')
    for value in (outbound,inbound):
        r.validate_control_principal(value,principal=principal(value.site,'library-admin'),registered_owner=None,
            expected_direction=value.direction,negotiated_contract_set_digest=SET_DIGEST,expected_contract_set_digest=SET_DIGEST)
    for payload,direction in ((request,'native-to-rag'),(decision,'rag-to-native')):
        with pytest.raises(ValidationError):control(payload,direction)
    for payload in (*x.parts(),x.permit(request),x.receipt(x.parts()[0])):
        with pytest.raises(ValidationError):m.ControlEvent(event_id='synthetic-event',idempotency_key=f.D,payload=payload)
    raw=outbound.model_dump(mode='json');raw.update(owner=f.owner(),channel_id='synthetic-channel')
    with pytest.raises(ValidationError):m.FullControl.model_validate(raw)


def test_old_capabilities_shape_and_old_ingest_keep_session_binding():
    assert set(m.Capabilities.model_fields)=={'contract','profile','domain','bridge_release','consumer_release',
        'contract_set_digest','deployment_manifest_digest','limits_digest','required_features','sdk_version',
        'negotiation','issued_at_ms','expires_at_ms'}
    from contracts.assistant_v21.goldens.build_vectors import vectors
    old=next(row['value'] for row in vectors() if row['schema']=='stage_permit')
    for field in ('binding','current_session'):
        raw=deepcopy(old);raw.pop(field)
        with pytest.raises(ValidationError):m.StagePermit.model_validate(raw)


@pytest.mark.parametrize('missing',['negotiated','expected'])
def test_service_control_principal_cannot_skip_contract_set_negotiation(missing):
    value=control(x.request(),'rag-to-native')
    options={'negotiated_contract_set_digest':SET_DIGEST,'expected_contract_set_digest':SET_DIGEST}
    options['negotiated_contract_set_digest' if missing=='negotiated' else 'expected_contract_set_digest']=None
    with pytest.raises(r.Refusal,match='academic-extension-not-negotiated'):
        r.validate_control_principal(value,principal=principal(value.site,'library-admin'),registered_owner=None,
            expected_direction='rag-to-native',**options)


@pytest.mark.parametrize('claim',[
    ('foreign.example','library-admin',None,None),
    (f.owner()['site'],'library',None,None),
    (f.owner()['site'],'jobs',None,None),
    (f.owner()['site'],'library-admin','forged-owner',None),
    (f.owner()['site'],'library-admin',None,'forged-channel')])
def test_service_request_requires_actual_site_scoped_ownerless_sdk_principal(claim):
    value=x.request();ctx=service_context(value);ctx['principal']=principal(*claim)
    with pytest.raises(r.Refusal,match='academic-service-principal'):
        r.validate_academic_checkpoint_request(value,**ctx)


def test_full_sized_academic_part_fits_existing_sdk_cap_and_validates_exact_bytes():
    import base64
    data=b'A'*524288
    raw=x.parts()[0].model_dump(mode='json')
    raw['resource'].update(byte_length=len(data),original_sha256=hashlib.sha256(data).hexdigest())
    raw.update(byte_length=len(data),part_sha256=hashlib.sha256(data).hexdigest(),data_b64=base64.b64encode(data).decode())
    part=m.AcademicFilePart.model_validate(raw);ctx=part_context(part)
    assert 699052 < len(ctx['request_body']) < 1048576
    assert r.validate_native_part_receipt(x.receipt(part),part,**ctx)=='accepted'
    raw['data_b64']=base64.b64encode(b'B'*524288).decode()
    corrupted=m.AcademicFilePart.model_validate(raw)
    with pytest.raises(r.Refusal,match='part-digest'):
        r.validate_native_part_receipt(x.receipt(corrupted),corrupted,**part_context(corrupted))
