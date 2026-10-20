"""Encrypted local Answer Vault and explicit fresh-authorized session viewer."""
import base64
import importlib
import json
import secrets

import frappe
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import config, events, lms_policy, policy, service_auth, storage
from .v2_models import EncryptedResult, Receipt, ReceiptEvent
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
    if expected['pins'] != manifest.pins.model_dump(mode='json') or expected['deployment'] != manifest.deployment.model_dump(mode='json'):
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
            policy.authorize(result.binding, job['native_owner'], result.manifest.dependencies)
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
            bot = events.require_channel(job['native_owner'], result.binding.channel_id)
            # IDs and status only. No answer, titles, excerpt, prompt or source URL.
            card = {'channel_id': result.binding.channel_id, 'is_bot_message': 1, 'bot': bot.raven_user,
                    'message_type': 'Text', 'message_batch_id': card_id,
                    'text': json.dumps({'type': 'assistant_answer_reference', 'answer_id': vault_id, 'job_id': result.binding.job_id, 'status': 'ready'}, separators=(',', ':'))}
            if frappe.db.exists('Raven Message', card_id):
                policy.deny()  # A card without the atomic receipt is a conflict.
            storage.insert('Raven Message', card_id, **card)
    except frappe.PermissionError:
        frappe.db.rollback(save_point='assistant_delivery')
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
        frappe.publish_realtime('assistant_status', {'vault_id': vault_id, 'card_id': card_id, 'status': 'ready'},
                                user=job['native_owner'], after_commit=True)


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
            validate_result_digests(result)
            if not result.created_at_ms <= storage.now_ms() < result.expires_at_ms:
                policy.deny()
            _pins(result.manifest)
            if result.manifest.pins.policy_version != version:
                policy.deny()
            channel = frappe.get_doc('Raven Channel', result.binding.channel_id)
            if not lms_policy.visible('LMS Course', getattr(channel, 'assistant_course', None)):
                policy.deny()
            # authorize() also rechecks native visibility for every lesson and
            # its current placement, including answers with no citations.
            policy.authorize(result.binding, user, result.manifest.dependencies)
            started = _local_permit(result.binding, 'view', result.dependency_hash)
            key = _key(result.key_id)
            if storage.now_ms() >= started + 1000:
                policy.deny()
            answer = AESGCM(key).decrypt(base64.b64decode(result.nonce_b64, validate=True),
                base64.b64decode(result.ciphertext_b64, validate=True), result_aad(result)).decode('utf-8')
            # Explicit read endpoint: never include it in cache, search, export,
            # realtime, or Raven history. Client renders textContent only.
            payload = {'vault_id': vault_id, 'status': 'ready', 'answer': answer}
            # Pinned Frappe handler passes Response through unchanged; no-store
            # is an actual HTTP header, never a field in a JSON response dict.
            response_type = importlib.import_module('werkzeug.wrappers').Response
            return response_type(service_auth.json_bytes({'message': payload}), content_type='application/json',
                            headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache', 'X-Content-Type-Options': 'nosniff'})
    except Exception:  # noqa: BLE001 - same public denial for decrypt/auth/storage failures
        raise frappe.PermissionError('Assistant answer is not available') from None


def expire():
    rows = frappe.get_all(storage.VAULT, filters={'expires_at': ['<=', storage.utc(storage.now_ms())], 'state': 'ready'}, fields=['name'], limit_page_length=250)
    for row in rows:
        storage.update(storage.VAULT, row['name'], {'ciphertext_b64': '', 'state': 'expired'})
