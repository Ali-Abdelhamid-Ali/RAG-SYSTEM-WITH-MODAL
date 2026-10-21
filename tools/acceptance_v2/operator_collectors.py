"""Operator-process collectors/controllers; never installed as web mutations.

The caller runs on the operator host with explicit canary authorization. Source
adapters are fixed at commissioning (platform/network/writer/process owners),
not supplied by students or remote request parameters. No native credential is
accepted by the RAG API. Controller operations always restore in finally.
"""
from __future__ import annotations

import time
from contextlib import contextmanager

from contracts.assistant_v2.models import Binding
from scr.exchange import observations
from scr.exchange.platform_audit import collect_modal
from tools.acceptance_v2.deploy.adapters import DeploymentAdapters


class OperatorRun:
    def __init__(self, *, run_id, approved_bindings, store, principal, expires_at_ms):
        self.run_id, self.store, self.principal = run_id, store, principal
        self.bindings = [Binding.model_validate(b).model_dump(mode='json') for b in approved_bindings]
        self.expires_at_ms = expires_at_ms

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
