"""Synthetic deterministic golden constructors, executed only by reviewed tests/generator.

Every concrete registered model has a positive wire vector and an unknown-field
negative. Semantic mutations are separate from structural schema negatives.
No real users, secrets, files, requests, deployments or cryptographic claims.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import hashlib

from contracts.assistant_v21 import models as m
from contracts.assistant_v21 import rules as r
from contracts.assistant_v21.goldens import fixtures as f
from contracts.assistant_v21.goldens.academic_extension_vectors import vectors as academic_extension_vectors
from contracts.assistant_v21.goldens.resource_lifecycle_extension_vectors import vectors as resource_lifecycle_extension_vectors


def vectors():
    values = {}
    def put(cls, value):
        values[cls] = value
        return value
    F, D, E, U, V, W, NOW = f.F, f.D, f.E, f.U, f.V, f.W, f.NOW
    sha = lambda data: hashlib.sha256(data).hexdigest()
    owner, conversation, binding = f.owner(), f.conversation(), f.binding()
    session, resource, image, span = f.session(), f.academic(), f.image(), f.span()
    prompt = f.manifest()
    question = 'synthetic question'
    prompt['dependencies'][0]['digest'] = sha(question.encode())
    prompt['assembled_prompt_digest'] = sha(b'synthetic prompt')
    model = lambda cls, raw: cls.model_validate(raw)
    md = lambda cls, raw: r.wire_digest(model(cls, raw))
    turn = f.turn()
    turn.update(question_sha256=sha(question.encode()), question_byte_length=len(question.encode()))
    retry = {'mode': 'never', 'remaining_attempts': 0, 'retry_after_ms': 0, 'automatic_paid_dispatch': False}
    staged = {**F, 'domain': 'inference.staged', 'certificates': f.bundle(), 'manifest': prompt,
        'dependency_hash': md(m.PromptManifest, prompt), 'permit': None, 'prompt': 'synthetic prompt',
        'images': [], 'deadline_ms': NOW + 30000}
    staged_raw = r.canonical_json(model(m.InferenceRequest, staged).model_dump(mode='json'))
    payload_digest = sha(staged_raw)
    staging_receipt = {**f.staging_receipt(payload_digest), 'total_bytes': len(staged_raw),
        'part_count': (len(staged_raw) + 65535) // 65536, 'validated_at_ms': NOW, 'expires_at_ms': NOW + 30000}
    permit = {**F, 'payload_digest': payload_digest, 'domain': 'stage.permit', 'permit_id': 'synthetic-permit', 'checkpoint_id': 'synthetic-checkpoint',
        'binding': binding, 'current_session': session, 'stage': 'generation', 'dependency_hash': md(m.PromptManifest, prompt),
        'deployment_manifest_digest': md(m.DeploymentManifest, prompt['deployments']), 'required_roles': ['text-generation'],
        'issued_at_ms': NOW, 'start_before_ms': NOW + 1000, 'consumer': 'gateway', 'single_use': True}
    private = f.private()
    private.update(original_sha256=sha(b'synthetic'), byte_length=9, page_count=1)
    upload = {**F, 'domain': 'private.upload', 'owner': owner, 'session': session, 'upload_id': U, 'resource_id': U,
        'resource_version': 1, 'authority_id': 'synthetic-upload', 'media_type': 'application/pdf',
        'expected_sha256': private['original_sha256'], 'expected_bytes': 9, 'max_parts': 1, 'part_bytes': 1_048_576,
        'issued_at_ms': NOW, 'expires_at_ms': NOW + 10000, 'original_authority': 'own-rag-encrypted-original'}
    storage = {**F, 'domain': 'private.storage-receipt', 'owner': owner, 'upload_id': U, 'resource_id': U,
        'resource_version': 1, 'storage_receipt_id': private['storage_receipt_id'], 'original_sha256': private['original_sha256'],
        'byte_length': 9, 'page_count': 1, 'media_type': 'application/pdf', 'encrypted_at_rest': True,
        'file_validation': 'server-verified-pdf', 'ready_for_reuse': False}
    ready = {**F, 'domain': 'private.ready', 'resource': private, 'parser_digest': D, 'chunker_digest': D,
        'embedding_digest': D, 'tokenizer_digest': D, 'schema_version': 1, 'artifact_fingerprint': D,
        'derivative_generation': 1, 'indexed_chunk_count': 1}
    ready['artifact_fingerprint'] = r.private_fingerprint(model(m.PrivateReady, ready))
    code, verifier, state = 'c' * 43, 'v' * 43, 's' * 43
    auth = {**F, 'domain': 'browser.bootstrap', 'owner': owner, 'session_epoch': 1, 'transaction_id': U,
        'family_id': V, 'code_digest': sha(code.encode()),
        'pkce_challenge': base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode(),
        'nonce_digest': D, 'state_digest': sha(state.encode()), 'audience': 'assistant-api', 'origin_site': owner['site'],
        'issued_at_ms': NOW, 'expires_at_ms': NOW + 60000, 'single_use': True}
    exchange = {**F, 'domain': 'browser.auth-exchange', 'transaction_id': U, 'code': code, 'verifier': verifier, 'state': state}
    taxonomy = {'document_title': 'Synthetic PDF', 'file_display_name': 'Synthetic.pdf', 'course_title': 'Course',
                'chapter_title': 'Chapter', 'lesson_title': 'Lesson'}
    citation = {'citation_id': 'synthetic-citation', 'dependency_id': 'synthetic-chunk', 'resource': resource,
                'span': span, 'taxonomy': taxonomy, 'native_authority_id': 'synthetic-citation-authority'}
    old_prompt = deepcopy(prompt)
    old_prompt['binding'].update(job_id=V, source_id='synthetic-old-question')
    old_bundle = {**f.bundle(), 'binding': old_prompt['binding']}
    old_prompt['certificate_bundle_digest'] = md(m.CertificateBundle, old_bundle)
    history_item = {'item_id': 'synthetic-history', 'native_message_id': 'synthetic-old-question', 'native_revision': 1,
        'kind': 'question', 'original_manifest': old_prompt, 'source_bindings': [old_prompt['binding']],
        'source_closure': old_prompt['selection']['resources'], 'ancestry_complete': True,
        'result_id': None, 'result_version': None, 'content_sha256': sha(question.encode()), 'created_at_ms': NOW - 1}
    reference = {'item_id': history_item['item_id'], 'manifest_digest': md(m.PromptManifest, old_prompt),
        'native_message_id': history_item['native_message_id'], 'native_revision': 1, 'kind': 'question',
        'result_id': None, 'result_version': None, 'content_sha256': history_item['content_sha256'], 'created_at_ms': NOW - 1}
    ancestor_node = {'manifest': old_prompt, 'items': [reference], 'derivations': []}
    ancestry_proof = {'root_manifest_digest': reference['manifest_digest'], 'nodes': [ancestor_node]}
    history_item['proof'] = ancestry_proof
    history = {**F, 'domain': 'history.certificate', 'conversation': conversation, 'certificate_id': 'synthetic-history-certificate',
        'transcript_version': 1, 'items': [history_item], 'next_cursor_id': None, 'forget_revision': 1,
        'issued_at_ms': NOW, 'expires_at_ms': NOW + 30000}
    derivation = {**F, 'domain': 'summary.ready', 'owner': owner, 'conversation': conversation,
        'receipt_id': 'synthetic-summary', 'generation': 1, 'result_id': 'synthetic-summary-result', 'result_version': 1,
        'content_sha256': sha(b'synthetic summary'), 'ancestors': [history_item],
        'ancestry_digest': m.derivation_ancestry_digest([model(m.HistoryItem, history_item)]),
        'forget_revision': 1, 'encrypted_at_rest': True, 'created_at_ms': NOW}
    trace_permit = deepcopy(permit)
    trace_permit.update(stage='trace-export', consumer='trace-worker', required_roles=[], payload_digest=None)
    feedback_permit = deepcopy(permit)
    feedback_permit.update(stage='feedback', consumer='bridge', required_roles=[], payload_digest=None)
    trace = {**F, 'domain': 'trace.export', 'binding': binding, 'trace_id': V, 'dependency_hash': permit['dependency_hash'],
        'consent_version': 1, 'forget_revision': 1, 'mode': 'full-text-owner-authorized',
        'export_gate': trace_permit, 'queue_policy': 'async-bounded-drop-with-accounting'}
    cipher = b'synthetic-ciphertext-with-tag'
    result = {**F, 'domain': 'result.encrypted', 'artifact_kind': 'answer', 'result_id': 'synthetic-result', 'result_version': 1,
        'binding': binding, 'manifest': prompt, 'dependency_hash': permit['dependency_hash'], 'algorithm': 'AES-256-GCM',
        'key_id': 'synthetic-key-id', 'nonce_b64': 'AAAAAAAAAAAAAAAA', 'ciphertext_b64': base64.b64encode(cipher).decode(),
        'ciphertext_digest': sha(cipher), 'aad_digest': D, 'created_at_ms': NOW, 'expires_at_ms': NOW + 1000}
    result['aad_digest'] = sha(r.result_aad(model(m.EncryptedResult, result)))
    checkpoint = {**F, 'payload_digest': payload_digest, 'domain': 'checkpoint.request', 'checkpoint_id': 'synthetic-checkpoint', 'manifest': prompt,
        'current_session': session, 'stage': 'generation', 'required_roles': ['text-generation'], 'consumer': 'gateway',
        'requested_at_ms': NOW, 'deadline_ms': NOW + 1000, 'transport_attempt': 1}
    decision = {**F, 'payload_digest': payload_digest, 'domain': 'checkpoint.decision', 'checkpoint_id': checkpoint['checkpoint_id'], 'binding': binding,
        'stage': 'generation', 'dependency_hash': permit['dependency_hash'], 'deployment_manifest_digest': permit['deployment_manifest_digest'],
        'outcome': 'allow', 'permit': permit, 'code': None, 'retry': retry, 'decided_at_ms': NOW}
    compute_permit = deepcopy(permit)
    compute_permit.update(stage='compute-start', compute_mode='allocate', permit_id='synthetic-compute-permit')
    compute = {**F, 'payload_digest': payload_digest, 'staging_receipt': staging_receipt, 'domain': 'compute.start', 'binding': binding, 'dependency_hash': permit['dependency_hash'],
        'deployments': prompt['deployments'], 'permit': compute_permit, 'deadline_ms': NOW + 30000}
    event = {'event_id': 'synthetic-event', 'idempotency_key': r.event_key(model(m.BrowserAuthAuthority, auth)), 'payload': auth}
    control = {**F, 'domain': 'control.full', 'direction': 'native-to-rag', 'site': owner['site'], 'purpose': 'chat-metadata',
        'owner': owner, 'channel_id': owner['parent_channel_id'], 'poll_nonce': 'synthetic-poll', 'events': [event]}
    ack = {'event_id': event['event_id'], 'idempotency_key': event['idempotency_key'], 'outcome': 'accepted',
           'refusal_code': None, 'retry': retry}

    put(m.Limits, f.limits()); put(m.Owner, owner); put(m.SessionAuthority, session); put(m.Conversation, conversation)
    put(m.Binding, binding); put(m.AcademicResource, resource); put(m.PrivateResource, private); put(m.QuestionImage, image)
    put(m.Selection, f.selection()); put(m.TextSpan, span)
    put(m.ImageSpan, {'kind': 'image-span', 'image_sha256': image['original_sha256'], 'processor_digest': D,
                     'x0': 0, 'y0': 0, 'x1': 1000000, 'y1': 1000000})
    put(m.Taxonomy, taxonomy); put(m.SourceCitation, citation); put(m.Dependency, prompt['dependencies'][1])
    put(m.ModelDeployment, f.deployment()); put(m.DeploymentManifest, prompt['deployments']); put(m.PromptManifest, prompt)
    put(m.NativeTurnAuthority, turn); put(m.BrowserJobSubmit, f.submit())
    put(m.BrowserAuthStart, {**F, 'domain': 'browser.auth-start', 'pkce_challenge': auth['pkce_challenge'], 'pkce_method': 'S256', 'state_digest': auth['state_digest']})
    put(m.BrowserAuthAuthority, auth); put(m.BrowserAuthExchange, exchange)
    put(m.BrowserTokenReceipt, {**F, 'domain': 'browser.token-receipt', 'family_id': V, 'rotation_revision': 1,
        'issued_at_ms': NOW, 'access_expires_at_ms': NOW + 120000, 'family_expires_at_ms': NOW + 900000,
        'access_token': 'a' * 43, 'access_expires_in_seconds': 120, 'refresh_absolute_lifetime_seconds': 900,
        'csrf_token': 's' * 43, 'refresh_transport': 'HttpOnly-Secure-SameSiteStrict-__Host-cookie-Path-/'})
    put(m.SessionRevoke, {**F, 'domain': 'session.revoke', 'owner': owner, 'session_epoch': 1, 'family_id': V,
        'revocation_id': 'synthetic-revoke', 'revoked_at_ms': NOW, 'reason': 'logout', 'preserve_durable_data': True})
    put(m.ViewAuthority, {**F, 'domain': 'history.view', 'current_session': f.session(2), 'original_binding': binding,
        'original_job_binding_digest': md(m.Binding, binding), 'result_id': 'synthetic-result', 'result_version': 1,
        'dependency_hash': permit['dependency_hash'], 'authority_id': 'synthetic-view', 'issued_at_ms': NOW, 'expires_at_ms': NOW + 1000})
    put(m.StagePermit, permit); put(m.PrivateUploadIntent, upload); put(m.PrivateStorageReceipt, storage); put(m.PrivateReady, ready)
    put(m.ResourceTombstone, {**F, 'domain': 'resource.delete', 'owner': owner, 'resource_id': U, 'resource_version': 1,
        'generation': 1, 'revocation_id': 'synthetic-file-delete', 'forget_revision': 2, 'effective_at_ms': NOW,
        'scope': 'resource-and-descendants'})
    put(m.ConversationMetadata, {**F, 'domain': 'conversation.register', 'conversation': conversation, 'authority_id': 'synthetic-conversation',
        'request_id': U, 'title': 'Synthetic conversation', 'revision': 1})
    put(m.HistoryRead, {**F, 'domain': 'history.read', 'conversation': conversation, 'current_session': session,
        'authority_id': 'synthetic-history-read', 'cursor_id': None, 'limit': 50})
    put(m.Feedback, {**F, 'gate': feedback_permit, 'authority_id': 'synthetic-feedback-authority', 'domain': 'feedback.record', 'binding': binding, 'current_session': session, 'feedback_id': U,
        'feedback_revision': 1, 'result_id': 'synthetic-result', 'result_version': 1, 'answer_digest': D, 'rating': 'helpful',
        'trace_id': V, 'occurred_at_ms': NOW, 'export_answer_again': False})
    put(m.TraceIntent, trace)
    put(m.Capabilities, {**F, 'domain': 'capabilities.advertise', 'bridge_release': D, 'consumer_release': E,
        'contract_set_digest': D, 'deployment_manifest_digest': permit['deployment_manifest_digest'], 'limits_digest': md(m.Limits, f.limits()),
        'required_features': 'browser-private-images-history-memory-citations-feedback-tracing-personal-thread',
        'sdk_version': '0.2.1', 'negotiation': 'exact-full-r1-or-deny', 'issued_at_ms': NOW, 'expires_at_ms': NOW + 300000})
    put(m.EncryptedResult, result)
    put(m.FileReadAuthority, {**F, 'domain': 'private.file-read', 'current_session': session, 'resource': private,
        'authority_id': 'synthetic-file-read', 'issued_at_ms': NOW, 'expires_at_ms': NOW + 1000, 'download_intent': 'original-pdf'})
    put(m.PrivateFilePart, {**F, 'domain': 'private.file-part', 'upload_id': U, 'resource_id': U, 'resource_version': 1,
        'authority_id': upload['authority_id'], 'part_index': 0, 'part_count': 1, 'offset': 0, 'byte_length': 9,
        'part_sha256': sha(b'synthetic'), 'data_b64': base64.b64encode(b'synthetic').decode()})
    put(m.NativeJobEnvelope, {**F, 'domain': 'native.turn', 'authority': turn, 'question': question, 'deadline_ms': NOW + 30000})
    put(m.InferenceImage, {'resource': image, 'data_b64': base64.b64encode(b'synthetic-image').decode()})
    put(m.CertificateBundle, f.bundle())
    put(m.InferenceRequest, {**F, 'domain': 'inference.full', 'certificates': f.bundle(), 'manifest': prompt,
        'dependency_hash': permit['dependency_hash'], 'permit': permit, 'prompt': 'synthetic prompt', 'images': [], 'deadline_ms': NOW + 30000})
    put(m.ComputeStartRequest, compute)
    put(m.AnswerPayload, {**F, 'domain': 'answer.payload', 'binding': binding, 'result_id': 'synthetic-result', 'result_version': 1,
        'dependency_hash': permit['dependency_hash'], 'answer': 'synthetic answer', 'citations': [], 'answer_sha256': sha(b'synthetic answer')})
    put(m.SourceRevocation, {**F, 'domain': 'source.revoke', 'binding': binding, 'revocation_id': 'synthetic-source-revoke',
        'source_revision': 2, 'selection_version': 1, 'forget_revision': 2, 'effective_at_ms': NOW, 'invalidation': 'source-and-descendants'})
    put(m.SDKPrincipal, {'site': owner['site'], 'purpose': 'chat-metadata', 'owner_pseudonym': owner['owner_pseudonym'], 'channel_id': owner['parent_channel_id']})
    put(m.RetryDirective, retry); put(m.CheckpointRequest, checkpoint); put(m.CheckpointDecision, decision)
    put(m.JobStatus, {**F, 'domain': 'job.status', 'binding': binding, 'revision': 1, 'state': 'queued', 'result_id': None,
        'result_version': None, 'code': None, 'retry': retry, 'updated_at_ms': NOW})
    put(m.DeadLetterReceipt, {**F, 'domain': 'transport.dead-letter', 'binding': binding, 'event_id': 'synthetic-event',
        'request_digest': D, 'attempts': 3, 'state': 'exhausted-failed-closed', 'code': 'unavailable',
        'automatic_paid_dispatch': False, 'created_at_ms': NOW})
    put(m.AncestorReference, reference); put(m.AncestorNode, ancestor_node); put(m.AncestryProof, ancestry_proof)
    put(m.AncestryDerivationLink, {'receipt_id': derivation['receipt_id'], 'kind': 'summary',
        'content_sha256': derivation['content_sha256'], 'generation': 1, 'forget_revision': 1,
        'parents': [reference], 'ancestry_digest': derivation['ancestry_digest']})
    put(m.LessonSpan, {'kind': 'lesson-span', 'unit': 'unicode-codepoint', 'text_start': 0, 'text_end': 5,
        'section_id': None, 'canonical_text_sha256': D, 'canonicalizer_digest': D})
    put(m.HistoryItem, history_item); put(m.HistoryCertificate, history); put(m.DerivationReceipt, derivation)
    put(m.DeletionReceipt, {**F, 'domain': 'derivative.deletion', 'owner': owner, 'revocation_id': 'synthetic-forget', 'generation': 1,
        'forget_revision': 2, 'affected_ids': ['synthetic-summary'], 'state': 'complete', 'remaining_derivatives': 0,
        'scope': 'derivatives-only', 'original_retained': True, 'observed_at_ms': NOW})
    put(m.AuthStartReceipt, {**F, 'domain': 'browser.auth-start-receipt', 'transaction_id': U, 'nonce': 'n' * 43,
        'issued_at_ms': NOW, 'expires_at_ms': NOW + 300000, 'transaction_transport': 'HttpOnly-Secure-SameSiteStrict-__Host-cookie-Path-/'})
    put(m.BrowserRefreshRequest, {**F, 'domain': 'browser.refresh', 'family_id': V, 'rotation_revision': 1,
        'request_id': U, 'exchange': exchange, 'refresh_transport': 'HttpOnly-cookie-not-JSON'})
    put(m.RefreshReuseReceipt, {**F, 'domain': 'browser.refresh-reuse', 'family_id': V, 'consumed_rotation': 1,
        'revocation_id': 'synthetic-reuse', 'family_revoked': True, 'rebootstrap_required': True, 'preserve_durable_data': True})
    put(m.BrowserLogoutRequest, {**F, 'domain': 'browser.logout', 'family_id': V, 'request_id': U, 'csrf_transport': 'family-bound-header'})
    put(m.BrowserLogoutReceipt, {**F, 'domain': 'browser.logout-receipt', 'family_id': V, 'request_id': U,
        'revocation_id': 'synthetic-logout', 'clear_refresh_cookie': True, 'pending_starts_revoked': True, 'preserve_durable_data': True})
    put(m.RefusalResponse, {**F, 'domain': 'protocol.refusal', 'request_id': 'synthetic-request', 'code': 'not-authorized',
        'retry': retry, 'content_returned': False})
    put(m.TraceReceipt, {**F, 'domain': 'trace.receipt', 'binding': binding, 'trace_id': V, 'export_event_id': 'synthetic-trace-event',
        'dependency_hash': permit['dependency_hash'], 'consent_version': 1, 'forget_revision': 1, 'state': 'dropped-before-export',
        'reason': 'queue-full', 'delivery_confirmed': False, 'observed_at_ms': NOW})
    retract = put(m.TraceRetraction, {**F, 'domain': 'trace.retract', 'binding': binding, 'request_id': 'synthetic-retract',
        'trace_ids': [V], 'forget_revision': 2, 'reason': 'forget', 'effective_at_ms': NOW})
    put(m.TraceRetractionReceipt, {**F, 'domain': 'trace.retraction-receipt', 'binding': binding, 'request_id': retract['request_id'],
        'trace_ids': [V], 'forget_revision': 2, 'state': 'provider-confirmed', 'deleted_count': 1, 'remaining_count': 0, 'observed_at_ms': NOW})
    put(m.NativeImagePart, {**F, 'domain': 'native.image-part', 'binding': binding, 'resource': image, 'transfer_id': 'synthetic-image-transfer',
        'part_index': 0, 'part_count': 1, 'offset': 0, 'byte_length': image['byte_length'], 'part_sha256': image['original_sha256'],
        'data_b64': base64.b64encode(b'synthetic-image').decode()})
    put(m.PrivateOwnershipAck, {**F, 'domain': 'private.ownership-ack', 'owner': owner, 'upload_id': U, 'resource_id': U,
        'resource_version': 1, 'storage_receipt_id': storage['storage_receipt_id'], 'storage_receipt_digest': md(m.PrivateStorageReceipt, storage),
        'native_ownership_ack_id': private['native_ownership_ack_id'], 'accepted': True, 'code': None})
    put(m.PrivateReuseAuthority, {**F, 'domain': 'private.reuse', 'current_session': session, 'resource': private,
        'artifact_fingerprint': ready['artifact_fingerprint'], 'derivative_generation': 1, 'authority_id': 'synthetic-reuse',
        'issued_at_ms': NOW, 'expires_at_ms': NOW + 1000, 'ingest_again': False, 'embed_again': False})
    put(m.AcademicCatalog, {**F, 'domain': 'academic.catalog', 'site': owner['site'], 'resource': resource, 'taxonomy': taxonomy,
        'catalog_event_id': 'synthetic-catalog', 'original_authority': 'native-lms-private-file', 'content_grant': False})
    put(m.AcademicTombstone, {**F, 'domain': 'academic.tombstone', 'site': owner['site'], 'resource': resource,
        'tombstone_id': 'synthetic-tombstone', 'generation': 1, 'reason': 'placement-changed', 'effect': 'deny-and-withdraw-before-restage'})
    academic_bytes = b'a' * resource['byte_length']
    put(m.AcademicFilePart, {**F, 'domain': 'academic.file-part', 'site': owner['site'], 'resource': resource,
        'transfer_id': 'synthetic-academic-transfer', 'part_index': 0, 'part_count': 1, 'offset': 0,
        'byte_length': len(academic_bytes), 'part_sha256': sha(academic_bytes), 'data_b64': base64.b64encode(academic_bytes).decode()})
    put(m.ComputeReceipt, {**F, 'payload_digest': payload_digest, 'domain': 'compute.ready', 'binding': binding, 'compute_permit_id': compute_permit['permit_id'],
        'dependency_hash': permit['dependency_hash'], 'deployment_manifest_digest': permit['deployment_manifest_digest'],
        'loaded_deployment_ids': ['synthetic-text-generation'], 'ready_at_ms': NOW, 'generation_started': False})
    put(m.ControlEvent, event); put(m.FullControl, control); put(m.EventAck, ack)
    put(m.FullResponse, {**F, 'domain': 'control.response', 'direction': 'rag-to-native', 'site': owner['site'],
        'purpose': 'chat-metadata', 'owner': owner, 'channel_id': owner['parent_channel_id'], 'poll_nonce': control['poll_nonce'],
        'request_digest': sha(r.canonical_json(control)), 'acks': [ack], 'events': []})
    put(m.IdentityRetirement, {**F, 'domain': 'identity.retire', 'owner': owner, 'retirement_id': 'synthetic-retirement',
        'next_ownership_version': 2, 'forget_revision': 2, 'effective_at_ms': NOW,
        'scope': 'assistant-and-descendants', 'irreversible': True})
    put(m.BrowserHistoryQuery, {**F, 'domain': 'browser.history-query', 'conversation_id': V, 'cursor_id': None,
        'limit': 50, 'authority_id': 'synthetic-history-view'})
    put(m.BrowserFeedbackSubmit, {**F, 'domain': 'browser.feedback-submit', 'authority_id': 'synthetic-feedback-authority',
        'conversation_id': V, 'job_id': W, 'result_id': 'synthetic-result', 'result_version': 1,
        'feedback_revision': 1, 'rating': 'helpful', 'request_id': U})
    staging_permit = deepcopy(permit)
    staging_permit.update(stage='inference-stage', required_roles=[], permit_id='synthetic-staging-permit')
    lease = {**F, 'domain': 'inference.staging-lease', 'lease_id': staging_receipt['lease_id'],
        'transfer_id': staging_receipt['transfer_id'], 'binding': binding, 'current_session': session,
        'dependency_hash': permit['dependency_hash'], 'payload_digest': payload_digest, 'total_bytes': len(staged_raw),
        'part_count': staging_receipt['part_count'], 'fencing_token': 1, 'issued_at_ms': NOW,
        'upload_before_ms': NOW + 10000, 'expires_at_ms': NOW + 30000, 'permit': staging_permit,
        'no_gpu_before_validation': True}
    put(m.GatewayPrincipal, {'site': owner['site'], 'purpose': 'gateway', 'owner_pseudonym': owner['owner_pseudonym'],
        'channel_id': conversation['channel_id']})
    put(m.StagingLease, lease)
    chunk = staged_raw[:65536]
    put(m.InferenceTransportPart, {**F, 'domain': 'inference.transport-part', 'lease_id': lease['lease_id'],
        'transfer_id': lease['transfer_id'], 'fencing_token': 1, 'binding_digest': md(m.Binding, binding),
        'session_epoch': 1, 'payload_digest': payload_digest, 'total_bytes': len(staged_raw), 'part_index': 0,
        'part_count': lease['part_count'], 'offset': 0, 'byte_length': len(chunk), 'part_sha256': sha(chunk),
        'data_b64': base64.b64encode(chunk).decode()})
    put(m.ImageVerification, {'resource': image, 'decoder_digest': D, 'decoded_sha256': image['original_sha256'],
        'verified_width': image['width'], 'verified_height': image['height'], 'verified_media_type': image['media_type'],
        'verified_frames': 1})
    put(m.StagingReceipt, staging_receipt)
    fresh_generation = deepcopy(permit)
    fresh_generation.update(permit_id='synthetic-new-generation', issued_at_ms=NOW + 2000, start_before_ms=NOW + 3000)
    put(m.InferenceCommit, {**F, 'domain': 'inference.commit', 'lease_id': lease['lease_id'], 'transfer_id': lease['transfer_id'],
        'fencing_token': 1, 'binding_digest': md(m.Binding, binding), 'payload_digest': payload_digest,
        'permit': fresh_generation, 'compute_receipt': values[m.ComputeReceipt]})
    abort = {**F, 'domain': 'inference.staging-abort', 'lease_id': lease['lease_id'], 'transfer_id': lease['transfer_id'],
        'binding_digest': md(m.Binding, binding), 'fencing_token': 1, 'tombstone_generation': 1, 'reason': 'revoked',
        'irreversible_for_lease': True, 'effective_at_ms': NOW}
    put(m.StagingAbort, abort)
    put(m.StagingCleanupReceipt, {**F, 'domain': 'inference.staging-cleanup', 'lease_id': lease['lease_id'],
        'transfer_id': lease['transfer_id'], 'fencing_token': 1, 'tombstone_generation': 1,
        'remaining_bytes': 0, 'state': 'complete', 'observed_at_ms': NOW})
    checkpoint.update(certificates=f.bundle(), staging_receipt=staging_receipt, compute_receipt=values[m.ComputeReceipt])
    ready_proof = {**F, 'domain': 'compute.owned-ready-proof', 'proof_id': 'synthetic-owned-ready',
        'binding': binding, 'family_id': V, 'session_epoch': 1, 'original_lease_id': lease['lease_id'],
        'original_payload_digest': payload_digest, 'allocated_compute_permit_id': compute_permit['permit_id'],
        'deployment_manifest_digest': permit['deployment_manifest_digest'], 'physical_deployment_ids': ['synthetic-text-generation'],
        'allocation_handle_digest': D, 'state': 'ready-owned-before-generation', 'issued_at_ms': NOW,
        'expires_at_ms': NOW + 1000, 'origin': 'trusted-gateway-owned-allocation-registry'}
    expired_abort = {**abort, 'reason': 'expired'}
    restage = {**F, 'domain': 'inference.cpu-restage', 'restage_id': 'synthetic-restage', 'binding': binding,
        'old_lease_id': lease['lease_id'], 'old_payload_digest': payload_digest, 'new_lease_id': 'synthetic-new-lease',
        'new_payload_digest': E, 'original_deadline_ms': NOW + 30000, 'restage_index': 1,
        'old_abort': expired_abort, 'ready_proof': ready_proof}
    rebind_compute = deepcopy(compute)
    rebind_compute.update(compute_mode='reuse-ready', payload_digest=E)
    rebind_compute['staging_receipt'].update(lease_id=restage['new_lease_id'], payload_digest=E)
    rebind_compute['permit'].update(compute_mode='reuse-ready', payload_digest=E, permit_id='synthetic-rebind-compute')
    rebind = {**F, 'domain': 'compute.readiness-rebind', 'restage': restage,
        'compute_request': rebind_compute, 'operation': 'cpu-readiness-rebind-only'}
    rebound_receipt = deepcopy(values[m.ComputeReceipt])
    rebound_receipt.update(payload_digest=E, compute_permit_id='synthetic-rebind-compute')
    put(m.ReadyAllocationProof, ready_proof); put(m.CpuRestageRequest, restage)
    put(m.ReadinessRebindRequest, rebind)
    put(m.ReadinessRebindReceipt, {**F, 'domain': 'compute.ready-rebound', 'restage_id': restage['restage_id'],
        'old_ready_proof_id': ready_proof['proof_id'], 'new_lease_id': restage['new_lease_id'],
        'allocation_handle_digest': D, 'compute_receipt': rebound_receipt, 'operation': 'cpu-readiness-rebind-only',
        'fresh_generation_required': True})
    values.update(academic_extension_vectors())
    values.update(resource_lifecycle_extension_vectors())
    missing = set(m.SCHEMA_MODELS.values()) - set(values)
    if missing:
        raise ValueError('golden_constructor_missing')
    return [{'schema': name, 'value': model(cls, deepcopy(values[cls])).model_dump(mode='json')}
            for name, cls in sorted(m.SCHEMA_MODELS.items())]


def negatives():
    return [{'schema': record['schema'], 'case': 'unknown-field',
             'value': {**record['value'], 'unexpected_wire_field': 'synthetic'}} for record in vectors()]
