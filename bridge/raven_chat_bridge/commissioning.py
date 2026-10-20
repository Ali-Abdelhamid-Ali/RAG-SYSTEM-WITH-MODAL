"""Operator-only, read-only runtime evidence for the A0 linkage verifier.

No native provisioning, arbitrary method execution, credentials or message text.
The installed Raven version and resolved hooks are evidence, never client claims.
"""
import asyncio
import base64
import hmac
import importlib
import importlib.metadata
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import frappe

from . import config, policy, provisioning, service_auth, storage
from .v2_models import Binding, GenerationProvenance, PromptManifest


def _operator():
    if 'System Manager' not in frappe.get_roles(frappe.session.user):
        raise frappe.PermissionError('Assistant evidence is not authorized')


def selfcheck():
    """Offline bench execute probe. Public TEST vector only; no site keys/network.

    Match the frozen signature, then verify freshly dated bytes through the
    installed SDK (including a tampered-body negative control). The historical
    vector itself has expired and must never require weakening runtime clocks.
    """
    versions = {}
    for name in ('raven-service-auth', 'http-message-signatures', 'http-sfv'):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    result = {'ok': False, 'code': 'signer_unavailable', 'versions': versions, 'canonical_vector': False}
    try:
        core = service_auth._core()
        data = json.loads(Path(__file__).resolve().with_name('signing_vector.json').read_text())
        vector = data['vector']
        args = vector['input']
        url = urlsplit(args['target_uri'])
        key = core.ServiceKey(key_id=args['key_id'], secret=bytes.fromhex(data['test_key_hex']),
            purpose=core.ServicePurpose(args['purpose']), site=args['site'], status='active')
        request = core.ServiceAuthRequest(method=args['method'], scheme=url.scheme, authority=url.netloc,
            path=url.path, query=url.query, headers={}, body=base64.b64decode(vector['body_b64'], validate=True))
        headers = core.sign_http_request(request, key=key, owner_user_id=args['owner'], channel_id=args['channel'],
            nonce=args['nonce'], created=datetime.fromtimestamp(args['created'], UTC),
            signature_ttl_seconds=args['expires'] - args['created'])
        signature = core.http_sfv.Dictionary()
        signature.parse({k.lower(): v for k, v in headers.items()}['signature'].encode())
        actual = base64.b64encode(next(iter(signature.values())).value).decode()
        if not hmac.compare_digest(actual, vector['signature_b64']):
            raise ValueError('vector_mismatch')
        headers = core.sign_http_request(request, key=key, owner_user_id=args['owner'], channel_id=args['channel'], nonce=args['nonce'])
        settings = core.ServiceAuthSettings(mode='signed', environment='production', authority=url.netloc,
            keys=(key,), replay_redis_url='redis://unused-selfcheck.invalid/0')

        class LocalReplay:
            async def consume(self, **kwargs):  # noqa: ARG002 - isolated ReplayStore
                return True

        async def verify():
            signed = replace(request, headers={k.lower(): v for k, v in headers.items()})
            kwargs = dict(settings=settings, purpose=key.purpose, expected_site=key.site,
                replay_store=LocalReplay(), require_owner_channel=False)
            principal = await core.verify_http_request(signed, **kwargs)
            if principal.key_id != key.key_id or principal.site != key.site:
                raise ValueError('principal_mismatch')
            try:
                await core.verify_http_request(replace(signed, body=signed.body + b'!'), **kwargs)
            except core.ServiceAuthError:
                return
            raise ValueError('tamper_accepted')

        asyncio.run(verify())
        result['canonical_vector'] = True
        compatible = versions['raven-service-auth'] == '0.2.1' and versions['http-message-signatures'] == '2.0.1'
        result.update(ok=compatible, code='ok' if compatible else 'signer_version_mismatch')
    except Exception:  # noqa: BLE001 - diagnostic never returns exception/key/body text
        pass
    return result


def _evidence(payload):
    response_type = importlib.import_module('werkzeug.wrappers').Response
    return response_type(json.dumps({'message': payload}, default=str).encode('utf-8'), content_type='application/json',
                         headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache', 'X-Content-Type-Options': 'nosniff'})


def _rows(doctype, filters, fields):
    rows = frappe.get_all(doctype, filters={'site': config.site(), **filters}, fields=fields, limit_page_length=101)
    if len(rows) > 100:
        raise frappe.PermissionError('Assistant evidence unavailable')
    return rows


def _chain(source_id, source_revision):
    try:
        revision = int(source_revision)
        if revision < 1 or str(revision) != str(source_revision):
            raise ValueError
    except (ValueError, TypeError):
        raise frappe.PermissionError('Assistant evidence unavailable') from None
    sources = _rows(storage.OUTBOX, {'event_type': 'submit', 'source_id': source_id, 'source_revision': revision},
        ['name', 'event_id', 'job_id', 'source_id', 'source_revision', 'channel_id', 'native_owner', 'payload_digest', 'state', 'attempt_count'])
    if len(sources) != 1:
        raise frappe.PermissionError('Assistant evidence unavailable')
    source = sources[0]
    binding = Binding(site=config.site(), owner_pseudonym=policy.opaque('owner', source['native_owner']),
        channel_id=source['channel_id'], source_id=source_id, source_revision=revision, job_id=source['job_id'])
    b = binding.model_dump(mode='json')
    inbox = _rows(storage.INBOX, {'job_id': binding.job_id, 'source_revision': revision},
        ['name', 'record_kind', 'checkpoint_id', 'stage', 'permit_id', 'permit_consumed_at', 'committed_at',
         'dependency_hash', 'result_id', 'vault_id', 'card_id', 'outcome', 'refusal_code'])
    receipts = [row for row in inbox if row['record_kind'] == 'receipt']
    receipt = receipts[0] if len(receipts) == 1 else {}
    gate = 'unavailable'
    vault = None
    sealed_metadata = None
    if receipt.get('vault_id'):
        # Inspect the local encrypted manifest for a fresh native gate. Never
        # decrypt, mint a permit, update a receipt, enqueue or contact Host3.
        vault = storage.row(storage.VAULT, receipt['vault_id'])
        if vault and vault['state'] == 'ready' and storage.milliseconds(vault['expires_at']) > storage.now_ms():
            manifest = json.loads(vault['manifest_json'])
            provenance = manifest.pop('_generation_provenance', None)
            provenance = GenerationProvenance.model_validate(provenance).model_dump(mode='json') if provenance is not None else None
            manifest = PromptManifest.model_validate(manifest)
            sealed_metadata = {'result_id': vault['result_id'], 'dependency_hash': vault['dependency_hash'],
                'ciphertext_digest': vault['ciphertext_digest'], 'aad_digest': vault['aad_digest'],
                'provenance': provenance}
            try:
                with policy.gate() as version:
                    if manifest.binding != binding:
                        policy.deny()
                    policy.authorize(binding, source['native_owner'], manifest.dependencies)
                    gate = 'allow' if version == manifest.pins.policy_version else 'refused'
            except frappe.PermissionError:
                gate = 'refused'
        else:
            gate = 'refused'
    delivery = [row for row in inbox if row['record_kind'] == 'permit' and row['stage'] == 'delivery']
    cards = frappe.get_all('Raven Message', filters={'name': receipt.get('card_id'), 'is_bot_message': 1}, fields=['name'], limit_page_length=2) if receipt.get('card_id') else []
    # A card is reference-only only if its exact stored text matches the
    # deterministic format; do not return that text to this audit endpoint.
    reference_only = False
    if len(cards) == 1 and vault:
        card = storage.row('Raven Message', cards[0]['name'])
        try:
            reference_only = (card['channel_id'] == binding.channel_id
                and receipt['card_id'] == storage.identity('card', binding.job_id, binding.source_revision)
                and json.loads(card['text']) == {'type': 'assistant_answer_reference', 'answer_id': receipt['vault_id'],
                'job_id': binding.job_id, 'status': 'ready'})
        except (ValueError, TypeError, KeyError):
            pass
    return {'binding': b,
        'outbox': {**b, **{k: source[k] for k in ('event_id', 'payload_digest', 'state', 'attempt_count')}, 'outbox_id': source['name']},
        'receipt': {**b, **{k: receipt.get(k) for k in ('result_id', 'vault_id', 'card_id', 'dependency_hash', 'outcome', 'committed_at')},
            'receipt_id': receipt.get('name'), 'receipt_count': len(receipts), 'card_count': len(cards),
            'reference_only': reference_only, 'current_gate': gate},
        'delivery_gate': {**b, **{k: delivery[0].get(k) if len(delivery) == 1 else None
            for k in ('checkpoint_id', 'permit_id', 'dependency_hash', 'permit_consumed_at')}},
        'native_checkpoints': [{k: row.get(k) for k in ('checkpoint_id', 'stage', 'permit_id', 'dependency_hash', 'outcome', 'committed_at', 'permit_consumed_at')}
            for row in inbox if row['record_kind'] == 'permit'],
        'sealed_result': sealed_metadata,
        'revocation_barrier': {'held': False, 'supported': False}, 'content_free': True}


@frappe.whitelist(methods=['GET'])
def acceptance_chain(source_id, source_revision):
    _operator()
    storage.begin_fresh()
    return _evidence(_chain(source_id, source_revision))


@frappe.whitelist(methods=['GET'])
def acceptance_revocation_state(source_id, source_revision):
    _operator()
    storage.begin_fresh()
    chain = _chain(source_id, source_revision)
    return _evidence({'binding': chain['binding'], 'source_id': source_id,
        'next_release': chain['receipt']['current_gate'], 'barrier': chain['revocation_barrier'],
        'checkpoints': chain['native_checkpoints'], 'content_free': True})


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _bot_inventory(name, label):
    fields = ['name', 'bot_name']
    if frappe.get_meta('Raven Bot').has_field('student_user'):
        fields.append('student_user')
    rows = frappe.get_all('Raven Bot', fields=fields, limit_page_length=1001)
    if len(rows) > 1000:
        raise frappe.PermissionError('Assistant linkage inventory unavailable')
    return sorted(row['name'] for row in rows if row['name'] == name or row.get('bot_name') == label or row.get('student_user'))


@frappe.whitelist(methods=['GET', 'POST'])
def linkage_status(bot_name=None):
    user = frappe.session.user
    if user != 'Administrator' and 'System Manager' not in frappe.get_roles(user):
        raise frappe.PermissionError('Assistant linkage is not authorized')
    name = frappe.conf.get('assistant_service_bot')
    bot = None
    if name:
        try:
            bot = provisioning.service_bot()
        except frappe.PermissionError:
            pass
    label = getattr(bot, 'bot_name', None) or name
    if bot_name is not None and bot_name not in (name, label):
        raise frappe.PermissionError('Assistant linkage is not authorized')
    flags = {key: config.enabled(key) for key in ('assistant_generation_enabled', 'assistant_view_enabled',
        'assistant_library_push_enabled', 'assistant_policy_lock_coverage')}
    hooks = {key: frappe.get_hooks(key, {}) or {} for key in ('override_whitelisted_methods', 'override_doctype_class', 'extend_doctype_class')}
    hooks['after_request'] = frappe.get_hooks('after_request', []) or []
    hooks['auth_hooks'] = frappe.get_hooks('auth_hooks', []) or []
    events = frappe.get_hooks('doc_events', {}) or {}
    personal_types=('Raven Bot','Raven User','Raven Channel','Raven Channel Member','Raven Message')
    permission_hooks=frappe.get_hooks('has_permission',{}) or {}
    personal_evidence={'has_permission':{kind:permission_hooks.get(kind,[]) for kind in personal_types},
        'doc_events':{kind:{event:events.get(kind,{}).get(event,[]) for event in ('before_validate','before_insert','before_save','on_trash')} for kind in personal_types}}
    required = [('Raven Message', 'before_insert', 'validate_message'), ('Raven Message', 'before_save', 'validate_message'),
                ('Raven Bot', 'before_save', 'validate_bot'), ('Raven Channel', 'validate', 'validate_private_assistant_channel')]
    guarded = all('raven_chat_bridge.raven_message_guard.' + target in set(_strings(events.get(doctype, {}).get(event)))
                  for doctype, event, target in required)
    try:
        version = getattr(importlib.import_module('raven'), '__version__', None)
    except ImportError:
        version = None  # Unknown installed version must fail the strict verifier.
    channels = frappe.get_all('Raven Channel', filters={'is_direct_message': 1, 'dm_user_2': bot.raven_user}, fields=['name'], limit_page_length=101) if bot else []
    reverse = frappe.get_all('Raven Channel', filters={'is_direct_message': 1, 'dm_user_1': bot.raven_user}, fields=['name'], limit_page_length=101) if bot else []
    blocked = bool(bot and not getattr(bot, 'bot_functions', None) and guarded)
    payload = {'schema_version': 1, 'profile': frappe.conf.get('assistant_profile'), 'raven_version': version,
        'signer_selfcheck': selfcheck(), 'authorization_mode': config.authorization_mode(),
        'full_auth': {'configured':config.full_auth_configured(), 'enabled':config.full_auth_enabled(),
            'implemented_scope':'native-auth-only', 'full_capabilities_ready':False,
            'on_session_creation':frappe.get_hooks('on_session_creation',[]) or [],
            'on_logout':frappe.get_hooks('on_logout',[]) or [],
            'user_events':{event:events.get('User',{}).get(event,[]) for event in ('on_update','on_trash')}},
        'personal_hook_evidence':personal_evidence, 'personal_configured':config.personal_configured(),
        'personal_principal_policy':'configured-list' if 'assistant_personal_pilot_principals' in frappe.conf else 'current-native-students',
        'personal_metadata_enabled': config.personal_enabled(), 'personal_dispatch_enabled': False,
        'personal_guards_implemented': config.PERSONAL_NATIVE_COVERAGE_COMPLETE, 'personal_required_external_evidence': ['native-hooks-order','native-query-share-race','native-file-provenance','native-socket-order-revocation'], 'service_bot': name, 'service_bot_names': _bot_inventory(name, label), 'bot_ready': bot is not None,
        'native_ai_dispatch_disabled': blocked, 'native_dispatch_blocked': blocked,
        'private_dm_count': len({r['name'] for r in channels + reverse}),
        'count_truncated': len(channels) > 100 or len(reverse) > 100, 'flags': flags,
        'control_queue': config.queue(), 'files_queue': config.queue(files=True), 'effective_hooks': hooks,
        # These capabilities were removed from the installed A0 implementation;
        # there is no configuration switch that restores a legacy execution path.
        'vault_mode': config.profile(), 'reference_card_format': 'assistant-reference-v1',
        'public_entry_enabled': False, 'fallback_enabled': False, 'stream_enabled': False,
        'shared_cache_enabled': False, 'facade_enabled': False,
        'tracing_enabled': any(os.environ.get(key, '').lower() not in ('', '0', 'false', 'off')
            for key in ('LANGCHAIN_TRACING', 'LANGCHAIN_TRACING_V2', 'LANGSMITH_TRACING'))}
    response_type = importlib.import_module('werkzeug.wrappers').Response
    return response_type(json.dumps({'message': payload}).encode('utf-8'), content_type='application/json',
                         headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache', 'X-Content-Type-Options': 'nosniff'})
