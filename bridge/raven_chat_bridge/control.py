"""Bounded ai_chat control pump with SQL leadership fencing and durable cursors."""
import json
import secrets
import time

import frappe

from . import commissioning as acceptance
from . import config, policy, storage, transport, vault
from . import library_selection as general
from . import ui_actions as status
from .v2_models import OPERATION_PERMIT_TTL_MS, PERMIT_CLOCK_SKEW_MS, RUNNER_PERMIT_TTL_MS, Binding, CourseQuestionScope, Decision, DecisionEvent, JobEnvelope, ScopeSnapshot, StagePermit, SubmitEvent
from .v2_rules import canonical_json, dependency_hash, idempotency_key, sha256


def binding_for(row):
    return Binding(site=row['site'], owner_pseudonym=policy.opaque('owner', row['native_owner']),
        channel_id=row['channel_id'], source_id=row['source_id'], source_revision=row['source_revision'], job_id=row['job_id'])


def local_job(binding):
    rows = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'job_id': binding.job_id, 'event_type': 'submit'}, fields=['name'], limit_page_length=2)
    if len(rows) != 1:
        policy.deny()
    row = storage.row(storage.OUTBOX, rows[0]['name'], lock=True)
    if binding_for(row) != binding:
        policy.deny()
    return row


def cold_budget():
    if not config.enabled('assistant_cold_dispatch_enabled'):
        return 0
    value = frappe.conf.get('assistant_cold_start_budget_ms', 0)
    if type(value) is not int or not 0 < value <= 600_000:
        raise frappe.ValidationError('Assistant cold budget is invalid')
    return value


def submit(row):
    with policy.gate() as version:
        binding = binding_for(row)
        acceptance.bind(binding)
        source, question = policy.source(binding, row['native_owner'])
        if sha256(question.encode()) != row['payload_digest'] or not question:
            policy.deny()
        channel = frappe.get_doc('Raven Channel', binding.channel_id)
        course = getattr(channel, 'assistant_course', None)
        general_enabled = config.enabled('assistant_general_answer_enabled')
        current = general.course_resources(row['native_owner'], course) if general_enabled else policy.resources(row['native_owner'], course)
        scope = [item[0] for item in current]
        scope_snapshot = ScopeSnapshot(contract='lms-access-v1', policy_version=version,
            checked_at_ms=storage.now_ms(), allowed=scope) if scope else CourseQuestionScope(contract='course-question-v1',
            policy_version=version, checked_at_ms=storage.now_ms(), course_id=policy.opaque('course', course), catalog_complete=True)
        job = JobEnvelope(binding=binding, question=question, question_digest=row['payload_digest'],
            course_id=policy.opaque('course', course), scope=scope_snapshot, deadline_ms=storage.now_ms() + 120_000,
            general_answer_policy='general-v1' if general_enabled else None, status_protocol='question-card-v1', cold_start_budget_ms=cold_budget())
        # Persist only metadata needed to replay byte-identical submissions.
        # Question text stays exclusively in its original native Raven source.
        saved = json.loads(row['payload_json'])
        if 'submit_metadata' in saved:
            payload = saved['submit_metadata']
            payload['job']['question'] = question
            event = SubmitEvent.model_validate(payload)
            if event.job.binding != binding or event.job.course_id != job.course_id:
                policy.deny()
            return event
        event = SubmitEvent(event_id=row['event_id'], idempotency_key=row['idempotency_key'], job=job)
        metadata = event.model_dump(mode='json')
        del metadata['job']['question']
        storage.update(storage.OUTBOX, row['name'], {'owner_pseudonym': binding.owner_pseudonym,
            'payload_json': canonical_json({'submit_metadata': metadata}).decode()})
        status.publish(binding, row['native_owner'], 'received')
        return event


def decision(checkpoint):
    row = local_job(checkpoint.binding)
    outcome, code, permit = 'deny', 'not_authorized', None
    with policy.gate() as version:
        if checkpoint.deadline_ms <= storage.now_ms():
            return Decision(checkpoint_id=checkpoint.checkpoint_id, binding=checkpoint.binding, stage=checkpoint.stage,
                dependency_hash=checkpoint.dependency_hash, outcome='deny', code='permit_expired')
        if checkpoint.requested_at_ms > storage.now_ms() + PERMIT_CLOCK_SKEW_MS:
            policy.deny()
        metadata = json.loads(row['payload_json']).get('submit_metadata', {}).get('job', {})
        course_only = metadata.get('scope', {}).get('contract') == 'course-question-v1'
        manifest = checkpoint.manifest
        if manifest is not None:
            if (dependency_hash(manifest) != checkpoint.dependency_hash
                    or manifest.decision_policy_version != metadata.get('general_answer_policy')
                    or manifest.course_id != metadata.get('course_id')):
                policy.deny()
            general.authorize_manifest(manifest, row['native_owner'])
        elif course_only and checkpoint.stage == 'scope':
            general.authorize(checkpoint.binding, row['native_owner'], checkpoint.dependencies,
                              course_id=metadata['course_id'], reason='course_no_resources')
        else:
            # Legacy generation cannot silently acquire a question-only grant.
            if checkpoint.stage == 'generation' and not any(d.resource is not None for d in checkpoint.dependencies):
                policy.deny()
            policy.authorize(checkpoint.binding, row['native_owner'], checkpoint.dependencies)
        deps = sorted(checkpoint.dependencies, key=lambda item: item.dependency_id)
        if checkpoint.stage in ('delivery', 'view'):
            policy.deny()  # These stages are local, never commanded by a peer.
        if checkpoint.stage in ('scope', 'text-rerank'):
            expected = sha256(canonical_json({'binding': checkpoint.binding.model_dump(mode='json'), 'stage': checkpoint.stage,
                'policy_version': version, 'dependencies': [d.model_dump(mode='json') for d in deps]}))
            if expected != checkpoint.dependency_hash:
                policy.deny()
        else:
            if sum(d.kind == 'question' for d in deps) != 1:
                policy.deny()
        if checkpoint.stage == 'generation' and not config.enabled('assistant_generation_enabled'):
            # Generation is the only operation this switch prevents. Keep the
            # control stream alive so the runner's terminal refusal is delivered.
            # Frozen v2 spells this closed refusal unavailable.
            return Decision(checkpoint_id=checkpoint.checkpoint_id, binding=checkpoint.binding, stage=checkpoint.stage,
                dependency_hash=checkpoint.dependency_hash, outcome='deny', code='unavailable')
        if checkpoint.stage == 'scope' and not course_only:
            channel = frappe.get_doc('Raven Channel', checkpoint.binding.channel_id)
            current = [t for t, _, _ in policy.resources(row['native_owner'], channel.assistant_course)]
            expected_tuples = sorted(canonical_json(t.model_dump(mode='json')) for t in current)
            if sorted(canonical_json(d.resource.model_dump(mode='json')) for d in deps if d.resource is not None) != expected_tuples:
                policy.deny()
            for d in deps:
                if (d.kind != 'chunk' or d.resource is None or d.version != d.resource.resource_version
                        or d.dependency_id != d.resource.resource_id
                        or d.digest != sha256(canonical_json(d.resource.model_dump(mode='json')))):
                    policy.deny()
        issued = storage.now_ms()
        ttl = RUNNER_PERMIT_TTL_MS if checkpoint.stage in ('scope', 'text-rerank') else OPERATION_PERMIT_TTL_MS
        # Cold readiness may spend only the extra budget in the signed submit.
        # The backend checkpoint also clamps to the actual elapsed cold wait.
        native_deadline = metadata.get('deadline_ms', checkpoint.deadline_ms) + metadata.get('cold_start_budget_ms', 0)
        start_before = min(issued + ttl, checkpoint.deadline_ms, native_deadline)
        if start_before <= issued:
            return Decision(checkpoint_id=checkpoint.checkpoint_id, binding=checkpoint.binding, stage=checkpoint.stage,
                dependency_hash=checkpoint.dependency_hash, outcome='deny', code='permit_expired')
        permit = StagePermit(contract='assistant-v2', permit_id=secrets.token_hex(32), checkpoint_id=checkpoint.checkpoint_id,
            binding=checkpoint.binding, stage=checkpoint.stage, dependency_hash=checkpoint.dependency_hash,
            policy_version=version, issued_at_ms=issued, start_before_ms=start_before,
            consumer='gateway' if checkpoint.stage == 'generation' else 'runner')
        outcome, code = 'allow', None
        storage.insert(storage.INBOX, storage.identity('permit', permit.permit_id), site=config.site(), record_kind='permit',
            event_id=permit.permit_id, job_id=checkpoint.binding.job_id, source_revision=checkpoint.binding.source_revision,
            checkpoint_id=checkpoint.checkpoint_id, stage=checkpoint.stage, dependency_hash=checkpoint.dependency_hash,
            payload_digest=sha256(canonical_json([d.model_dump(mode='json') for d in deps])), permit_id=permit.permit_id, fence=0,
            outcome='allow', committed_at=storage.utc(issued))
    return Decision(checkpoint_id=checkpoint.checkpoint_id, binding=checkpoint.binding, stage=checkpoint.stage,
        dependency_hash=checkpoint.dependency_hash, outcome=outcome, permit=permit, code=code)


def checkpoint_event(checkpoint):
    """Replayed checkpoints receive the saved deny or an explicit expired deny.

    Never extend a permit. A new checkpoint ID is required for fresh recovery.
    """
    name = storage.identity('checkpoint', config.site(), checkpoint.checkpoint_id)
    existing = storage.row(storage.INBOX, name, lock=True)
    digest = sha256(canonical_json(checkpoint.model_dump(mode='json')))
    if existing and existing['payload_digest'] != digest:
        policy.deny()
    key = idempotency_key(site=config.site(), purpose='chat-metadata', event_type='decision', identity=checkpoint.checkpoint_id, revision=checkpoint.binding.source_revision)
    saved = storage.row(storage.OUTBOX, key)
    if saved:
        return
    if acceptance.hold(checkpoint.binding, checkpoint.stage, checkpoint.checkpoint_id,
            mode=checkpoint.manifest.answer_mode if checkpoint.manifest else None):
        return
    try:
        answer = decision(checkpoint)
    except frappe.PermissionError:
        answer = Decision(checkpoint_id=checkpoint.checkpoint_id, binding=checkpoint.binding, stage=checkpoint.stage,
            dependency_hash=checkpoint.dependency_hash, outcome='deny', code='not_authorized')
    acceptance.decided(checkpoint.binding, checkpoint.stage, answer.outcome)
    event = DecisionEvent(event_id=key, idempotency_key=key, decision=answer)
    storage.insert(storage.OUTBOX, key, site=config.site(), event_id=key, purpose='chat-metadata', event_type='decision',
        idempotency_key=key, job_id=checkpoint.binding.job_id, source_id=checkpoint.binding.source_id,
        source_revision=checkpoint.binding.source_revision, channel_id=checkpoint.binding.channel_id,
        owner_pseudonym=checkpoint.binding.owner_pseudonym, payload_digest=sha256(canonical_json(event.model_dump(mode='json'))),
        payload_json=event.model_dump_json(), state='pending', attempt_count=0, next_attempt_at=storage.utc(storage.now_ms()), fence=0)
    if not existing:
        storage.insert(storage.INBOX, name, site=config.site(), record_kind='event', event_id=checkpoint.checkpoint_id,
            job_id=checkpoint.binding.job_id, payload_digest=digest, checkpoint_id=checkpoint.checkpoint_id, fence=0)
    return answer.outcome == 'allow'


def _stream(owner, channel, purpose, leader):
    name = storage.identity('stream', config.site(), owner, channel, purpose)
    if not frappe.db.exists(storage.INBOX, name):
        frappe.db.savepoint('assistant_stream')
        try:
            storage.insert(storage.INBOX, name, site=config.site(), record_kind='control-state', event_id=name,
                stream_owner=owner, stream_channel=channel, fence=0)
        except frappe.DuplicateEntryError:
            frappe.db.rollback(save_point='assistant_stream')
    row = storage.row(storage.INBOX, name, lock=True)
    if row.get('leadership_until') and storage.milliseconds(row['leadership_until']) > storage.now_ms():
        return None
    fence = row['fence'] + 1
    storage.update(storage.INBOX, name, {'leadership_owner': leader, 'leadership_until': storage.utc(storage.now_ms() + 35_000), 'fence': fence})
    return name, fence, row.get('cursor')


def _check_fence(stream, leader):
    name, fence, _ = stream
    row = storage.row(storage.INBOX, name, lock=True)
    if row['fence'] != fence or row['leadership_owner'] != leader or storage.milliseconds(row['leadership_until']) <= storage.now_ms():
        raise ValueError('stale_revision')


def _status_event(event, job):
    state = {'accepted': 'received', 'claimed': 'received', 'searching': 'searching',
             'warming': 'warming', 'generating': 'generating', 'generated': 'generating', 'deferred': 'deferred',
             'failed': 'refused', 'expired': 'refused', 'cancelled': 'refused'}.get(event.status)
    if state:
        try:
            with policy.gate():
                status.publish(event.binding, job['native_owner'], state, backend_sequence=event.sequence)
                return True
        except frappe.PermissionError:
            return False  # Session/channel/source revision was revoked or replaced.


def _send(owner, channel, purpose, leader):
    stream = _stream(owner, channel, purpose, leader)
    if stream is None:
        frappe.db.rollback()
        return
    events_out = []
    rows = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'purpose': purpose, 'channel_id': channel, 'state': 'pending',
        'next_attempt_at': ['<=', storage.utc(storage.now_ms())]}, fields=['name'], order_by='creation asc', limit_page_length=25)
    for item in rows:
        _check_fence(stream, leader)
        row = storage.row(storage.OUTBOX, item['name'], lock=True)
        if purpose == 'jobs':
            try:
                event = submit(row)
            except frappe.PermissionError:
                storage.update(storage.OUTBOX, row['name'], {'state': 'refused', 'last_code': 'not_authorized'})
                try:
                    status.publish(binding_for(row), row['native_owner'], 'refused')
                except frappe.PermissionError:
                    pass
                frappe.db.commit()
                continue
            if event.job.binding.owner_pseudonym != owner:
                policy.deny()
        else:
            event = json.loads(row['payload_json'])
            if event['type'] == 'decision' and event['decision'].get('permit') and event['decision']['permit']['start_before_ms'] <= storage.now_ms():
                # Permit bytes and idempotency remain stable. Never resend an
                # expired allow; API must request a new checkpoint.
                storage.update(storage.OUTBOX, row['name'], {'state': 'expired', 'last_code': 'permit_expired'})
                continue
        events_out.append(event)
        # End each submission gate before the next one. Keep only serialized
        # metadata in memory; no enrollment/publication lock spans HTTP.
        frappe.db.commit()
    response = transport.exchange(purpose=purpose, events=events_out, owner=owner, channel=channel, cursor=stream[2])
    _check_fence(stream, leader)
    for ack in response.acks:
        row = storage.row(storage.OUTBOX, ack.event_id, lock=True)
        if not row or row['idempotency_key'] != ack.idempotency_key:
            policy.deny()
        storage.update(storage.OUTBOX, row['name'], {'state': 'refused' if ack.outcome == 'refused' else 'accepted',
            'last_code': ack.code, 'attempt_count': row['attempt_count'] + 1})
        if row['event_type'] == 'submit' and ack.outcome == 'refused':
            try:
                status.publish(binding_for(row), row['native_owner'], 'refused')
            except frappe.PermissionError:
                pass
        if row['event_type'] == 'receipt' and ack.outcome in ('accepted', 'duplicate'):
            sources = frappe.get_all(storage.OUTBOX, filters={'job_id': row['job_id'], 'event_type': 'submit'}, fields=['name'], limit_page_length=2)
            for source in sources:
                storage.update(storage.OUTBOX, source['name'], {'state': 'complete'})
    # Actual dispatch metadata must be published before the result's ready card.
    for event in sorted(response.events, key=lambda item: item.type == 'result'):
        _check_fence(stream, leader)
        job = local_job(event.binding)
        if event.type == 'checkpoint':
            applied = checkpoint_event(event)
        elif event.type == 'result':
            applied = vault.store_result(event, job) == 'stored'
        else:
            applied = _status_event(event, job)
            if event.status in ('failed', 'cancelled', 'expired'):
                storage.update(storage.OUTBOX, job['name'], {'state': 'complete', 'last_code': event.code})
            name = storage.identity('status', event.event_id)
            if not frappe.db.exists(storage.INBOX, name):
                storage.insert(storage.INBOX, name, site=config.site(), record_kind='event', event_id=event.event_id,
                    job_id=event.binding.job_id, source_revision=event.binding.source_revision, outcome=event.status, fence=0)
        acceptance.note_event(event.binding, applied)
        # Gate + its ledger/card writes form one short native transaction.
        # A crash before cursor advancement replays idempotent local writes.
        frappe.db.commit()
    _check_fence(stream, leader)
    storage.update(storage.INBOX, stream[0], {'cursor': response.cursor, 'leadership_owner': None, 'leadership_until': None})
    frappe.db.commit()
    return bool(events_out or response.events or response.more)


def pump(slot=0):
    """RQ queue ai_chat only, bounded to 30s, no web-worker network dependency."""
    if not config.dispatch_enabled():
        return
    config.queue()
    storage.begin_fresh()
    acceptance.refresh_views()
    acceptance.process_tick()
    wake_pump()
    start = time.monotonic()
    leader = secrets.token_hex(16)
    # Includes accepted jobs, so a lost receipt/result is polled after restart.
    rows = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'event_type': 'submit', 'state': ['in', ['pending', 'accepted']]},
        fields=['name', 'native_owner', 'channel_id'], order_by='modified asc', limit_page_length=100)
    streams = sorted({(row['native_owner'], row['channel_id']) for row in rows})
    for native_owner, channel in streams:
        if time.monotonic() - start > 12:
            break
        try:
            owner = policy.opaque('owner', native_owner)
            _send(owner, channel, 'jobs', leader)
            progressed = True
            while progressed and time.monotonic() - start < 12:
                progressed = _send(owner, channel, 'chat-metadata', leader)
        except Exception:  # noqa: BLE001 - retry unchanged durable work, no data logged
            frappe.db.rollback()
            # Leave lease until expiry. Publish only a durable deferred status;
            # backend outage cannot activate a native or external fallback.
            for source in rows:
                if (source['native_owner'], source['channel_id']) == (native_owner, channel):
                    try:
                        job = storage.row(storage.OUTBOX, source['name'], lock=True)
                        status.publish(binding_for(job), native_owner, 'deferred')
                    except frappe.PermissionError:
                        pass
            frappe.db.commit()
            continue
    storage.release_connection()
    # Keep a healthy pump alive between minute watchdog ticks. Two alternating
    # deterministic RQ IDs bound the successor backlog even if watchdog races.
    # No DB transaction/connection is retained during the bounded idle delay.
    time.sleep(1)
    if config.dispatch_enabled():
        next_slot = 1 - int(bool(slot))
        frappe.enqueue('raven_chat_bridge.control.pump', slot=next_slot, queue=config.queue(), timeout=45,
            job_id=f'assistant-control:{config.site()}:{next_slot}', deduplicate=True)


def tick():
    """Scheduler watchdog enqueues only dedicated jobs; no hook uses this."""
    frappe.enqueue('raven_chat_bridge.vault.expire', queue=config.queue(), timeout=45,
                   job_id='assistant-retention:' + config.site(), deduplicate=True)
    if config.dispatch_enabled():
        frappe.enqueue('raven_chat_bridge.control.pump', queue=config.queue(), timeout=45,
                       slot=0, job_id='assistant-control:' + config.site() + ':0', deduplicate=True)
    if config.files_enabled():
        frappe.enqueue('raven_chat_bridge.files.pump', queue=config.queue(files=True), timeout=120,
                       job_id='assistant-files:' + config.site(), deduplicate=True)


def wake_pump():
    if not config.dispatch_enabled() or not config.enabled('assistant_wake_enabled'):
        return
    config.queue()
    rows = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'event_type': 'wake-intent',
        'state': ['in', ['pending', 'claimed']]}, fields=['name'], limit_page_length=60)
    if not rows:
        return
    # Serialize all wake workers on the durable global rate row. Commit the
    # claim BEFORE HTTPS; crashed claims expire instead of replaying GPU work.
    storage.row(storage.OUTBOX, storage.identity('wake-global', config.site()), lock=True)
    claimed = []
    for item in rows:
        row = storage.row(storage.OUTBOX, item['name'], lock=True)
        payload = json.loads(row['payload_json'])
        if payload['expires_ms'] <= storage.now_ms():
            storage.update(storage.OUTBOX, row['name'], {'state': 'expired', 'last_code': 'deadline_exceeded'})
            continue
        if row['state'] != 'pending':
            continue
        storage.update(storage.OUTBOX, row['name'], {'state': 'claimed', 'attempt_count': 1})
        claimed.append((row['name'], payload['nonce']))
    frappe.db.commit()
    if not claimed:
        return
    try:
        outcome = transport.wake_ping(claimed[0][1])
    except Exception:  # noqa: BLE001 -- fixed audit code; never exception/body logging
        outcome = 'unavailable'
    for name, _ in claimed:
        storage.update(storage.OUTBOX, name, {'state': 'done', 'last_code': outcome})
    frappe.db.commit()
