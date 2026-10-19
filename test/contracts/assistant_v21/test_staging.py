from __future__ import annotations

import base64
from copy import deepcopy
import hashlib

import pytest
from pydantic import ValidationError

from contracts.assistant_v21 import models as m
from contracts.assistant_v21 import rules as r
from contracts.assistant_v21.goldens.build_vectors import vectors

NOW = 10000
F = {'contract': 'assistant-v2.1', 'profile': 'full-r1'}
D, E = '0' * 64, '1' * 64
VECTORS = vectors()


def raw(cls):
    return deepcopy(next(record['value'] for record in VECTORS if m.SCHEMA_MODELS[record['schema']] is cls))


def typed(cls):
    return cls.model_validate(raw(cls))


def guard():
    return dict(now_ms=NOW, current_epoch=1, family_revoked=False, current_fencing_token=1, tombstoned=False)


def test_staging_whole_hash_canonical_payload_and_decoder_before_compute():
    part, lease = typed(m.InferenceTransportPart), typed(m.StagingLease)
    data, staged = r.assemble_staging([part], lease, **guard())
    assert hashlib.sha256(data).hexdigest() == lease.payload_digest
    assert staged.permit is None and staged.domain == 'inference.staged'
    r.validate_staging_receipt(typed(m.StagingReceipt), lease, staged, **guard())
    with pytest.raises(r.Refusal, match='generation-permit-required'):
        r.validate_inference(staged, now_ms=NOW, current_epoch=1, family_revoked=False, used=False)
    commit = typed(m.InferenceCommit)
    full = r.bind_inference_commit(commit, staged, lease, typed(m.StagingReceipt),
        **(guard() | {'now_ms': NOW + 2001}), generation_permit_used=False)
    assert full.permit.permit_id != lease.permit.permit_id
    assert full.permit.payload_digest == lease.payload_digest


def test_sdk_http_caps_and_fixed_part_expansion_budget():
    # SDK implementation remains untouched; generic gateway limit is not assembled JSON limit.
    from raven_service_auth.service_auth import ServicePurpose, signed_body_limit
    assert signed_body_limit(ServicePurpose.GATEWAY, method='POST', path='/v1/full/inference/parts') == 98304
    assert signed_body_limit(ServicePurpose.LIBRARY) == 1048576
    assert signed_body_limit(ServicePurpose.GATEWAY, method='POST', path='/v1/chat/completions') == 262144
    part = raw(m.InferenceTransportPart)
    payload = b'x' * 65536
    for name in ('lease_id', 'transfer_id'):
        part[name] = 'a' * 128
    part.update(byte_length=65536, total_bytes=65536, part_count=1, part_sha256=hashlib.sha256(payload).hexdigest(),
                data_b64=base64.b64encode(payload).decode())
    assert len(r.canonical_json(m.InferenceTransportPart.model_validate(part).model_dump(mode='json'))) < 98304
    for cls in (m.NativeImagePart, m.AcademicFilePart):
        part = raw(cls)
        payload = b'x' * 524288
        part['resource']['byte_length'] = len(payload)
        part.update(byte_length=len(payload), part_count=1, part_sha256=hashlib.sha256(payload).hexdigest(),
                    data_b64=base64.b64encode(payload).decode())
        assert len(r.canonical_json(cls.model_validate(part).model_dump(mode='json'))) < 1048576


@pytest.mark.parametrize('change', [
    {'session_epoch': 2}, {'fencing_token': 2}, {'binding_digest': E}, {'payload_digest': E},
    {'lease_id': 'different'}, {'transfer_id': 'different'}, {'part_sha256': E},
])
def test_part_cross_binding_and_bytes_refused(change):
    with pytest.raises(r.Refusal):
        r.validate_staging_part(m.InferenceTransportPart.model_validate(raw(m.InferenceTransportPart) | change),
            typed(m.StagingLease), **guard(), stored_part_digest=None)


def test_duplicate_same_part_is_idempotent_but_changed_part_aborts():
    part = typed(m.InferenceTransportPart)
    assert r.validate_staging_part(part, typed(m.StagingLease), **guard(), stored_part_digest=r.wire_digest(part))
    with pytest.raises(r.Refusal, match='staging-part-conflict-abort-required'):
        r.validate_staging_part(part, typed(m.StagingLease), **guard(), stored_part_digest=E)


@pytest.mark.parametrize('change', [{'current_epoch': 2}, {'family_revoked': True}, {'current_fencing_token': 2},
                                   {'tombstoned': True}, {'now_ms': NOW + 10000}])
def test_upload_expiry_revocation_and_fences(change):
    with pytest.raises(r.Refusal):
        r.validate_staging_part(typed(m.InferenceTransportPart), typed(m.StagingLease),
            **(guard() | change), stored_part_digest=None)


def test_missing_duplicate_order_and_noncanonical_complete_payload_are_refused():
    part = typed(m.InferenceTransportPart)
    for parts in ([], [part, part]):
        with pytest.raises(r.Refusal):
            r.assemble_staging(parts, typed(m.StagingLease), **guard())
    with pytest.raises(ValidationError):
        m.InferenceTransportPart.model_validate(raw(m.InferenceTransportPart) | {'offset': 1})
    with pytest.raises(ValidationError):
        m.InferenceTransportPart.model_validate(raw(m.InferenceTransportPart) | {'part_count': 401})
    with pytest.raises(ValidationError):
        m.InferenceTransportPart.model_validate(raw(m.InferenceTransportPart) | {'part_index': 1})


def test_generation_requires_same_assembled_sha_fresh_permit_and_no_replay():
    _, staged = r.assemble_staging([typed(m.InferenceTransportPart)], typed(m.StagingLease), **guard())
    kwargs = guard() | {'now_ms': NOW + 2001}
    with pytest.raises(r.Refusal):
        r.bind_inference_commit(typed(m.InferenceCommit), staged, typed(m.StagingLease), typed(m.StagingReceipt),
            **kwargs, generation_permit_used=True)
    with pytest.raises(r.Refusal):
        r.bind_inference_commit(typed(m.InferenceCommit), staged, typed(m.StagingLease), typed(m.StagingReceipt),
            **(kwargs | {'now_ms': NOW + 3000}), generation_permit_used=False)
    wrong = raw(m.InferenceCommit)
    wrong['payload_digest'] = E
    with pytest.raises(ValidationError):
        m.InferenceCommit.model_validate(wrong)
    wrong = raw(m.InferenceCommit)
    wrong['permit']['current_session']['session_epoch'] = 2
    with pytest.raises(ValidationError):
        m.InferenceCommit.model_validate(wrong)


def test_decoder_mismatch_and_missing_image_certificate_refused():
    image = raw(m.ImageVerification)
    with pytest.raises(ValidationError):
        m.ImageVerification.model_validate(image | {'verified_width': image['verified_width'] + 1})
    _, staged = r.assemble_staging([typed(m.InferenceTransportPart)], typed(m.StagingLease), **guard())
    receipt = raw(m.StagingReceipt)
    receipt['image_verifications'] = [raw(m.ImageVerification)]
    with pytest.raises(r.Refusal, match='staging-decoder-certificate-set'):
        r.validate_staging_receipt(m.StagingReceipt.model_validate(receipt), typed(m.StagingLease), staged, **guard())


def test_abort_tombstone_cleanup_cannot_revive_or_hide_remaining_bytes():
    r.validate_staging_cleanup(typed(m.StagingCleanupReceipt), typed(m.StagingAbort))
    with pytest.raises(ValidationError):
        m.StagingCleanupReceipt.model_validate(raw(m.StagingCleanupReceipt) | {'remaining_bytes': 1})
    with pytest.raises(r.Refusal):
        r.validate_staging_cleanup(m.StagingCleanupReceipt.model_validate(raw(m.StagingCleanupReceipt) | {'tombstone_generation': 2}),
            typed(m.StagingAbort))


def test_retention_during_cold_start_is_not_extension_of_old_session_authority():
    staged_value = raw(m.InferenceRequest)
    staged_value.update(domain='inference.staged', permit=None, deadline_ms=NOW + 300000)
    staged = m.InferenceRequest.model_validate(staged_value)
    body = r.staged_payload_bytes(staged)
    digest = hashlib.sha256(body).hexdigest()
    lease_value = raw(m.StagingLease)
    lease_value.update(payload_digest=digest, total_bytes=len(body), part_count=1, expires_at_ms=NOW + 300000)
    lease_value['permit']['payload_digest'] = digest
    lease = m.StagingLease.model_validate(lease_value)
    receipt_value = raw(m.StagingReceipt)
    receipt_value.update(payload_digest=digest, total_bytes=len(body), part_count=1, expires_at_ms=NOW + 300000)
    receipt = m.StagingReceipt.model_validate(receipt_value)
    later = NOW + 130000
    # The original 60-second SessionAuthority has expired; retained bytes grant nothing.
    with pytest.raises(r.Refusal):
        r.require_staging_lease(lease, **(guard() | {'now_ms': later}))
    r.require_staging_lease(lease, **(guard() | {'now_ms': later}), for_upload=False)
    commit_value = raw(m.InferenceCommit)
    commit_value['payload_digest'] = digest
    commit_value['permit'].update(payload_digest=digest, issued_at_ms=later, start_before_ms=later + 1000)
    commit_value['permit']['current_session'].update(issued_at_ms=later, expires_at_ms=later + 120000)
    commit_value['compute_receipt'].update(payload_digest=digest, ready_at_ms=later)
    commit = m.InferenceCommit.model_validate(commit_value)
    full = r.bind_inference_commit(commit, staged, lease, receipt,
        **(guard() | {'now_ms': later + 1}), generation_permit_used=False)
    assert full.permit.current_session.issued_at_ms == later
    with pytest.raises(r.Refusal):
        r.bind_inference_commit(commit, staged, lease, receipt,
            **(guard() | {'now_ms': later + 1, 'family_revoked': True}), generation_permit_used=False)
