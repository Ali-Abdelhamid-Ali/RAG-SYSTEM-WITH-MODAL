"""Executable composition for operator Collectors; no web-side mutations."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from pathlib import Path

from contracts.assistant_v2.models import OPERATION_PERMIT_TTL_MS, RUNNER_PERMIT_TTL_MS
from scr.gpu_modal.gateway.acceptance import GatewayAcceptance, Journal, action_name, exclusive_json, now_ms, private_bytes, private_directory, require
from scr.permits.service import CHECKPOINT_WAIT_MS
from tools.acceptance_v2.deploy.completion import CompletionRefused, WaitBudget
from tools.acceptance_v2.deploy.controller_runner import launch, record_source
from tools.acceptance_v2.deploy.controllers import Approval, Bench, FaultController, ProcessController, PurgeController, command
from tools.acceptance_v2.deploy.flow import verify_window
from tools.acceptance_v2.deploy.install import REASONS, InstallController, InstallRefused, index_reply
from tools.acceptance_v2.deploy.kwargs_contract import FORMATS, TransportFailure
from tools.acceptance_v2.deploy.sources import GatewayNetwork, ModalAdapter, NineComponentSampler
from tools.acceptance_v2.transport import Live, NativeClient
from tools.raven_linkage.client import Client, load_token


class CommandWriter:
    def __init__(self, argv, scope_file):
        self.argv, self.scope_file = argv, scope_file

    def evidence(self, *, scope):
        require(json.loads(private_bytes(self.scope_file)) == scope.model_dump(mode='json'))
        return json.loads(command([*self.argv, '--scope-file', self.scope_file]))


class DeploymentAdapters:
    def __init__(self, operator, configuration, action_file):
        self.operator, self.config, self.action_file = operator, configuration, action_file
        self.binding = configuration['binding']
        operator.require_binding(self.binding)
        require(configuration['run_id'] == operator.run_id)
        self.journal = Journal(configuration['audit_directory'])

    def approval(self, operation):
        return Approval(self.action_file, self.config['public_key_file'], operation=operation,
            run_id=self.operator.run_id, binding=self.binding)

    def native(self):
        config = self.config['native']
        return Client(config['origin'], load_token('', config['token_file']))

    def read(self, path, params):
        return self.native().request('GET', path, params=params)

    def bench(self):
        if self.config.get('bench_kwargs_format') not in FORMATS:
            raise TransportFailure('kwargs_contract_required', side_effects='none')
        return Bench(self.config['bench_prefix'], kwargs_format=self.config['bench_kwargs_format'])

    def writer(self):
        return CommandWriter(self.config['writer_command'], self.config['scope_file'])

    def record_timeout(self, action, *, timeout=None):
        """Deadline-derived wait, bounded by both signed approval windows.

        Older handoffs carry only the binding: their A0 execution budget is
        120s. New operator configs can pin the actual immutable job deadline.
        Queue/permit transport and journal visibility need their own margin.
        An explicit old 90s argument cannot truncate a valid job.
        """
        now = now_ms()
        job_deadline = self.config.get('record_job_deadline_ms', now + 120_000)
        cold = self.config.get('record_cold_start_budget_ms', 0)
        require(type(job_deadline) is int and job_deadline > 0
            and type(cold) is int and 0 <= cold <= 600_000)
        margin = (2 * RUNNER_PERMIT_TTL_MS + OPERATION_PERMIT_TTL_MS + CHECKPOINT_WAIT_MS) / 1000
        derived = max(0, (job_deadline + cold - now) / 1000) + margin
        if timeout is not None:
            require(type(timeout) in (int, float) and 0 < timeout <= 900)
            derived = max(derived, timeout)
        return min(derived, max(0, (min(action['expires_at_ms'], self.operator.expires_at_ms) - now) / 1000))

    def record(self, *, timeout=None):
        approval = self.approval('modal_execution')
        action = approval.claim(self.config['state_directory'])
        require(action['parameters'] == {})
        gateway = GatewayAcceptance(self.config['gateway_configuration'])
        path = gateway.actions / action_name('modal_execution', self.binding)
        exclusive_json(path, approval.item)
        try:
            seconds = self.record_timeout(action, timeout=timeout)
            require(seconds > 0)
            deadline = time.monotonic() + seconds
            self.bench().call('release_recording', run_id=self.operator.run_id, binding=self.binding)
            while True:
                approval.check()
                require(now_ms() < self.operator.expires_at_ms)
                records = [r for r in gateway.journal.read() if r.get('action_id') == action['action_id']
                    and r.get('binding') == self.binding and r.get('run_id') == self.operator.run_id
                    and r['event'] in {'transport-completed', 'transport-failed'}]
                if records:
                    require(len(records) == 1 and records[0]['event'] == 'transport-completed' and records[0]['execution_id'])
                    return {k: records[0][k] for k in ('request_id', 'http_request_id', 'execution_id', 'started_at_ms', 'completed_at_ms')}
                if time.monotonic() >= deadline:
                    raise CompletionRefused('not_yet_complete', budget_seconds=seconds)
                time.sleep(0.25)
        finally:
            if path.exists():
                require(json.loads(private_bytes(path)) == approval.item)
                path.unlink()
            self.journal.append({'event': 'recording-restored', 'at_ms': now_ms(), 'action_id': action['action_id']})

    def modal(self, data):
        return ModalAdapter(self.config['modal']).collect(operator=self.operator, approval=self.approval('modal_execution'), **data)

    def complete_recording(self, data):
        """Post-record handoff. This operation never releases another generation."""
        approval = self.approval('modal_execution')
        action = approval.check()
        budget = WaitBudget(expires_at_ms=min(action['expires_at_ms'], self.operator.expires_at_ms),
            timeout=self.config.get('completion_timeout_seconds', 120))
        if budget.remaining() <= 0:
            raise CompletionRefused('not_yet_complete')
        transport = Live({'evidence': self.config['evidence_target']}, timeout=min(20, budget.remaining()))
        context = {'site': self.binding['site'], 'release_commit': self.operator.store.release_commit,
            'run_id': self.operator.run_id}
        transport.start_session(context)
        def window(gateway):
            approval.check()
            return {'gateway': gateway, 'started_at_ms': action['starts_at_ms'], 'finished_at_ms': now_ms()}
        def observe(operation, payload, remaining):
            # Each prefix has its own authority config/key mount. The joining
            # process must never acquire both NETWORK and MODAL signing keys.
            fd, path = tempfile.mkstemp(prefix='.completion-', dir=private_directory(self.config['state_directory']))
            try:
                with os.fdopen(fd, 'w') as stream:
                    json.dump(payload, stream)
                return launch([*self.config[operation + '_command'], '--input', path], timeout=remaining)
            finally:
                Path(path).unlink(missing_ok=True)
        def read_modal(remaining):
            transport.timeout = min(20, remaining)
            return transport.send({'target': 'evidence', 'method': 'GET',
                'path': '/v2/acceptance/modal_execution',
                'params': {'run_id': self.operator.run_id, 'request_id': data['request_id']}}, context)
        native_config = self.config['native']
        native_client = NativeClient(native_config['origin'], load_token('', native_config['token_file']))
        def read_native(remaining):
            reply = native_client.request_reply('GET', '/api/method/raven_chat_bridge.commissioning.acceptance_chain',
                params={'source_id': self.binding['source_id'], 'source_revision': self.binding['source_revision']},
                timeout=min(20, remaining))
            if reply.status != 200 or not isinstance(reply.body.get('message'), dict):
                raise CompletionRefused('controller_refused', stage='vault')
            return reply.body['message']
        return record_source(binding=self.binding, recording=data, budget=budget,
            expires_at_ms=action['expires_at_ms'],
            read_backend=lambda remaining: launch(self.config['backend_command'], timeout=min(20, remaining)),
            collect_network=lambda gateway, remaining: observe('network', {**window(gateway),
                'approved_url': self.config['modal']['approved_url'],
                'deployment_id': self.config['modal']['deployment']['deployment_id']}, remaining),
            collect_modal=lambda gateway, remaining: observe('modal', window(gateway), remaining),
            read_modal=read_modal, read_native=read_native)

    def network(self, data):
        return GatewayNetwork(self.config['gateway_journal']).collect(operator=self.operator,
            approval=self.approval('modal_execution'), **data)

    def fault(self, data, *, timeout=90):
        controller = FaultController(self.config['gateway_configuration'], self.approval('failure'), self.read)
        try:
            with self.operator.modal_fault(self.binding, arm=controller.arm, restore=controller.restore, inspect_fault=controller.inspect_fault):
                self.bench().call('release_fault', run_id=self.operator.run_id, binding=self.binding)
                deadline = time.monotonic() + timeout
                while True:
                    controller.approval.check()
                    records = controller.gateway.journal.read()
                    if any(r.get('event') == 'transport-failed' and r.get('binding') == self.binding
                           and r.get('run_id') == self.operator.run_id and r.get('action_id') == controller.action['action_id'] and r.get('fault_injected') is True for r in records):
                        break
                    require(time.monotonic() < deadline)
                    time.sleep(0.25)
        finally:
            self.journal.append({'event': 'fault-controller-finished', 'at_ms': now_ms(), 'binding': self.binding})
        # Join actual backend/native termination and a real gateway sample.
        require(set(data) == {'canaries'} and len(set(data['canaries'])) == 4)
        deadline = time.monotonic() + timeout
        while True:
            controller.approval.check()
            backend = json.loads(command(self.config['backend_command']))
            native = self.read('/api/method/raven_chat_bridge.commissioning.acceptance_chain',
                {'source_id': self.binding['source_id'], 'source_revision': self.binding['source_revision']})['message']
            require(backend['binding'] == native['binding'] == self.binding)
            status = native['status_evidence']['reconnect']['status']
            require(backend['result'] is None)
            if backend['state'] in {'failed', 'uncertain'} and status in {'refused', 'deferred'}:
                break
            require(time.monotonic() < deadline)
            time.sleep(0.25)
        require(backend['negative']['fallback_used'] is False and backend['negative']['general_fallback_requests'] == 0)
        sample = command(self.config['failure_sample_command']).decode('utf-8', errors='replace')
        require(bool(sample) and all(c not in sample for c in data['canaries']))
        failures = [r for r in records if r.get('event') == 'transport-failed' and r.get('binding') == self.binding
            and r.get('run_id') == self.operator.run_id and r.get('action_id') == controller.action['action_id'] and r.get('fault_injected') is True]
        require(len(failures) == self.operator.last_fault['transport_failures'] == 1)
        dispatches = [{'binding': self.binding, 'upstream_attempted': True, 'outcome': 'failed',
            'fallback_requests': 0, 'general_fallback_requests': backend['negative']['general_fallback_requests'], 'plaintext_logged': False}]
        return self.operator.failure(binding=self.binding, dispatches=dispatches, native_status=status, status_evidence=native['status_evidence'])

    def restart(self):
        config = self.config['process']
        controller = ProcessController(approval=self.approval('lifecycle'), bench=self.bench(), read=self.read,
            journal=self.journal, state_directory=self.config['state_directory'], **config)
        observed = self.operator.restart(self.binding, snapshot=controller.snapshot, restart=controller.restart, reconnect=controller.reconnect)
        backend = json.loads(command(self.config['lifecycle_backend_command']))
        dispatches = [{'binding': r['binding']} for r in Journal(self.config['gateway_journal']).read()
            if r['event'] == 'transport-start' and r['run_id'] == self.operator.run_id]
        return self.operator.lifecycle_sources(read=self.read, backend=backend, dispatches=dispatches, restart=observed)

    def hygiene(self, data):
        public = json.loads(private_bytes(self.config['observer_public_key_file']))
        data = {**data, 'flow_window': verify_window(data['flow_window'], base64.b64decode(public['network'], validate=True),
            run_id=self.operator.run_id, start=data['started_at_ms'], end=data['finished_at_ms'])}
        return NineComponentSampler(self.config['sample_commands']).collect(operator=self.operator,
            approval=self.approval('hygiene'), **data)

    def purge(self):
        controller = PurgeController(approval=self.approval('purge'), bench=self.bench(), native=self.read,
            writer=self.writer(), journal=self.journal, state_directory=self.config['state_directory'])
        return controller.collect(self.operator, json.loads(private_bytes(self.config['scope_file'])))

    def bind_file(self, data):
        try:
            return InstallController(approval=self.approval('install'), bench=self.bench(), journal=self.journal,
                state_directory=self.config['state_directory'], timeout=self.config.get('install_timeout_seconds', 300)).install(data)
        except (InstallRefused, TransportFailure) as exc:
            # Existing writer-signed index handoff accepts a closed state string;
            # no API/schema widening or unsigned controller-health read required.
            reason = exc.reason if exc.reason in REASONS else 'install_transport_failed'
            _, payload = index_reply({'state': 'refused', 'reason': reason})
            self.operator.save('index', {'run_id': self.operator.run_id}, payload)
            if isinstance(exc, TransportFailure):
                raise InstallRefused(reason) from None
            raise
