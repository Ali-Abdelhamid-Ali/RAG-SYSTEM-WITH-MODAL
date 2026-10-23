"""Durable question-card metadata, scoped native realtime and reconnect reads."""
import base64
import hashlib
import hmac
import json

import frappe

from . import commissioning as acceptance
from . import config, events, policy, storage
from . import library_selection as general
from .v2_models import Binding, Deployment, PromptManifest, VersionPins

STATES = ('received', 'searching', 'warming', 'generating', 'deferred', 'ready', 'refused')


def identity(binding):
    return storage.identity('question-status', binding.job_id, binding.source_revision)


def payload(binding, row):
    return {'job_id': binding.job_id, 'channel_id': binding.channel_id, 'source_id': binding.source_id,
            'source_revision': binding.source_revision, 'sequence': row['fence'], 'status': row['outcome'],
            'card_id': row['card_id'], 'answer_id': row.get('vault_id'), 'answer_mode': row.get('stage') or 'grounded'}


def publish(binding, owner, state, *, backend_sequence=None, vault_id=None, answer_mode='grounded'):
    """Caller commits card, ledger and any Vault write atomically.

    Peers cannot signal ready. Replays/reordering never roll back a phase;
    sequence is allocated under the source/ledger lock and survives restarts.
    """
    if state not in STATES:
        policy.deny()
    policy.source(binding, owner)
    name = identity(binding)
    previous = storage.row(storage.INBOX, name, lock=True)
    if previous:
        if previous['outcome'] in ('ready', 'refused'):
            if state == 'ready' and previous['outcome'] == 'refused':
                policy.deny()
            return
        if backend_sequence is not None:
            observed = int(previous.get('cursor') or 0)
            if backend_sequence < observed or (backend_sequence == observed and previous['outcome'] != 'deferred'):
                return
        if previous['outcome'] == 'generating' and state in ('received', 'searching', 'warming'):
            return
        if previous['outcome'] == 'searching' and state == 'received':
            return
    if state == 'ready':
        saved = storage.row(storage.VAULT, vault_id, lock=True) if vault_id else None
        if not saved or saved['job_id'] != binding.job_id or saved['state'] != 'ready':
            policy.deny()
    card_id = storage.identity('card', binding.job_id, binding.source_revision)
    sequence = (previous['fence'] if previous else 0) + 1
    values = dict(site=config.site(), record_kind='question-status', event_id=name,
        job_id=binding.job_id, source_revision=binding.source_revision, stream_owner=binding.owner_pseudonym,
        stream_channel=binding.channel_id, outcome=state, card_id=card_id, vault_id=vault_id,
        stage=answer_mode,
        cursor=str(backend_sequence or (previous or {}).get('cursor') or 0), fence=sequence,
        committed_at=storage.utc(storage.now_ms()))
    if previous and previous['outcome'] == state:
        storage.update(storage.INBOX, name, {'cursor': values['cursor']})
        return
    if previous:
        storage.update(storage.INBOX, name, values)
    else:
        storage.insert(storage.INBOX, name, **values)
    card = {'type': 'assistant_question_reference', **payload(binding, values)}
    if answer_mode == 'general':
        card['warning'] = general.WARNING
    elif state == 'ready':
        # Retain the deployed four-key grounded reference card. Its complete
        # binding/sequence lives in the native ledger and realtime projection.
        card = {'type': 'assistant_answer_reference', 'answer_id': vault_id,
                'job_id': binding.job_id, 'status': 'ready'}
    text = json.dumps(card, ensure_ascii=False, separators=(',', ':'))
    metadata = creation_metadata(binding, owner, card_id, text, state, answer_mode, vault_id)
    # Raven uses content for plain-text rendering/search/notifications. Updating
    # through db.set_value bypasses its ORM content derivation, so both fields
    # must carry the same reference in the same write (never the Vault answer).
    projection = {'text': text, 'content': text, 'assistant_creation_metadata': metadata}
    if frappe.db.exists('Raven Message', card_id):
        existing = storage.row('Raven Message', card_id, lock=True)
        if not existing or existing['channel_id'] != binding.channel_id or not existing.get('is_bot_message'):
            policy.deny()
        with storage.trusted():
            storage.update('Raven Message', card_id, projection)
    else:
        bot = events.require_channel(owner, binding.channel_id)
        storage.insert('Raven Message', card_id, channel_id=binding.channel_id, is_bot_message=1,
            bot=bot.raven_user, message_type='Text', message_batch_id=card_id, **projection)
    # No text, labels, question or answer in the realtime event.
    cause = {'received': 'native-commit', 'searching': 'retrieval-start', 'generating': 'gateway-dispatch',
        'warming': 'upstream-warming', 'ready': 'vault-commit', 'refused': 'native-refusal', 'deferred': 'upstream-unavailable'}[state]
    if state == 'searching':
        sources = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'job_id': binding.job_id, 'event_type': 'submit'},
            fields=['payload_json'], limit_page_length=2)
        if len(sources) == 1 and json.loads(sources[0]['payload_json']).get('submit_metadata', {}).get('job', {}).get('scope', {}).get('contract') == 'course-question-v1':
            cause = 'catalog-check'
    acceptance.publish(binding, owner, payload(binding, values), cause=cause)


def snapshot(owner, channel_id):
    """No new endpoint: library_tree carries this freshly authorized projection."""
    events.require_channel(owner, channel_id)
    rows = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'native_owner': owner,
        'channel_id': channel_id, 'event_type': 'submit'}, fields=['name'], order_by='creation desc', limit_page_length=25)
    result = []
    for item in rows:
        job = storage.row(storage.OUTBOX, item['name'])
        binding = Binding(site=job['site'], owner_pseudonym=policy.opaque('owner', owner), channel_id=channel_id,
                          source_id=job['source_id'], source_revision=job['source_revision'], job_id=job['job_id'])
        try:
            policy.source(binding, owner)
        except frappe.PermissionError:
            continue  # Edited/deleted sources never revive their old card.
        row = storage.row(storage.INBOX, identity(binding))
        if row:
            result.append(payload(binding, row))
    return result


METADATA_FIELD = 'assistant_creation_metadata'
METADATA_DOMAIN = b'assistant-card-creation-v1\x00'
PROJECTION_KEYS = {'schema_version', 'policy_version', 'pins', 'flags', 'answer_mode',
                   'card_id', 'channel_id', 'text_digest'}


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _metadata_key(key_id=None):
    # Dedicated purpose/key mount. Never reuse transport, identity or Vault keys.
    ring = config.keyring('assistant_card_metadata_keyring_file')
    key_id = ring['active_key_id'] if key_id is None else key_id
    if not isinstance(key_id, str) or not key_id:
        policy.deny()
    key = base64.b64decode(ring['keys'][key_id], validate=True)
    if len(key) != 32:
        policy.deny()
    return key_id, key


def _seal(snapshot):
    key_id, key = _metadata_key()
    value = {'algorithm': 'hmac-sha256', 'key_id': key_id, 'snapshot': snapshot}
    return {**value, 'signature': hmac.new(key, METADATA_DOMAIN + _json(value).encode(), hashlib.sha256).hexdigest()}


def _verify(sealed, card):
    """Verify historical evidence without consulting today's flags or pins."""
    try:
        value = json.loads(sealed) if isinstance(sealed, str) else sealed
        if set(value) != {'algorithm', 'key_id', 'snapshot', 'signature'} or value['algorithm'] != 'hmac-sha256':
            policy.deny()
        _, key = _metadata_key(value['key_id'])
        signed = {k: value[k] for k in ('algorithm', 'key_id', 'snapshot')}
        expected = hmac.new(key, METADATA_DOMAIN + _json(signed).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, value['signature']):
            policy.deny()
        saved = value['snapshot']
        if (set(saved) != {'site', 'binding', 'projection', 'authorization_mode', 'deployment',
                          'created_at_ms', 'provenance_status', 'card_id', 'channel_id', 'text_digest'}
                or saved['site'] != config.site() or saved['card_id'] != card['name']
                or saved['channel_id'] != card['channel_id'] or saved['text_digest'] != _digest(card['text'])
                or type(saved['created_at_ms']) is not int or saved['created_at_ms'] <= 0):
            policy.deny()
        projection = saved['projection']
        if saved['provenance_status'] == 'legacy_unprovenanced':
            if projection != {'legacy_unprovenanced': True}:
                policy.deny()
            return value
        if saved['provenance_status'] != 'proven' or set(projection) != PROJECTION_KEYS:
            policy.deny()
        pins = VersionPins.model_validate(projection['pins'])
        Deployment.model_validate(saved['deployment'])
        binding = Binding.model_validate(saved['binding'])
        flags = projection['flags']
        if (type(projection['schema_version']) is not int or projection['schema_version'] != 1
                or projection['pins'] != pins.model_dump(mode='json')
                or projection['policy_version'] != pins.policy_version
                or projection['card_id'] != card['name'] or projection['channel_id'] != card['channel_id']
                or projection['text_digest'] != saved['text_digest']
                or projection['answer_mode'] not in ('grounded', 'general', 'refusal')
                or saved['authorization_mode'] not in ('fresh_reads', 'policy_locks')
                or set(flags) != {'assistant_generation_enabled', 'assistant_general_answer_enabled'}
                or any(type(flag) is not bool for flag in flags.values())
                or binding.site != saved['site'] or binding.channel_id != card['channel_id']
                or storage.identity('card', binding.job_id, binding.source_revision) != card['name']):
            policy.deny()
        return value
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        policy.deny()


def _metadata_id(card):
    return storage.identity('card-creation', config.site(), card['name'], _digest(card['text']))


def _save_creation(sealed, card):
    value = _verify(sealed, card)
    saved = value['snapshot']
    name = _metadata_id(card)
    previous = storage.row(storage.INBOX, name, lock=True)
    if previous:
        if json.loads(previous['creation_metadata_json']) != value:
            policy.deny()
    else:
        binding = saved['binding'] or {}
        storage.insert(storage.INBOX, name, site=config.site(), record_kind='card-creation', event_id=name,
            card_id=card['name'], stream_channel=card['channel_id'], job_id=binding.get('job_id'),
            source_revision=binding.get('source_revision'), stream_owner=binding.get('owner_pseudonym'),
            creation_metadata_json=_json(value), payload_digest=saved['text_digest'],
            outcome=saved['provenance_status'], fence=0, committed_at=storage.utc(saved['created_at_ms']))
    return _json(saved['projection'])


def creation_metadata(binding, owner, card_id, text, state, answer_mode, vault_id):
    """Append-only snapshots for each rendering of the durable status card.

    Nothing rewrites earlier creation evidence when the status/mode changes.
    The native field projects only the snapshot bound to the current exact text.
    """
    card = {'name': card_id, 'channel_id': binding.channel_id, 'text': text}
    if state == 'ready':
        vault = storage.row(storage.VAULT, vault_id, lock=True)
        raw = json.loads(vault['manifest_json'])
        raw.pop('_generation_provenance', None)
        manifest = PromptManifest.model_validate(raw)
        if (manifest.binding != binding or manifest.answer_mode != answer_mode or vault['card_id'] != card_id
                or vault['native_owner'] != owner or vault['state'] != 'ready'):
            policy.deny()
        pins, deployment = manifest.pins, manifest.deployment
    else:
        configured = frappe.conf.get('assistant_manifest_pins')
        if not isinstance(configured, dict) or set(configured) != {'pins', 'deployment'}:
            policy.deny()
        pins = VersionPins.model_validate(configured['pins'])
        deployment = Deployment.model_validate(configured['deployment'])
    current = storage.row(storage.POLICY, policy.policy_name())
    if not current or pins.policy_version != str(current['policy_version']):
        policy.deny()
    flags = {name: config.enabled(name) for name in ('assistant_generation_enabled', 'assistant_general_answer_enabled')}
    projection = dict(schema_version=1, policy_version=pins.policy_version, pins=pins.model_dump(mode='json'),
        flags=flags, answer_mode='refusal' if state == 'refused' else answer_mode,
        card_id=card_id, channel_id=binding.channel_id, text_digest=_digest(text))
    saved = dict(site=config.site(), binding=binding.model_dump(mode='json'), projection=projection,
        authorization_mode=config.authorization_mode(), deployment=deployment.model_dump(mode='json'),
        created_at_ms=storage.now_ms(), provenance_status='proven', card_id=card_id,
        channel_id=binding.channel_id, text_digest=_digest(text))
    sealed = _seal(saved)
    metadata = _save_creation(sealed, card)
    if state == 'ready':
        # Signed local Vault binding can restore a lost projection during a
        # migration. The manifest alone cannot establish historical flags.
        storage.update(storage.VAULT, vault_id, {'creation_metadata_json': _json(sealed)})
    return metadata


def validate_creation_metadata(doc, method=None):  # noqa: ARG001 - native document hook
    before = doc.get_doc_before_save() if hasattr(doc, 'get_doc_before_save') else None
    observed = getattr(doc, METADATA_FIELD, None)
    if not storage.TRUSTED.get():
        if observed or (before and getattr(before, METADATA_FIELD, None)):
            policy.deny()  # Including clearing/copying the field or editing a card.
        return
    if observed or _service_card(doc):
        verify_creation_metadata({'name': doc.name, 'channel_id': doc.channel_id, 'text': doc.text,
                                  METADATA_FIELD: observed})


def verify_creation_metadata(card):
    """Private signed ledger is authoritative; the native field is a projection."""
    row = storage.row(storage.INBOX, _metadata_id(card))
    if not row or row['record_kind'] != 'card-creation' or row['site'] != config.site():
        policy.deny()
    value = _verify(row['creation_metadata_json'], card)
    try:
        projection = card[METADATA_FIELD]
        if isinstance(projection, str):
            projection = json.loads(projection)
        if projection != value['snapshot']['projection']:
            policy.deny()
    except (ValueError, TypeError, KeyError):
        policy.deny()
    return projection


def _service_card(doc):
    if not getattr(doc, 'is_bot_message', False):
        return False
    name = frappe.conf.get('assistant_service_bot')
    bot = frappe.db.get_value('Raven Bot', name, 'raven_user') if name else None
    return bool(bot and bot == getattr(doc, 'bot', None))


def message_permission(doc, ptype=None, user=None, **kwargs):  # noqa: ARG001 - native permission hook
    """Integrity checks supplement native Raven permissions; never grant an ACL."""
    if getattr(doc, METADATA_FIELD, None) or _service_card(doc):
        if 'System Manager' not in frappe.get_roles(user or frappe.session.user):
            events.require_channel(user or frappe.session.user, doc.channel_id)
        verify_creation_metadata({'name': doc.name, 'channel_id': doc.channel_id, 'text': doc.text,
                                  METADATA_FIELD: getattr(doc, METADATA_FIELD, None)})
    # Frappe's has_controller_permissions treats None as a denial. True only
    # leaves the native role/owner/channel permissions in force; it cannot grant.
    return True


def execute():
    """One-off post-model-sync Frappe patch: raven_chat_bridge.ui_actions.

    Only an existing, independently signed full creation snapshot is enough.
    A result digest/manifest, today's config, or an unsigned commissioning row
    cannot establish old flags, authorization mode and creation time.
    """
    bot = frappe.db.get_value('Raven Bot', frappe.conf.get('assistant_service_bot'), 'raven_user')
    if not bot:
        return
    offset = 0
    while True:
        cards = frappe.get_all('Raven Message', filters={'bot': bot, 'is_bot_message': 1},
            fields=['name'], order_by='name asc', limit_start=offset, limit_page_length=250)
        if not cards:
            return
        for item in cards:
            card = storage.row('Raven Message', item['name'], lock=True)
            saved = storage.row(storage.INBOX, _metadata_id(card), lock=True)
            candidates = [saved['creation_metadata_json']] if saved and saved.get('creation_metadata_json') else []
            vaults = frappe.get_all(storage.VAULT, filters={'site': config.site(), 'card_id': card['name']},
                fields=['creation_metadata_json'], limit_page_length=2)
            candidates += [row['creation_metadata_json'] for row in vaults if row.get('creation_metadata_json')]
            if len(set(candidates)) > 1:
                policy.deny()  # Conflicting signed provenance is never guessed.
            if candidates:
                metadata = _save_creation(candidates[0], card)  # Bad signatures abort the patch.
            else:
                # Signing this marker attests only to lack of provenance. It
                # must never be upgraded using present configuration.
                value = dict(site=config.site(), binding=None, projection={'legacy_unprovenanced': True},
                    authorization_mode=None, deployment=None, created_at_ms=storage.now_ms(),
                    provenance_status='legacy_unprovenanced', card_id=card['name'],
                    channel_id=card['channel_id'], text_digest=_digest(card['text']))
                metadata = _save_creation(_seal(value), card)
            with storage.trusted():
                storage.update('Raven Message', card['name'], {METADATA_FIELD: metadata})
        offset += len(cards)
