"""Operator-process collectors/controllers; never installed as web mutations.

The caller runs on the operator host with explicit canary authorization. Source
adapters are fixed at commissioning (platform/network/writer/process owners),
not supplied by students or remote request parameters. No native credential is
accepted by the RAG API. Controller operations always restore in finally.
"""
from __future__ import annotations

import argparse
import json
import time
from contextlib import contextmanager
from types import SimpleNamespace

from sqlalchemy import delete, select

from contracts.assistant_v2.models import Binding, ErrorCode, TupleFilter
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, sha256
from scr.DB.clock import millis
from scr.DB.database import create_session_factory
from scr.DB.models.assistant_v2 import Checkpoint, Dependency, Permit, Result
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryJob
from scr.exchange import observations
from scr.exchange.collector_store import private_bytes
from scr.exchange.platform_audit import collect_modal
from scr.gpu_modal.gateway.acceptance import AdapterRefused, Journal
from scr.permits.service import PermitService
from tools.acceptance_v2.deploy.adapters import DeploymentAdapters


class DeleteCheckpointPending(ContractRefusal):
    """Closed diagnostic; keep the existing unavailable wire refusal."""
    reason = 'checkpoint_pending_live'

    def __init__(self):
        super().__init__(ErrorCode.UNAVAILABLE)
        self.args = (self.reason,)


class OperatorRun:
    def __init__(self, *, run_id, approved_bindings, store, principal, expires_at_ms):
        self.run_id, self.store, self.principal = run_id, store, principal
        self.bindings = [Binding.model_validate(b).model_dump(mode='json') for b in approved_bindings]
        self.expires_at_ms = expires_at_ms

    def delete_principal(self, resource):
        # The approved roster includes B even before B has posted a source.
        owner = resource.get('owner_pseudonym', self.principal.owner_user_id)
        roster = getattr(self, 'delete_principals', {self.principal.owner_user_id: self.principal.channel_id})
        observations.require(owner in roster)
        return SimpleNamespace(site=self.principal.site, owner_user_id=owner, channel_id=roster[owner])

    def delete_native(self, *, read, cleanup, intent_id=None):
        """Native-authority watch tick. Discover early intents without a File ID handoff."""
        observations.require(time.time_ns() // 1_000_000 < self.expires_at_ms)
        inventory = read('/api/method/raven_chat_bridge.commissioning.acceptance_chain',
            {'kind': 'cleanup_inventory', 'run_id': self.run_id})['message']
        observations.require(inventory['run_id'] == self.run_id and len(inventory['intents']) <= 1000)
        if intent_id is not None:
            selected = [item for item in inventory['intents'] if item['intent']['intent_id'] == intent_id]
            observations.require(len(selected) == 1)
            inventory = {**inventory, 'intents': selected}
        count = 0
        for item in inventory['intents']:
            intent = item['intent']
            resource = intent['resource']
            selectors = {k: resource[k] for k in ('run_id', 'doctype', 'name')}
            observations.require(selectors['run_id'] == self.run_id)
            principal = self.delete_principal(resource)
            observations.delete_identity(intent, selectors, principal)
            if getattr(self, 'delete_approval_sha256', None) is not None:
                observations.require(intent['owner_approval_sha256'] == self.delete_approval_sha256)
            expiry = min(self.expires_at_ms, intent['expires_at_ms'])
            self.store.publish('cleanup_intent', principal, selectors, intent,
                observed_at_ms=time.time_ns() // 1_000_000, expires_at_ms=expiry)
            snapshot = item['deletion']
            if snapshot is None:
                continue
            observations.require(all(snapshot.get(k) == intent[k] for k in ('resource', 'intent_id', 'intent_sha256', 'expires_at_ms')))
            # Publish the pre-cleanup tombstone so the writer can work independently.
            self.store.publish('delete_native', principal, selectors, snapshot,
                observed_at_ms=time.time_ns() // 1_000_000, expires_at_ms=expiry)
            try:
                writer = self.store.read('delete_writer', principal, selectors)
            except observations.ContractRefusal:
                continue  # No writer proof is ordinary pending, not native RPC failure.
            observations.require(all(writer.get(k) == snapshot[k] for k in (*observations.DELETE_KEYS, 'resources', 'job_ids')))
            frame = json.loads(private_bytes(self.store.path('delete_writer', principal, selectors)))
            final = (snapshot if snapshot.get('writer_receipt_id') == writer['writer_receipt_id']
                and type(snapshot.get('native_cleanup_at_ms')) is int else
                cleanup(run_id=self.run_id, doctype=resource['doctype'], name=resource['name'], writer_evidence=frame))
            observations.delete_identity(final, selectors, principal)
            observations.delete_completion(native=final, writer=writer, now_ms=time.time_ns() // 1_000_000)
            self.store.publish('delete_native', principal, selectors, final,
                observed_at_ms=time.time_ns() // 1_000_000, expires_at_ms=expiry)
            count += 1
        return {'run_id': self.run_id, 'completed': count}

    def delete_writer(self, *, selectors, sessions, evidence, generation_ended=None, intent_id=None):
        """Writer-authority tick: authenticated native snapshot, real scoped readback."""
        observations.require(selectors['run_id'] == self.run_id)
        # Resolve B from the approved roster; never trust caller-supplied claims.
        candidates = [SimpleNamespace(site=self.principal.site, owner_user_id=owner, channel_id=channel)
            for owner, channel in getattr(self, 'delete_principals', {self.principal.owner_user_id: self.principal.channel_id}).items()]
        matches = []
        for principal in candidates:
            try:
                snapshot = self.store.read('delete_native', principal, selectors)
                matches.append((principal, snapshot))
            except observations.ContractRefusal:
                continue
        observations.require(len(matches) == 1)
        principal, snapshot = matches[0]
        intent = self.store.read('cleanup_intent', principal, selectors)
        if intent_id is not None:
            observations.require(intent['intent_id'] == intent_id)
        if getattr(self, 'delete_approval_sha256', None) is not None:
            observations.require(intent['owner_approval_sha256'] == self.delete_approval_sha256)
        observations.require(all(snapshot.get(k) == intent[k] for k in ('resource', 'intent_id', 'intent_sha256', 'expires_at_ms')))
        value = delete_writer_payload(snapshot=snapshot, principal=principal, sessions=sessions, evidence=evidence, generation_ended=generation_ended)
        # Preserve the receipt/time across retries, after rechecking real storage.
        try:
            previous = self.store.read('delete_writer', principal, selectors)
        except observations.ContractRefusal:
            previous = None
        if previous is not None:
            observations.require(all(previous.get(k) == value[k] for k in (*observations.DELETE_KEYS, 'resources', 'job_ids', 'writer_receipt_id')))
            value['writer_cleanup_at_ms'] = previous['writer_cleanup_at_ms']
            if previous.get('events'):
                observations.require(not value.get('events') or value['events'] == previous['events'])
                value['events'] = previous['events']
        self.store.publish('delete_writer', principal, selectors, value,
            observed_at_ms=time.time_ns() // 1_000_000, expires_at_ms=min(self.expires_at_ms, value['expires_at_ms']))
        return value

    def deployment(self, configuration, action_file):
        return DeploymentAdapters(self, configuration, action_file)

    def require_binding(self, binding):
        b = Binding.model_validate(binding).model_dump(mode='json')
        observations.require(b in self.bindings and time.time_ns() // 1_000_000 < self.expires_at_ms)
        return b

    def save(self, kind, selectors, value):
        self.store.publish(kind, self.principal, selectors, value, observed_at_ms=time.time_ns() // 1_000_000,
            expires_at_ms=self.expires_at_ms)
        return value

    def native(self, kind, *, read, source_id, source_revision, stage=None, answer_mode=None):
        """read is an operator-owned native client, never a backend HTTP client."""
        selectors = {'source_id': source_id, 'source_revision': source_revision}
        params = dict(selectors)
        if kind in {'revocation_barrier', 'revocation_state'}:
            params.update(stage=stage, answer_mode=answer_mode, run_id=self.run_id)
            method = 'acceptance_revocation_state'
        else:
            method = 'acceptance_chain'
            if kind == 'negative':
                params['kind'] = 'negative'
        data = read('/api/method/raven_chat_bridge.commissioning.' + method, params)['message']
        self.require_binding(data['binding'])
        if kind == 'status':
            data = data['status_evidence']
        if kind in {'revocation_barrier', 'revocation_state'}:
            selectors.update(run_id=self.run_id, stage=stage, answer_mode=answer_mode)
        return self.save(kind, selectors, data)

    def modal(self, *, gateway, platform):
        network = self.store.read('network', self.principal, {'run_id': self.run_id, 'request_id': gateway['request_id']})
        value = observations.modal_execution(run_id=self.run_id, gateway=gateway, platform=platform, network=network)
        return self.save('modal_execution', {'run_id': self.run_id, 'request_id': gateway['request_id']}, value)

    def modal_server(self, **sources):
        sources['network'] = self.store.read('network', self.principal,
            {'run_id': self.run_id, 'request_id': sources['gateway']['request_id']})
        value = collect_modal(run_id=self.run_id, **sources)
        return self.save('modal_execution', {'run_id': self.run_id, 'request_id': value['request_id']}, value)

    def network(self, *, request_id, deployment_id, approved_url, flows, native_peers, complete):
        value = observations.network(run_id=self.run_id, request_id=request_id, deployment_id=deployment_id, approved_url=approved_url,
            flows=flows, native_peers=native_peers, complete=complete)
        return self.save('network', {'run_id': self.run_id, 'request_id': request_id}, value)

    def error_log(self, *, read):
        value = read('/api/method/raven_chat_bridge.commissioning.acceptance_chain',
            {'kind': 'error_log', 'run_id': self.run_id})['message']
        observations.require(value['run_id'] == self.run_id)
        return self.save('error_log', {'run_id': self.run_id}, value)

    def lifecycle_sources(self, *, read, backend, dispatches, restart):
        """Join real native counts, backend inbox submissions and gateway sends."""
        native = read('/api/method/raven_chat_bridge.commissioning.acceptance_chain',
            {'kind': 'lifecycle', 'run_id': self.run_id, 'source_id': backend['binding']['source_id']})['message']
        before, after = native['before'], native['after']
        observations.require(backend['binding'] == before['binding'])
        count = backend['control']['submissions_observed']
        observations.require(type(count) is int and 2 <= count <= 100)
        receipts, cards = [], []
        for chain in (before, after):
            receipt = chain['receipt']
            observations.require(receipt['card_count'] == receipt['receipt_count'] == 1 and receipt['reference_only'] is True)
            receipts.append({'binding': chain['binding'], 'vault_id': receipt['vault_id']})
            cards.append({'binding': chain['binding'], 'card_id': receipt['card_id']})
        return self.lifecycle(before=before['binding'], after=after['binding'],
            submissions=[{'binding': before['binding'], 'event_id': backend['control']['event_id']}] * count,
            dispatches=dispatches, receipts=receipts, cards=cards, process_before=restart['instance_before'],
            process_after=restart['instance_after'], old_release=before['receipt']['current_gate'],
            stale_events_applied=native['stale_events_applied'], restart=restart)

    def index(self, *, catalog, writer, scope):
        return self.save('index', {'run_id': self.run_id}, observations.index(catalog=catalog, writer=writer, scope=scope))

    def purge(self, *, scope, writer, native):
        return self.save('purge', {'run_id': self.run_id}, observations.purge(run_id=self.run_id, scope=scope, writer=writer, native=native))

    def hygiene(self, *, samples, canaries, connections, error_window):
        result = observations.hygiene(run_id=self.run_id, samples=samples, canaries=canaries,
            connections=connections, error_window=error_window)
        return self.save('hygiene', {'run_id': self.run_id}, result)

    def lifecycle(self, **observed):
        self.require_binding(observed['before'])
        self.require_binding(observed['after'])
        result = observations.lifecycle(run_id=self.run_id, **observed)
        return self.save('lifecycle', {'run_id': self.run_id, 'source_id': observed['after']['source_id'],
            'source_revision': observed['after']['source_revision']}, result)

    @contextmanager
    def modal_fault(self, binding, *, arm, restore, inspect_fault):
        """Exact canary job only; inspection must show actual upstream failure.

        arm/restore belong to the university network controller. This API does
        not substitute a gateway dispatch refusal for a Modal network attempt.
        """
        b = self.require_binding(binding)
        armed_at = time.time_ns() // 1_000_000
        try:
            arm(b)
            yield
        finally:
            restore(b)
            observed = inspect_fault(b)
            observations.require(observed['binding'] == b and observed['restored'] is True)
            observed = {**observed, 'armed_at_ms': armed_at, 'restored_at_ms': time.time_ns() // 1_000_000}
            self.last_fault = observed

    def failure(self, *, binding, dispatches, native_status, status_evidence):
        b = self.require_binding(binding)
        result = observations.failure(binding=b, fault=self.last_fault, dispatches=dispatches,
            native_status=native_status, status_evidence=status_evidence)
        return self.save('failure', {'run_id': self.run_id, 'source_id': b['source_id']}, result)

    def restart(self, binding, *, snapshot, restart, reconnect):
        """Actual process controller operation, with durable/reconnect readings."""
        b = self.require_binding(binding)
        before = snapshot(b)
        restart(b)
        after = snapshot(b)
        current = reconnect(b)
        observations.require(before['instance'] != after['instance'] and after['sequence'] >= before['sequence']
            and after['cursor'] >= before['cursor'] and current == after['durable_snapshot'])
        return {'instance_before': before['instance'], 'instance_after': after['instance'],
            'sequence_before': before['sequence'], 'sequence_after': after['sequence'],
            'cursor_before': before['cursor'], 'cursor_after': after['cursor'],
            'reconnect': current, 'durable_snapshot': after['durable_snapshot']}


def delete_writer_payload(*, snapshot, principal, sessions, evidence, generation_ended=None):
    """Local writer authority only. Fence/erase exact derivatives, then read back.

    No lease expiry proves drain. An ambiguous started generation stays pending.
    Enrollment identities have no vector schema; their held jobs are fenced in
    SQL without touching shared course vectors or the baseline lifecycle jobs.
    Files use real all-schema mediated-writer readback, including retired tuples.
    An empty, native-signed File catalog inventory proves no catalog was sent.
    """
    resource = snapshot['resource']
    observations.require(snapshot.get('native_absent') is True and resource['site'] == principal.site)
    observations.require(time.time_ns() // 1_000_000 < snapshot['expires_at_ms'])
    scopes = snapshot['resources']
    observations.require(isinstance(scopes, list) and len(scopes) <= 100)
    if resource['doctype'] == 'LMS Enrollment':
        observations.require(not scopes and resource['owner_pseudonym'] == principal.owner_user_id)
    else:
        observations.require(resource['doctype'] == 'File' and not snapshot['job_ids'])
    vector_count, text_count = 0, 0
    absences = []
    for raw in scopes:
        scope = TupleFilter(site=principal.site, owner_pseudonym=principal.owner_user_id, any_of=[raw])
        proof = evidence(scope)
        entries = proof['resources']
        observations.require(proof['readback_verified'] is True and type(proof['vector_count']) is int
            and proof['vector_count'] == 0 and bool(entries))
        if any(row.get('absence_verified') is True for row in entries):
            observations.require(len(entries) == 1 and entries[0]['versions'] == []
                and entries[0]['site'] == principal.site and entries[0]['resource_id'] == raw['resource_id']
                and entries[0]['state'] == 'absent' and entries[0]['binding_absent'] is True
                and entries[0]['producers_drained'] is True
                and all(type(entries[0][k]) is int and entries[0][k] == 0 for k in ('text_count', 'encrypted_chunk_count')))
            absences.append({'resource': raw, 'counts': entries[0]['absence_evidence']})
            continue
        observations.require(any(v['resource'] == raw for row in entries for v in row['versions']))
        observations.require(all(row['state'] == 'purged' and row['writer_fenced'] is True and row['producers_drained'] is True
            and all(type(row[k]) is int and row[k] == 0 for k in ('text_count', 'encrypted_chunk_count')) for row in entries))
        vector_count += proof['vector_count']
        text_count += sum(row['text_count'] + row['encrypted_chunk_count'] for row in entries)
    value = {key: snapshot[key] for key in (*observations.DELETE_KEYS, 'resources', 'job_ids')}
    if absences:
        value.update(absence_verified=True, absence_evidence=absences)
        observations.delete_absence(value)
    requested = snapshot['job_ids']
    observations.require(isinstance(requested, list) and len(requested) <= 1000 and len(set(requested)) == len(requested))
    resource_ids = {row['resource_id'] for row in scopes}
    # Voids are durable even if another live checkpoint or ambiguous provider
    # later refuses cleanup. This short transaction only closes terminal gates;
    # it does not erase content, fence live work or attest producer drain.
    with sessions.begin() as session:
        terminal_candidates = set(requested)
        if resource_ids:
            terminal_candidates.update(session.scalars(select(Dependency.job_id).where(Dependency.site == principal.site,
                Dependency.resource_id.in_(resource_ids)).limit(1001)))
        observations.require(len(terminal_candidates) <= 1000)
        for job_id in sorted(terminal_candidates):
            job = session.scalar(select(RagChatJob).where(RagChatJob.v2_site == principal.site,
                RagChatJob.record_kind == 'job', RagChatJob.wire_job_id == job_id).with_for_update())
            observations.require(job is not None)
            if resource['doctype'] == 'LMS Enrollment':
                observations.require((job.v2_owner, job.v2_channel) == (principal.owner_user_id, principal.channel_id)
                    and (not job.envelope_json or job.envelope_json.get('course_id') == resource['course_id']))
            PermitService.void_terminal(session, job)
    voids = []
    with sessions.begin() as session:
        originals = session.scalars(select(RagLibraryJob).where(RagLibraryJob.v2_site == principal.site,
            RagLibraryJob.v2_resource_id.in_(resource_ids)).limit(1001)).all()
        observations.require(len(originals) <= 1000 and all(row.v2_bytes is None and row.state == 'cancelled' for row in originals))
        jobs = set(requested)
        if resource_ids:
            jobs.update(session.scalars(select(Dependency.job_id).where(Dependency.site == principal.site,
                Dependency.resource_id.in_(resource_ids)).limit(1001)))
        observations.require(len(jobs) <= 1000)
        for job_id in sorted(jobs):
            job = session.scalar(select(RagChatJob).where(RagChatJob.v2_site == principal.site,
                RagChatJob.record_kind == 'job', RagChatJob.wire_job_id == job_id).with_for_update())
            observations.require(job is not None)
            if resource['doctype'] == 'LMS Enrollment':
                observations.require((job.v2_owner, job.v2_channel) == (principal.owner_user_id, principal.channel_id))
                if job.envelope_json:
                    observations.require(job.envelope_json.get('course_id') == resource['course_id'])
            # Recover a pre-upgrade terminal checkpoint before testing drain.
            # Same job lock as consume: neither this nor expiry authorizes a
            # provider operation or asserts that a started one has ended.
            PermitService.void_terminal(session, job)
            results = session.scalars(select(Result).where(Result.site == principal.site, Result.job_id == job_id).with_for_update()).all()
            checkpoints = session.scalars(select(Checkpoint).where(Checkpoint.site == principal.site,
                Checkpoint.job_id == job_id).with_for_update()).all()
            for cp in checkpoints:
                if cp.state == 'voided':
                    observations.require(cp.decided_at is not None and cp.refusal_code == 'job_terminal')
                    voids.append({'checkpoint_id': cp.checkpoint_id, 'job_id': cp.job_id, 'outcome': 'void',
                        'cause': 'job_terminal', 'decided_at_ms': millis(cp.decided_at)})
            # Native records acceptance.decided() in the same transaction as
            # its deny/receipt outbox. Preserve the exchange inputs until that
            # transaction reaches Host3. Cancellation is never a native deny.
            consumed = set(session.scalars(select(Permit.checkpoint_id).where(Permit.site == principal.site,
                Permit.job_id == job_id, Permit.consumed_at.is_not(None))))
            if any(cp.state in {'pending', 'allowed'} and cp.checkpoint_id not in consumed for cp in checkpoints):
                raise DeleteCheckpointPending()
            observations.require(all(row.state != 'pending' and row.receipted_at is not None for row in results)
                or job.state == 'cancelled' and (job.ack_json or {}).get('delete_completion_ended') is True
                and all(not row.ciphertext for row in results))
            # A durable complete result proves generation ended; cancelled jobs
            # with erased results are an idempotent retry. Unknown sends refuse.
            if job.generation_started_at is not None or job.state == 'uncertain':
                complete = ((job.state in {'generated', 'delivered', 'failed'} and bool(results))
                    or job.state == 'cancelled' and (bool(results) or (job.ack_json or {}).get('delete_completion_ended') is True)
                    and all(not row.ciphertext for row in results))
                binding = dict(site=job.v2_site, owner_pseudonym=job.v2_owner, channel_id=job.v2_channel,
                    source_id=job.question_message_id, source_revision=job.source_revision, job_id=job.wire_job_id)
                observations.require(complete or generation_ended is not None and generation_ended(binding) is True)
            if job.state != 'cancelled':
                job.lease_fence += 1
            job.state = 'cancelled'
            job.ack_json = {**(job.ack_json or {}), 'delete_completion_ended': True}
            job.envelope_json = job.question = job.answer_content = job.rag_library_selection_json = None
            for row in results:
                row.ciphertext, row.manifest_json, row.state = b'', {}, 'expired'
            for row in checkpoints:
                if row.state in {'pending', 'allowed'}:
                    row.state = 'cancelled'
                row.dependencies_json = []
            session.execute(delete(Dependency).where(Dependency.site == principal.site, Dependency.job_id == job_id))
        session.flush()
        observations.require(not session.scalar(select(Dependency.job_id).where(Dependency.site == principal.site,
            Dependency.job_id.in_(jobs)).limit(1)))
        for row in session.scalars(select(Result).where(Result.site == principal.site, Result.job_id.in_(jobs))):
            observations.require(not row.ciphertext and row.manifest_json == {} and row.state == 'expired')
    # Receipt identity is independent of timestamps/lease increments and cannot
    # acknowledge a different enrollment, intent, File version or held job set.
    receipt = sha256(canonical_json(value))
    if voids:
        # Existing writer signature covers every local terminal decision; this
        # is a void audit, never a forged native authorization/deny.
        value['events'] = sorted(voids, key=lambda item: (item['job_id'], item['checkpoint_id']))
    return {**value, 'writer_receipt_id': receipt, 'writer_cleanup_at_ms': time.time_ns() // 1_000_000,
        'writer_fenced': True, 'producers_drained': True, 'readback_verified': True,
        'vector_count': vector_count, 'text_count': text_count}


def complete_delete_intent(*, operator, configuration, action_file, intent_id, authority):
    """Resume ONE consumed intent through existing signed, authority-local gates.

    No DELETE, run creation, expiry extension or SQL override is available.
    Native and writer invoke separately with their existing isolated mounts.
    """
    observations.require(isinstance(intent_id, str) and len(intent_id) == 64
        and all(c in '0123456789abcdef' for c in intent_id))
    adapter = delete_runtime.DeleteRuntime(operator, configuration, action_file)
    observations.require(authority in {'native', 'writer'} and set(operator.store.signing_keys) == {authority})
    journal = Journal(configuration['audit_directory'])
    journal.append({'event': 'delete-intent-resume', 'run_id': operator.run_id, 'intent_id': intent_id,
        'authority': authority, 'at_ms': time.time_ns() // 1_000_000})
    if authority == 'native':
        # Reuse the ordinary transport and bench adapter, with a filtered
        # inventory so no unrelated intent can be completed by this command.
        cfg = configuration['native']
        client = delete_runtime.Client(cfg['origin'], delete_runtime.load_token('', cfg['token_file']))
        bench = delete_runtime.DeleteBench(configuration['bench_prefix'], kwargs_format=configuration['bench_kwargs_format'])
        result = operator.delete_native(read=lambda path, params: client.request('GET', path, params=params),
            cleanup=lambda **kwargs: bench.call('purge_delete_vaults', **kwargs), intent_id=intent_id)
    else:
        paths = list(operator.store.root.glob('*.json'))
        observations.require(len(paths) <= 10000)
        matches = []
        for path in paths:
            frame = json.loads(private_bytes(path))['observation']
            if (frame['kind'] == 'delete_native' and frame['selectors'].get('run_id') == operator.run_id
                    and frame['payload'].get('intent_id') == intent_id):
                matches.append(frame['selectors'])
        observations.require(len(matches) == 1)
        sessions = create_session_factory()
        try:
            value = operator.delete_writer(selectors=matches[0], sessions=sessions, evidence=adapter.vectors,
                generation_ended=adapter.generation_ended, intent_id=intent_id)
            result = {'run_id': operator.run_id, 'intent_id': value['intent_id'],
                'writer_receipt_id': value['writer_receipt_id'], 'completed': 1}
        finally:
            sessions.kw['bind'].dispose()
    journal.append({'event': 'delete-intent-resumed', 'run_id': operator.run_id, 'intent_id': intent_id,
        'authority': authority, 'completed': result['completed'], 'at_ms': time.time_ns() // 1_000_000})
    return result


def main():
    parser = argparse.ArgumentParser(description='Complete an existing DELETE intent; never reissue DELETE')
    parser.add_argument('--config', required=True)
    parser.add_argument('--action', required=True)
    parser.add_argument('--intent-id', required=True)
    parser.add_argument('--authority', required=True, choices=['native', 'writer'])
    args = parser.parse_args()
    try:
        configuration = json.loads(private_bytes(args.config))
        result = complete_delete_intent(operator=delete_runtime.configured_operator(configuration), configuration=configuration,
            action_file=args.action, intent_id=args.intent_id, authority=args.authority)
    except (ContractRefusal, AdapterRefused) as exc:
        print(json.dumps({'state': 'pending', 'reason': exc.reason if isinstance(exc, DeleteCheckpointPending) else 'unavailable'}))
        return 1
    except Exception:  # noqa: BLE001 -- never print provider/SQL/command diagnostics at the operator boundary
        print(json.dumps({'state': 'refused', 'reason': 'unavailable'}))
        return 1
    print(json.dumps(result))
    return 0


# Import the module after OperatorRun exists: runtime composes that class.
# Module attributes are resolved only when the explicit operator command runs.
from tools.acceptance_v2.deploy import runtime as delete_runtime  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(main())
