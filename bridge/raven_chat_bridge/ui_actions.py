"""Durable question-card metadata, scoped native realtime and reconnect reads."""
import json

import frappe

from . import commissioning as acceptance
from . import config, events, policy, storage
from . import library_selection as general
from .v2_models import Binding

STATES = ('received', 'searching', 'generating', 'deferred', 'ready', 'refused')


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
        if previous['outcome'] == 'generating' and state in ('received', 'searching'):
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
    if frappe.db.exists('Raven Message', card_id):
        existing = storage.row('Raven Message', card_id, lock=True)
        if not existing or existing['channel_id'] != binding.channel_id or not existing.get('is_bot_message'):
            policy.deny()
        with storage.trusted():
            storage.update('Raven Message', card_id, {'text': text})
    else:
        bot = events.require_channel(owner, binding.channel_id)
        storage.insert('Raven Message', card_id, channel_id=binding.channel_id, is_bot_message=1,
            bot=bot.raven_user, message_type='Text', message_batch_id=card_id, text=text)
    # No text, labels, question or answer in the realtime event.
    cause = {'received': 'native-commit', 'searching': 'retrieval-start', 'generating': 'gateway-dispatch',
        'ready': 'vault-commit', 'refused': 'native-refusal', 'deferred': 'upstream-unavailable'}[state]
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
