"""130-second synthetic metadata transition; does not measure GPU or billing."""
from copy import deepcopy
import pytest
from pydantic import ValidationError
from contracts.assistant_v21 import models as m, rules as r
from .test_r4_security import raw, typed
from .test_completion import history_prompt
from .fixtures import F, NOW, E


def scenario():
    now = NOW + 130000
    prompt, certificates = history_prompt()
    old_raw = raw(m.InferenceRequest) | {'manifest': prompt, 'certificates': certificates,
        'dependency_hash': r.digest(prompt), 'deadline_ms': NOW + 300000, 'domain': 'inference.staged', 'permit': None}
    old = m.InferenceRequest.model_validate(old_raw)
    new_raw = deepcopy(old_raw)
    for cert in new_raw['certificates']['history']:
        cert.update(certificate_id='renewed-history', issued_at_ms=now, expires_at_ms=now + 30000)
    new_raw['manifest']['certificate_bundle_digest'] = r.digest(new_raw['certificates'])
    new_raw['dependency_hash'] = r.digest(new_raw['manifest'])
    new = m.InferenceRequest.model_validate(new_raw)
    session = raw(m.SessionAuthority) | {'issued_at_ms': now - 1, 'expires_at_ms': now + 60000}
    def lease(request, identifier, fence, at, current_session, restage_index=0, predecessor=None):
        wire = r.canonical_json(request.model_dump(mode='json'))
        permit = raw(m.StagePermit) | {'stage': 'inference-stage', 'compute_mode': 'not-compute', 'required_roles': [],
            'permit_id': identifier + '-stage', 'current_session': current_session,
            'dependency_hash': request.dependency_hash, 'payload_digest': r.staged_payload_digest(request),
            'issued_at_ms': at, 'start_before_ms': at + 1000}
        return m.StagingLease.model_validate(raw(m.StagingLease) | {'lease_id': identifier, 'transfer_id': identifier + '-transfer',
            'restage_index': restage_index, 'predecessor_lease_id': predecessor, 'current_session': current_session,
            'dependency_hash': request.dependency_hash, 'payload_digest': r.staged_payload_digest(request),
            'total_bytes': len(wire), 'part_count': (len(wire) + 65535) // 65536, 'fencing_token': fence,
            'issued_at_ms': at, 'upload_before_ms': at + 10000, 'expires_at_ms': old.deadline_ms, 'permit': permit})
    old_lease = lease(old, 'original-lease', 1, NOW, raw(m.SessionAuthority))
    new_lease = lease(new, 'renewed-lease', 2, now, session, 1, old_lease.lease_id)
    abort = m.StagingAbort.model_validate(raw(m.StagingAbort) | {'lease_id': old_lease.lease_id,
        'transfer_id': old_lease.transfer_id, 'fencing_token': old_lease.fencing_token,
        'reason': 'expired', 'effective_at_ms': now})
    ready = m.ReadyAllocationProof.model_validate(raw(m.ReadyAllocationProof) | {'original_lease_id': old_lease.lease_id,
        'original_payload_digest': old_lease.payload_digest, 'issued_at_ms': now, 'expires_at_ms': now + 1000})
    restage = m.CpuRestageRequest.model_validate(raw(m.CpuRestageRequest) | {'old_lease_id': old_lease.lease_id,
        'old_payload_digest': old_lease.payload_digest, 'new_lease_id': new_lease.lease_id,
        'new_payload_digest': new_lease.payload_digest, 'original_deadline_ms': old.deadline_ms,
        'old_abort': abort, 'ready_proof': ready})
    receipt = m.StagingReceipt.model_validate(raw(m.StagingReceipt) | {'lease_id': new_lease.lease_id,
        'transfer_id': new_lease.transfer_id, 'fencing_token': 2, 'payload_digest': new_lease.payload_digest,
        'total_bytes': new_lease.total_bytes, 'part_count': new_lease.part_count,
        'validated_at_ms': now, 'expires_at_ms': new_lease.expires_at_ms})
    permit = m.StagePermit.model_validate(raw(m.StagePermit) | {'stage': 'compute-start', 'compute_mode': 'reuse-ready',
        'permit_id': 'fresh-rebind-permit', 'current_session': session, 'dependency_hash': new.dependency_hash,
        'payload_digest': new_lease.payload_digest, 'issued_at_ms': now, 'start_before_ms': now + 1000})
    compute = m.ComputeStartRequest.model_validate(raw(m.ComputeStartRequest) | {'compute_mode': 'reuse-ready',
        'payload_digest': new_lease.payload_digest, 'staging_receipt': receipt, 'dependency_hash': new.dependency_hash,
        'permit': permit, 'deadline_ms': old.deadline_ms})
    request = m.ReadinessRebindRequest.model_validate(raw(m.ReadinessRebindRequest) | {'restage': restage, 'compute_request': compute})
    trusted = {r.wire_digest(n.manifest): n for n in new.certificates.history[0].items[0].proof.nodes}
    kwargs = dict(old_request=old, new_request=new, old_lease=old_lease, new_lease=new_lease,
        trusted_ready=ready, recorded_abort=abort, completed_restage_count=0, generation_started=False,
        source_revoked=False, now_ms=now, current_epoch=1, family_revoked=False, current_fencing_token=2,
        tombstoned=False, compute_permit_used=False, trusted_ancestry_nodes=trusted)
    return request, kwargs


def test_history_expiry_requires_new_cpu_lease_sha_and_fresh_ready_checkpoint():
    request, kwargs = scenario()
    old, new = kwargs['old_request'], kwargs['new_request']
    with pytest.raises(r.Refusal):
        r.validate_manifest_certificates(old.manifest, old.certificates, now_ms=kwargs['now_ms'], trusted_ancestry_nodes=kwargs['trusted_ancestry_nodes'])
    assert request.restage.old_payload_digest != request.restage.new_payload_digest
    assert new.certificates.history[0].expires_at_ms - new.certificates.history[0].issued_at_ms == 30000
    r.validate_readiness_rebind(request, **kwargs)
    compute = request.compute_request
    ready = m.ComputeReceipt.model_validate(raw(m.ComputeReceipt) | {'payload_digest': compute.payload_digest,
        'compute_permit_id': compute.permit.permit_id, 'dependency_hash': compute.dependency_hash,
        'ready_at_ms': kwargs['now_ms']})
    response = m.ReadinessRebindReceipt.model_validate(raw(m.ReadinessRebindReceipt) | {'restage_id': request.restage.restage_id,
        'new_lease_id': kwargs['new_lease'].lease_id, 'old_ready_proof_id': request.restage.ready_proof.proof_id,
        'compute_receipt': ready})
    r.validate_readiness_rebind_receipt(response, request, now_ms=kwargs['now_ms'])
    generation = m.StagePermit.model_validate(raw(m.StagePermit) | {'permit_id': 'fresh-generation-after-rebind',
        'current_session': compute.permit.current_session, 'dependency_hash': compute.dependency_hash,
        'payload_digest': compute.payload_digest, 'issued_at_ms': kwargs['now_ms'], 'start_before_ms': kwargs['now_ms'] + 1000})
    lease = kwargs['new_lease']
    commit = m.InferenceCommit.model_validate(raw(m.InferenceCommit) | {'lease_id': lease.lease_id,
        'transfer_id': lease.transfer_id, 'fencing_token': lease.fencing_token, 'payload_digest': lease.payload_digest,
        'permit': generation, 'compute_receipt': ready})
    r.bind_inference_commit(commit, new, lease, compute.staging_receipt, now_ms=kwargs['now_ms'], current_epoch=1,
        family_revoked=False, current_fencing_token=2, tombstoned=False, generation_permit_used=False,
        trusted_ancestry_nodes=kwargs['trusted_ancestry_nodes'])
    with pytest.raises(r.Refusal):
        r.validate_staging_receipt(compute.staging_receipt, kwargs['old_lease'], new, now_ms=kwargs['now_ms'],
            current_epoch=1, family_revoked=False, current_fencing_token=1, tombstoned=False)


@pytest.mark.parametrize('change', [{'completed_restage_count': 1}, {'generation_started': True},
    {'source_revoked': True}, {'trusted_ready': None}, {'recorded_abort': None}, {'family_revoked': True},
    {'current_epoch': 2}, {'now_ms': NOW + 131000}, {'now_ms': NOW + 300000}, {'tombstoned': True},
    {'current_fencing_token': 3}])
def test_no_paid_fallback_or_reuse_after_authority_change(change):
    request, kwargs = scenario()
    with pytest.raises(r.Refusal):
        r.validate_readiness_rebind(request, **(kwargs | change))


def test_same_job_content_and_allocation_pins_cannot_change_during_restage():
    request, kwargs = scenario()
    new = kwargs['new_request'].model_dump(mode='json')
    new['prompt'] = 'different prompt'
    changed = m.InferenceRequest.model_validate(new)
    with pytest.raises(r.Refusal):
        r.validate_readiness_rebind(request, **(kwargs | {'new_request': changed}))
    with pytest.raises(ValidationError):
        m.CpuRestageRequest.model_validate(request.restage.model_dump() | {'new_lease_id': request.restage.old_lease_id})
    with pytest.raises(r.Refusal):
        r.validate_compute_start(request.compute_request, manifest=kwargs['new_request'].manifest,
            now_ms=kwargs['now_ms'], current_epoch=1, family_revoked=False, used=False)
