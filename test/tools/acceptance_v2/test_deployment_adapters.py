"""Operator adapters with fakes only; no provider/native network or real restart."""
import asyncio
import base64
import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contracts.assistant_v2.models import Binding, TupleFilter
from contracts.assistant_v2.rules import canonical_json
from scr.exchange.collector_store import AUTHORITIES, CollectorStore
from scr.exchange.observations import HOOKS
from scr.gpu_modal.gateway.acceptance import DOMAIN, AdapterRefused, GatewayAcceptance, Journal, action_name, now_ms, verify_action
from tools.acceptance_v2.deploy.controllers import Approval, Bench, FaultController, ProcessController, PurgeController, fresh_file
from tools.acceptance_v2.deploy.runtime import commissioned_hooks
from tools.acceptance_v2.deploy.sources import COMPONENTS, GatewayNetwork, ModalAdapter, NineComponentSampler, modal_server
from tools.acceptance_v2.operator_collectors import OperatorRun

B = {'site': 'university.test', 'owner_pseudonym': 'owner-a', 'channel_id': 'channel-a',
    'source_id': 'source-a', 'source_revision': 1, 'job_id': 'job-a'}
RUN = 'a' * 32
RESOURCE = {'kind': 'academic', 'site': B['site'], 'resource_id': 'pdf-a', 'resource_version': 1,
    'course_id': 'course-a', 'lesson_id': 'lesson-a', 'placement_id': 'placement-a', 'semester_id': 'semester-a'}


def private(path, value):
    path.write_bytes(value if isinstance(value, bytes) else canonical_json(value))
    path.chmod(0o600)
    return str(path)


class Setup:
    def __init__(self, root):
        self.root = root
        self.key = Ed25519PrivateKey.generate()
        self.public_file = private(root / 'public', base64.b64encode(self.key.public_key().public_bytes_raw()))
        self.dirs = {}
        for name in ('actions', 'state', 'journal', 'observations'):
            path = root / name; path.mkdir(mode=0o700); self.dirs[name] = path
        self.config_file = private(root / 'gateway.json', {'public_key_file': self.public_file,
            'actions_directory': str(self.dirs['actions']), 'state_directory': str(self.dirs['state']), 'journal_directory': str(self.dirs['journal'])})
        self.gateway = GatewayAcceptance(self.config_file)
        self.principal = SimpleNamespace(site=B['site'], owner_user_id=B['owner_pseudonym'], channel_id=B['channel_id'])
        self.store = CollectorStore.for_operator(self.dirs['observations'],
            {role: Ed25519PrivateKey.generate().private_bytes_raw() for role in set(AUTHORITIES.values())},
            release_commit='b' * 40, commissioned_hooks=HOOKS)
        self.run = OperatorRun(run_id=RUN, approved_bindings=[B], store=self.store, principal=self.principal, expires_at_ms=now_ms() + 60000)

    def approve(self, operation, binding=B, parameters=None, **overrides):
        value = {'schema': 'acceptance-deployment-action-v1', 'run_id': RUN, 'operation': operation,
            'action_id': 'c' * 32, 'starts_at_ms': now_ms() - 10000, 'expires_at_ms': now_ms() + 60000,
            'binding': json.loads(json.dumps(binding)), 'parameters': parameters or {}, **overrides}
        item = {'action': value, 'signature': base64.b64encode(self.key.sign(DOMAIN + canonical_json(value))).decode()}
        path = private(self.root / ('approval-' + operation + '.json'), item)
        return Approval(path, self.public_file, operation=operation, run_id=RUN, binding=binding)


@pytest.fixture
def setup(tmp_path):
    return Setup(tmp_path)


def native_empty(_path, _params):
    return {'message': {'binding': B, 'status_evidence': {'events': [{'payload': {'answer_id': None, 'card_id': None}}]}}}


def envelope(binding=B):
    return SimpleNamespace(manifest=SimpleNamespace(binding=Binding.model_validate(binding)), request_id='body-request')


@pytest.mark.parametrize('change', [
    {'binding': {**B, 'job_id': 'other'}}, {'expires_at_ms': 1}, {'starts_at_ms': now_ms() + 3600000},
    {'operation': 'purge'}, {'expires_at_ms': now_ms() + 5 * 3600000}])
def test_approval_refuses_wrong_binding_operation_and_window(setup, change):
    approval = setup.approve('failure')
    altered = {**approval.item, 'action': {**approval.item['action'], **change}}
    altered['signature'] = base64.b64encode(setup.key.sign(DOMAIN + canonical_json(altered['action']))).decode()
    with pytest.raises(AdapterRefused):
        verify_action(altered, setup.key.public_key().public_bytes_raw(), operation='failure', binding=B)


def test_tampered_and_world_readable_approval_refused(setup):
    approval = setup.approve('failure')
    approval.item['action']['binding']['job_id'] = 'other'
    with pytest.raises(AdapterRefused): approval.check()
    path = setup.root / 'gateway.json'; path.chmod(0o644)
    with pytest.raises(AdapterRefused): GatewayAcceptance(path)


def test_exact_job_fault_is_one_shot_restores_on_exception_and_survives_restart(setup):
    controller = FaultController(setup.config_file, setup.approve('failure'), native_empty)
    called = []
    async def upstream(request):
        called.append(request)
        return httpx.Response(200, headers={'x-university-execution-id': 'execution-a'}, json={})
    async def send(binding):
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            return await setup.gateway.send(client, client.build_request('POST', 'https://approved.modal.run/v1/chat/completions'),
                envelope=envelope(binding), http_request_id='http-id')
    with pytest.raises(RuntimeError):
        with setup.run.modal_fault(B, arm=controller.arm, restore=controller.restore, inspect_fault=controller.inspect_fault):
            assert asyncio.run(send({**B, 'job_id': 'other'})).status_code == 200
            with pytest.raises(httpx.ConnectError): asyncio.run(send(B))
            setup.gateway = GatewayAcceptance(setup.config_file)
            assert asyncio.run(send(B)).status_code == 200
            raise RuntimeError('drill-interrupted')
    assert len(called) == 2
    assert setup.run.last_fault['restored'] is True
    assert controller.inspect_fault(B)['transport_failures'] == 1
    with pytest.raises(AdapterRefused): controller.arm(B)
    assert not list(setup.dirs['actions'].iterdir())
    assert 'prompt' not in json.dumps(setup.gateway.journal.read())


def test_expired_signed_fault_does_not_touch_ordinary_dispatch(setup):
    approval = setup.approve('failure')
    approval.item['action']['expires_at_ms'] = now_ms() - 1
    approval.item['signature'] = base64.b64encode(setup.key.sign(DOMAIN + canonical_json(approval.item['action']))).decode()
    private(setup.dirs['actions'] / action_name('failure', B), approval.item)
    assert setup.gateway.consume_fault(B) is None
    assert not list(setup.dirs['state'].glob('*.used'))
    with pytest.raises(AdapterRefused):
        verify_action(approval.item, setup.key.public_key().public_bytes_raw(), operation='failure', binding=B)


def test_process_controller_changes_identity_reconnects_and_restores_on_error(setup):
    calls = []
    snapshots = [{'binding': B, 'instance': 'before', 'sequence': 2, 'cursor': 3, 'durable_snapshot': {'sequence': 2}},
        {'binding': B, 'instance': 'after', 'sequence': 2, 'cursor': 3, 'durable_snapshot': {'sequence': 2}}]
    current = [0]
    def invoke(argv):
        calls.append(argv)
        if argv[1] == 'restart': current[0] = 1
    controller = ProcessController(approval=setup.approve('lifecycle'), bench=SimpleNamespace(call=lambda *a, **kw: calls.append(a)),
        read=lambda *a: {'message': snapshots[current[0]]}, restart_command=['/usr/bin/supervisorctl', 'restart', 'bench-ai_chat-0'],
        ensure_command=['/usr/bin/supervisorctl', 'start', 'bench-ai_chat-0'], journal=Journal(setup.dirs['journal']),
        state_directory=setup.dirs['state'], invoke=invoke)
    observed = setup.run.restart(B, snapshot=controller.snapshot, restart=controller.restart, reconnect=controller.reconnect)
    assert observed['instance_before'] != observed['instance_after'] and observed['reconnect'] == {'sequence': 2}
    assert calls[-1] == ['/usr/bin/supervisorctl', 'start', 'bench-ai_chat-0']
    with pytest.raises(FileExistsError): controller.restart(B)


def test_restart_finally_starts_worker_when_restart_fails(setup):
    calls = []
    def broken(argv):
        calls.append(argv)
        if argv[1] == 'restart': raise RuntimeError('local-only')
    controller = ProcessController(approval=setup.approve('lifecycle'), bench=SimpleNamespace(call=lambda *a, **kw: None),
        read=lambda *a: {'message': {'binding': B, 'instance': 'before'}},
        restart_command=['/usr/bin/systemctl', 'restart', 'acceptance-canary-a.service'],
        ensure_command=['/usr/bin/systemctl', 'start', 'acceptance-canary-a.service'], journal=Journal(setup.dirs['journal']),
        state_directory=setup.dirs['state'], invoke=broken)
    with pytest.raises(RuntimeError): controller.restart(B)
    assert calls[-1][1] == 'start'


def test_purge_waits_for_writer_and_joins_exact_native_resource(setup):
    scope = TupleFilter(site=B['site'], owner_pseudonym=B['owner_pseudonym'], any_of=[RESOURCE])
    proof = {'readback_verified': True, 'vector_count': 0, 'resources': [{'state': 'purged', 'writer_fenced': True,
        'producers_drained': True, 'text_count': 0, 'encrypted_chunk_count': 0, 'tombstone': {'journal_digest': 'd' * 64},
        'versions': [{'fence': 'fence-a'}]}]}
    calls = []
    native = {'run_id': RUN, 'resource': RESOURCE, 'vault_count': 0}
    controller = PurgeController(approval=setup.approve('purge', parameters={'resource': RESOURCE}),
        bench=SimpleNamespace(call=lambda *a, **kw: calls.append(a)), native=lambda *a: {'message': native},
        writer=SimpleNamespace(evidence=lambda **kw: proof), journal=Journal(setup.dirs['journal']), state_directory=setup.dirs['state'])
    proof['resources'][0]['producers_drained'] = False
    with pytest.raises(AdapterRefused): controller.collect(setup.run, scope)
    assert calls == []
    proof['resources'][0]['producers_drained'] = True
    assert controller.collect(setup.run, scope)['vault_count'] == 0
    assert calls == [('purge_vaults',)]
    observed = setup.store.read('purge', setup.principal, {'run_id': RUN})
    assert observed['resource'] == RESOURCE and observed['writer_fenced']


def test_fresh_file_uses_normal_api_binds_fresh_catalog_and_cleans_in_finally(setup):
    pdf = b'%PDF-1.4 synthetic only'
    approval = setup.approve('install', parameters={'pdf_sha256': hashlib.sha256(pdf).hexdigest(), 'lesson': 'L1'})
    calls = []
    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {'data': [] if method == 'GET' else {'name': 'file-fresh'}}
    def invoke(argv, **_kwargs):
        calls.append(('bench', argv))
        return json.dumps({'run_id': RUN, 'resource': RESOURCE, 'pdf_sha256': hashlib.sha256(pdf).hexdigest(),
            'catalog_state': 'pending'}).encode()
    bench = Bench(['/opt/bench', '--site', 'university.test'], kwargs_format='python-literal-v1', invoke=invoke)
    with pytest.raises(RuntimeError):
        with fresh_file(approval=approval, native=SimpleNamespace(request=request), bench=bench, pdf=pdf, lesson='L1',
                resource=lambda *args: RESOURCE, journal=Journal(setup.dirs['journal']), state_directory=setup.dirs['state']):
            raise RuntimeError('drill-interrupted')
    assert calls[1][0:2] == ('POST', '/api/resource/File')
    assert any('bind_resource' in arg for arg in calls[2][1])
    assert calls[-1][0:2] == ('DELETE', '/api/resource/File/file-fresh')


def test_nine_samples_bound_to_both_nonces_identities_and_complete_window(setup):
    now = now_ms()
    approval = setup.approve('hygiene')
    sources = {c: [c, '{start_ms}', '{end_ms}'] for c in COMPONENTS}
    def invoke(argv):
        return canonical_json({'run_id': RUN, 'component': argv[0], 'started_at_ms': now - 1000, 'finished_at_ms': now,
            'complete': True, 'records': ['runtime-event nonce-a' if argv[0] == 'bridge' else 'runtime-event']})
    sampler = NineComponentSampler(sources, invoke=invoke)
    args = dict(operator=setup.run, approval=approval, canaries=['nonce-a', 'nonce-b', 'identity-a', 'identity-b'],
        started_at_ms=now - 1000, finished_at_ms=now, flow_window={'run_id': RUN, 'complete': True,
            'started_at_ms': now - 1000, 'finished_at_ms': now, 'backend_to_frappe_connections': 0},
        error_window={'run_id': RUN, 'started_at_ms': now - 1000, 'finished_at_ms': now})
    result = sampler.collect(**args)
    assert len(result['samples']) == 9 and sum(s['forbidden_matches'] for s in result['samples']) == 1
    assert 'nonce-a' not in json.dumps(result) and 'runtime-event' not in json.dumps(result)
    args['flow_window']['finished_at_ms'] -= 1
    with pytest.raises(AdapterRefused): sampler.collect(**args)
    with pytest.raises(AdapterRefused): NineComponentSampler({k: v for k, v in sources.items() if k != 'realtime'})


def test_network_and_modal_are_separate_authorities_and_join_body_and_execution(setup):
    now = now_ms()
    deployment = {'workspace': 'university', 'compute_region': 'eu-west', 'routing_region': 'eu-west', 'deployment_id': 'prod'}
    gateway = {'request_id': 'body-a', 'http_request_id': 'http-a', 'execution_id': 'execution-a', 'deployment': deployment}
    approval = setup.approve('modal_execution')
    setup.gateway.journal.append({'event': 'transport-completed', 'run_id': RUN, 'binding': B, 'request_id': 'body-a',
        'execution_id': 'execution-a', 'destination': 'approved.modal.run', 'port': 443, 'socket_attempted': True,
        'fault_injected': False, 'status': 200, 'started_at_ms': now - 500, 'completed_at_ms': now - 100})
    network = GatewayNetwork(setup.dirs['journal']).collect(operator=setup.run, approval=approval, gateway=gateway,
        approved_url='https://approved.modal.run', deployment_id='prod', started_at_ms=now - 1000, finished_at_ms=now)
    receipt = {'schema': 'university-generation-execution-v1', 'request_id': 'body-a', 'http_request_id': 'modal-http',
        'execution_id': 'execution-a', 'deployment': deployment, 'started_at_ms': now - 500, 'completed_at_ms': now - 100}
    entry = SimpleNamespace(message=json.dumps(receipt), object_id='fu-approved', context_ids=['ta-container'], timestamp=datetime.fromtimestamp(now / 1000, UTC))
    info = SimpleNamespace(server_url='https://approved.modal.run', unauthenticated=False,
        image_info=SimpleNamespace(image_id='im-approved', image_name=None), routing_region='eu-west', compute_regions=['eu-west'])
    @contextmanager
    def server(_config):
        yield SimpleNamespace(info=lambda **kw: info, object_id='fu-approved', logs=SimpleNamespace(fetch=lambda **kw: [entry]))
    adapter = ModalAdapter({'workspace': 'university', 'approved_server_id': 'fu-approved', 'approved_url': info.server_url,
        'approved_image_ref': '', 'approved_image_id': 'im-approved', 'deployment': deployment}, server_factory=server)
    value = adapter.collect(operator=setup.run, approval=approval, gateway=gateway, started_at_ms=now - 1000, finished_at_ms=now)
    assert value['execution_id'] == network['execution_id']
    gateway['execution_id'] = 'foreign'
    with pytest.raises(AdapterRefused): adapter.collect(operator=setup.run, approval=approval, gateway=gateway, started_at_ms=now - 1000, finished_at_ms=now)


def test_authenticated_sdk_credentials_stay_operator_only_and_close_in_finally(setup):
    secret_file = private(setup.root / 'token.json', {'MODAL_TOKEN_ID': 'synthetic-id', 'MODAL_TOKEN_SECRET': 'synthetic-value'})
    calls = []
    client = SimpleNamespace(_close=lambda: calls.append('closed'))
    sdk = SimpleNamespace(Client=SimpleNamespace(from_credentials=lambda *args: calls.append(args) or client),
        Server=SimpleNamespace(from_id=lambda *args, **kw: 'server'))
    with pytest.raises(RuntimeError):
        with modal_server({'token_file': secret_file, 'approved_server_id': 'fu-approved'}, sdk=sdk) as server:
            assert server == 'server'
            raise RuntimeError('drill-interrupted')
    assert calls == [('synthetic-id', 'synthetic-value'), 'closed']


def test_commissioning_dry_run_advertises_twelve_only_with_all_attached_smokes(setup):
    result = commissioned_hooks(adapters=dict.fromkeys(HOOKS, object()), smoke=dict.fromkeys(HOOKS, True))
    assert len(result['commissioned_hooks']) == 12 and result['production_accepted'] is False
    with pytest.raises(AdapterRefused): commissioned_hooks(adapters=dict.fromkeys(HOOKS, object()), smoke={**dict.fromkeys(HOOKS, True), 'failure': False})
    # API capability integration is covered in the shared collector suite;
    # this verifies the deployable store inventory feeds exactly the same set.
    assert set(setup.store.hooks) == set(result['commissioned_hooks'])


def test_independent_flow_window_signature_refuses_cross_run_and_partial_capture(setup):
    from cryptography.exceptions import InvalidSignature

    from tools.acceptance_v2.deploy.flow import DOMAIN, native_connections, verify_window
    value = {'run_id': RUN, 'started_at_ms': 10, 'finished_at_ms': 20, 'complete': True, 'backend_to_frappe_connections': 0}
    item = {'window': value, 'signature': base64.b64encode(setup.key.sign(DOMAIN + canonical_json(value))).decode()}
    public = setup.key.public_key().public_bytes_raw()
    assert verify_window(item, public, run_id=RUN, start=11, end=19) == value
    with pytest.raises(AdapterRefused): verify_window(item, public, run_id='b' * 32, start=11, end=19)
    with pytest.raises(AdapterRefused): verify_window(item, public, run_id=RUN, start=11, end=21)
    value['backend_to_frappe_connections'] = 1
    with pytest.raises(InvalidSignature): verify_window(item, public, run_id=RUN, start=11, end=19)
    assert native_connections(['tcp src=172.20.1.2 dst=192.0.2.10 sport=456 dport=443 src=192.0.2.10 dst=172.20.1.2',
        'tcp src=172.20.1.2 dst=198.51.100.1 sport=456 dport=443'],
        backend_networks=['172.20.0.0/16'], native_addresses=['192.0.2.10']) == 1


def test_disarmed_unconsumed_fault_cannot_be_replayed(setup):
    approval = setup.approve('failure')
    controller = FaultController(setup.config_file, approval, native_empty)
    controller.arm(B)
    controller.restore(B)
    private(setup.dirs['actions'] / action_name('failure', B), approval.item)
    assert setup.gateway.consume_fault(B) is None


def test_wrong_native_purge_tuple_is_refused_before_mutation(setup):
    calls = []
    controller = PurgeController(approval=setup.approve('purge', parameters={'resource': RESOURCE}),
        bench=SimpleNamespace(call=lambda *a, **kw: calls.append(a)),
        native=lambda *a: {'message': {'run_id': RUN, 'resource': {**RESOURCE, 'resource_id': 'bootstrap'}}},
        writer=SimpleNamespace(evidence=lambda **kw: pytest.fail('must refuse before writer read')),
        journal=Journal(setup.dirs['journal']), state_directory=setup.dirs['state'])
    with pytest.raises(AdapterRefused):
        controller.collect(setup.run, TupleFilter(site=B['site'], owner_pseudonym=B['owner_pseudonym'], any_of=[RESOURCE]))
    assert calls == []


def test_recording_handshake_failure_restores_signed_arm(setup, monkeypatch):
    import importlib

    module = importlib.import_module('tools.acceptance_v2.deploy.adapters')
    approval = setup.approve('modal_execution')
    config = {'binding': B, 'run_id': RUN, 'public_key_file': setup.public_file, 'audit_directory': str(setup.dirs['journal']),
        'state_directory': str(setup.dirs['state']), 'gateway_configuration': setup.config_file}
    adapter = module.DeploymentAdapters(setup.run, config, str(setup.root / 'approval-modal_execution.json'))
    calls = []
    def fail(method, **kwargs):
        calls.append((method, kwargs))
        raise RuntimeError('local-only')
    monkeypatch.setattr(adapter, 'bench', lambda: SimpleNamespace(call=fail))
    with pytest.raises(RuntimeError): adapter.record()
    assert calls == [('release_recording', {'run_id': RUN, 'binding': B})]
    assert not list(setup.dirs['actions'].iterdir())
    assert any(r['event'] == 'recording-restored' and r['action_id'] == approval.item['action']['action_id'] for r in setup.gateway.journal.read())


def test_record_budget_derives_from_job_deadline_permits_margin_and_signed_expiry(setup, monkeypatch):
    import tools.acceptance_v2.deploy.adapters as module
    now = now_ms()
    monkeypatch.setattr(module, 'now_ms', lambda: now)
    setup.run.expires_at_ms = now + 900_000
    adapter = module.DeploymentAdapters(setup.run, {'binding': B, 'run_id': RUN,
        'audit_directory': str(setup.dirs['journal']), 'record_job_deadline_ms': now + 120_000}, 'unused')
    action = {'expires_at_ms': now + 900_000}
    assert adapter.record_timeout(action) == 246  # 120 + 30 + 30 + 1 + 65
    assert adapter.record_timeout(action, timeout=90) == 246
    adapter.config['record_job_deadline_ms'] -= 20_000
    assert adapter.record_timeout(action) == 226
    adapter.config['record_cold_start_budget_ms'] = 600_000
    assert adapter.record_timeout(action) == 826
    assert adapter.record_timeout({'expires_at_ms': now + 99_000}) == 99
    setup.run.expires_at_ms = now + 50_000
    assert adapter.record_timeout(action) == 50


def test_record_legitimate_115_second_progress_is_not_cut_off_at_90(setup, monkeypatch):
    import tools.acceptance_v2.deploy.adapters as module
    now = now_ms()
    setup.run.expires_at_ms = now + 600_000
    approval = setup.approve('modal_execution', expires_at_ms=setup.run.expires_at_ms)
    config = {'binding': B, 'run_id': RUN, 'public_key_file': setup.public_file, 'audit_directory': str(setup.dirs['journal']),
        'state_directory': str(setup.dirs['state']), 'gateway_configuration': setup.config_file,
        'record_job_deadline_ms': now + 120_000}
    adapter = module.DeploymentAdapters(setup.run, config, str(setup.root / 'approval-modal_execution.json'))
    elapsed, released = [0], []
    monkeypatch.setattr(module.time, 'monotonic', lambda: elapsed[0])
    monkeypatch.setattr(module, 'now_ms', lambda: now + int(elapsed[0] * 1000))
    def sleep(seconds):
        elapsed[0] += seconds
        if elapsed[0] == 115:
            setup.gateway.journal.append({'event': 'transport-completed', 'run_id': RUN, 'binding': B,
                'action_id': approval.item['action']['action_id'], 'request_id': 'request-a', 'http_request_id': 'http-a',
                'execution_id': 'execution-a', 'started_at_ms': now, 'completed_at_ms': now + 115_000})
    monkeypatch.setattr(module.time, 'sleep', sleep)
    monkeypatch.setattr(adapter, 'bench', lambda: SimpleNamespace(call=lambda *a, **kw: released.append(a)))
    assert adapter.record()['execution_id'] == 'execution-a'
    assert elapsed[0] == 115 and released == [('release_recording',)]
    assert not list(setup.dirs['actions'].iterdir())


def test_bounded_operator_commands_kill_oversized_and_timed_out_sources():
    import sys

    from tools.acceptance_v2.deploy.controllers import bounded_process
    with pytest.raises(AdapterRefused):
        bounded_process([sys.executable, '-c', 'import sys; sys.stdout.write("x" * 100000)'], maximum=4096)
    with pytest.raises(AdapterRefused):
        bounded_process([sys.executable, '-c', 'import time; time.sleep(30)'], timeout=0.05)


def test_in_memory_window_refuses_gaps_overflow_and_missing_samples():
    from tools.acceptance_v2.deploy.window import SampleWindow
    window = SampleWindow(RUN)
    window.append('api', ['runtime event'], 10, 20)
    assert window.snapshot('api', 11, 19)['records'] == ['runtime event']
    with pytest.raises(AdapterRefused): window.snapshot('api', 9, 19)
    with pytest.raises(AdapterRefused): window.snapshot('api', 11, 21)
    window.failed = True
    with pytest.raises(AdapterRefused): window.snapshot('api', 11, 19)
    with pytest.raises(AdapterRefused): window.append('api', ['x' * (4 * 1024 * 1024)], 20, 21)


def test_realtime_wire_capture_authenticates_handles_ping_scans_frames_and_closes(setup):
    import threading

    from tools.acceptance_v2.deploy.realtime import RealtimeSample, listen
    sample, stop, calls = RealtimeSample(RUN), threading.Event(), []
    config = {'origin': 'https://university.test', 'binding': B,
        'token_file': private(setup.root / 'native-token', b'synthetic-id:synthetic-secret')}
    frames = iter(['0{"sid":"session-id"}', '40/university.test,{"sid":"namespace-session"}', '2',
        '42/university.test,["assistant_status",{"accidental":"nonce-a"}]'])
    class Socket:
        def __enter__(self): return self
        def __exit__(self, *_args): calls.append('closed')
        def recv(self, **_kwargs):
            frame = next(frames)
            if frame.startswith('42'):
                stop.set()
            return frame
        def send(self, data): calls.append(data)
    def connect(url, **kwargs):
        calls.append((url, kwargs['additional_headers'], kwargs['proxy']))
        return Socket()
    listen(config, setup.approve('hygiene'), sample, stop, connector=connect)
    assert not sample.failed and calls[-1] == 'closed' and '3' in calls
    assert 'nonce-a' in sample.snapshot(sample.started, sample.finished)['records'][0]
    assert calls[0][1] == {'Authorization': 'token synthetic-id:synthetic-secret'} and calls[0][2] is None


def test_socket_disconnect_invalidates_realtime_window(setup):
    import threading

    from tools.acceptance_v2.deploy.realtime import RealtimeSample, listen
    sample, stop = RealtimeSample(RUN), threading.Event()
    config = {'origin': 'https://university.test', 'binding': B, 'token_file': private(setup.root / 'native-token', b'id:secret')}
    def disconnected(*_args, **_kwargs): raise OSError('raw sensitive transport data')
    listen(config, setup.approve('hygiene'), sample, stop, connector=disconnected)
    assert sample.failed and stop.is_set()
    with pytest.raises(AdapterRefused): sample.snapshot(1, 2)


def test_conntrack_decoder_reads_original_ipv4_ipv6_only_and_refuses_truncation():
    import ipaddress
    import socket
    import struct

    from tools.acceptance_v2.deploy.flow import conntrack_lines, receive
    def attribute(kind, value):
        data = struct.pack('HH', 4 + len(value), kind) + value
        return data + b'\0' * (-len(data) % 4)
    def message(src, dst):
        ipv6 = ':' in src
        addresses = attribute(3 if ipv6 else 1, ipaddress.ip_address(src).packed) + attribute(4 if ipv6 else 2, ipaddress.ip_address(dst).packed)
        protocol = attribute(1, b'\x06') + attribute(2, struct.pack('!H', 100)) + attribute(3, struct.pack('!H', 443))
        body = b'\x00' * 4 + attribute(1, attribute(1, addresses) + attribute(2, protocol))
        return struct.pack('IHHII', len(body) + 16, 256, 0, 0, 0) + body
    rows = conntrack_lines(message('172.20.1.2', '192.0.2.10') + message('2001:db8::1', '2001:db8::2'))
    assert rows == ['src=172.20.1.2 dst=192.0.2.10 sport=100 dport=443', 'src=2001:db8::1 dst=2001:db8::2 sport=100 dport=443']
    with pytest.raises(AdapterRefused): conntrack_lines(b'broken')
    with pytest.raises(AdapterRefused): receive(SimpleNamespace(recvmsg=lambda _n: (b'partial', [], socket.MSG_TRUNC, None)))


def test_commissioning_executable_dry_run_exercises_five_sources_and_real_capabilities(tmp_path):
    from tools.acceptance_v2.deploy.commission import dry_run
    result = dry_run(tmp_path)
    assert len(result['commissioned_hooks']) == 12 and result['capabilities']['operator_required'] == []
    assert result['transport_smokes'] == {'bench-execute': True, 'delete-bench-execute': True, 'native-approval-rpc': True}
    assert set(HOOKS).issubset(result['capabilities']['hooks'])
    assert len(result['adapter_smokes']) == 5 and all(result['adapter_smokes'].values())
    assert result['mode'] == 'fixture' and result['production_accepted'] is False


@pytest.mark.parametrize('header,expected', [('exec-' + 'a' * 32, 'exec-' + 'a' * 32), ('PRIVATE nonce-a prompt', None)])
def test_gateway_journal_keeps_only_closed_execution_receipt_ids(setup, header, expected):
    approval = setup.approve('modal_execution')
    private(setup.dirs['actions'] / action_name('modal_execution', B), approval.item)
    async def send():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, headers={'x-university-execution-id': header}))) as client:
            return await setup.gateway.send(client, client.build_request('POST', 'https://approved.modal.run/v1/chat/completions'),
                envelope=envelope(), http_request_id='http-a')
    assert asyncio.run(send()).status_code == 200
    rows = setup.gateway.journal.read()
    assert next(r for r in rows if r['event'] == 'transport-completed')['execution_id'] == expected
    assert 'PRIVATE' not in json.dumps(rows)


def test_multi_identity_sampler_reads_both_native_sources_without_saving_plaintext(monkeypatch):
    import importlib

    module = importlib.import_module('tools.acceptance_v2.deploy.capture')
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        return 0, argv[0].encode()
    monkeypatch.setattr(module, 'bounded_process', run)
    sources = [{'kind': 'command', 'argv': [identity, '{start_iso}', '{end_iso}']} for identity in ('identity-a', 'identity-b')]
    assert module.capture({'kind': 'multi', 'sources': sources}, start=1000, end=2000) == ['identity-a', 'identity-b']
    assert len(calls) == 2 and all('1970' in argv[1] and '1970' in argv[2] for argv in calls)
