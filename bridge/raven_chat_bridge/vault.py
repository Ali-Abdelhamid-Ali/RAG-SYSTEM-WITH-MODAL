"""Encrypted local Answer Vault and explicit fresh-authorized session viewer."""
import base64
import importlib
import json
import secrets

import frappe
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import commissioning as acceptance
from . import config, lms_policy, policy, service_auth, storage
from . import library_selection as general
from . import ui_actions as status
from .v2_models import GENERAL_TEMPLATE_DIGEST, GENERAL_TEMPLATE_VERSION, GROUNDED_TEMPLATE_DIGEST, GROUNDED_TEMPLATE_VERSION, EncryptedResult, Receipt, ReceiptEvent
from .v2_rules import canonical_json, idempotency_key, result_aad, sha256, validate_result_digests


def _key(key_id):
    ring = config.keyring('assistant_vault_keyring_file')
    key = base64.b64decode(ring['keys'][key_id], validate=True)
    if len(key) != 32:
        policy.deny()
    return key


def _pins(manifest):
    expected = frappe.conf.get('assistant_manifest_pins')
    if not isinstance(expected, dict) or set(expected) != {'pins', 'deployment'}:
        policy.deny()
    historical = frappe.conf.get('assistant_manifest_legacy_pins', [])
    if (not isinstance(historical, list) or len(historical) > 16
            or any(not isinstance(item, dict) or set(item) != {'pins', 'deployment'} for item in historical)):
        policy.deny()
    actual = {'pins': manifest.pins.model_dump(mode='json'), 'deployment': manifest.deployment.model_dump(mode='json')}
    approved = [expected, *historical]
    if manifest.answer_mode == 'general':
        # A general-v1 permit changes only the template pair. All remaining
        # deployment/model/policy/retrieval pins must match an approved snapshot.
        for snapshot in [expected, *historical]:
            base = snapshot.get('pins')
            if (isinstance(base, dict) and base.get('template_version') == GROUNDED_TEMPLATE_VERSION
                    and base.get('template_digest') == GROUNDED_TEMPLATE_DIGEST):
                approved.append({**snapshot, 'pins': {**base, 'template_version': GENERAL_TEMPLATE_VERSION,
                    'template_digest': GENERAL_TEMPLATE_DIGEST}})
    if actual not in approved:
        policy.deny()


def _local_permit(binding, stage, digest):
    now = storage.now_ms()
    permit_id = secrets.token_hex(32)
    storage.insert(storage.INBOX, storage.identity('permit', permit_id), site=config.site(), record_kind='permit',
        event_id=permit_id, permit_id=permit_id, checkpoint_id=storage.identity(stage, permit_id), stage=stage,
        job_id=binding.job_id, source_revision=binding.source_revision, dependency_hash=digest,
        permit_consumed_at=storage.utc(now), committed_at=storage.utc(now), outcome='allow', fence=0)
    # Gate and consumption share a native transaction; plaintext release follows
    # immediately. There is no network/admission queue in this local operation.
    return now


def _queue_receipt(receipt):
    key = idempotency_key(site=config.site(), purpose='chat-metadata', event_type='receipt', identity=receipt.result_id,
                          revision=receipt.binding.source_revision)
    event = ReceiptEvent(event_id=key, idempotency_key=key, receipt=receipt)
    if not frappe.db.exists(storage.OUTBOX, key):
        storage.insert(storage.OUTBOX, key, site=config.site(), event_id=key, purpose='chat-metadata', event_type='receipt',
            idempotency_key=key, job_id=receipt.binding.job_id, channel_id=receipt.binding.channel_id,
            source_id=receipt.binding.source_id, source_revision=receipt.binding.source_revision,
            owner_pseudonym=receipt.binding.owner_pseudonym, payload_digest=sha256(canonical_json(event.model_dump(mode='json'))),
            payload_json=event.model_dump_json(), state='pending', attempt_count=0, next_attempt_at=storage.utc(storage.now_ms()), fence=0)


def store_result(result, job):
    """Called only by fenced response consumer; never decrypt during delivery."""
    validate_result_digests(result)
    receipt_id = storage.identity('receipt', config.site(), result.result_id)
    saved = storage.row(storage.INBOX, receipt_id, lock=True)
    digest = sha256(canonical_json(result.model_dump(mode='json')))
    if saved:
        if saved['payload_digest'] != digest:
            policy.deny()
        return
    if acceptance.hold(result.binding, 'delivery', storage.identity('delivery', result.result_id), mode=result.manifest.answer_mode):
        return
    now = storage.now_ms()
    card_id = storage.identity('card', result.binding.job_id, result.binding.source_revision)
    vault_id = storage.reference_id('vault', result.result_id)
    outcome, code = 'stored', None
    frappe.db.savepoint('assistant_delivery')
    try:
        if not config.dispatch_enabled() or not result.created_at_ms <= now < result.expires_at_ms:
            policy.deny()
        _pins(result.manifest)
        _key(result.key_id)  # Only check mounted key availability; no decryption.
        with policy.gate() as version:
            general.authorize_manifest(result.manifest, job['native_owner'])
            if result.manifest.pins.policy_version != version:
                policy.deny()
            dependencies_digest = sha256(canonical_json([d.model_dump(mode='json') for d in sorted(result.manifest.dependencies, key=lambda item: item.dependency_id)]))
            permits = frappe.get_all(storage.INBOX, filters={'site': config.site(), 'record_kind': 'permit', 'stage': 'generation',
                'job_id': result.binding.job_id, 'source_revision': result.binding.source_revision,
                'dependency_hash': result.dependency_hash, 'payload_digest': dependencies_digest, 'outcome': 'allow'}, fields=['name'], limit_page_length=1)
            if not permits:
                policy.deny()
            started = _local_permit(result.binding, 'delivery', result.dependency_hash)
            if storage.now_ms() >= started + 1000:
                policy.deny()
            binding = result.binding.model_dump(mode='json')
            storage.insert(storage.VAULT, vault_id, vault_id=vault_id, native_owner=job['native_owner'], **binding,
                result_id=result.result_id, card_id=card_id, dependency_hash=result.dependency_hash,
                manifest_json=json.dumps({**result.manifest.model_dump(mode='json'),
                    **({'_generation_provenance': result.provenance.model_dump(mode='json')} if result.provenance else {})}), algorithm=result.algorithm, key_id=result.key_id,
                nonce_b64=result.nonce_b64, ciphertext_b64=result.ciphertext_b64, ciphertext_digest=result.ciphertext_digest,
                aad_digest=result.aad_digest, created_at=storage.utc(result.created_at_ms), expires_at=storage.utc(result.expires_at_ms),
                state='ready', delivery_receipt_id=receipt_id)
            status.publish(result.binding, job['native_owner'], 'ready', vault_id=vault_id,
                           answer_mode=result.manifest.answer_mode)
    except frappe.PermissionError:
        frappe.db.rollback(save_point='assistant_delivery')
        acceptance.decided(result.binding, 'delivery', 'deny')
        outcome, code = 'refused', 'not_authorized'
        vault_id, card_id = None, None
    receipt = Receipt(event_id=result.event_id, result_id=result.result_id, binding=result.binding, dependency_hash=result.dependency_hash,
        vault_id=vault_id, card_id=card_id, committed_at_ms=now, outcome=outcome, code=code)
    storage.insert(storage.INBOX, receipt_id, site=config.site(), record_kind='receipt', event_id=receipt_id,
        result_id=result.result_id, job_id=result.binding.job_id, source_revision=result.binding.source_revision,
        payload_digest=digest, vault_id=vault_id, card_id=card_id, dependency_hash=result.dependency_hash,
        outcome=outcome, refusal_code=code, committed_at=storage.utc(now), fence=0)
    _queue_receipt(receipt)
    if outcome == 'stored':
        acceptance.hold(result.binding, 'view', storage.identity('view', result.result_id), mode=result.manifest.answer_mode)
    if outcome == 'refused':
        # A revoked session/channel may no longer receive even status metadata.
        try:
            status.publish(result.binding, job['native_owner'], 'refused')
        except frappe.PermissionError:
            pass
    return outcome


def _from_vault(row):
    manifest = json.loads(row['manifest_json'])
    provenance = manifest.pop('_generation_provenance', None)
    return EncryptedResult(provenance=provenance, contract='assistant-v2', event_id=row['result_id'], result_id=row['result_id'],
        binding=manifest['binding'], manifest=manifest, dependency_hash=row['dependency_hash'], algorithm=row['algorithm'],
        key_id=row['key_id'], nonce_b64=row['nonce_b64'], ciphertext_b64=row['ciphertext_b64'], ciphertext_digest=row['ciphertext_digest'],
        aad_digest=row['aad_digest'], created_at_ms=storage.milliseconds(row['created_at']), expires_at_ms=storage.milliseconds(row['expires_at']))


@frappe.whitelist(methods=['POST'])
def view_answer(vault_id):
    """Current session only. Generic denials reveal neither ownership nor existence."""
    observed_binding = None
    try:
        config.reject_client_claims()
        storage.begin_fresh()
        user = frappe.session.user
        if not config.enabled('assistant_view_enabled') or user in ('Guest', 'Administrator') or not isinstance(vault_id, str) or len(vault_id) > 128:
            policy.deny()
        with policy.gate() as version:
            row = storage.row(storage.VAULT, vault_id, lock=True)
            if not row or row['native_owner'] != user or row['state'] != 'ready' or row['site'] != config.site():
                policy.deny()
            result = _from_vault(row)
            observed_binding = result.binding
            if acceptance.hold(result.binding, 'view', storage.identity('view', result.result_id), mode=result.manifest.answer_mode):
                policy.deny()
            validate_result_digests(result)
            if not result.created_at_ms <= storage.now_ms() < result.expires_at_ms:
                policy.deny()
            _pins(result.manifest)
            if result.manifest.pins.policy_version != version:
                policy.deny()
            channel = frappe.get_doc('Raven Channel', result.binding.channel_id)
            if not lms_policy.visible('LMS Course', getattr(channel, 'assistant_course', None)):
                policy.deny()
            # Grounded authorization rechecks every lesson/placement; general
            # authorization rechecks the course/question, including empty courses.
            general.authorize_manifest(result.manifest, user)
            started = _local_permit(result.binding, 'view', result.dependency_hash)
            key = _key(result.key_id)
            if storage.now_ms() >= started + 1000:
                policy.deny()
            answer = AESGCM(key).decrypt(base64.b64decode(result.nonce_b64, validate=True),
                base64.b64decode(result.ciphertext_b64, validate=True), result_aad(result)).decode('utf-8')
            # Explicit read endpoint: never include it in cache, search, export,
            # realtime, or Raven history. Client renders textContent only.
            payload = {'vault_id': vault_id, 'status': 'ready', 'answer': answer}
            if answer.startswith('assistant-answer-v1\n'):
                sealed = json.loads(answer.split('\n', 1)[1])
                if not isinstance(sealed, dict) or set(sealed) != {'answer', 'citations', 'evidence'} or not isinstance(sealed['answer'], str):
                    policy.deny()
                evidence, citations = sealed['evidence'], sealed['citations']
                authorized = {d.dependency_id for d in result.manifest.dependencies
                              if d.kind in {'chunk', 'neighbor'} and d.resource is not None}
                if (result.manifest.answer_mode != 'grounded' or not isinstance(evidence, list) or not evidence
                        or any(not isinstance(key, str) for key in evidence) or len(evidence) != len(set(evidence))
                        or not set(evidence).issubset(authorized) or not isinstance(citations, list) or not citations):
                    policy.deny()
                labels = {f'S{rank}': key for rank, key in enumerate(evidence, 1)}
                seen = set()
                for citation in citations:
                    if (not isinstance(citation, dict) or set(citation) != {'label', 'dependency_id', 'attribution'}
                            or not isinstance(citation['label'], str) or citation['label'] in seen
                            or labels.get(citation['label']) != citation['dependency_id']
                            or citation['attribution'] not in {'model-asserted', 'evidence-derived'}):
                        policy.deny()
                    seen.add(citation['label'])
                payload.update(answer=sealed['answer'], answer_mode='grounded', citations=citations)
            if result.manifest.answer_mode == 'general':
                payload.update(answer_mode='general', warning=general.WARNING, citations=[])
            # Pinned Frappe handler passes Response through unchanged; no-store
            # is an actual HTTP header, never a field in a JSON response dict.
            response_type = importlib.import_module('werkzeug.wrappers').Response
            return response_type(service_auth.json_bytes({'message': payload}), content_type='application/json',
                            headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache', 'X-Content-Type-Options': 'nosniff'})
    except Exception:  # noqa: BLE001 - same public denial for decrypt/auth/storage failures
        if observed_binding is not None:
            acceptance.decided(observed_binding, 'view', 'deny')
        raise frappe.PermissionError('Assistant answer is not available') from None


def expire():
    acceptance.expire()
    rows = frappe.get_all(storage.VAULT, filters={'expires_at': ['<=', storage.utc(storage.now_ms())], 'state': 'ready'}, fields=['name'], limit_page_length=250)
    for row in rows:
        storage.update(storage.VAULT, row['name'], {'ciphertext_b64': '', 'state': 'expired'})
