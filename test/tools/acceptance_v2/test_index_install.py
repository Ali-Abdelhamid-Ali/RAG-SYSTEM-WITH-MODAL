# ruff: noqa: F811 -- imported pytest fixture
"""Install/catalog races with durable restart and signed hook refusal evidence."""
import json
from types import SimpleNamespace

import pytest

from scr.gpu_modal.gateway.acceptance import AdapterRefused, Journal, now_ms
from test.scr.integrations.test_evidence import evidence_world as evidence_world
from test.tools.acceptance_v2.test_deployment_adapters import RESOURCE, RUN, B, Setup
from tools.acceptance_v2.deploy.adapters import DeploymentAdapters
from tools.acceptance_v2.deploy.install import InstallController, InstallRefused, index_reply

DATA = {'file_id': 'fresh-file', 'pdf_sha256': 'a' * 64, 'lesson': 'lesson-a', 'resource': RESOURCE}


class Clock:
    def __init__(self):
        self.elapsed = 0
        self.start = now_ms()

    def monotonic(self):
        return self.elapsed

    def wall(self):
        return self.start + int(self.elapsed * 1000)

    def sleep(self, seconds):
        self.elapsed += seconds


@pytest.fixture
def rig(tmp_path):
    setup = Setup(tmp_path)
    approval = setup.approve('install', parameters={k: DATA[k] for k in ('pdf_sha256', 'lesson')})
    clock = Clock()
    calls = []
    def call(method, *, timeout, **kwargs):
        calls.append((method, timeout, kwargs))
        assert kwargs == {'run_id': RUN, **{k: DATA[k] for k in ('file_id', 'pdf_sha256', 'resource')}}
        if clock.elapsed < 2:
            return {**kwargs, 'state': 'refused', 'reason': 'catalog_not_ready', 'retryable': True, 'catalog_state': 'missing'}
        return {'run_id': RUN, 'resource': RESOURCE, 'pdf_sha256': DATA['pdf_sha256'], 'catalog_state': 'pending'}
    def controller(**overrides):
        options = dict(approval=approval, bench=SimpleNamespace(call=call), journal=Journal(setup.dirs['journal']),
            state_directory=setup.dirs['state'], timeout=3, clock=clock.monotonic, wall=clock.wall, sleep=clock.sleep)
        return InstallController(**{**options, **overrides})
    return SimpleNamespace(setup=setup, approval=approval, clock=clock, calls=calls, controller=controller, call=call)


def task(rig):
    return json.loads(next(rig.setup.dirs['state'].glob('install-*.json')).read_bytes())


def test_attach_then_catalog_appears_after_two_seconds_installs_exact_source(rig):
    result = rig.controller().install(DATA)
    assert result['resource'] == RESOURCE and result['catalog_state'] == 'pending'
    assert rig.clock.elapsed == 2 and len(rig.calls) == 3
    assert all(0 < timeout <= 3 - i for i, (_, timeout, _) in enumerate(rig.calls))
    assert task(rig)['state'] == 'finished'
    states = Journal(rig.setup.dirs['journal']).read()
    assert {(s['state'], s['catalog_state']) for s in states} == {('refused', 'missing'), ('finished', 'pending')}


def test_catalog_never_appears_refuses_with_precise_code_inside_original_budget(rig):
    with pytest.raises(InstallRefused, match='catalog_not_ready'):
        rig.controller(timeout=1.5).install(DATA)
    assert rig.clock.elapsed == 1.5 and len(rig.calls) == 2
    assert task(rig)['reason'] == 'catalog_not_ready' and task(rig)['retryable'] is False
    deadline = task(rig)['deadline_ms']
    rig.clock.elapsed = 2
    with pytest.raises(InstallRefused, match='catalog_not_ready'):
        rig.controller(timeout=900).install(DATA)
    assert len(rig.calls) == 2 and task(rig)['deadline_ms'] == deadline


def test_refused_before_readiness_resumes_after_restart_without_extending_deadline(rig):
    def crash(_seconds):
        raise InterruptedError('simulated process exit after explicit refusal')
    with pytest.raises(InterruptedError):
        rig.controller(sleep=crash).install(DATA)
    assert task(rig)['retryable'] is True and task(rig)['state'] == 'refused'
    deadline = task(rig)['deadline_ms']
    rig.clock.elapsed = 2
    assert rig.controller(timeout=900).install(DATA)['resource'] == RESOURCE
    assert task(rig)['deadline_ms'] == deadline and len(rig.calls) == 2
    assert rig.controller().install(DATA)['resource'] == RESOURCE and len(rig.calls) == 2


@pytest.mark.parametrize('failure', ['exception', 'foreign_tuple', 'foreign_digest', 'foreign_file'])
def test_other_refusals_and_cross_source_responses_are_terminal_and_never_retried(rig, failure):
    def call(*args, **kwargs):
        result = rig.call(*args, **kwargs)
        if failure == 'exception':
            raise AssertionError('SECRET native traceback')
        if failure == 'foreign_tuple':
            result['resource'] = {**RESOURCE, 'resource_version': 2}
        if failure == 'foreign_digest':
            result['pdf_sha256'] = 'b' * 64
        if failure == 'foreign_file':
            result['file_id'] = 'foreign'
        return result
    with pytest.raises(InstallRefused, match='install_refused'):
        rig.controller(bench=SimpleNamespace(call=call)).install(DATA)
    with pytest.raises(InstallRefused, match='install_refused'):
        rig.controller().install(DATA)
    assert len(rig.calls) == 1
    assert 'SECRET' not in json.dumps(task(rig))


def test_crash_during_ambiguous_command_requires_reconciliation(rig):
    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        rig.controller(bench=SimpleNamespace(call=interrupted)).install(DATA)
    assert task(rig)['state'] == 'binding'
    with pytest.raises(InstallRefused, match='install_outcome_unknown'):
        rig.controller().install(DATA)
    assert not rig.calls


def test_approval_is_rechecked_while_waiting(rig, monkeypatch):
    check = rig.approval.check
    def current():
        if rig.clock.elapsed:
            raise AdapterRefused()
        return check()
    monkeypatch.setattr(rig.approval, 'check', current)
    with pytest.raises(InstallRefused, match='install_approval_expired'):
        rig.controller().install(DATA)
    assert len(rig.calls) == 1 and task(rig)['retryable'] is False


def test_late_command_cannot_report_install_success_after_budget(rig):
    def late(*args, **kwargs):
        rig.clock.elapsed = 4
        return rig.call(*args, **kwargs)
    with pytest.raises(InstallRefused, match='install_refused'):
        rig.controller(bench=SimpleNamespace(call=late)).install(DATA)
    assert task(rig)['state'] == 'refused'


def test_terminal_install_refusal_is_published_through_real_signed_writer_handoff(rig, monkeypatch):
    adapter = DeploymentAdapters(rig.setup.run, {'run_id': RUN, 'binding': B,
        'audit_directory': str(rig.setup.dirs['journal']), 'state_directory': str(rig.setup.dirs['state']),
        'install_timeout_seconds': 1}, 'unused')
    monkeypatch.setattr(adapter, 'approval', lambda _operation: rig.approval)
    monkeypatch.setattr(adapter, 'bench', lambda: SimpleNamespace(call=rig.call))
    # Inject deterministic time without changing the actual adapter composition.
    monkeypatch.setattr('tools.acceptance_v2.deploy.adapters.InstallController',
        lambda **kw: rig.controller(**kw))
    with pytest.raises(InstallRefused, match='catalog_not_ready'):
        adapter.bind_file(DATA)
    assert rig.setup.store.read('index', rig.setup.principal, {'run_id': RUN}) == {'state': 'refused-catalog_not_ready'}


@pytest.mark.parametrize('state', ['refused', 'refused-AssertionError'])
def test_hook_fails_fast_on_terminal_install_even_if_old_ready_evidence_exists(state):
    assert index_reply({'state': state, 'reason': 'catalog_not_ready'},
        {'state': 'index-ready', 'readback_verified': True}) == (200, {'state': 'refused-catalog_not_ready'})
    assert index_reply({'state': 'waiting'}) == (202, {'state': 'pending'})


def test_hook_cannot_report_success_before_install_finished():
    proof = {'state': 'index-ready', 'readback_verified': True}
    assert index_reply({'state': 'waiting'}, proof) == (202, {'state': 'pending'})
    assert index_reply({'state': 'finished'}, proof) == (200, proof)


@pytest.mark.parametrize('reason', ['rpc_unavailable', 'kwargs_json_required'])
def test_no_dispatch_rpc_failure_retries_within_same_durable_budget(rig, reason):
    from tools.acceptance_v2.deploy.kwargs_contract import TransportFailure
    calls = []
    def call(*args, **kwargs):
        calls.append(kwargs)
        if rig.clock.elapsed < 2:
            raise TransportFailure(reason, side_effects='none')
        return rig.call(*args, **kwargs)
    assert rig.controller(bench=SimpleNamespace(call=call)).install(DATA)['resource'] == RESOURCE
    assert len(calls) == 3 and task(rig)['attempts'] == 3
    assert len({json.dumps(kw, sort_keys=True) for kw in calls}) == 3  # Only per-attempt timeout shrinks.
    assert all(kw['file_id'] == DATA['file_id'] for kw in calls)


@pytest.mark.parametrize('reason', ['rpc_unavailable', 'kwargs_json_required'])
def test_persistent_no_dispatch_failure_expires_with_real_closed_reason(rig, reason):
    from tools.acceptance_v2.deploy.kwargs_contract import TransportFailure
    def call(*_args, **_kwargs):
        raise TransportFailure(reason, side_effects='none')
    expected = 'kwargs_json_required' if reason.startswith('kwargs_') else 'install_transport_failed'
    with pytest.raises(InstallRefused, match=expected):
        rig.controller(bench=SimpleNamespace(call=call), timeout=2).install(DATA)
    assert rig.clock.elapsed == 2 and task(rig)['attempts'] == 2
    assert index_reply(task(rig)) == (200, {'state': 'refused-' + expected})
    with pytest.raises(InstallRefused, match=expected): rig.controller(timeout=900).install(DATA)
    assert task(rig)['attempts'] == 2


def test_no_dispatch_retry_survives_restart_without_extending_expiry(rig):
    from tools.acceptance_v2.deploy.kwargs_contract import TransportFailure
    def call(*_args, **_kwargs):
        raise TransportFailure('rpc_unavailable', side_effects='none')
    def interrupted(_seconds):
        raise InterruptedError()
    with pytest.raises(InterruptedError):
        rig.controller(bench=SimpleNamespace(call=call), sleep=interrupted).install(DATA)
    assert task(rig)['retryable'] is True
    deadline = task(rig)['deadline_ms']
    rig.clock.elapsed = 2
    assert rig.controller().install(DATA)['resource'] == RESOURCE
    assert task(rig)['deadline_ms'] == deadline


@pytest.mark.parametrize('reason', ['rpc_failed', 'rpc_response_invalid'])
def test_ambiguous_rpc_failure_requires_reconciliation_and_is_never_replayed(rig, reason):
    from tools.acceptance_v2.deploy.kwargs_contract import TransportFailure
    def call(*_args, **_kwargs):
        raise TransportFailure(reason)
    with pytest.raises(InstallRefused, match='install_outcome_unknown'):
        rig.controller(bench=SimpleNamespace(call=call)).install(DATA)
    with pytest.raises(InstallRefused, match='install_outcome_unknown'): rig.controller().install(DATA)
    assert task(rig)['attempts'] == 1 and not rig.calls


def test_native_approval_denial_is_terminal_even_without_side_effects(rig):
    from tools.acceptance_v2.deploy.kwargs_contract import TransportFailure
    def call(*_args, **_kwargs):
        raise TransportFailure('native_approval_refused', side_effects='none')
    with pytest.raises(InstallRefused, match='install_refused'):
        rig.controller(bench=SimpleNamespace(call=call)).install(DATA)
    assert task(rig)['attempts'] == 1


@pytest.mark.parametrize('appears_at', [117, 240])
def test_catalog_wait_allows_real_assistant_files_latency(rig, appears_at):
    from tools.acceptance_v2.deploy.install import wait_catalog
    assert wait_catalog(lambda: RESOURCE if rig.clock.elapsed >= appears_at else None,
        expires_at_ms=rig.clock.wall() + 600000, clock=rig.clock.monotonic,
        sleep=rig.clock.sleep, wall=rig.clock.wall) == RESOURCE
    assert rig.clock.elapsed == appears_at


def test_catalog_wait_and_install_default_are_300_seconds_and_expiry_bounded(rig):
    from tools.acceptance_v2.deploy.install import DEFAULT_WAIT_SECONDS, wait_catalog
    assert DEFAULT_WAIT_SECONDS >= 300
    controller = InstallController(approval=rig.approval, bench=SimpleNamespace(call=rig.call),
        journal=Journal(rig.setup.dirs['journal']), state_directory=rig.setup.dirs['state'])
    assert controller.timeout == DEFAULT_WAIT_SECONDS
    with pytest.raises(InstallRefused, match='catalog_not_ready'):
        wait_catalog(lambda: None, expires_at_ms=rig.clock.wall() + 2300,
            clock=rig.clock.monotonic, sleep=rig.clock.sleep, wall=rig.clock.wall)
    assert rig.clock.elapsed == 2.3
    with pytest.raises(AdapterRefused): wait_catalog(lambda: RESOURCE, expires_at_ms=rig.clock.wall() + 999999, timeout=120)


@pytest.mark.parametrize('reason', ['install_transport_failed', 'kwargs_json_required', 'install_outcome_unknown'])
def test_terminal_transport_failure_has_signed_index_http200_with_real_reason(rig, monkeypatch, evidence_world, reason):
    from scr.exchange.collector_store import CollectorStore
    from test.scr.integrations.test_evidence import get
    monkeypatch.setattr(CollectorStore, 'configured', lambda: rig.setup.store)
    # Use the real adapter catch/publication path; the durable controller's
    # negative result is signed by the writer authority before the API read.
    adapter = DeploymentAdapters(rig.setup.run, {'run_id': RUN, 'binding': B,
        'audit_directory': str(rig.setup.dirs['journal']), 'state_directory': str(rig.setup.dirs['state'])}, 'unused')
    monkeypatch.setattr(adapter, 'approval', lambda _operation: rig.approval)
    monkeypatch.setattr(adapter, 'bench', lambda: None)
    def refused(_data):
        raise InstallRefused(reason)
    monkeypatch.setattr('tools.acceptance_v2.deploy.adapters.InstallController', lambda **_kw: SimpleNamespace(install=refused))
    with pytest.raises(InstallRefused): adapter.bind_file(DATA)
    response = get(evidence_world, path='/v2/acceptance/index', query='run_id=' + RUN)
    assert response.status_code == 200 and response.json() == {'state': 'refused-' + reason}
    assert 'signature' in response.headers and response.headers['cache-control'] == 'no-store'


@pytest.mark.parametrize('contract', [None, 'auto'])
def test_missing_transport_declaration_publishes_precise_refusal_before_rpc(rig, monkeypatch, contract):
    config = {'run_id': RUN, 'binding': B, 'bench_prefix': ['must-not-run'],
        'audit_directory': str(rig.setup.dirs['journal']), 'state_directory': str(rig.setup.dirs['state'])}
    if contract is not None:
        config['bench_kwargs_format'] = contract
    adapter = DeploymentAdapters(rig.setup.run, config, 'unused')
    monkeypatch.setattr(adapter, 'approval', lambda _operation: rig.approval)
    with pytest.raises(InstallRefused, match='kwargs_contract_required'):
        adapter.bind_file(DATA)
    assert rig.setup.store.read('index', rig.setup.principal, {'run_id': RUN}) == {'state': 'refused-kwargs_contract_required'}
    assert not list(rig.setup.dirs['state'].glob('install-*.json'))
