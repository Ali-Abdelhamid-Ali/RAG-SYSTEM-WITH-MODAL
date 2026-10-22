# ruff: noqa: F811 -- imported native and operator fixtures
"""The executable DELETE adapter uses two roles and fixed approved operations."""
import base64
import copy
from types import SimpleNamespace
from uuid import uuid4

import pytest

# Make the imported producer fixture's native dependencies available locally.
from bridge.tests.test_delete_completion import cleanup as cleanup
from bridge.tests.v2_double import site as site
from contracts.assistant_v2.rules import ContractRefusal, canonical_json
from scr.exchange.observations import HOOKS, read_delete_completion
from scr.gpu_modal.gateway.acceptance import DOMAIN, AdapterRefused, Journal, now_ms
from test.tools.acceptance_v2.test_delete_producers import producer as producer
from test.tools.acceptance_v2.test_delete_producers import remove
from test.tools.acceptance_v2.test_deployment_adapters import RUN, B, private
from test.tools.acceptance_v2.test_deployment_adapters import setup as setup
from tools.acceptance_v2.deploy import runtime
from tools.acceptance_v2.deploy.runtime import DeleteRuntime, commissioned_hooks


def adapter(setup, operator=None, binding=B):
    operator = operator or setup.run
    operator.delete_principals = getattr(operator, 'delete_principals', {binding['owner_pseudonym']: binding['channel_id']})
    approval_sha = getattr(operator, 'delete_approval_sha256', 'f' * 64)
    parameters = {'delete_completion': 'delete-completion-v1', 'owner_approval_sha256': approval_sha,
        'delete_principals': operator.delete_principals}
    action = {'schema': 'acceptance-deployment-action-v1', 'run_id': operator.run_id, 'operation': 'install',
        'action_id': 'd' * 32, 'starts_at_ms': now_ms() - 1000, 'expires_at_ms': operator.expires_at_ms,
        'binding': binding, 'parameters': parameters}
    private(setup.root / 'approval-install.json', {'action': action,
        'signature': base64.b64encode(setup.key.sign(DOMAIN + canonical_json(action))).decode()})
    config = {'binding': binding, 'public_key_file': setup.public_file, 'owner_approval_sha256': approval_sha,
        'gateway_journal': str(setup.dirs['journal'])}
    return DeleteRuntime(operator, config, setup.root / 'approval-install.json')


def test_delete_inventory_requires_real_smoke_for_additional_hook():
    adapters = {name: object() for name in (*HOOKS, 'delete')}
    smoke = dict.fromkeys(adapters, True)
    assert 'delete' in commissioned_hooks(adapters=adapters, smoke=smoke)['commissioned_hooks']
    smoke['delete'] = False
    with pytest.raises(AdapterRefused): commissioned_hooks(adapters=adapters, smoke=smoke)


def test_authority_role_is_checked_before_any_native_or_sql_access(setup, monkeypatch):
    item = adapter(setup)
    monkeypatch.setattr(runtime, 'create_session_factory', lambda: pytest.fail('SQL before role validation'))
    monkeypatch.setattr(runtime, 'Client', lambda *_a: pytest.fail('native before role validation'))
    with pytest.raises(AdapterRefused): item.native()
    with pytest.raises(AdapterRefused): item.writer()
    item.config['owner_approval_sha256'] = 'c' * 64
    with pytest.raises(AdapterRefused): item.check()


@pytest.mark.parametrize('ending', ['missing', 'remote-failure', 'injected-failure', 'completed', 'foreign',
    'late-start', 'duplicate', 'duplicate-start', 'foreign-http', 'orphan-end', 'future', 'missing-http'])
def test_started_generation_needs_exact_terminal_gateway_record(setup, ending):
    item = adapter(setup)
    base = {'run_id': RUN, 'binding': B, 'request_id': 'request-a', 'http_request_id': 'http-a',
        'action_id': 'a' * 32, 'started_at_ms': 100}
    if ending == 'missing-http': del base['http_request_id']
    journal = Journal(setup.dirs['journal'])
    journal.append({**base, 'event': 'transport-start'})
    end = {**base, 'event': 'transport-completed', 'completed_at_ms': 101, 'execution_id': 'exec-' + 'a' * 32, 'status': 200}
    if ending in ('remote-failure', 'injected-failure'):
        end.update(event='transport-failed', fault_injected=ending == 'injected-failure', socket_attempted=ending != 'injected-failure')
    elif ending == 'foreign': end['binding'] = {**B, 'job_id': 'foreign'}
    elif ending == 'late-start': end['completed_at_ms'] = 99
    elif ending == 'future': end['completed_at_ms'] = now_ms() + 60000
    elif ending == 'foreign-http': end['http_request_id'] = 'http-other'
    if ending != 'missing': journal.append(end)
    if ending == 'duplicate': journal.append(end)
    if ending == 'duplicate-start': journal.append({**base, 'event': 'transport-start'})
    if ending == 'orphan-end': journal.append({**end, 'http_request_id': 'http-orphan'})
    assert item.generation_ended(B) is (ending in ('injected-failure', 'completed'))


def test_writer_refuses_parser_spill_until_normal_sweep_erases_it(setup, tmp_path, monkeypatch):
    item = adapter(setup)
    roots = [tmp_path / 'input', tmp_path / 'output']
    for root in roots: root.mkdir()
    item.config.update(delete_sandbox_input_root=str(roots[0]), delete_sandbox_output_root=str(roots[1]))
    identifier = str(uuid4())
    observed = {'resources': [{'index_jobs': [{'job_id': identifier}]}]}
    monkeypatch.setattr(runtime, 'vector_evidence', lambda _scope: copy.deepcopy(observed))
    scope = SimpleNamespace(model_dump=lambda **_kw: {})
    spill = roots[0] / (identifier + '.pdf'); spill.write_bytes(b'opaque-test')
    with pytest.raises(ContractRefusal): item.vectors(scope)
    spill.unlink()
    assert item.vectors(scope) == observed
    spill.symlink_to(roots[0] / 'absent')
    with pytest.raises(ContractRefusal): item.vectors(scope)


def test_executable_composition_drives_real_writer_and_native_cleanup(site, producer, setup, monkeypatch):
    p = producer
    p.tick(); remove(site, p); p.tick()
    writer = adapter(setup, p.operators['writer'], p.binding)
    # No native section or token is available in the writer authority config.
    monkeypatch.setattr(runtime, 'create_session_factory', lambda: p.world.sessions)
    result = writer.writer()
    assert result['completed'] == 1 and result['pending'] == 0
    native = adapter(setup, p.operators['native'], p.binding)
    native.config.update(native={'origin': 'https://native.invalid', 'token_file': '/synthetic'}, bench_prefix=['bench'], bench_kwargs_format='python-literal-v1')
    monkeypatch.setattr(runtime, 'load_token', lambda *_a: 'synthetic')
    monkeypatch.setattr(runtime, 'Client', lambda *_a: SimpleNamespace(request=lambda _verb, _path, params:
        p.native.acceptance_chain(**params).get_json()))
    methods = []
    monkeypatch.setattr(runtime.DeleteBench, 'call', lambda _self, method, **kw:
        methods.append(method) or p.native.purge_delete_vaults(**kw))
    assert native.native()['completed'] == 1 and methods == ['purge_delete_vaults']
    assert native.native()['completed'] == 1 and methods == ['purge_delete_vaults']  # Readback recovers committed cleanup.
    proof = read_delete_completion(store=p.operators['writer'].store, principal=p.principal, selectors=p.selectors,
        now_ms=runtime.time.time_ns() // 1_000_000)
    assert proof['state'] == 'purged'
