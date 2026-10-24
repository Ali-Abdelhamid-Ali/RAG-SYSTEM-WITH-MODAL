"""Operator-only, read-only runtime evidence for the A0 linkage verifier.

No native provisioning, arbitrary method execution, credentials or message text.
The installed Raven version and resolved hooks are evidence, never client claims.
"""
import asyncio
import base64
import hashlib
import hmac
import importlib
import importlib.metadata
import json
import os
import re
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import frappe
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import config, policy, provisioning, service_auth, storage, ui_actions
from . import library_selection as general
from .v2_models import AcademicTuple, Binding, CatalogEvent, GenerationProvenance, PromptManifest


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


def _chain(source_id, source_revision):
    return chain(source_id, source_revision)


@frappe.whitelist(methods=['GET'])
def acceptance_chain(source_id=None, source_revision=None, run_id=None, kind='chain'):
    _operator()
    storage.begin_fresh()
    if kind == 'cleanup_inventory':
        if source_id is not None or source_revision is not None:
            policy.deny()
        return _evidence(cleanup_inventory(run_id))
    if kind in ('cleanup_intent', 'native_delete'):
        # Reuse the frozen native endpoint signature: source_id is the native
        # name and source_revision is the closed doctype for these two kinds.
        return _evidence(cleanup_intent(run_id, source_revision, source_id) if kind == 'cleanup_intent'
                         else native_delete(run_id, source_revision, source_id))
    if kind in ('process', 'lifecycle'):
        if kind == 'lifecycle':
            return _evidence(lifecycle_snapshot(run_id, source_id))
        chain = _chain(source_id, source_revision)
        return _evidence(process_snapshot(run_id, Binding.model_validate(chain['binding'])))
    if kind in ('canary', 'error_log', 'purge'):
        if source_id is not None or source_revision is not None:
            policy.deny()
        if kind == 'purge':
            return _evidence(vault_cleanup(run_id))
        return _evidence(canary(run_id) if kind == 'canary' else error_window(run_id))
    if kind not in ('chain', 'negative') or run_id is not None:
        policy.deny()
    chain = _chain(source_id, source_revision)
    binding = Binding.model_validate(chain['binding'])
    if source(binding) is not None:
        chain['status_evidence'] = status(binding)
    if kind == 'negative':
        # A native pre-submit refusal never reached retrieval or generation.
        # Unknown/accepted jobs must instead use Host3's actual observations.
        if chain['outbox']['state'] != 'refused' or 'status_evidence' not in chain:
            policy.deny()
        return _evidence({**chain['binding'], 'binding': chain['binding'], 'terminal': True, 'outcome': 'refused',
            'retrieved_resources': [], 'cited_resources': [], 'fallback_used': False,
            'general_fallback_requests': 0, 'status_evidence': chain['status_evidence']})
    return _evidence(chain)


@frappe.whitelist(methods=['GET'])
def acceptance_revocation_state(source_id, source_revision, answer_mode=None, stage=None, run_id=None):
    _operator()
    storage.begin_fresh()
    chain = _chain(source_id, source_revision)
    if stage is not None or answer_mode is not None or run_id is not None:
        binding = Binding.model_validate(chain['binding'])
        observed = barrier(binding, stage, answer_mode)
        if run_id is not None and observed['run_id'] != run_id:
            policy.deny()
        return _evidence(observed)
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
    flags = {key: config.enabled(key) for key in ('assistant_generation_enabled', 'assistant_general_answer_enabled', 'assistant_view_enabled',
        'assistant_library_push_enabled', 'assistant_policy_lock_coverage')}
    hooks = {key: frappe.get_hooks(key, {}) or {} for key in ('override_whitelisted_methods', 'override_doctype_class', 'extend_doctype_class')}
    hooks['after_request'] = frappe.get_hooks('after_request', []) or []
    events = frappe.get_hooks('doc_events', {}) or {}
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
        'service_bot': name, 'service_bot_names': _bot_inventory(name, label), 'bot_ready': bot is not None,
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


RELEASES = (('grounded', 'scope'), ('grounded', 'text-rerank'), ('grounded', 'generation'),
            ('grounded', 'delivery'), ('grounded', 'view'), ('general', 'scope'),
            ('general', 'generation'), ('general', 'delivery'), ('general', 'view'))
KINDS = ('acceptance-source', 'acceptance-status', 'acceptance-hold', 'acceptance-revoke', 'acceptance-process', 'acceptance-stale', 'acceptance-errors', 'acceptance-resource', 'acceptance-fault-ready', 'acceptance-cleanup', 'acceptance-delete', 'acceptance-cleaned', 'acceptance-disarmed', 'acceptance-adoption', 'acceptance-restored')
INSTANCE = secrets.token_hex(32)
STATUS_KEYS = ('job_id', 'channel_id', 'source_id', 'source_revision', 'sequence', 'status', 'card_id', 'answer_id', 'answer_mode')


def _runs_at(now):
    configured = frappe.conf.get('assistant_acceptance_runs', {})
    if not isinstance(configured, dict) or len(configured) > 4:
        return {}
    return {key: value for key, value in configured.items() if isinstance(key, str) and re.fullmatch('[0-9a-f]{32}', key)
        and isinstance(value, dict) and type(value.get('started_at_ms')) is int
        and type(value.get('expires_at_ms')) is int
        and value['started_at_ms'] <= now < value['expires_at_ms'] <= value['started_at_ms'] + 30 * 86400000
        and isinstance(value.get('owner_approval_sha256'), str)
        and re.fullmatch('[0-9a-f]{64}', value['owner_approval_sha256'])
        and all(isinstance(value.get(field), str) and 0 < len(value[field]) <= 255
            for field in ('student_a', 'student_b', 'channel_a', 'channel_b', 'course', 'chapter', 'lesson'))
        and value['student_a'] != value['student_b'] and value['channel_a'] != value['channel_b']
        and value.get('site') == config.site()}


def runs():
    # Disarmed runs cannot be revived by changing site_config or a clock.
    return {key: value for key, value in _runs_at(storage.now_ms()).items()
        if not storage.row(storage.INBOX, storage.identity('acceptance-disarmed', key))}


def run(run_id):
    value = runs().get(run_id)
    if value is None:
        policy.deny()
    return value


def rows(kind, **filters):
    result = frappe.get_all(storage.INBOX, filters={'site': config.site(), 'record_kind': kind, **filters},
        fields=['name', 'job_id', 'source_revision', 'stream_owner', 'stream_channel', 'native_source_id', 'result_id',
            'catalog_outbox_id', 'checkpoint_id',
            'stage', 'outcome', 'refusal_code', 'committed_at', 'permit_consumed_at', 'vault_id', 'card_id', 'fence', 'cursor'],
        limit_page_length=1001)
    if len(result) > 1000:
        policy.deny()
    return result


def enrolled(value):
    return bool(frappe.db.get_value('LMS Enrollment', {'course': value['course'], 'member': value['student_a']}, 'name'))


def bind(binding):
    """Called in the control worker, never in a message document hook."""
    b = binding.model_dump(mode='json')
    for run_id, value in runs().items():
        owner = b['owner_pseudonym']
        is_a = (owner, b['channel_id']) == (policy.opaque('owner', value['student_a']), value['channel_a'])
        is_b = (owner, b['channel_id']) == (policy.opaque('owner', value['student_b']), value['channel_b'])
        if not (is_a or is_b):
            continue
        source = storage.row('Raven Message', b['source_id'])
        if not source or storage.microseconds(source['modified']) < value['started_at_ms'] * 1000:
            continue
        name = storage.identity('acceptance-source', run_id, b['job_id'])
        found = storage.row(storage.INBOX, name, lock=True)
        if found:
            return found
        previous = rows('acceptance-source', cursor=run_id, stream_owner=owner)
        ordinal = max((r['fence'] for r in previous), default=0) + 1
        release_ordinals = value.get('release_source_ordinals', list(range(3, 12)))
        if (not isinstance(release_ordinals, list) or len(release_ordinals) != len(RELEASES)
                or any(type(n) is not int or not 3 <= n <= 99 for n in release_ordinals)
                or sorted(set(release_ordinals)) != release_ordinals):
            policy.deny()
        mode, stage = RELEASES[release_ordinals.index(ordinal)] if is_a and ordinal in release_ordinals else ('general' if is_a and ordinal == 2 else 'grounded', '')
        recording_ordinals = value.get('record_source_ordinals', [])
        if (not isinstance(recording_ordinals, list) or any(type(n) is not int or not 1 <= n <= 100 for n in recording_ordinals)
                or len(set(recording_ordinals)) != len(recording_ordinals)):
            policy.deny()
        if is_a and ordinal in recording_ordinals and not stage:
            stage = 'record-generation'
        fault_ordinal = value.get('fault_source_ordinal')
        if fault_ordinal is not None and (type(fault_ordinal) is not int or not 12 <= fault_ordinal <= 100 or fault_ordinal in release_ordinals):
            policy.deny()
        if is_a and ordinal == fault_ordinal:
            stage = 'fault-generation'
        storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-source', event_id=name,
            job_id=b['job_id'], source_revision=b['source_revision'], stream_owner=owner, stream_channel=b['channel_id'],
            native_source_id=b['source_id'], stage=stage, refusal_code=mode, cursor=run_id, fence=ordinal,
            committed_at=storage.utc(storage.now_ms()))
        counter = storage.identity('acceptance-stale', run_id, b['job_id'])
        storage.insert(storage.INBOX, counter, site=config.site(), record_kind='acceptance-stale', event_id=counter,
            job_id=b['job_id'], cursor=run_id, fence=0, committed_at=storage.utc(storage.now_ms()))
        return storage.row(storage.INBOX, name)
    return None


def source(binding):
    if not runs():
        return None
    found = rows('acceptance-source', job_id=binding.job_id, source_revision=binding.source_revision)
    return found[0] if len(found) == 1 and found[0]['cursor'] in runs() else None


def revoked(run_id, held_at):
    candidates = rows('acceptance-revoke', cursor=run_id)
    times = [storage.milliseconds(r['committed_at']) for r in candidates]
    return max((t for t in times if t >= held_at), default=None)


def hold(binding, stage, checkpoint_id, *, mode=None):
    """Return pending only for an explicitly commissioned canary release.

    Expiry never grants: the ordinary native gate still runs on release. Reads
    of evidence do not arm/release holds or mint stage permits.
    """
    bound = source(binding)
    if bound is not None and bound['stage'] in {'fault-generation', 'record-generation'} and stage == 'generation':
        # Before a permit exists: the controller installs the signed gateway
        # action first, then explicitly releases this exact local job.
        ready = storage.row(storage.INBOX, storage.identity('acceptance-fault-ready', bound['cursor'], binding.job_id, bound['stage']))
        return ready is None
    if bound is None or bound['stage'] != stage:
        return False
    if mode is not None and mode != bound['refusal_code']:
        policy.deny()
    name = storage.identity('acceptance-hold', binding.job_id, stage)
    saved = storage.row(storage.INBOX, name, lock=True)
    if saved is None:
        storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-hold', event_id=name,
            job_id=binding.job_id, source_revision=binding.source_revision, stream_owner=binding.owner_pseudonym,
            stream_channel=binding.channel_id, native_source_id=binding.source_id, checkpoint_id=checkpoint_id,
            stage=stage, refusal_code=bound['refusal_code'], cursor=bound['cursor'], outcome='held', fence=0,
            committed_at=storage.utc(storage.now_ms()))
        saved = storage.row(storage.INBOX, name)
    value = run(bound['cursor'])
    if saved['outcome'] != 'held' or not enrolled(value):
        return False
    # Bound by the original source job's 120s lifetime. No ordinary user is held.
    if storage.now_ms() - storage.milliseconds(saved['committed_at']) > 60000:
        policy.deny()
    return True


def decided(binding, stage, outcome):
    if not runs():
        return
    name = storage.identity('acceptance-hold', binding.job_id, stage)
    saved = storage.row(storage.INBOX, name, lock=True)
    if (saved and saved['outcome'] == 'held' and outcome == 'deny' and saved['cursor'] in runs()
            and not enrolled(run(saved['cursor']))
            and revoked(saved['cursor'], storage.milliseconds(saved['committed_at'])) is not None):
        storage.update(storage.INBOX, name, {'outcome': 'refused', 'permit_consumed_at': storage.utc(storage.now_ms())})


def mutation(doc, method):
    if getattr(doc, 'doctype', None) != 'LMS Enrollment' or method != 'on_trash':
        return
    for run_id, value in runs().items():
        if (getattr(doc, 'course', None), getattr(doc, 'member', None)) == (value['course'], value['student_a']):
            name = storage.identity('acceptance-revoke', run_id, storage.now_ms())
            storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-revoke', event_id=name,
                cursor=run_id, fence=0, committed_at=storage.utc(storage.now_ms()))


def publish(binding, owner, payload, *, cause):
    bound = source(binding)
    if bound is None:
        frappe.publish_realtime('assistant_status', payload, user=owner, after_commit=True)
        return
    if set(payload) != set(STATUS_KEYS):
        policy.deny()
    name = storage.identity('acceptance-status', binding.job_id, payload['sequence'])
    storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-status', event_id=name,
        job_id=binding.job_id, source_revision=binding.source_revision, stream_owner=binding.owner_pseudonym,
        stream_channel=binding.channel_id, native_source_id=binding.source_id, checkpoint_id=cause,
        stage=payload['answer_mode'], outcome=payload['status'], card_id=payload['card_id'], vault_id=payload['answer_id'],
        cursor='scheduled', fence=payload['sequence'], committed_at=storage.utc(storage.now_ms()))
    def after_commit():
        # Record actual broker publication after its source transaction commits.
        committed = storage.now_ms()
        frappe.publish_realtime('assistant_status', payload, user=owner, after_commit=False)
        storage.update(storage.INBOX, name, {'committed_at': storage.utc(committed),
            'permit_consumed_at': storage.utc(storage.now_ms()), 'cursor': 'published'})
        frappe.db.commit()
    frappe.db.after_commit.add(after_commit)


def status(binding):
    found = sorted(rows('acceptance-status', job_id=binding.job_id, source_revision=binding.source_revision), key=lambda r: r['fence'])
    events = []
    for row in found:
        if row['cursor'] != 'published' or not row['permit_consumed_at']:
            policy.deny()
        events.append({'payload': {'job_id': row['job_id'], 'channel_id': row['stream_channel'], 'source_id': row['native_source_id'],
            'source_revision': row['source_revision'], 'sequence': row['fence'], 'status': row['outcome'],
            'card_id': row['card_id'], 'answer_id': row['vault_id'], 'answer_mode': row['stage']},
            'cause': row['checkpoint_id'], 'committed_at_ms': storage.milliseconds(row['committed_at'])})
    if not events:
        policy.deny()
    current = storage.row(storage.INBOX, storage.identity('question-status', binding.job_id, binding.source_revision))
    reconnect = ui_actions.payload(binding, current)
    if reconnect != events[-1]['payload']:
        policy.deny()
    receipt = rows('receipt', job_id=binding.job_id, source_revision=binding.source_revision)
    return {'events': events, 'reconnect': reconnect,
        'vault_committed_at_ms': max((storage.milliseconds(r['committed_at']) for r in receipt), default=None)}


def barrier(binding, stage, mode):
    found = rows('acceptance-hold', job_id=binding.job_id, source_revision=binding.source_revision, stage=stage)
    if len(found) != 1 or found[0]['refusal_code'] != mode:
        policy.deny()
    row = found[0]
    value = run(row['cursor'])
    return {'run_id': row['cursor'], 'binding': binding.model_dump(mode='json'), 'source_id': binding.source_id,
        'stage': stage, 'answer_mode': mode, 'checkpoint_id': row['checkpoint_id'],
        'decision': 'pending' if row['outcome'] == 'held' else row['outcome'],
        'held_before_release': True, 'held_before_view': True, 'issued_at_ms': storage.milliseconds(row['committed_at']),
        'enrolled': enrolled(value), 'revoked_at_ms': revoked(row['cursor'], storage.milliseconds(row['committed_at'])),
        'decided_at_ms': storage.milliseconds(row['permit_consumed_at']) if row['permit_consumed_at'] else None,
        'next_release': row['outcome'], 'released_bytes_after_revoke': row['fence'],
        'general_fallback_requests': 0, 'hold_released': row['outcome'] == 'refused'}


class _FileContentNotBytes(Exception):
    pass


def _file_content_bytes(file):
    """Read a File through Frappe's binary accessor without text decoding."""
    content = file.get_content(encodings=[])
    if not isinstance(content, bytes):
        raise _FileContentNotBytes
    return content


def canary(run_id):
    value = run(run_id)
    files = frappe.get_all('File', filters={'file_name': 'acceptance-' + run_id + '.pdf', 'is_private': 1,
        'attached_to_doctype': 'Course Lesson', 'attached_to_name': value['lesson']}, fields=['name'], limit_page_length=2)
    if len(files) != 1:
        policy.deny()
    # Frappe's default accessor decodes text-like PDFs to str. Evidence must
    # hash the original bytes, never a decode/encode round trip.
    try:
        content = _file_content_bytes(frappe.get_doc('File', files[0]['name']))
    except _FileContentNotBytes as error:
        raise frappe.PermissionError('file_content_not_bytes: binary File accessor required') from error
    if len(content) > 1048576:
        policy.deny()
    return {'run_id': run_id, 'approved': True, 'owner_approval_sha256': value['owner_approval_sha256'],
        'pdf_sha256': hashlib.sha256(content).hexdigest(),
        'student_a_enrolled': enrolled(value), 'student_b_enrolled': bool(frappe.db.get_value('LMS Enrollment',
            {'course': value['course'], 'member': value['student_b']}, 'name')),
        'owner_a': policy.opaque('owner', value['student_a']), 'owner_b': policy.opaque('owner', value['student_b']),
        'file_id': files[0]['name'], 'course_id': value['course'], 'chapter_id': value['chapter'], 'lesson_id': value['lesson']}


def _error_timezone():
    try:
        name = frappe.utils.get_system_timezone()
        # Frappe's utility has a historical default when System Settings is
        # empty; that fallback is not evidence of this site's configured zone.
        if not isinstance(name, str) or not name.strip() or frappe.get_system_settings('time_zone') != name:
            policy.deny()
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - unavailable/invalid site timezone must refuse without error text
        policy.deny()


def _error_in_window(creation, timezone, started, finished):
    """Native creation is site-local; never let the host timezone infer an offset.

    Round trips reject nonexistent wall times. At a repeated DST hour, either
    both possible instants agree about membership or the evidence is refused.
    """
    try:
        local = datetime.fromisoformat(creation) if isinstance(creation, str) else creation
        if not isinstance(local, datetime) or local.tzinfo is not None:
            policy.deny()
        candidates = {local.replace(tzinfo=timezone, fold=fold).astimezone(UTC) for fold in (0, 1)}
        candidates = {stamp for stamp in candidates
            if stamp.astimezone(timezone).replace(tzinfo=None) == local}
        membership = {started <= stamp <= finished for stamp in candidates}
        if len(membership) != 1:
            policy.deny()
        return membership.pop()
    except (ValueError, TypeError, OverflowError):
        policy.deny()


def error_window(run_id):
    run(run_id)
    baseline = storage.row(storage.INBOX, storage.identity('acceptance-errors', run_id))
    if not baseline:
        policy.deny()
    started = storage.milliseconds(baseline['committed_at'])
    finished = storage.now_ms()
    timezone = _error_timezone()
    start_utc, finish_utc = (storage.utc(stamp).replace(tzinfo=UTC) for stamp in (started, finished))
    if finish_utc < start_utc:
        policy.deny()
    after = frappe.db.count('Error Log')
    # No native method/error text leaves this process. Counts are complete or fail.
    # All legal UTC offsets are strictly within 24 hours. This bounded superset
    # avoids losing records when a DST rollback reverses the local endpoints;
    # exact inclusive membership is checked in UTC below, at full DB precision.
    records = frappe.get_all('Error Log', filters={'creation': ['between',
        [(start_utc - timedelta(days=1)).replace(tzinfo=None), (finish_utc + timedelta(days=1)).replace(tzinfo=None)]]},
        fields=['method', 'creation'], limit_page_length=10001)
    if len(records) > 10000:
        policy.deny()
    groups = {'Session Stopped': 0, 'other': 0}
    for record in records:
        if not _error_in_window(record.get('creation'), timezone, start_utc, finish_utc):
            continue
        groups['Session Stopped' if record['method'] == 'Session Stopped' else 'other'] += 1
    if after - baseline['fence'] != sum(groups.values()):
        policy.deny()
    return {'run_id': run_id, 'started_at_ms': started, 'finished_at_ms': finished,
        'site_timezone': timezone.key, 'started_at_utc': start_utc.isoformat(), 'finished_at_utc': finish_utc.isoformat(),
        'error_count_before': baseline['fence'], 'error_count_after': after,
        'error_groups': [{'method': key, 'n': n} for key, n in groups.items() if n]}


def expire():
    # Keep unprocessed source mappings for the next bounded sweep, even after
    # operators remove the expired approval configuration.
    cutoff = storage.utc(storage.now_ms() - 30 * 86400000)
    old = frappe.get_all(storage.INBOX, filters={'site': config.site(), 'record_kind': 'acceptance-source',
        'creation': ['<', cutoff]}, fields=['name', 'job_id'], limit_page_length=250)
    for row in old:
        frappe.db.delete(storage.VAULT, {'site': config.site(), 'job_id': row['job_id']})
        frappe.db.delete(storage.INBOX, {'name': row['name'], 'site': config.site()})
    evidence = frappe.get_all(storage.INBOX, filters={'site': config.site(),
        'record_kind': ['in', [kind for kind in KINDS if kind != 'acceptance-source']],
        'creation': ['<', cutoff]}, fields=['name'], limit_page_length=250)
    for row in evidence:
        frappe.db.delete(storage.INBOX, {'name': row['name'], 'site': config.site()})


def refresh_views():
    """Control-worker checkpoint for a held local viewer; never decrypt/mint."""
    if not runs():
        return
    for row in rows('acceptance-hold', stage='view', outcome='held'):
        if row['cursor'] not in runs() or enrolled(run(row['cursor'])):
            continue
        # Native primary enrollment absence is a current deny for this exact
        # run's principal/course. The viewer independently repeats its full gate.
        if revoked(row['cursor'], storage.milliseconds(row['committed_at'])) is not None:
            storage.update(storage.INBOX, row['name'], {'outcome': 'refused', 'permit_consumed_at': storage.utc(storage.now_ms())})


def release_fault(run_id, binding):
    """Bench-only handshake after the signed exact-job fault arm is installed."""
    return _release_generation(run_id, binding, 'fault-generation')


def release_recording(run_id, binding):
    """Bench-only handshake after a signed transport observation is attached."""
    return _release_generation(run_id, binding, 'record-generation')


def _release_generation(run_id, binding, expected_stage):
    require_operator()
    value = run(run_id)
    binding = Binding.model_validate(binding)
    bound = source(binding)
    if (bound is None or bound['cursor'] != run_id or bound['stage'] != expected_stage
            or binding.owner_pseudonym != policy.opaque('owner', value['student_a'])
            or binding.channel_id != value['channel_a']):
        policy.deny()
    name = storage.identity('acceptance-fault-ready', run_id, binding.job_id, expected_stage)
    if not storage.row(storage.INBOX, name, lock=True):
        storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-fault-ready', event_id=name,
            job_id=binding.job_id, cursor=run_id, fence=0, committed_at=storage.utc(storage.now_ms()))
    frappe.db.commit()
    return {'binding': binding.model_dump(mode='json'), 'run_id': run_id}


def installed_resource(run_id):
    value = run(run_id)
    saved = storage.row(storage.INBOX, storage.identity('acceptance-resource', run_id))
    if not saved:
        return value.get('resource')
    catalog = storage.row(storage.OUTBOX, saved['catalog_outbox_id'])
    if not catalog or catalog['site'] != config.site():
        policy.deny()
    event = CatalogEvent.model_validate_json(catalog['payload_json'])
    if event.catalog.source_digest != saved['payload_digest']:
        policy.deny()
    return event.catalog.resource.model_dump(mode='json')


def bind_resource(run_id, file_id, pdf_sha256, resource):
    """Bench-only fresh File/catalog handoff; never mutate Press site_config.

    The normal REST File creation remains the harness/operator's operation.
    Install one immutable exact resource for cleanup after its native catalog
    exists. A bootstrap resource in site_config cannot override this binding.
    """
    require_operator()
    storage.begin_fresh()
    value = run(run_id)
    selected = AcademicTuple.model_validate(resource)
    snapshot = canary(run_id)
    file = frappe.get_doc('File', file_id)
    if (snapshot['file_id'] != file_id or snapshot['pdf_sha256'] != pdf_sha256
            or storage.microseconds(file.creation) < value['started_at_ms'] * 1000):
        policy.deny()
    with policy.gate():
        if not any(r == selected and name == file_id for r, name, _ in policy.resources(None, value['course'])):
            policy.deny()
        candidates = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'event_type': 'catalog', 'source_id': file_id},
            fields=['name', 'payload_json', 'state'], limit_page_length=801)
        if len(candidates) > 800:
            policy.deny()
        matches = [row for row in candidates if (event := CatalogEvent.model_validate_json(row['payload_json'])).catalog.resource == selected
            and event.catalog.source_digest == pdf_sha256]
        if not matches:
            # This is a non-mutating, retryable precondition failure. Catalog
            # hashing/page probing stays on assistant_files, never in a hook.
            return {'run_id': run_id, 'file_id': file_id, 'resource': selected.model_dump(mode='json'),
                'pdf_sha256': pdf_sha256, 'state': 'refused', 'reason': 'catalog_not_ready',
                'retryable': True, 'catalog_state': 'missing'}
        if len(matches) != 1 or matches[0]['state'] not in {'pending', 'accepted', 'complete'}:
            policy.deny()
        name = storage.identity('acceptance-resource', run_id)
        saved = storage.row(storage.INBOX, name, lock=True)
        if saved and (saved['catalog_outbox_id'], saved['payload_digest']) != (matches[0]['name'], pdf_sha256):
            policy.deny()
        if not saved:
            storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-resource', event_id=name,
                catalog_outbox_id=matches[0]['name'], payload_digest=pdf_sha256, cursor=run_id, fence=0,
                committed_at=storage.utc(storage.now_ms()))
    frappe.db.commit()
    return {'run_id': run_id, 'resource': installed_resource(run_id), 'pdf_sha256': pdf_sha256,
        'catalog_state': matches[0]['state']}


def vault_cleanup(run_id):
    """Count remaining canary Vault rows; GET never erases a Vault."""
    value = run(run_id)
    resource = installed_resource(run_id)
    if not isinstance(resource, dict) or resource.get('site') != config.site():
        policy.deny()
    resource = AcademicTuple.model_validate(resource).model_dump(mode='json')
    if (resource['course_id'], resource['lesson_id']) != (policy.opaque('course', value['course']), policy.opaque('lesson', value['lesson'])):
        policy.deny()
    jobs = {r['job_id'] for r in rows('acceptance-source', cursor=run_id)}
    found = frappe.get_all(storage.VAULT, filters={'site': config.site()},
        fields=['name', 'job_id', 'manifest_json', 'ciphertext_b64'], limit_page_length=1001)
    if len(found) > 1000:
        policy.deny()
    names = [r['name'] for r in found if (r['job_id'] in jobs or any(d.get('resource') == resource
        for d in json.loads(r['manifest_json']).get('dependencies', [])))]
    return {'run_id': run_id, 'resource': resource, 'vault_count': len(names)}


def purge_vaults(run_id):
    """Explicit bench/operator cleanup after native tombstone, not a web route."""
    require_operator()
    value = run(run_id)
    resource = installed_resource(run_id)
    vault_cleanup(run_id)  # Validate exact approved course/lesson tuple first.
    jobs = {r['job_id'] for r in rows('acceptance-source', cursor=run_id)}
    if not frappe.db.exists(storage.TOMBSTONE, {'site': config.site(), 'scope_id': resource.get('resource_id')}):
        policy.deny()
    found = frappe.get_all(storage.VAULT, filters={'site': config.site(), 'owner_pseudonym': policy.opaque('owner', value['student_a'])},
        fields=['name', 'job_id', 'manifest_json'], limit_page_length=1001)
    if len(found) > 1000:
        policy.deny()
    for row in found:
        if row['job_id'] in jobs or any(d.get('resource') == resource for d in json.loads(row['manifest_json']).get('dependencies', [])):
            frappe.db.delete(storage.VAULT, {'name': row['name'], 'site': config.site()})
    frappe.db.commit()
    return vault_cleanup(run_id)


def redeliver(run_id, source_id, source_revision):
    """Commissioned duplicate drill using the exact original outbox event."""
    require_operator()
    value = run(run_id)
    snapshot = chain(source_id, source_revision)
    bound = source(Binding.model_validate(snapshot['binding']))
    if (snapshot['binding']['owner_pseudonym'] != policy.opaque('owner', value['student_a'])
            or snapshot['binding']['channel_id'] != value['channel_a'] or bound is None or bound['cursor'] != run_id):
        policy.deny()
    if snapshot['receipt']['current_gate'] != 'allow' or snapshot['receipt']['receipt_count'] != 1:
        policy.deny()
    storage.update(storage.OUTBOX, snapshot['outbox']['outbox_id'], {'state': 'pending', 'next_attempt_at': storage.utc(storage.now_ms())})
    frappe.db.commit()


def process_tick():
    """Called only by the ai_chat worker. Web workers never mint this identity."""
    for run_id in runs():
        name = storage.identity('acceptance-process', run_id, INSTANCE)
        saved = storage.row(storage.INBOX, name, lock=True)
        if saved:
            storage.update(storage.INBOX, name, {'committed_at': storage.utc(storage.now_ms())})
        else:
            storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-process', event_id=name,
                stream_owner=INSTANCE, cursor=run_id, fence=0, committed_at=storage.utc(storage.now_ms()))


def process_snapshot(run_id, binding):
    value = run(run_id)
    if binding.owner_pseudonym != policy.opaque('owner', value['student_a']):
        policy.deny()
    workers = rows('acceptance-process', cursor=run_id)
    if not workers:
        policy.deny()
    worker = max(workers, key=lambda r: storage.milliseconds(r['committed_at']))
    current = status(binding)['reconnect']
    stream_name = storage.identity('stream', config.site(), binding.owner_pseudonym, binding.channel_id, 'chat-metadata')
    stream = storage.row(storage.INBOX, stream_name)
    cursor = (stream or {}).get('cursor') or ''
    if re.fullmatch(r'[0-9a-f]{32}\.[0-9]+\.[0-9a-f]{64}', cursor) is None:
        policy.deny()
    return {'binding': binding.model_dump(mode='json'), 'instance': worker['stream_owner'],
        'sequence': current['sequence'], 'cursor': int(cursor.split('.')[1]), 'durable_snapshot': current}


def lifecycle_snapshot(run_id, source_id):
    value = run(run_id)
    found = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'event_type': 'submit', 'source_id': source_id,
        'native_owner': value['student_a'], 'channel_id': value['channel_a']}, fields=['source_revision'], limit_page_length=3)
    if len(found) != 2:
        policy.deny()
    before, after = sorted(found, key=lambda r: r['source_revision'])
    first, last = chain(source_id, before['source_revision']), chain(source_id, after['source_revision'])
    counters = rows('acceptance-stale', cursor=run_id, job_id=first['binding']['job_id'])
    if len(counters) != 1:
        policy.deny()
    return {'before': first, 'after': last, 'stale_events_applied': counters[0]['fence']}


def note_event(binding, applied):
    bound = source(binding)
    if not applied or bound is None:
        return
    modified = frappe.db.get_value('Raven Message', binding.source_id, 'modified', for_update=True, cache=False)
    if modified is None or storage.microseconds(modified) != binding.source_revision:
        name = storage.identity('acceptance-stale', bound['cursor'], binding.job_id)
        saved = storage.row(storage.INBOX, name, lock=True)
        if not saved:
            policy.deny()
        storage.update(storage.INBOX, name, {'fence': saved['fence'] + 1})


def begin_run(run_id):
    """Operator/bench commissioning before the harness starts; not a web route."""
    require_operator()
    value = run(run_id)
    name = storage.identity('acceptance-errors', run_id)
    if frappe.db.exists(storage.INBOX, name):
        policy.deny()  # A retry may not reset the run's Error Log baseline.
    storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-errors', event_id=name,
        cursor=run_id, fence=frappe.db.count('Error Log'),
        creation_metadata_json=(cleanup_bytes(_orphan_seal(_run_descriptor(run_id, value))).decode()
            if frappe.conf.get('assistant_cleanup_intent_keyring_file') else None),
        committed_at=storage.utc(storage.now_ms()))
    frappe.db.commit()


def require_operator():
    if 'System Manager' not in frappe.get_roles(frappe.session.user):
        raise frappe.PermissionError('Assistant evidence is not authorized')


def chain_rows(doctype, filters, fields):
    rows = frappe.get_all(doctype, filters={'site': config.site(), **filters}, fields=fields, limit_page_length=101)
    if len(rows) > 100:
        raise frappe.PermissionError('Assistant evidence unavailable')
    return rows


def chain(source_id, source_revision):
    try:
        revision = int(source_revision)
        if revision < 1 or str(revision) != str(source_revision):
            raise ValueError
    except (ValueError, TypeError):
        raise frappe.PermissionError('Assistant evidence unavailable') from None
    sources = chain_rows(storage.OUTBOX, {'event_type': 'submit', 'source_id': source_id, 'source_revision': revision},
        ['name', 'event_id', 'job_id', 'source_id', 'source_revision', 'channel_id', 'native_owner', 'payload_digest', 'state', 'attempt_count'])
    if len(sources) != 1:
        raise frappe.PermissionError('Assistant evidence unavailable')
    source = sources[0]
    binding = Binding(site=config.site(), owner_pseudonym=policy.opaque('owner', source['native_owner']),
        channel_id=source['channel_id'], source_id=source_id, source_revision=revision, job_id=source['job_id'])
    b = binding.model_dump(mode='json')
    inbox = chain_rows(storage.INBOX, {'job_id': binding.job_id, 'source_revision': revision},
        ['name', 'record_kind', 'checkpoint_id', 'stage', 'permit_id', 'permit_consumed_at', 'committed_at',
         'dependency_hash', 'result_id', 'vault_id', 'card_id', 'outcome', 'refusal_code', 'fence'])
    receipts = [row for row in inbox if row['record_kind'] == 'receipt']
    receipt = receipts[0] if len(receipts) == 1 else {}
    gate = 'unavailable'
    vault = None
    sealed_metadata = None
    manifest = None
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
            if manifest.decision_policy_version is not None:
                sealed_metadata.update(answer_mode=manifest.answer_mode, no_evidence_reason=manifest.no_evidence_reason,
                                       decision_policy_version=manifest.decision_policy_version)
            try:
                with policy.gate() as version:
                    if manifest.binding != binding:
                        policy.deny()
                    general.authorize_manifest(manifest, source['native_owner'])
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
            expected = {'type': 'assistant_answer_reference', 'answer_id': receipt['vault_id'],
                        'job_id': binding.job_id, 'status': 'ready'}
            if manifest is not None and manifest.answer_mode == 'general':
                states = [row for row in inbox if row['record_kind'] == 'question-status']
                if len(states) != 1 or states[0]['outcome'] != 'ready':
                    raise ValueError('status_unavailable')
                expected = {'type': 'assistant_question_reference', 'answer_id': receipt['vault_id'],
                    'job_id': binding.job_id, 'status': 'ready', 'channel_id': binding.channel_id,
                    'source_id': binding.source_id, 'source_revision': binding.source_revision,
                    'card_id': receipt['card_id'], 'sequence': states[0]['fence'], 'answer_mode': 'general', 'warning': general.WARNING}
            reference_only = (card['channel_id'] == binding.channel_id
                and receipt['card_id'] == storage.identity('card', binding.job_id, binding.source_revision)
                and json.loads(card['text']) == expected)
        except (ValueError, TypeError, KeyError):
            pass
    creation_card = storage.row('Raven Message', storage.identity('card', binding.job_id, binding.source_revision))
    creation_metadata = ui_actions.verify_creation_metadata(creation_card) if creation_card else None
    return {'binding': b,
        'assistant_creation_metadata': creation_metadata,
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


# Native intent signatures have their own key mount and domain. Collector
# observations continue to use the existing native/writer Ed25519 authorities.
CLEANUP_DOMAIN = b'assistant-cleanup-intent-v1\0'


def cleanup_bytes(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def _cleanup_signature(snapshot, key_id=None):
    ring = config.keyring('assistant_cleanup_intent_keyring_file')
    key_id = ring['active_key_id'] if key_id is None else key_id
    key = base64.b64decode(ring['keys'][key_id], validate=True)
    if len(key) != 32 or not isinstance(key_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', key_id):
        policy.deny()
    return {'key_id': key_id, 'snapshot': snapshot,
        'signature': hmac.new(key, CLEANUP_DOMAIN + cleanup_bytes([key_id, snapshot]), hashlib.sha256).hexdigest()}


def _cleanup_scope(value, doc):
    if doc.doctype == 'LMS Enrollment':
        return (getattr(doc, 'course', None) == value['course']
                and getattr(doc, 'member', None) in (value['student_a'], value['student_b']))
    if doc.doctype == 'File':
        return (getattr(doc, 'file_name', None) == value.get('cleanup_file_name', 'acceptance-' + value['run_id'] + '.pdf')
                and getattr(doc, 'is_private', None) == 1
                and getattr(doc, 'attached_to_doctype', None) == 'Course Lesson'
                and getattr(doc, 'attached_to_name', None) == value['lesson']
                and storage.milliseconds(doc.creation) >= value['started_at_ms'])
    return False


def _cleanup_resource(run_id, doc):
    resource = {'site': config.site(), 'run_id': run_id, 'doctype': doc.doctype, 'name': doc.name}
    if doc.doctype == 'LMS Enrollment':
        resource.update(owner_pseudonym=policy.opaque('owner', doc.member), course_id=policy.opaque('course', doc.course))
    return resource


def _cleanup_row(run_id, doctype, name, *, lock=False):
    if doctype not in ('File', 'LMS Enrollment') or not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', name):
        policy.deny()
    return storage.row(storage.INBOX, storage.identity('acceptance-cleanup', run_id, doctype, name), lock=lock)


def _verify_cleanup(run_id, doctype, name, *, lock=False):
    try:
        return _verify_cleanup_value(run_id, doctype, name, lock=lock)
    except (KeyError, TypeError, ValueError):
        policy.deny()


def _verify_cleanup_value(run_id, doctype, name, *, lock=False, expired_value=None):
    value = run(run_id) if expired_value is None else expired_value
    row = _cleanup_row(run_id, doctype, name, lock=lock)
    if not row or row['record_kind'] != 'acceptance-cleanup' or row['site'] != config.site():
        policy.deny()
    sealed = json.loads(row['creation_metadata_json'])
    if set(sealed) != {'key_id', 'snapshot', 'signature'} or not hmac.compare_digest(_cleanup_signature(sealed['snapshot'], sealed['key_id'])['signature'], sealed['signature']):
        policy.deny()
    snapshot = sealed['snapshot']
    resource = snapshot['resource']
    if (resource['site'], resource['run_id'], resource['doctype'], resource['name']) != (config.site(), run_id, doctype, name):
        policy.deny()
    if (snapshot['started_at_ms'], snapshot['expires_at_ms'], snapshot['owner_approval_sha256']) != (
            value['started_at_ms'], value['expires_at_ms'], value['owner_approval_sha256']):
        policy.deny()
    if not value['started_at_ms'] <= snapshot['created_at_ms'] < value['expires_at_ms']:
        policy.deny()
    if hashlib.sha256(cleanup_bytes(snapshot)).hexdigest() != row['payload_digest']:
        policy.deny()
    _adopted_jobs(snapshot)
    return row, snapshot


def _bind_cleanup(run_id, doc):
    value = dict(run(run_id), run_id=run_id)
    if not _cleanup_scope(value, doc):
        policy.deny()
    previous = _cleanup_row(run_id, doc.doctype, doc.name, lock=True)
    if previous:
        row, snapshot = _verify_cleanup(run_id, doc.doctype, doc.name)
        if storage.row(storage.INBOX, storage.identity('acceptance-delete', row['name'])):
            policy.deny()  # A consumed document identity cannot be recreated.
        if snapshot['resource'] != _cleanup_resource(run_id, doc):
            policy.deny()
        return row
    snapshot = {'resource': _cleanup_resource(run_id, doc), 'created_at_ms': storage.now_ms(),
        'started_at_ms': value['started_at_ms'], 'expires_at_ms': value['expires_at_ms'],
        'owner_approval_sha256': value['owner_approval_sha256']}
    name = storage.identity('acceptance-cleanup', run_id, doc.doctype, doc.name)
    values = dict(site=config.site(), record_kind='acceptance-cleanup', event_id=name,
        cursor=run_id, creation_metadata_json=cleanup_bytes(_cleanup_signature(snapshot)).decode(),
        payload_digest=hashlib.sha256(cleanup_bytes(snapshot)).hexdigest(), fence=0,
        committed_at=storage.utc(snapshot['created_at_ms']))
    if storage.hook_row_size({**values, 'committed_at': snapshot['created_at_ms']}) > 2048:
        policy.deny()
    storage.insert(storage.INBOX, name, **values)
    return storage.row(storage.INBOX, name)


def bind_cleanup(run_id, doctype, name):
    """Bench-only pre-bind for initial enrollments; creation hooks bind new rows.

    The caller owns commit. Never call begin_fresh/commit inside a document hook.
    """
    require_operator()
    run(run_id)
    previous = _cleanup_row(run_id, doctype, name)  # Validate closed selectors before get_doc.
    if previous and not storage.row(doctype, name, lock=True):
        # Resume committed cleanup, including pre-roll intents. Never recreate
        # a File or rewrite its signed window/consumption to finish a receipt.
        row, _ = _verify_cleanup(run_id, doctype, name, lock=True)
        if not _delete_receipt(run_id, row, 'acceptance-delete', lock=True):
            policy.deny()
        return cleanup_intent(run_id, doctype, name)
    doc = frappe.get_doc(doctype, name)
    _bind_cleanup(run_id, doc)
    return cleanup_intent(run_id, doctype, name)


def cleanup_created(doc, method=None):  # noqa: ARG001 - tiny native after_insert hook
    matches = [(run_id, value) for run_id, value in runs().items()
               if _cleanup_scope(dict(value, run_id=run_id), doc)]
    if len(matches) > 1:
        policy.deny()
    for run_id, _ in matches:
        _bind_cleanup(run_id, doc)


def _delete_receipt(run_id, intent, kind, *, lock=False):
    receipt = storage.row(storage.INBOX, storage.identity(kind, intent['name']), lock=lock)
    if receipt:
        result_ids = {intent['name'] + ':' + kind.removeprefix('acceptance-')}
        # Preserve consumed pre-fix intents without rewriting their audit rows.
        if kind == 'acceptance-delete':
            result_ids.add(intent['name'])
        if (receipt['site'] != config.site() or receipt['record_kind'] != kind
                or receipt['event_id'] != receipt['name'] or receipt['cursor'] != run_id
                or receipt['payload_digest'] != intent['payload_digest'] or receipt['result_id'] not in result_ids):
            policy.deny()
    return receipt


def cleanup_deleting(doc, method=None):  # noqa: ARG001 - tiny on_trash hook, same native TX
    for run_id, value in runs().items():
        row = _cleanup_row(run_id, doc.doctype, doc.name, lock=True)
        if not row and not _cleanup_scope(dict(value, run_id=run_id), doc):
            continue
        row, snapshot = _verify_cleanup(run_id, doc.doctype, doc.name, lock=True)
        if snapshot['resource'] != _cleanup_resource(run_id, doc):
            policy.deny()
        name = storage.identity('acceptance-delete', row['name'])
        if not _delete_receipt(run_id, row, 'acceptance-delete', lock=True):
            storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-delete', event_id=name,
                cursor=run_id, result_id=row['name'] + ':delete', payload_digest=row['payload_digest'], fence=0,
                committed_at=storage.utc(storage.now_ms()))


def cleanup_intent(run_id, doctype, name):
    row, snapshot = _verify_cleanup(run_id, doctype, name)
    # adoption_id is private journal metadata; retain the frozen collector schema.
    public = {key: value for key, value in snapshot.items() if key != 'adoption_id'}
    return {**public, 'intent_id': row['name'], 'intent_sha256': row['payload_digest']}


def _delete_catalogs(doctype, name):
    """Include retired/never-sent versions: absence still needs writer proof."""
    if doctype != 'File':
        return []
    candidates = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'event_type': 'catalog', 'source_id': name},
        fields=['payload_json'], limit_page_length=101)
    if len(candidates) > 100:
        policy.deny()
    return sorted([CatalogEvent.model_validate_json(row['payload_json']).catalog.resource.model_dump(mode='json')
                   for row in candidates], key=cleanup_bytes)


def _delete_vaults(snapshot, resources):
    jobs = set(snapshot['job_ids'])
    found = frappe.get_all(storage.VAULT, filters={'site': config.site()},
        fields=['name', 'job_id', 'manifest_json', 'owner_pseudonym'], limit_page_length=1001)
    if len(found) > 1000:
        policy.deny()
    return [r for r in found if r['job_id'] in jobs or any(d.get('resource') in resources
        for d in json.loads(r['manifest_json']).get('dependencies', []))]


def native_delete(run_id, doctype, name):
    """Read-only exact native observation. Missing intent/commit/absence refuses.

    The operator relay signs this with its existing native authority. Host3
    joins it to separately writer-signed cleanup; this alone is NOT completion.
    """
    row, snapshot = _verify_cleanup(run_id, doctype, name)
    consumed = _delete_receipt(run_id, row, 'acceptance-delete')
    if not consumed or storage.row(doctype, name, lock=True):
        policy.deny()
    resources = _delete_catalogs(doctype, name)
    # Enrollment removal is permission revocation, not deletion of every answer
    # this principal ever owned. Only the explicit held canary jobs belong to
    # this drill's derivative cleanup; baseline lifecycle receipts remain.
    cleaned = _delete_receipt(run_id, row, 'acceptance-cleaned')
    adopted = _adopted_jobs(snapshot)
    job_ids = (json.loads(cleaned['creation_metadata_json'])['job_ids'] if cleaned else adopted if adopted is not None else
        sorted({r['job_id'] for r in rows('acceptance-hold', cursor=run_id)
               if doctype == 'LMS Enrollment' and r['stream_owner'] == snapshot['resource']['owner_pseudonym']}))
    snapshot = {**snapshot, 'job_ids': job_ids}
    return {**cleanup_intent(run_id, doctype, name), 'run_id': run_id, 'tombstone_id': consumed['name'],
        'deleted_at_ms': storage.milliseconds(consumed['committed_at']), 'native_absent': True,
        'resources': resources, 'job_ids': job_ids, 'vault_count': len(_delete_vaults(snapshot, resources)), 'observed_at_ms': storage.now_ms(),
        'writer_receipt_id': cleaned['checkpoint_id'] if cleaned else None,
        'native_cleanup_at_ms': storage.milliseconds(cleaned['committed_at']) if cleaned else None}


def purge_delete_vaults(run_id, doctype, name, writer_evidence):
    """Bench-only final cleanup, after independent writer receipts are available.

    Enrollment revocation never removes shared course vectors. File resources
    must already carry the normal native catalog tombstones. Originals stay.
    """
    require_operator()
    observed = native_delete(run_id, doctype, name)
    writer = _verify_delete_writer(run_id, observed, writer_evidence)
    for resource in observed['resources']:
        if not frappe.db.exists(storage.TOMBSTONE, {'site': config.site(), 'scope_id': resource['resource_id']}):
            policy.deny()
    for row in _delete_vaults(observed, observed['resources']):
        frappe.db.delete(storage.VAULT, {'name': row['name'], 'site': config.site()})
    cleaned = storage.identity('acceptance-cleaned', observed['intent_id'])
    saved = storage.row(storage.INBOX, cleaned, lock=True)
    if saved and saved['checkpoint_id'] != writer['writer_receipt_id']:
        policy.deny()
    if not saved:
        storage.insert(storage.INBOX, cleaned, site=config.site(), record_kind='acceptance-cleaned', event_id=cleaned,
            cursor=run_id, result_id=observed['intent_id'] + ':cleaned', checkpoint_id=writer['writer_receipt_id'],
            payload_digest=observed['intent_sha256'], creation_metadata_json=cleanup_bytes({'job_ids': observed['job_ids']}).decode(),
            fence=0, committed_at=storage.utc(storage.now_ms()))
    frappe.db.commit()
    return native_delete(run_id, doctype, name)


def _verify_delete_writer(run_id, observed, evidence):
    """Verify the existing writer Ed25519 authority BEFORE native erasure.

    Pass the CollectorStore on-disk frame through the operator relay; neither
    private writer keys nor native credentials are installed on Host3's API.
    """
    value = run(run_id)
    try:
        frame = evidence['observation']
        keys = config.keyring('assistant_acceptance_observer_public_key_file')
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(keys['writer'], validate=True))
        key.verify(base64.b64decode(evidence['signature'], validate=True),
                   b'acceptance-observation-v2\0' + cleanup_bytes(frame))
        expected = {'run_id': run_id, 'doctype': observed['resource']['doctype'], 'name': observed['resource']['name']}
        release = value.get('release_commit')
        if (not isinstance(release, str) or not re.fullmatch('[0-9a-f]{40}', release)
                or frame['release_commit'] != release or frame['kind'] != 'delete_writer'
                or frame['selectors'] != expected or frame['site'] != config.site()
                or not observed['deleted_at_ms'] <= frame['observed_at_ms'] <= storage.now_ms() < frame['expires_at_ms'] <= observed['expires_at_ms']):
            policy.deny()
        resource = observed['resource']
        student = value['student_a']
        if resource['doctype'] == 'LMS Enrollment' and resource['owner_pseudonym'] == policy.opaque('owner', value['student_b']):
            student = value['student_b']
        channel = value['channel_a'] if student == value['student_a'] else value['channel_b']
        if (frame['owner_pseudonym'], frame['channel_id']) != (policy.opaque('owner', student), channel):
            policy.deny()
        writer = frame['payload']
        if any(writer.get(k) != observed[k] for k in ('run_id', 'resource', 'intent_id', 'intent_sha256', 'tombstone_id',
                                                     'deleted_at_ms', 'expires_at_ms', 'resources', 'job_ids')):
            policy.deny()
        if (any(writer.get(k) is not True for k in ('writer_fenced', 'producers_drained', 'readback_verified'))
                or any(type(writer.get(k)) is not int or writer[k] != 0 for k in ('vector_count', 'text_count'))
                or not isinstance(writer.get('writer_receipt_id'), str) or not writer['writer_receipt_id']
                or type(writer.get('writer_cleanup_at_ms')) is not int
                or not observed['deleted_at_ms'] <= writer['writer_cleanup_at_ms'] <= frame['observed_at_ms']):
            policy.deny()
        if 'absence_verified' in writer or 'absence_evidence' in writer:
            blocks = writer.get('absence_evidence')
            if writer.get('absence_verified') is not True or not isinstance(blocks, list) or not 0 < len(blocks) <= 100:
                policy.deny()
            count_keys = {'catalog_count', 'job_count', 'text_count', 'encrypted_chunk_count', 'in_flight_writers', 'unknown_writers'}
            for block in blocks:
                counts = block['counts']
                if (set(block) != {'resource', 'counts'} or block['resource'] not in observed['resources']
                        or set(counts) != count_keys | {'vector_counts'}
                        or any(type(counts[k]) is not int or counts[k] != 0 for k in count_keys)
                        or not isinstance(counts['vector_counts'], dict) or not counts['vector_counts']
                        or any(not isinstance(k, str) or not k or type(v) is not int or v != 0 for k, v in counts['vector_counts'].items())):
                    policy.deny()
        return writer
    except (KeyError, TypeError, ValueError, InvalidSignature):
        policy.deny()


def commission_delete(run_id):
    """Bench-only, idempotent preparation of initial enrollment cleanup intents.

    Call after begin_run, before any live DELETE. Restored enrollments and fresh
    Files bind in their creation TX; this handles the two pre-existing rows.
    No baseline reset, inference, network, queue or permission is introduced.
    """
    require_operator()
    value = run(run_id)
    if not re.fullmatch('[0-9a-f]{40}', value.get('release_commit', '')):
        policy.deny()
    events = frappe.get_hooks('doc_events', {}) or {}
    for doctype in ('File', 'LMS Enrollment'):
        for event, handler in (('after_insert', 'cleanup_created'), ('on_trash', 'cleanup_deleting')):
            if 'raven_chat_bridge.commissioning.' + handler not in set(_strings(events.get(doctype, {}).get(event))):
                policy.deny()
    keys = config.keyring('assistant_acceptance_observer_public_key_file')
    Ed25519PublicKey.from_public_bytes(base64.b64decode(keys['writer'], validate=True))
    intents = []
    for member in (value['student_a'], value['student_b']):
        found = frappe.get_all('LMS Enrollment', filters={'course': value['course'], 'member': member},
            fields=['name'], limit_page_length=2)
        if len(found) != 1:
            policy.deny()
        intents.append(bind_cleanup(run_id, 'LMS Enrollment', found[0]['name'])['intent_id'])
    frappe.db.commit()
    return {'run_id': run_id, 'revision': 'delete-completion-v1', 'hooks': ['purge', 'delete'],
        'cleanup_course_id': policy.opaque('course', value['course']), 'intent_ids': intents}



def cleanup_inventory(run_id):
    """Operator-local discovery, including failed setup before index-ready.

    No polling error is generated for a still-present document. Hooks own the
    intent and consumption; this GET only projects their committed metadata.
    """
    run(run_id)
    found = []
    for row in rows('acceptance-cleanup', cursor=run_id):
        saved = storage.row(storage.INBOX, row['name'])
        resource = json.loads(saved['creation_metadata_json'])['snapshot']['resource']
        intent = cleanup_intent(run_id, resource['doctype'], resource['name'])
        consumed = storage.row(storage.INBOX, storage.identity('acceptance-delete', row['name']))
        deletion = (native_delete(run_id, resource['doctype'], resource['name'])
                    if consumed and not storage.row(resource['doctype'], resource['name'], lock=True) else None)
        found.append({'intent': intent, 'deletion': deletion})
    return {'run_id': run_id, 'intents': found}


# Orphan recovery is a separate, operator-only authority transition. Expired
# intents are verified as historical evidence, never accepted for DELETE.
ORPHAN_DOMAIN = b'assistant-orphan-adoption-v1\0'


def _orphan_refuse(reason):
    raise frappe.PermissionError(reason)


def _run_descriptor(run_id, value):
    return {'run_id': run_id, 'site': value['site'],
        'started_at_ms': value['started_at_ms'], 'expires_at_ms': value['expires_at_ms'],
        'owner_approval_sha256': value['owner_approval_sha256'],
        'scope': {key: policy.opaque(key, value[key]) for key in
            ('course', 'chapter', 'lesson', 'student_a', 'student_b', 'channel_a', 'channel_b')}}


def _orphan_seal(snapshot, key_id=None):
    ring = config.keyring('assistant_cleanup_intent_keyring_file')
    key_id = ring['active_key_id'] if key_id is None else key_id
    key = base64.b64decode(ring['keys'][key_id], validate=True)
    if len(key) != 32:
        policy.deny()
    return {'key_id': key_id, 'snapshot': snapshot,
        'signature': hmac.new(key, ORPHAN_DOMAIN + cleanup_bytes([key_id, snapshot]), hashlib.sha256).hexdigest()}


def _orphan_read(row):
    try:
        if not row or row['site'] != config.site():
            _orphan_refuse('orphan_not_acceptance')
        sealed = json.loads(row['creation_metadata_json'])
        expected = _orphan_seal(sealed['snapshot'], sealed['key_id'])
        if sealed != expected:
            _orphan_refuse('orphan_not_acceptance')
        return sealed['snapshot']
    except (KeyError, ValueError, TypeError):
        _orphan_refuse('orphan_not_acceptance')


def _orphan_disabled():
    if any(config.enabled(key) for key in ('assistant_generation_enabled',
            'assistant_general_answer_enabled', 'assistant_library_push_enabled')):
        _orphan_refuse('orphan_not_disarmed')


def _disarm_chain(run_id):
    """Follow append-only corrections under the locked permanent disarm slot."""
    name = storage.identity('acceptance-disarmed', run_id)
    previous = None
    for _ in range(1000):
        row = storage.row(storage.INBOX, name, lock=True)
        if not row:
            return previous, name
        try:
            snapshot = _orphan_read(row)
        except frappe.PermissionError:
            _orphan_refuse('disarm_signature_invalid')
        if snapshot.get('run_id') != run_id:
            _orphan_refuse('orphan_other_scope')
        if previous:
            if (snapshot.get('previous_record_sha256') != hashlib.sha256(cleanup_bytes(previous)).hexdigest()
                    or any(snapshot.get(key) != previous.get(key) for key in
                        ('run_id', 'site', 'started_at_ms', 'expires_at_ms', 'owner_approval_sha256', 'scope'))):
                _orphan_refuse('orphan_other_scope')
        previous = snapshot
        name = storage.identity('acceptance-disarmed', run_id, hashlib.sha256(cleanup_bytes(snapshot)).hexdigest())
    _orphan_refuse('orphan_other_scope')


def _disarm_actor(snapshot, operator, run_id, value):
    if snapshot.get('operator') == operator:
        return
    # A role name or Administrator alone is never an owner approval. The owner
    # signs the exact historical seal and the fresh run's approval digest.
    try:
        approval = value['disarm_administrator_approval']
        action = approval['action']
        expected = {'run_id': run_id, 'disarmed_run_id': snapshot['run_id'], 'site': config.site(),
            'administrator': snapshot['operator'], 'owner_approval_sha256': value['owner_approval_sha256'],
            'disarm_record_sha256': hashlib.sha256(cleanup_bytes(snapshot)).hexdigest()}
        if action != expected:
            _orphan_refuse('disarm_actor_unknown')
        key = config.keyring('assistant_acceptance_adoption_public_key_file')['owner']
        Ed25519PublicKey.from_public_bytes(base64.b64decode(key, validate=True)).verify(
            base64.b64decode(approval['signature'], validate=True),
            b'assistant-disarm-actor-v1\0' + cleanup_bytes(action))
    except (KeyError, TypeError, ValueError, InvalidSignature, OSError):
        _orphan_refuse('disarm_actor_unknown')


def disarm_orphan_run(run_id):
    """Bench only. Journal an expired run after controllers/leases are removed.

    Native kill switches are observed here; the operator must independently
    stop its external controllers. No expiry or historical receipt is edited.
    """
    require_operator()
    _orphan_disabled()
    previous, name = _disarm_chain(run_id)
    if previous:
        if storage.now_ms() < previous['expires_at_ms']:
            _orphan_refuse('run_not_expired')
        if previous['operator'] == policy.opaque('owner', frappe.session.user):
            return previous
        # Correct only the actor, never the historical scope, approval or window.
        snapshot = {**previous, 'operator': policy.opaque('owner', frappe.session.user),
            'disarmed_at_ms': storage.now_ms(),
            'previous_record_sha256': hashlib.sha256(cleanup_bytes(previous)).hexdigest()}
        storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-disarmed',
            event_id=name, cursor=run_id, fence=0, creation_metadata_json=cleanup_bytes(_orphan_seal(snapshot)).decode(),
            committed_at=storage.utc(storage.now_ms()))
        frappe.db.commit()
        return snapshot
    value = frappe.conf.get('assistant_acceptance_runs', {}).get(run_id, {})
    start = value.get('started_at_ms')
    value = _runs_at(start).get(run_id) if type(start) is int else None
    if value is None:
        _orphan_refuse('orphan_other_scope')
    if storage.now_ms() < value['expires_at_ms']:
        _orphan_refuse('run_not_expired')
    snapshot = {**_run_descriptor(run_id, value), 'disarmed_at_ms': storage.now_ms(),
        'operator': policy.opaque('owner', frappe.session.user)}
    baseline = storage.row(storage.INBOX, storage.identity('acceptance-errors', run_id))
    if baseline and baseline.get('creation_metadata_json'):
        if _orphan_read(baseline) != _run_descriptor(run_id, value):
            _orphan_refuse('orphan_other_scope')
    storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-disarmed',
        event_id=name, cursor=run_id, fence=0, creation_metadata_json=cleanup_bytes(_orphan_seal(snapshot)).decode(),
        committed_at=storage.utc(storage.now_ms()))
    frappe.db.commit()
    return snapshot


def _orphan_card_creation(card):
    # verify_creation_metadata verifies this exact immutable ledger signature;
    # the projected native field alone is never sufficient provenance.
    name = storage.identity('card-creation', config.site(), card['name'],
        hashlib.sha256(card['text'].encode()).hexdigest())
    row = storage.row(storage.INBOX, name, lock=True)
    try:
        return json.loads(row['creation_metadata_json'])['snapshot']['created_at_ms']
    except (KeyError, TypeError, ValueError):
        _orphan_refuse('orphan_not_acceptance')


def _orphan_children(old):
    children = []
    for marker in rows('acceptance-source', cursor=old['run_id']):
        source = storage.row('Raven Message', marker['native_source_id'], lock=True)
        if not source:
            _orphan_refuse('orphan_not_acceptance')
        channel = source.get('channel_id')
        if (policy.opaque('student_a', source['owner']) != old['scope']['student_a']
                or policy.opaque('channel_a', channel) != old['scope']['channel_a']
                or marker['stream_owner'] != policy.opaque('owner', source['owner'])
                or marker['stream_channel'] != channel
                or storage.microseconds(source['modified']) != marker['source_revision']
                or not old['started_at_ms'] <= storage.milliseconds(source['creation']) < old['expires_at_ms']
                or not old['started_at_ms'] <= storage.milliseconds(marker['committed_at']) < old['expires_at_ms']):
            _orphan_refuse('orphan_other_scope')
        receipts = rows('receipt', job_id=marker['job_id'], source_revision=marker['source_revision'])
        if len(receipts) != 1:
            _orphan_refuse('orphan_not_acceptance')
        receipt = receipts[0]
        card = storage.row('Raven Message', receipt['card_id'], lock=True)
        vault = storage.row(storage.VAULT, receipt['vault_id'], lock=True)
        if (not card or not vault or vault['job_id'] != marker['job_id'] or vault['site'] != config.site()
                or vault['source_id'] != source['name'] or vault['channel_id'] != channel
                or vault['owner_pseudonym'] != marker['stream_owner']
                or receipt['card_id'] != storage.identity('card', marker['job_id'], marker['source_revision'])
                or card['channel_id'] != channel
                or not old['started_at_ms'] <= storage.milliseconds(receipt['committed_at']) < old['expires_at_ms']
                or not old['started_at_ms'] <= storage.milliseconds(vault['created_at']) < old['expires_at_ms']):
            _orphan_refuse('orphan_not_acceptance')
        ui_actions.verify_creation_metadata(card)
        created = _orphan_card_creation(card)
        if not old['started_at_ms'] <= created < old['expires_at_ms']:
            _orphan_refuse('orphan_not_acceptance')
        children.append({'job_id': marker['job_id'], 'source_id': source['name'],
            'source_revision': marker['source_revision'], 'card_id': card['name'], 'vault_id': vault['name']})
    return sorted(children, key=cleanup_bytes)


def _adoption_chain(expired_run_id):
    # Lock the immutable root before following deterministic successor slots.
    # Concurrent transfers serialize here; no mutable head or history rewrite.
    name = storage.identity('acceptance-adoption', expired_run_id)
    chain = []
    seen = {expired_run_id}
    while True:
        row = storage.row(storage.INBOX, name, lock=True)
        if not row:
            return chain, name
        try:
            snapshot = _orphan_read(row)
        except frappe.PermissionError:
            _orphan_refuse('adoption_signature_invalid')
        previous = chain[-1][1]['new_run_id'] if chain else expired_run_id
        if (snapshot['old_run_id'] != expired_run_id or snapshot['new_run_id'] in seen
                or (chain and (snapshot.get('previous_run_id') != previous
                    or snapshot.get('previous_record_sha256') != hashlib.sha256(
                        cleanup_bytes(chain[-1][1])).hexdigest()))):
            _orphan_refuse('orphan_other_scope')
        chain.append((name, snapshot))
        seen.add(snapshot['new_run_id'])
        if len(chain) >= 1000:
            _orphan_refuse('orphan_other_scope')
        name = storage.identity('acceptance-adoption', expired_run_id, snapshot['new_run_id'])


def _adoption_actor(snapshot, operator, run_id, value):
    if snapshot.get('operator') == operator:
        return
    # Owner approval pins the historical actor and exact immutable record,
    # scoped to this fresh run; administrator roles alone grant nothing.
    try:
        approval = value['adoption_administrator_approval']
        action = approval['action']
        expected = {'run_id': run_id, 'old_run_id': snapshot['old_run_id'],
            'adopted_run_id': snapshot['new_run_id'], 'site': config.site(),
            'administrator': snapshot['operator'], 'owner_approval_sha256': value['owner_approval_sha256'],
            'adoption_record_sha256': hashlib.sha256(cleanup_bytes(snapshot)).hexdigest()}
        if action != expected:
            _orphan_refuse('adoption_actor_unknown')
        key = config.keyring('assistant_acceptance_adoption_public_key_file')['owner']
        Ed25519PublicKey.from_public_bytes(base64.b64decode(key, validate=True)).verify(
            base64.b64decode(approval['signature'], validate=True),
            b'assistant-adoption-actor-v1\0' + cleanup_bytes(action))
    except (KeyError, TypeError, ValueError, InvalidSignature, OSError):
        _orphan_refuse('adoption_actor_unknown')


def _adoption_binding(old, chain, run_id, value):
    if not chain:
        return old
    latest = chain[-1][1]
    _adoption_actor(latest, old['operator'], run_id, value)
    bound = latest['new_run_id']
    previous, _ = _disarm_chain(bound)
    if bound in runs():
        _orphan_refuse('orphan_bound_to_live_run')
    if not previous:
        _orphan_refuse('orphan_not_disarmed')
    _disarm_actor(previous, old['operator'], run_id, value)
    baseline = storage.row(storage.INBOX, storage.identity('acceptance-errors', bound), lock=True)
    descriptor = {key: previous[key] for key in
        ('run_id', 'site', 'started_at_ms', 'expires_at_ms', 'owner_approval_sha256', 'scope')}
    if (_orphan_read(baseline) != descriptor or previous['run_id'] != bound
            or previous['scope'] != old['scope'] or previous['site'] != old['site']
            or storage.now_ms() < previous['expires_at_ms']):
        _orphan_refuse('orphan_other_scope')
    return previous


def orphan_inventory(run_id, expired_run_id):
    """Bench-only dry run. Return bounded IDs/digests; never content or keys."""
    require_operator()
    _orphan_disabled()
    value = run(run_id)
    chain, _ = _adoption_chain(expired_run_id)
    if expired_run_id in runs():
        _orphan_refuse('orphan_bound_to_live_run')
    old, _ = _disarm_chain(expired_run_id)
    if not old:
        _orphan_refuse('orphan_not_disarmed')
    if storage.now_ms() < old['expires_at_ms'] or old['run_id'] == run_id:
        _orphan_refuse('run_not_expired')
    current = _run_descriptor(run_id, value)
    if current['scope'] != old['scope'] or current['site'] != old['site']:
        _orphan_refuse('orphan_other_scope')
    operator = policy.opaque('owner', frappe.session.user)
    _disarm_actor(old, operator, run_id, value)
    old = {**old, 'operator': operator}  # File/transfer ownership stays with the acceptance operator.
    bound = _adoption_binding(old, chain, run_id, value)
    if (current['owner_approval_sha256'] == bound['owner_approval_sha256']
            or current['started_at_ms'] < bound['expires_at_ms']):
        _orphan_refuse('adoption_unapproved')
    baseline = storage.row(storage.INBOX, storage.identity('acceptance-errors', run_id))
    if not baseline or not baseline.get('creation_metadata_json') or _orphan_read(baseline) != current:
        _orphan_refuse('adoption_unapproved')
    lesson = storage.row('Course Lesson', value['lesson'], lock=True)
    if not lesson or (lesson.get('course'), lesson.get('chapter')) != (value['course'], value['chapter']):
        _orphan_refuse('orphan_other_scope')
    files = []
    for item in rows('acceptance-cleanup', cursor=expired_run_id):
        saved = storage.row(storage.INBOX, item['name'], lock=True)
        raw = json.loads(saved['creation_metadata_json'])['snapshot']['resource']
        if raw['doctype'] != 'File':
            continue  # Never adopt baseline enrollment/native resources.
        row, snapshot = _verify_cleanup_value(expired_run_id, 'File', raw['name'], expired_value=old, lock=True)
        file = storage.row('File', raw['name'], lock=True)
        if (not file or file.get('file_name') != 'acceptance-' + expired_run_id + '.pdf'
                or file.get('is_private') != 1 or policy.opaque('owner', file.get('owner')) != old['operator']
                or not old['started_at_ms'] <= storage.milliseconds(file['creation']) < old['expires_at_ms']
                or _delete_receipt(expired_run_id, row, 'acceptance-delete', lock=True)):
            _orphan_refuse('orphan_not_acceptance')
        if (file.get('attached_to_doctype') != 'Course Lesson' or file.get('attached_to_name') != value['lesson']):
            _orphan_refuse('orphan_other_scope')
        files.append({'doctype': 'File', 'name': file['name'], 'intent_sha256': row['payload_digest']})
    if len(files) != 1:
        _orphan_refuse('orphan_not_acceptance')
    inventory = {'old_run_id': expired_run_id, 'new_run_id': run_id, 'scope': current['scope'],
        'files': sorted(files, key=cleanup_bytes), 'children': _orphan_children(old)}
    if chain:
        inventory.update(previous_run_id=bound['run_id'],
            previous_record_sha256=hashlib.sha256(cleanup_bytes(chain[-1][1])).hexdigest(),
            adoption_chain=[expired_run_id] + [record['new_run_id'] for _, record in chain])
    return {**inventory, 'inventory_sha256': hashlib.sha256(cleanup_bytes(inventory)).hexdigest()}


def _adoption_record(run_id, expired_run_id):
    chain, _ = _adoption_chain(expired_run_id)
    if not chain or chain[-1][1]['new_run_id'] != run_id:
        _orphan_refuse('orphan_other_scope')
    return chain[-1]


def adopt_orphans(run_id, expired_run_id, approval):
    """Bench only; fresh owner Ed25519 approval pins the dry-run inventory."""
    require_operator()
    _orphan_disabled()
    value = run(run_id)
    # Retry returns the immutable transfer, even after DELETE removed the File.
    chain, name = _adoption_chain(expired_run_id)
    if chain and chain[-1][1]['new_run_id'] == run_id:
        _, snapshot = _adoption_record(run_id, expired_run_id)
        baseline = storage.row(storage.INBOX, storage.identity('acceptance-errors', run_id), lock=True)
        if (snapshot['operator'] != policy.opaque('owner', frappe.session.user)
                or _orphan_read(baseline) != _run_descriptor(run_id, value)
                or snapshot['approval_sha256'] != hashlib.sha256(cleanup_bytes(approval)).hexdigest()):
            _orphan_refuse('adoption_unapproved')
        return snapshot
    inventory = orphan_inventory(run_id, expired_run_id)
    try:
        action = approval['action']
        key = config.keyring('assistant_acceptance_adoption_public_key_file')['owner']
        Ed25519PublicKey.from_public_bytes(base64.b64decode(key, validate=True)).verify(
            base64.b64decode(approval['signature'], validate=True), ORPHAN_DOMAIN + cleanup_bytes(action))
        if (set(action) != {'old_run_id', 'new_run_id', 'inventory_sha256', 'owner_approval_sha256',
                'starts_at_ms', 'expires_at_ms', 'original_file'}
                or any(action[k] != inventory[k] for k in ('old_run_id', 'new_run_id', 'inventory_sha256'))
                or action['owner_approval_sha256'] != value['owner_approval_sha256']
                or not value['started_at_ms'] <= action['starts_at_ms'] <= storage.now_ms() < action['expires_at_ms'] == value['expires_at_ms']):
            _orphan_refuse('adoption_unapproved')
        original = action['original_file']
        if chain and original != chain[-1][1]['original_file']:
            _orphan_refuse('orphan_other_scope')
        if set(original) != {'name', 'sha256', 'attached_to_field'} or original['name'] in {f['name'] for f in inventory['files']}:
            _orphan_refuse('orphan_not_acceptance')
        _orphan_original(original)
    except _FileContentNotBytes:
        _orphan_refuse('file_content_not_bytes: binary File accessor required')
    except (KeyError, TypeError, ValueError, InvalidSignature, OSError):
        _orphan_refuse('adoption_unapproved')
    snapshot = {**inventory, 'original_file': original, 'adopted_at_ms': storage.now_ms(),
        'approval_sha256': hashlib.sha256(cleanup_bytes(approval)).hexdigest(),
        'operator': policy.opaque('owner', frappe.session.user)}
    storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-adoption', event_id=name,
        cursor=run_id, fence=0, creation_metadata_json=cleanup_bytes(_orphan_seal(snapshot)).decode(),
        committed_at=storage.utc(storage.now_ms()))
    for file in inventory['files']:
        intent = {'resource': {'site': config.site(), 'run_id': run_id, 'doctype': 'File', 'name': file['name']},
            'created_at_ms': storage.now_ms(), 'started_at_ms': value['started_at_ms'],
            'expires_at_ms': value['expires_at_ms'], 'owner_approval_sha256': value['owner_approval_sha256'],
            'adoption_id': name}
        identity = storage.identity('acceptance-cleanup', run_id, 'File', file['name'])
        if storage.row(storage.INBOX, identity, lock=True):
            _orphan_refuse('orphan_other_scope')
        storage.insert(storage.INBOX, identity, site=config.site(), record_kind='acceptance-cleanup', event_id=identity,
            cursor=run_id, fence=0, creation_metadata_json=cleanup_bytes(_cleanup_signature(intent)).decode(),
            payload_digest=hashlib.sha256(cleanup_bytes(intent)).hexdigest(), committed_at=storage.utc(storage.now_ms()))
    frappe.db.commit()
    return snapshot


def _adopted_jobs(snapshot):
    if 'adoption_id' not in snapshot:
        return None
    record = _orphan_read(storage.row(storage.INBOX, snapshot['adoption_id'], lock=True))
    resource = snapshot['resource']
    current = _run_descriptor(resource['run_id'], run(resource['run_id']))
    baseline = storage.row(storage.INBOX, storage.identity('acceptance-errors', resource['run_id']))
    if _orphan_read(baseline) != current:
        _orphan_refuse('adoption_unapproved')
    if (record['scope'] != current['scope']
            or record['new_run_id'] != resource['run_id']
            or resource['name'] not in {f['name'] for f in record['files']}):
        _orphan_refuse('orphan_other_scope')
    return sorted({child['job_id'] for child in record['children']})


def _orphan_original(original, *, lesson=None):
    if not storage.row('File', original['name'], lock=True):
        _orphan_refuse('orphan_other_scope')
    file = frappe.get_doc('File', original['name'])
    attachment = tuple(getattr(file, key, None) for key in ('attached_to_doctype', 'attached_to_name', 'attached_to_field'))
    attachment_ok = not any(attachment) or (lesson is not None
        and attachment == ('Course Lesson', lesson, original['attached_to_field']))
    if (file.is_private != 1 or original['attached_to_field'] not in ('content', 'body')
            or not attachment_ok
            or hashlib.sha256(_file_content_bytes(file)).hexdigest() != original['sha256']):
        _orphan_refuse('orphan_other_scope')
    return file


def finish_orphan_adoption(run_id, expired_run_id, writer_evidence):
    """Bench only. Revalidate completion/purge before message cleanup + restore."""
    require_operator()
    _orphan_disabled()
    value = run(run_id)
    _, adopted = _adoption_record(run_id, expired_run_id)
    if len(adopted['files']) != 1:
        policy.deny()  # One exact canary File per restore; ambiguous inventories stay closed.
    file = adopted['files'][0]
    observed = native_delete(run_id, 'File', file['name'])
    writer = _verify_delete_writer(run_id, observed, writer_evidence)
    if (observed['writer_receipt_id'] != writer['writer_receipt_id']
            or observed['native_cleanup_at_ms'] is None or observed['vault_count'] != 0):
        _orphan_refuse('orphan_completion_required')
    try:
        original = _orphan_original(adopted['original_file'], lesson=value['lesson'])
    except _FileContentNotBytes:
        _orphan_refuse('file_content_not_bytes: binary File accessor required')
    # Verify all existing children before the first deletion. Card signatures
    # and source revision prevent reuse of a name from adopting changed content.
    targets = []
    for child in adopted['children']:
        if storage.row(storage.VAULT, child['vault_id']):
            _orphan_refuse('orphan_completion_required')
        source = storage.row('Raven Message', child['source_id'], lock=True)
        card = storage.row('Raven Message', child['card_id'], lock=True)
        if source and storage.microseconds(source['modified']) != child['source_revision']:
            _orphan_refuse('orphan_not_acceptance')
        if card:
            ui_actions.verify_creation_metadata(card)
        targets.extend(name for name, row in ((child['card_id'], card), (child['source_id'], source)) if row)
    for name in targets:
        frappe.delete_doc('Raven Message', name)
    if not original.attached_to_name:
        original.attached_to_doctype, original.attached_to_name = 'Course Lesson', value['lesson']
        original.attached_to_field = adopted['original_file']['attached_to_field']
        original.save()
    result = {'run_id': run_id, 'old_run_id': expired_run_id, 'restored': True,
        'writer_receipt_id': writer['writer_receipt_id'], 'purge_verified': True}
    name = storage.identity('acceptance-restored', expired_run_id)
    if not storage.row(storage.INBOX, name, lock=True):
        storage.insert(storage.INBOX, name, site=config.site(), record_kind='acceptance-restored', event_id=name,
            cursor=run_id, fence=0, creation_metadata_json=cleanup_bytes(_orphan_seal(result)).decode(),
            committed_at=storage.utc(storage.now_ms()))
    frappe.db.commit()
    return result


def prepare_orphan_adoption(run_id, expired_run_id):
    """Native deployment adapter: current approval/run anchors the disarm step."""
    require_operator()
    value = run(run_id)
    chain, _ = _adoption_chain(expired_run_id)
    bound = chain[-1][1]['new_run_id'] if chain else expired_run_id
    if chain and chain[-1][1]['operator'] != policy.opaque('owner', frappe.session.user):
        _orphan_refuse('orphan_not_acceptance')
    previous, _ = _disarm_chain(bound)
    if previous and (_run_descriptor(run_id, value)['scope'] != previous['scope']
            or previous['site'] != config.site()):
        _orphan_refuse('orphan_other_scope')
    return disarm_orphan_run(bound)
