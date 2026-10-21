"""Roll incident regressions: no Docker, network, paid model or native writes."""
from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest

from tools.release.roll import Budgets, ComposeBackend, Refused, classify, fingerprint, recover, roll

IDENTITY = 'a' * 64


def probe(direct=200, gateway=200, *, identity=IDENTITY, **updates):
    result = {'direct_status': direct, 'direct_ready': direct == 200, 'gateway_status': gateway,
              'verified': True, 'pins_match': True, 'generation': 'enabled', 'identity': identity,
              'pools': {'generation': 'ready' if gateway == 200 else 'not_ready', 'retrieval': 'ready'}}
    return {**result, **updates}


class Fake:
    pools = ['generation', 'retrieval']
    generation_pool = 'generation'
    roles = ['dispatcher', 'gateway']

    def __init__(self, probes, *, failure=None):
        self.probes = iter(probes)
        self.last = {}
        self.failure = failure
        self.events = []
        self.now = 0
        self.records = []

    def clock(self): return self.now
    def sleep(self, seconds): self.now += seconds

    def event(self, name):
        self.events.append(name)
        if name == self.failure:
            raise Refused('fake_failure')

    def record(self, status, changed, **metadata):
        self.records.append({'status': status, 'changed_roles': list(changed), **metadata})

    def preflight(self): self.event('preflight')
    def guard_dry_runs(self): self.event('guards')
    def verify_bundles(self): self.event('fingerprints')
    def local_check(self): self.event('local')
    def strict_check(self): self.event('strict')
    def alert(self): self.event('alert')
    def rollback(self, timeout): self.event('rollback')

    def recreate(self, role, timeout):
        self.event('up:' + role)
        self.now += 1

    def probe(self, timeout):
        self.events.append('probe')
        self.last = next(self.probes, self.last)
        return self.last


BUDGETS = Budgets(preflight=3, postroll=3, retry=1, successes=3)


def test_preexisting_503_refuses_without_mutation_or_rollback():
    backend = Fake([probe(503, 503)])
    assert roll(backend, BUDGETS) == 78
    assert backend.records[-1] == {'status': 'REFUSED', 'changed_roles': [], 'reason': 'upstream_unavailable'}
    assert 'rollback' not in backend.events
    assert not any(e.startswith('up:') for e in backend.events)


def test_healthy_roll_matches_baseline_and_succeeds():
    backend = Fake([probe()] * 9)
    assert roll(backend, BUDGETS) == 0
    assert backend.records[-1]['status'] == 'DEPLOYED'
    assert [e for e in backend.events if e.startswith('up:')] == ['up:dispatcher', 'up:gateway']
    assert backend.events.index('guards') < backend.events.index('up:dispatcher')


def test_200_before_shared_503_after_is_blocked_alerted_and_never_rolled_back():
    backend = Fake([probe()] * 3 + [probe(503, 503)])
    assert roll(backend, BUDGETS) == 78
    assert backend.records[-1]['status'] == 'BLOCKED_UPSTREAM_UNAVAILABLE'
    assert backend.records[-1]['local_verified'] is True
    assert 'strict' in backend.events and 'alert' in backend.events
    assert 'rollback' not in backend.events and 'up:gateway' not in backend.events


@pytest.mark.parametrize('bad', [probe(200, 503), probe(503, 503, pins_match=False),
                                     probe(503, 503, verified=False), {}, probe(identity='b' * 64),
                                     probe(503, 503, pools={'generation': 'not_ready', 'retrieval': 'not_ready'})])
def test_local_or_incomplete_evidence_rolls_back(bad):
    backend = Fake([probe()] * 3 + [bad])
    assert roll(backend, BUDGETS) == 1
    assert 'rollback' in backend.events
    assert backend.records[-1]['status'] == 'ROLLED_BACK'


@pytest.mark.parametrize('failure', ['guards', 'preflight'])
def test_precondition_failure_refuses_without_touching_live_services(failure):
    backend = Fake([probe()], failure=failure)
    assert roll(backend, BUDGETS) == 1
    assert backend.records[-1]['status'] == 'REFUSED'
    assert not any(e.startswith('up:') for e in backend.events)
    assert 'rollback' not in backend.events


def test_local_process_failure_rolls_back_even_if_upstream_is_down():
    backend = Fake([probe()] * 3 + [probe(503, 503)], failure='up:dispatcher')
    assert roll(backend, BUDGETS) == 1
    assert 'rollback' in backend.events


def test_strict_refusal_check_must_pass_before_settling_outage():
    backend = Fake([probe()] * 3 + [probe(503, 503)], failure='strict')
    assert roll(backend, BUDGETS) == 1
    assert 'rollback' in backend.events


def test_alert_failure_preserves_settled_upstream_state():
    backend = Fake([probe()] * 3 + [probe(503, 503)], failure='alert')
    assert roll(backend, BUDGETS) == 78
    assert backend.records[-1]['alert_failed'] is True
    assert 'rollback' not in backend.events


def test_stale_gate_is_reprobed_before_next_service():
    backend = Fake([probe()] * 3 + [probe(503, 503)])
    # Even the first gate expires during fingerprint validation; no service changes.
    original = backend.verify_bundles

    def slow_verify():
        original()
        backend.now += 121

    backend.verify_bundles = slow_verify
    assert roll(backend, BUDGETS) == 78
    assert not any(e.startswith('up:') for e in backend.events)


def test_deadline_includes_probe_time_and_does_not_accept_late_success():
    backend = Fake([probe()])

    def slow_probe(timeout):
        backend.now += timeout + 1
        return probe()

    backend.probe = slow_probe
    assert roll(backend, BUDGETS) == 78
    assert backend.now == 4
    assert not any(e.startswith('up:') for e in backend.events)


def test_partial_success_streak_does_not_pass_gate():
    backend = Fake([probe(), probe(), probe(503, 503), probe()])
    assert roll(backend, BUDGETS) == 78
    assert not any(e.startswith('up:') for e in backend.events)


@pytest.mark.parametrize('field,value', [('verified', False), ('generation', 'disabled'), ('pins_match', False), ('identity', '')])
def test_verified_does_not_mean_healthy(field, value):
    assert classify(probe(**{field: value}), Fake.pools, Fake.generation_pool) == 'gateway_failure'


def bundle(tmp_path):
    marker = tmp_path / 'marker.json'
    marker.write_text('{}')
    return {'name': 'rag-assistant', 'services': {
        role: {'image': 'sha256:' + '1' * 64, 'user': '10001:10001',
               'networks': {'backend': None}, 'read_only': True,
               'volumes': [{'type': 'bind', 'source': str(marker), 'target': '/run/rag-dr/marker.json', 'read_only': True}]}
        for role in ['dispatcher', 'gateway']}}


def backend_for(tmp_path):
    config = bundle(tmp_path)
    path = tmp_path / 'bundle.json'
    path.write_text(json.dumps(config))
    plan = {'baseline': str(path), 'candidate': str(path), 'roles': ['dispatcher', 'gateway'],
            'pools': ['generation', 'retrieval'], 'generation_pool': 'generation',
            **{key: ['/bin/true'] for key in ('local_check', 'strict_check', 'watchdog_check', 'alert')}}
    plan['bundle_sha256'] = {name: fingerprint(config) for name in ('baseline', 'candidate')}
    return ComposeBackend(plan, tmp_path / 'state.json', tmp_path)


def test_guard_dry_runs_use_new_and_rollback_image_without_network_or_writes(tmp_path, monkeypatch):
    backend = backend_for(tmp_path)
    calls = []

    def run(argv, **kwargs):
        config = json.loads(Path(argv[argv.index('-f') + 1]).read_text())
        role = argv[argv.index('python') + 1]
        service = config['services'][role]
        assert service['network_mode'] == 'none' and 'networks' not in service
        assert service['read_only'] is True
        assert service['user'] == '10001:10001'
        assert all(v['read_only'] for v in service['volumes'])
        assert argv[-4:] == ['/opt/rag/runtime_guard.py', 'python', '-c', 'pass']
        calls.append(argv)
        return ''

    monkeypatch.setattr('tools.release.roll.command', run)
    backend.guard_dry_runs()
    assert len(calls) == 4


def test_guard_dry_run_failure_is_not_swallowed(tmp_path, monkeypatch):
    backend = backend_for(tmp_path)

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, ['docker'])

    monkeypatch.setattr('tools.release.roll.subprocess.run', fail)
    with pytest.raises(Refused, match='command_failed'):
        backend.guard_dry_runs()


def test_fingerprints_refuse_runtime_drift(tmp_path):
    backend = backend_for(tmp_path)
    (tmp_path / 'marker.json').write_text('{"changed":true}')
    with pytest.raises(Refused, match='runtime_bundle_changed'):
        backend.verify_bundles()
    with pytest.raises(Refused, match='rollback_bundle_changed'):
        backend.rollback(180)


@pytest.mark.parametrize('target', ['/opt/rag/runtime_guard.py', '/app/scr/main.py'])
def test_host_source_mount_is_refused(tmp_path, target):
    config = bundle(tmp_path)
    config['services']['gateway']['volumes'][0]['target'] = target
    with pytest.raises(Refused, match='host_executable_mount'):
        fingerprint(config)


def test_mutable_tag_and_other_project_are_refused(tmp_path):
    backend = backend_for(tmp_path)
    config = copy.deepcopy(backend.configs['candidate'])
    config['services']['gateway']['image'] = 'gateway:latest'
    Path(backend.plan['candidate']).write_text(json.dumps(config))
    with pytest.raises(Refused, match='immutable_images_required'):
        ComposeBackend(backend.plan, backend.state, tmp_path)


@pytest.mark.parametrize('state,restored', [({}, True), ({'status': 'ROLLING'}, True),
    ({'status': 'BLOCKED_UPSTREAM_UNAVAILABLE'}, True), ({'status': 'DEPLOYED'}, False),
    ({'status': 'BLOCKED_UPSTREAM_UNAVAILABLE', 'local_verified': True,
      'shared_failure_confirmed': True, 'strict_verified': True}, False)])
def test_watchdog_unknown_restores_but_settled_shared_outage_does_not(tmp_path, state, restored):
    backend = Fake([])
    backend.state = tmp_path / 'state.json'
    backend.state.write_text(json.dumps(state))
    recover(backend, BUDGETS)
    assert ('rollback' in backend.events) is restored


def test_roll_journal_contains_only_metadata(tmp_path):
    backend = backend_for(tmp_path)
    backend.record('REFUSED', [], reason='upstream_unavailable')
    value = json.loads(backend.state.read_text())
    assert value['mutated'] is False
    assert set(value) == {'status', 'changed_roles', 'mutated', 'reason', 'observed_at_utc', 'bundle_sha256'}
    assert 'marker.json' not in backend.state.read_text()


@pytest.mark.parametrize('value', [0, -1, float('nan'), float('inf')])
def test_invalid_budget_fails_closed(value):
    with pytest.raises(Refused):
        Budgets(max_age=value)


def test_failed_rollback_keeps_durable_recovery_requirement():
    backend = Fake([probe()] * 3 + [probe(200, 503)], failure='rollback')
    assert roll(backend, BUDGETS) == 1
    assert backend.records[-1]['status'] == 'ROLLBACK_REQUIRED'


def test_recovery_uses_sealed_baseline_when_candidate_is_missing(tmp_path):
    backend = backend_for(tmp_path)
    backend.plan['candidate'] = str(tmp_path / 'missing.json')
    recovered = ComposeBackend(backend.plan, backend.state, tmp_path, recovery=True)
    assert set(recovered.configs) == {'baseline'}


def test_recovery_refuses_changed_baseline_instead_of_resealing(tmp_path):
    backend = backend_for(tmp_path)
    (tmp_path / 'marker.json').write_text('{"changed": true}')
    with pytest.raises(Refused, match='unsealed_or_changed_bundle'):
        ComposeBackend(backend.plan, backend.state, tmp_path, recovery=True)


def test_compose_snapshot_escapes_literal_dollars(tmp_path):
    backend = backend_for(tmp_path)
    path = Path(backend.plan['candidate'])
    config = json.loads(path.read_text())
    config['services']['gateway']['environment'] = {'EXAMPLE': '$literal'}
    path.write_text(json.dumps(config))
    backend.plan['bundle_sha256'] = {name: fingerprint(config) for name in ('baseline', 'candidate')}
    fresh = ComposeBackend(backend.plan, backend.state, tmp_path)
    assert json.loads(fresh.paths['candidate'].read_text())['services']['gateway']['environment']['EXAMPLE'] == '$$literal'


def test_probe_runs_authenticated_exact_origin_and_tls_without_leaking_body(tmp_path, monkeypatch, capsys):
    import sys
    from types import SimpleNamespace

    from tools.release.roll import PROBE

    ca = tmp_path / 'ca.crt'
    ca.write_text('fake-ca-for-context-double')
    monkeypatch.setenv('SSL_CERT_FILE', str(ca))
    monkeypatch.setattr('ssl.create_default_context', lambda **kwargs: kwargs)
    settings = SimpleNamespace(generation_mode='strict', medmo_url='https://university.example',
                               modal_proxy_token='fixture-credential', validate_egress=lambda: None)
    manifest = SimpleNamespace(modal_url=settings.medmo_url, require_ready=lambda: None)
    monkeypatch.setitem(sys.modules, 'scr.gpu_modal.gateway.config',
                        SimpleNamespace(GatewaySettings=SimpleNamespace(from_env=lambda: settings)))
    monkeypatch.setitem(sys.modules, 'scr.gpu_modal.gateway.app',
                        SimpleNamespace(_deployment_evidence=lambda: {'deployment': {'model_id': 'approved'}}))
    monkeypatch.setitem(sys.modules, 'scr.gpu_modal.manifest', SimpleNamespace(load_manifest=lambda: manifest))
    calls = []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs['trust_env'] is False and kwargs['follow_redirects'] is False
            assert kwargs['verify'] == {'cafile': str(ca)}

        def __enter__(self): return self
        def __exit__(self, *args): pass

        def get(self, url, headers):
            calls.append((url, headers))
            body = {'status': 'ready'} if len(calls) == 1 else {
                'verified': True, 'generation': 'enabled', 'deployment': {'model_id': 'approved'},
                'pools': {'generation': {'upstream': 'ready'}, 'retrieval': {'upstream': 'ready'}},
                'ignored': 'private-body-canary'}
            return SimpleNamespace(status_code=200, content=json.dumps(body).encode())

    monkeypatch.setattr('httpx.Client', Client)
    exec(PROBE, {})
    out = capsys.readouterr().out
    assert classify(json.loads(out), Fake.pools, Fake.generation_pool) == 'ready'
    assert calls == [('https://university.example/readyz', {'Authorization': 'Bearer fixture-credential'}),
                     ('https://gateway:8443/readyz?probe=upstream', {})]
    assert 'fixture-credential' not in out and 'private-body-canary' not in out


def test_generation_circuit_open_with_confirmed_direct_503_is_upstream_only():
    outage = probe(503, 503, pools={'generation': 'circuit_open', 'retrieval': 'ready'})
    backend = Fake([probe()] * 3 + [outage])
    assert roll(backend, BUDGETS) == 78
    assert backend.records[-1]['status'] == 'BLOCKED_UPSTREAM_UNAVAILABLE'
    assert 'rollback' not in backend.events


def test_interrupt_during_alert_cannot_rollback_settled_upstream_outage():
    backend = Fake([probe()] * 3 + [probe(503, 503)])

    def interrupt():
        raise KeyboardInterrupt

    backend.alert = interrupt
    assert roll(backend, BUDGETS) == 78
    assert backend.records[-1]['status'] == 'BLOCKED_UPSTREAM_UNAVAILABLE'
    assert 'rollback' not in backend.events
