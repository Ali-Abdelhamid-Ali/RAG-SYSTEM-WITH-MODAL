"""Synthetic additive vectors only; no real sources, readiness or paid effects."""
from __future__ import annotations

import base64
import hashlib

from contracts.assistant_v21 import models as m
from contracts.assistant_v21 import rules as r
from contracts.assistant_v21.goldens import fixtures as f


def retry():
    return {'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False}


def catalog():
    resource=f.academic()
    resource['original_sha256']=hashlib.sha256(b'A'*100).hexdigest()
    return m.AcademicCatalog(**f.F,domain='academic.catalog',site=resource['site'],resource=resource,
        taxonomy={'document_title':'Synthetic PDF','file_display_name':'synthetic.pdf',
                  'course_title':'Synthetic Course','chapter_title':'Synthetic Chapter','lesson_title':'Synthetic Lesson'},
        catalog_event_id='synthetic-academic-catalog',original_authority='native-lms-private-file',content_grant=False)


def parts():
    academic=m.AcademicFilePart(**f.F,domain='academic.file-part',site=catalog().site,resource=catalog().resource,
        transfer_id='synthetic-academic-transfer',part_index=0,part_count=1,offset=0,byte_length=100,
        part_sha256=hashlib.sha256(b'A'*100).hexdigest(),data_b64=base64.b64encode(b'A'*100).decode())
    data=b'synthetic-image'
    image=m.NativeImagePart(**f.F,domain='native.image-part',binding=f.binding(),resource=f.image(),
        transfer_id='synthetic-image-transfer',part_index=0,part_count=1,offset=0,byte_length=len(data),
        part_sha256=hashlib.sha256(data).hexdigest(),data_b64=base64.b64encode(data).decode())
    return academic,image


def deployments():
    value=f.deployments();value['roles']=[f.deployment('embedding')]
    return m.DeploymentManifest.model_validate(value)


def request(stage='compute-start'):
    ready={'ready_receipt_digest':None,'allocation_handle_digest':None,'compute_permit_id':None}
    if stage=='embedding':ready.update(ready_receipt_digest=f.E,allocation_handle_digest=f.D,compute_permit_id='synthetic-prior-compute-permit')
    return m.AcademicCheckpointRequest(**f.F,domain='academic.checkpoint-request',site=catalog().site,
        service_identity='academic-library-worker',activation='requires-C5-activation',ingest_id=f.U,
        checkpoint_id='synthetic-academic-'+stage,resource=catalog().resource,catalog_event_id=catalog().catalog_event_id,
        catalog_digest=r.wire_digest(catalog()),source_observation_digest=f.D,transfer_manifest_digest=f.E,
        deployments=deployments(),deployment_manifest_digest=r.wire_digest(deployments()),stage=stage,
        required_roles=['embedding'],consumer='gateway',original_deadline_ms=f.NOW+30000,requested_at_ms=f.NOW,
        deadline_ms=f.NOW+1000,transport_attempt=1,automatic_paid_dispatch=False,
        readiness_origin='requires-C5-trusted-ready-registry',**ready)


def permit(value=None):
    value=value or request()
    return m.AcademicServicePermit(**f.F,domain='academic.service-permit',site=value.site,
        service_identity=value.service_identity,activation=value.activation,permit_id='synthetic-academic-permit-'+value.stage,
        checkpoint_id=value.checkpoint_id,ingest_id=value.ingest_id,request_digest=r.wire_digest(value),
        resource=value.resource,catalog_digest=value.catalog_digest,source_observation_digest=value.source_observation_digest,
        transfer_manifest_digest=value.transfer_manifest_digest,deployment_manifest_digest=value.deployment_manifest_digest,
        stage=value.stage,required_roles=['embedding'],consumer='gateway',original_deadline_ms=value.original_deadline_ms,
        issued_at_ms=f.NOW,start_before_ms=f.NOW+1000,single_use=True,readiness_origin=value.readiness_origin,
        ready_receipt_digest=value.ready_receipt_digest,allocation_handle_digest=value.allocation_handle_digest,
        compute_permit_id=value.compute_permit_id)


def decision(value=None):
    value=value or request()
    return m.AcademicCheckpointDecision(**f.F,domain='academic.checkpoint-decision',site=value.site,
        ingest_id=value.ingest_id,checkpoint_id=value.checkpoint_id,request_digest=r.wire_digest(value),stage=value.stage,
        outcome='allow',permit=permit(value),code=None,retry=retry(),decided_at_ms=f.NOW)


def receipt(part):
    common=dict(**f.F,site=part.resource.site,transfer_id=part.transfer_id,part_index=part.part_index,
        part_count=part.part_count,resource_digest=r.wire_digest(part.resource),part_sha256=part.part_sha256,
        byte_length=part.byte_length,request_digest=hashlib.sha256(r.canonical_json(part.model_dump(mode='json'))).hexdigest(),
        request_nonce='synthetic-authenticated-nonce',outcome='accepted',refusal_code=None,retry=retry(),persisted=True,
        original_complete=False,native_ack=False,index_ready=False)
    if type(part) is m.AcademicFilePart:return m.AcademicPartReceipt(domain='academic.part-receipt',**common)
    return m.NativeImagePartReceipt(domain='native.image-part-receipt',binding_digest=r.wire_digest(part.binding),**common)


def vectors():
    academic,image=parts()
    return {m.AcademicPartReceipt:receipt(academic).model_dump(mode='json'),
            m.NativeImagePartReceipt:receipt(image).model_dump(mode='json'),
            m.AcademicCheckpointRequest:request().model_dump(mode='json'),
            m.AcademicServicePermit:permit().model_dump(mode='json'),
            m.AcademicCheckpointDecision:decision().model_dump(mode='json')}
