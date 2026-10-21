"""Authenticated platform, independent gateway journal and nine-source sampler."""
from __future__ import annotations

import hashlib
import importlib
import io
import json
import os
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from urllib.parse import urlsplit

from contracts.assistant_v2.rules import canonical_json
from scr.exchange.platform_audit import collect_modal
from scr.gpu_modal.gateway.acceptance import Journal, now_ms, private_bytes, require
from tools.acceptance_v2.deploy.controllers import command

COMPONENTS = {'api', 'bridge', 'gateway', 'retrieval', 'modal', 'metrics', 'raven-card', 'realtime', 'generic-read'}


@contextmanager
def modal_server(configuration, *, sdk=None):
    """Operator-only SDK client; runtime containers never receive deploy tokens.

    Verified against installed Modal 1.5 Server.from_id/Client APIs. The SDK
    has no public close method; _close is contained here, never in web runtime.
    """
    if configuration.get('token_file'):
        credentials = json.loads(private_bytes(configuration['token_file'], 16384))
        require(set(credentials) == {'MODAL_TOKEN_ID', 'MODAL_TOKEN_SECRET'})
    else:
        credentials = {key: os.environ.get(key) for key in ('MODAL_TOKEN_ID', 'MODAL_TOKEN_SECRET')}
    require(all(isinstance(v, str) and 0 < len(v) <= 4096 for v in credentials.values()))
    sdk = sdk or importlib.import_module('modal')
    # Suppress provider startup/warning diagnostics too; only a fixed local
    # failure code is reported by the entrypoint. Never retain log content.
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        client = sdk.Client.from_credentials(credentials['MODAL_TOKEN_ID'], credentials['MODAL_TOKEN_SECRET'])
        try:
            yield sdk.Server.from_id(configuration['approved_server_id'], client=client)
        finally:
            client._close()


class GatewayNetwork:
    """Read the gateway-owned transport journal, sign as NETWORK, not Modal.

    This is independent of provider stdout. TLS packet counts alone cannot
    bind a body ID; the gateway journal records that ID before actual send and
    the execution receipt header after it. Neither is sufficient on its own.
    """
    def __init__(self, directory):
        self.journal = Journal(directory)

    def collect(self, *, operator, approval, gateway, approved_url, deployment_id, started_at_ms, finished_at_ms):
        action = approval.check()
        require(action['operation'] == 'modal_execution')
        require(action['starts_at_ms'] <= started_at_ms <= finished_at_ms <= action['expires_at_ms'])
        matches = [r for r in self.journal.read() if r.get('event') == 'transport-completed'
            and r.get('run_id') == operator.run_id and r.get('binding') == approval.binding
            and r.get('request_id') == gateway['request_id'] and r.get('execution_id') == gateway['execution_id']
            and started_at_ms <= r['started_at_ms'] <= r['completed_at_ms'] <= finished_at_ms]
        require(len(matches) == 1)
        record = matches[0]
        endpoint = urlsplit(approved_url)
        require(endpoint.scheme == 'https' and not endpoint.username and not endpoint.password)
        require((record['destination'], record['port']) == (endpoint.hostname, endpoint.port or 443)
            and record['socket_attempted'] is True and record['fault_injected'] is False and record['status'] == 200)
        value = {'run_id': operator.run_id, 'request_id': gateway['request_id'], 'execution_id': gateway['execution_id'],
            'deployment_id': deployment_id, 'destination_allowed': True,
            'started_at_ms': record['started_at_ms'], 'finished_at_ms': record['completed_at_ms'],
            'evidence_sha256': hashlib.sha256(canonical_json(record)).hexdigest()}
        return operator.save('network', {'run_id': operator.run_id, 'request_id': gateway['request_id']}, value)


class ModalAdapter:
    def __init__(self, configuration, server_factory=modal_server):
        self.configuration, self.server_factory = configuration, server_factory

    def collect(self, *, operator, approval, gateway, started_at_ms, finished_at_ms):
        action = approval.check()
        require(action['operation'] == 'modal_execution' and action['parameters'] == {})
        operator.require_binding(approval.binding)
        network = operator.store.read('network', operator.principal, {'run_id': operator.run_id, 'request_id': gateway['request_id']})
        require(network['execution_id'] == gateway['execution_id'])
        require(action['starts_at_ms'] <= started_at_ms <= finished_at_ms <= action['expires_at_ms'])
        config = self.configuration
        with self.server_factory(config) as server:
            value = collect_modal(server=server, run_id=operator.run_id, gateway=gateway, network=network,
                started_at_ms=started_at_ms, finished_at_ms=finished_at_ms,
                **{k: config[k] for k in ('workspace', 'approved_server_id', 'approved_url', 'approved_image_ref', 'approved_image_id', 'deployment')})
        return operator.save('modal_execution', {'run_id': operator.run_id, 'request_id': gateway['request_id']}, value)


class NineComponentSampler:
    """Configured operator commands read real sources; scan only in memory.

    Each command receives the exact window via literal {start_ms}/{end_ms}
    substitutions. It must return a closed JSON envelope from capture.py (or
    the native authority's identical relay). Empty/unavailable sources fail.
    Original native student messages must never be a capture source.
    """
    def __init__(self, sources, invoke=command):
        require(set(sources) == COMPONENTS)
        self.sources, self.invoke = sources, invoke

    def collect(self, *, operator, approval, canaries, started_at_ms, finished_at_ms, flow_window, error_window):
        action = approval.check()
        require(action['operation'] == 'hygiene' and action['parameters'] == {})
        require(len(set(canaries)) == 4 and all(isinstance(c, str) and c for c in canaries))
        require(action['starts_at_ms'] <= started_at_ms <= finished_at_ms <= now_ms() < action['expires_at_ms'])
        require(flow_window['run_id'] == operator.run_id and flow_window['complete'] is True
            and flow_window['started_at_ms'] <= started_at_ms and flow_window['finished_at_ms'] >= finished_at_ms)
        require(type(flow_window['backend_to_frappe_connections']) is int and flow_window['backend_to_frappe_connections'] >= 0)
        require(error_window['started_at_ms'] <= started_at_ms and error_window['finished_at_ms'] >= finished_at_ms)
        samples = {}
        for component, argv in self.sources.items():
            require(isinstance(argv, list) and '{start_ms}' in argv and '{end_ms}' in argv)
            expanded = [str(started_at_ms) if s == '{start_ms}' else str(finished_at_ms) if s == '{end_ms}' else s for s in argv]
            data = json.loads(self.invoke(expanded))
            require(set(data) == {'run_id', 'component', 'started_at_ms', 'finished_at_ms', 'complete', 'records'})
            require(data['run_id'] == operator.run_id and data['component'] == component and data['complete'] is True
                and data['started_at_ms'] <= started_at_ms and data['finished_at_ms'] >= finished_at_ms)
            samples[component] = data['records']
        return operator.hygiene(samples=samples, canaries=canaries,
            connections=flow_window['backend_to_frappe_connections'], error_window=error_window)


def iso_time(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000, UTC).isoformat()
