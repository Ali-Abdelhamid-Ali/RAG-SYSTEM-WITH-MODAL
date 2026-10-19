from __future__ import annotations

from copy import deepcopy
import hashlib
import json

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaError
from pydantic import ValidationError

from contracts.assistant_v21 import models as m
from contracts.assistant_v21 import rules as r
from contracts.assistant_v21.goldens.build_vectors import vectors, negatives
from .fixtures import D, E, F, NOW, U, V, W, binding, bundle, deployment, image, limits, manifest, owner, session

VALID = vectors()
NEGATIVE = negatives()
VALUES = {record['schema']: record['value'] for record in VALID}


def value(cls):
    return deepcopy(next(record['value'] for record in VALID if m.SCHEMA_MODELS[record['schema']] is cls))


def typed(cls):
    return cls.model_validate(value(cls))


@pytest.mark.parametrize('record', VALID, ids=lambda record: record['schema'])
def test_all_model_golden_schema_and_typed_positive(record):
    cls = m.SCHEMA_MODELS[record['schema']]
    Draft202012Validator(cls.model_json_schema()).validate(record['value'])
    assert cls.model_validate(record['value']).model_dump(mode='json') == record['value']


@pytest.mark.parametrize('record', NEGATIVE, ids=lambda record: record['schema'])
def test_all_model_unknown_field_golden_is_schema_and_typed_negative(record):
    cls = m.SCHEMA_MODELS[record['schema']]
    with pytest.raises(SchemaError):
        Draft202012Validator(cls.model_json_schema()).validate(record['value'])
    with pytest.raises(ValidationError):
        cls.model_validate(record['value'])


def test_all_concrete_wire_models_have_vectors():
    concrete = {cls for cls in vars(m).values() if isinstance(cls, type) and issubclass(cls, m.Wire) and cls not in {m.Wire, m.Full}}
    assert set(m.SCHEMA_MODELS.values()) == concrete
    assert {record['schema'] for record in VALID} == set(m.SCHEMA_MODELS)
    assert {record['schema'] for record in NEGATIVE} == set(m.SCHEMA_MODELS)
    assert len(VALID) >= 76


def control_for(payload, direction='native-to-rag'):
    binding_value = m.payload_binding(payload)
    conversation_value = getattr(payload, 'conversation', None)
    own = m.payload_owner(payload)
    channel = binding_value.conversation.channel_id if binding_value is not None else conversation_value.channel_id if conversation_value is not None else own.parent_channel_id if own else None
    return m.FullControl.model_validate({**F, 'domain': 'control.full', 'direction': direction, 'site': owner()['site'],
        'purpose': m.PURPOSE_BY_DOMAIN[payload.domain], 'owner': own, 'channel_id': channel,
        'poll_nonce': 'synthetic-poll', 'events': [{'event_id': 'synthetic-event', 'idempotency_key': r.event_key(payload), 'payload': payload}]})


def test_question_transport_is_signed_native_envelope_not_browser_body():
    envelope = typed(m.NativeJobEnvelope)
    control = control_for(envelope)
    assert control.purpose == 'jobs'
    assert control.channel_id == envelope.authority.binding.conversation.channel_id
    assert r.parse_control(r.canonical_json(control.model_dump(mode='json'))) == control
    r.validate_native_envelope(envelope, typed(m.BrowserJobSubmit), session=typed(m.SessionAuthority),
        now_ms=NOW, current_epoch=1, family_revoked=False, authority_used=False)
    r.validate_manifest_turn(typed(m.PromptManifest), envelope)
    bad = value(m.NativeJobEnvelope)
    bad['question'] = 'different bytes'
    with pytest.raises(ValidationError):
        m.NativeJobEnvelope.model_validate(bad)
    with pytest.raises(ValidationError):
        m.ControlEvent.model_validate({'event_id': 'event', 'idempotency_key': D, 'payload': value(m.NativeTurnAuthority)})
    with pytest.raises(ValidationError):
        m.BrowserJobSubmit.model_validate(value(m.BrowserJobSubmit) | {'question': envelope.question})


def test_sdk_principal_real_claims_and_authoritative_bootstrap_mapping():
    request = typed(m.FullControl)
    principal = typed(m.SDKPrincipal)
    r.validate_control_principal(request, principal=principal, registered_owner=None, bootstrap_registration_permitted=True, now_ms=NOW)
    with pytest.raises(r.Refusal, match='owner-mapping-missing'):
        r.validate_control_principal(request, principal=principal, registered_owner=None)
    r.validate_control_principal(request, principal=principal, registered_owner=typed(m.Owner))
    foreign = m.Owner.model_validate(value(m.Owner) | {'assistant_id': W})
    with pytest.raises(r.Refusal, match='owner-mapping-mismatch'):
        r.validate_control_principal(request, principal=principal, registered_owner=foreign)
    for changed in ({'owner_pseudonym': 'foreign'}, {'channel_id': 'foreign'}, {'purpose': 'jobs'}, {'site': 'other.example'}):
        with pytest.raises(r.Refusal):
            r.validate_control_principal(request, principal=m.SDKPrincipal.model_validate(value(m.SDKPrincipal) | changed),
                registered_owner=typed(m.Owner), bootstrap_registration_permitted=True, now_ms=NOW)
    job = control_for(typed(m.NativeJobEnvelope))
    job_principal = m.SDKPrincipal.model_validate({'site': job.site, 'purpose': job.purpose,
        'owner_pseudonym': job.owner.owner_pseudonym, 'channel_id': job.channel_id})
    with pytest.raises(r.Refusal, match='owner-mapping-missing'):
        r.validate_control_principal(job, principal=job_principal, registered_owner=None, bootstrap_registration_permitted=True, now_ms=NOW)


def multimodal_prompt():
    raw = value(m.PromptManifest)
    source = image()
    raw['selection']['resources'].append(source)
    raw['intent'] = 'image-answer'
    raw['deployments']['roles'][0]['modalities'] = ['image', 'text']
    raw['dependencies'].append({'dependency_id': 'image', 'kind': 'image', 'digest': source['original_sha256'], 'version': 1,
        'resource': source, 'derived_from': [], 'span': value(m.ImageSpan)})
    return raw


def test_single_multimodal_medmo_deployment_image_answer_and_shared_alias_pins():
    prompt = m.PromptManifest.model_validate(multimodal_prompt())
    assert prompt.required_roles == ['text-generation']
    assert r.required_deployment_ids(prompt) == ['synthetic-text-generation']
    aliases = value(m.DeploymentManifest)
    entry = deepcopy(aliases['roles'][0])
    entry['role'] = 'summary'
    aliases['roles'].insert(0, entry)
    m.DeploymentManifest.model_validate(aliases)
    aliases['roles'][0]['model_digest'] = E
    with pytest.raises(ValidationError):
        m.DeploymentManifest.model_validate(aliases)
    unnecessary = multimodal_prompt()
    unnecessary['required_roles'] = ['text-generation', 'vision']
    unnecessary['deployments']['roles'].append(deployment('vision'))
    with pytest.raises(ValidationError):
        m.PromptManifest.model_validate(unnecessary)


def test_limits_version_image_boundaries_and_base64_body_budget():
    profile = typed(m.Limits)
    assert profile.pdf_max_bytes == 25 * 1024 * 1024 and profile.pdf_max_pages == 200
    assert profile.image_max_count == 4 and profile.image_max_bytes == 8 * 1024 * 1024
    assert profile.image_total_bytes == 16 * 1024 * 1024 and profile.image_max_pixels == 20_000_000
    worst_base64 = 4 * ((profile.image_total_bytes + 2) // 3) + 4 * profile.image_max_count
    assert worst_base64 + profile.prompt_max_bytes + profile.control_bytes + 65536 <= profile.inference_body_bytes
    for changed in ({'pdf_max_bytes': 100_000_000}, {'image_max_count': 8}, {'image_max_pixels': 40_000_000}, {'limits_id': 'unreviewed'}):
        with pytest.raises(ValidationError):
            m.Limits.model_validate(value(m.Limits) | changed)
    raw = image()
    raw.update(width=5000, height=4000, byte_length=8 * 1024 * 1024)
    m.QuestionImage.model_validate(raw)
    with pytest.raises(ValidationError):
        m.QuestionImage.model_validate(raw | {'width': 5001})
    with pytest.raises(ValidationError):
        m.QuestionImage.model_validate(raw | {'byte_length': 8 * 1024 * 1024 + 1})


def test_checkpoints_closed_allow_deny_expiry_and_no_paid_retry():
    request = typed(m.CheckpointRequest)
    decision = typed(m.CheckpointDecision)
    r.validate_checkpoint_decision(decision, request, now_ms=NOW, current_epoch=1, family_revoked=False)
    denial = value(m.CheckpointDecision) | {'outcome': 'deny', 'permit': None, 'code': 'not-authorized'}
    m.CheckpointDecision.model_validate(denial)
    for update in ({'permit': value(m.StagePermit)}, {'retry': {'mode': 'new-checkpoint', 'remaining_attempts': 1,
        'retry_after_ms': 0, 'automatic_paid_dispatch': False}}):
        with pytest.raises(ValidationError):
            m.CheckpointDecision.model_validate(denial | update)
    with pytest.raises(r.Refusal):
        r.validate_checkpoint_decision(decision, request, now_ms=NOW + 1000, current_epoch=1, family_revoked=False)
    allowed = m.RetryDirective.model_validate({'mode': 'retry-identical-transport', 'remaining_attempts': 1,
        'retry_after_ms': 1, 'automatic_paid_dispatch': False})
    kwargs = dict(stored_request_digest=D, incoming_request_digest=D, completed_attempts=1, now_ms=NOW,
        original_deadline_ms=NOW + 1000, paid_started=False, uncertain=False, fresh_checkpoint=False)
    r.validate_transport_retry(allowed, **kwargs)
    for update in ({'incoming_request_digest': E}, {'paid_started': True}, {'uncertain': True}, {'completed_attempts': 3},
                   {'original_deadline_ms': NOW + 1}):
        with pytest.raises(r.Refusal):
            r.validate_transport_retry(allowed, **(kwargs | update))


def test_checkpoint_direction_and_response_owner_echo_are_not_swappable():
    checkpoint = typed(m.CheckpointRequest)
    control_for(checkpoint, 'rag-to-native')
    with pytest.raises(ValidationError):
        control_for(checkpoint, 'native-to-rag')
    response = typed(m.FullResponse)
    request = typed(m.FullControl)
    r.validate_response(response, request, r.canonical_json(request.model_dump(mode='json')))
    wrong = value(m.FullResponse) | {'owner': value(m.Owner) | {'assistant_id': W}}
    with pytest.raises(r.Refusal):
        r.validate_response(m.FullResponse.model_validate(wrong), request, r.canonical_json(request.model_dump(mode='json')))


def history_prompt():
    prompt = value(m.PromptManifest)
    certificate = value(m.HistoryCertificate)
    item = certificate['items'][0]
    certificates = value(m.CertificateBundle)
    certificates['history'] = [certificate]
    prompt['dependencies'].append({'dependency_id': 'old-history', 'kind': 'history', 'digest': item['content_sha256'],
        'version': item['native_revision'], 'resource': None, 'span': None, 'derived_from': ['synthetic-chunk'],
        'origin_binding': item['original_manifest']['binding'], 'ancestor_manifest_digest': r.digest(item['original_manifest']),
        'provenance_ref': item['item_id']})
    prompt['certificate_bundle_digest'] = r.digest(certificates)
    return prompt, certificates


def test_history_version_certificates_and_complete_source_closure():
    prompt, certificates = history_prompt()
    typed_prompt = m.PromptManifest.model_validate(prompt)
    typed_certificates = m.CertificateBundle.model_validate(certificates)
    r.validate_manifest_certificates(typed_prompt, typed_certificates, now_ms=NOW, trusted_ancestry_nodes={r.wire_digest(n.manifest): n for n in typed_certificates.history[0].items[0].proof.nodes})
    r.validate_history_certificate(typed(m.HistoryCertificate), conversation=typed(m.Conversation),
        now_ms=NOW, transcript_version=1, forget_revision=1)
    for version in (2, 0):
        with pytest.raises(r.Refusal):
            r.validate_history_certificate(typed(m.HistoryCertificate), conversation=typed(m.Conversation),
                now_ms=NOW, transcript_version=version, forget_revision=1)
    missing = deepcopy(certificates)
    missing['history'][0]['items'][0]['source_closure'] = []
    with pytest.raises(ValidationError):
        m.CertificateBundle.model_validate(missing)
    foreign = deepcopy(certificates)
    foreign['history'][0]['conversation']['owner']['owner_pseudonym'] = 'foreign'
    with pytest.raises(ValidationError):
        m.CertificateBundle.model_validate(foreign)
    with pytest.raises(r.Refusal):
        r.validate_manifest_certificates(typed_prompt, typed_certificates, now_ms=NOW + 30000)


def test_summary_memory_receipts_ancestry_digest_and_forget():
    receipt = typed(m.DerivationReceipt)
    r.validate_derivation(receipt, owner=typed(m.Owner), forget_revision=1)
    with pytest.raises(r.Refusal):
        r.validate_derivation(receipt, owner=typed(m.Owner), forget_revision=2)
    with pytest.raises(ValidationError):
        r.validate_derivation(m.DerivationReceipt.model_validate(value(m.DerivationReceipt) | {'ancestry_digest': E}),
            owner=typed(m.Owner), forget_revision=1)
    memory = value(m.DerivationReceipt) | {'domain': 'memory.ready', 'conversation': None}
    m.DerivationReceipt.model_validate(memory)
    with pytest.raises(ValidationError):
        m.DerivationReceipt.model_validate(value(m.DerivationReceipt) | {'conversation': None})
    deletion = value(m.DeletionReceipt)
    assert m.DeletionReceipt.model_validate(deletion).original_retained is True
    with pytest.raises(ValidationError):
        m.DeletionReceipt.model_validate(deletion | {'remaining_derivatives': 1})


def test_refresh_rotation_reuse_and_logout_preserve_durable_data():
    request = typed(m.BrowserRefreshRequest)
    authority = m.BrowserAuthAuthority.model_validate(value(m.BrowserAuthAuthority) | {'domain': 'browser.renew'})
    kwargs = dict(session=typed(m.SessionAuthority), now_ms=NOW, original_family_expires_at_ms=NOW + 900000,
        stored_rotation=1, current_epoch=1, family_revoked=False, consumed=False, cookie_verified=True,
        state_digest=authority.state_digest, nonce_digest=authority.nonce_digest)
    r.validate_refresh(request, authority, **kwargs)
    for update in ({'consumed': True}, {'stored_rotation': 2}, {'current_epoch': 2}, {'cookie_verified': False},
                   {'original_family_expires_at_ms': NOW}):
        with pytest.raises(r.Refusal):
            r.validate_refresh(request, authority, **(kwargs | update))
    receipt = m.BrowserTokenReceipt.model_validate(value(m.BrowserTokenReceipt) | {'rotation_revision': 2})
    r.validate_refresh_receipt(receipt, family_id=V, previous_rotation=1, original_family_expires_at_ms=NOW + 900000, now_ms=NOW)
    with pytest.raises(r.Refusal):
        r.validate_refresh_receipt(receipt, family_id=V, previous_rotation=1, original_family_expires_at_ms=NOW + 800000, now_ms=NOW)
    for cls in (m.RefreshReuseReceipt, m.BrowserLogoutReceipt):
        assert typed(cls).preserve_durable_data is True
        with pytest.raises(ValidationError):
            cls.model_validate(value(cls) | {'preserve_durable_data': False})


def test_capabilities_fresh_windows_independent_but_immutable_claims_exact():
    original = typed(m.Capabilities)
    later = m.Capabilities.model_validate(value(m.Capabilities) | {'issued_at_ms': NOW + 1, 'expires_at_ms': NOW + 299999})
    kwargs = dict(expected_contract_digest=original.contract_set_digest, expected_deployment_digest=original.deployment_manifest_digest,
        expected_limits_digest=original.limits_digest, now_ms=NOW + 2)
    r.negotiate_full(original, later, **kwargs)
    with pytest.raises(r.Refusal):
        r.negotiate_full(original, later, **(kwargs | {'expected_limits_digest': E}))


def test_private_ack_reuse_and_native_file_parts_are_bound():
    r.validate_ownership_ack(typed(m.PrivateOwnershipAck), typed(m.PrivateStorageReceipt))
    r.validate_private_reuse(typed(m.PrivateReuseAuthority), typed(m.PrivateReady), ack=typed(m.PrivateOwnershipAck), storage_receipt=typed(m.PrivateStorageReceipt), now_ms=NOW,
        current_epoch=1, family_revoked=False)
    with pytest.raises(r.Refusal):
        r.validate_private_reuse(typed(m.PrivateReuseAuthority), typed(m.PrivateReady), ack=typed(m.PrivateOwnershipAck), storage_receipt=typed(m.PrivateStorageReceipt), now_ms=NOW,
            current_epoch=2, family_revoked=False)
    for cls in (m.NativeImagePart, m.AcademicFilePart):
        assert r.validate_native_file_part(typed(cls))
        with pytest.raises(r.Refusal):
            r.validate_native_file_part(cls.model_validate(value(cls) | {'part_sha256': E}))


def test_trace_drop_and_retraction_cannot_claim_unconfirmed_remote_delete():
    assert typed(m.TraceReceipt).state == 'dropped-before-export'
    r.validate_trace_retraction(typed(m.TraceRetractionReceipt), typed(m.TraceRetraction))
    with pytest.raises(ValidationError):
        m.TraceReceipt.model_validate(value(m.TraceReceipt) | {'delivery_confirmed': True})
    with pytest.raises(ValidationError):
        m.TraceRetractionReceipt.model_validate(value(m.TraceRetractionReceipt) | {'deleted_count': 0, 'remaining_count': 1})
    mismatch = value(m.TraceRetractionReceipt) | {'forget_revision': 3}
    with pytest.raises(r.Refusal):
        r.validate_trace_retraction(m.TraceRetractionReceipt.model_validate(mismatch), typed(m.TraceRetraction))


def test_compute_readiness_reports_only_required_physical_deployment():
    r.validate_compute_receipt(typed(m.ComputeReceipt), typed(m.ComputeStartRequest), typed(m.PromptManifest))
    with pytest.raises(r.Refusal):
        r.validate_compute_receipt(m.ComputeReceipt.model_validate(value(m.ComputeReceipt) | {'loaded_deployment_ids': ['unrequested']}),
            typed(m.ComputeStartRequest), typed(m.PromptManifest))


def test_feedback_submit_ids_bind_native_gate_and_actual_answer_trace():
    feedback = typed(m.Feedback)
    r.validate_feedback_submit(typed(m.BrowserFeedbackSubmit), feedback, result=typed(m.EncryptedResult),
        expected_answer_digest=feedback.answer_digest, expected_trace_id=feedback.trace_id, now_ms=NOW,
        current_epoch=1, family_revoked=False, authority_used=False)
    with pytest.raises(r.Refusal):
        r.validate_feedback_submit(typed(m.BrowserFeedbackSubmit), feedback, result=typed(m.EncryptedResult),
            expected_answer_digest=E, expected_trace_id=feedback.trace_id, now_ms=NOW,
            current_epoch=1, family_revoked=False, authority_used=False)
