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
    def strict_check(self, upstream_class, timeout): self.event('strict')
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


def test_require_upstream_ready_refuses_503_without_mutation_or_rollback():
    backend = Fake([probe(503, 503)])
    assert roll(backend, BUDGETS, require_upstream_ready=True) == 78
    assert backend.records[-1] == {'status': 'REFUSED', 'changed_roles': [], 'reason': 'upstream_unavailable'}
    assert 'rollback' not in backend.events
    assert not any(e.startswith('up:') for e in backend.events)


def test_healthy_roll_matches_baseline_and_succeeds():
    backend = Fake([probe()] * 9)
    assert roll(backend, BUDGETS) == 0
    assert backend.records[-1]['status'] == 'DEPLOYED'
    assert [e for e in backend.events if e.startswith('up:')] == ['up:dispatcher', 'up:gateway']
    assert backend.events.index('guards') < backend.events.index('up:dispatcher')


def test_ready_before_503_after_completes_alerted_without_rollback():
    backend = Fake([probe()] * 3 + [probe(503, 503)])
    assert roll(backend, BUDGETS) == 0
    assert backend.records[-1]['status'] == 'DEPLOYED'
    assert backend.records[-1]['local_verified'] is True
    assert backend.records[-1]['baseline_upstream_class'] == 'ready'
    assert backend.records[-1]['fresh_upstream_gate'] == 'upstream_unavailable'
    assert 'strict' in backend.events and 'alert' in backend.events
    assert 'rollback' not in backend.events and 'up:gateway' in backend.events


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


def test_strict_refusal_check_must_pass_before_any_mutation():
    backend = Fake([probe()] * 3 + [probe(503, 503)], failure='strict')
    assert roll(backend, BUDGETS) == 1
    assert backend.records[-1]['status'] == 'REFUSED'
    assert not any(e.startswith('up:') for e in backend.events)


def test_alert_failure_preserves_settled_upstream_state():
    backend = Fake([probe()] * 3 + [probe(503, 503)], failure='alert')
    assert roll(backend, BUDGETS) == 0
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
    assert roll(backend, BUDGETS, require_upstream_ready=True) == 78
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


@pytest.mark.parametrize('status,expected', [(200, 'ready'), (503, 'upstream_unavailable'), (401, 'auth_failure')])
def test_probe_runs_authenticated_exact_origin_and_tls_without_leaking_body(tmp_path, monkeypatch, capsys, status, expected):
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
                'pools': {'generation': {'upstream': 'ready' if status == 200 else 'not_ready'},
                          'retrieval': {'upstream': 'ready'}},
                'ignored': 'private-body-canary'}
            # A non-JSON auth denial must keep its HTTP classification.
            content = b'private-body-canary' if status == 401 else json.dumps(body).encode()
            return SimpleNamespace(status_code=status, content=content)

    monkeypatch.setattr('httpx.Client', Client)
    exec(PROBE, {})
    out = capsys.readouterr().out
    assert classify(json.loads(out), Fake.pools, Fake.generation_pool) == expected
    assert calls == [('https://university.example/readyz', {'Authorization': 'Bearer fixture-credential'}),
                     ('https://gateway:8443/readyz?probe=upstream', {})]
    assert 'fixture-credential' not in out and 'private-body-canary' not in out


def test_generation_circuit_open_with_confirmed_direct_503_is_upstream_only():
    outage = probe(503, 503, pools={'generation': 'circuit_open', 'retrieval': 'ready'})
    backend = Fake([probe()] * 3 + [outage])
    assert roll(backend, BUDGETS) == 0
    assert backend.records[-1]['status'] == 'DEPLOYED'
    assert 'rollback' not in backend.events


def test_interrupt_during_alert_cannot_rollback_settled_upstream_outage():
    backend = Fake([probe()] * 3 + [probe(503, 503)])

    def interrupt():
        raise KeyboardInterrupt

    backend.alert = interrupt
    assert roll(backend, BUDGETS) == 0
    assert backend.records[-1]['status'] == 'DEPLOYED'
    assert 'rollback' not in backend.events


def acceptance_bundle(tmp_path):
    config = bundle(tmp_path)
    config['x-acceptance-controller-state'] = {}
    config['volumes'] = {}
    for kind in ('state', 'journal'):
        source = 'acceptance-' + kind
        config['x-acceptance-controller-state'][kind] = {
            'volume': source, 'owner': 'acceptance-controller', 'uid': 10001, 'gid': 10001,
            'mode': '0700', 'run_id': 'a' * 32, 'starts_at': 1000, 'expires_at': 2000}
        config['volumes'][source] = {'external': True, 'name': 'rag-acceptance-' + 'a' * 32 + '-' + kind}
        config['services']['gateway']['volumes'].append({
            'type': 'volume', 'source': source, 'target': '/var/lib/acceptance/' + kind,
            'volume': {'nocopy': True}})
    return config


def test_declared_acceptance_named_volumes_accepted_and_declaration_pinned(tmp_path, monkeypatch):
    monkeypatch.setattr('tools.release.roll.time.time', lambda: 1500)
    config = acceptance_bundle(tmp_path)
    sealed = fingerprint(config)
    for item in config['x-acceptance-controller-state'].values():
        item['expires_at'] += 1
    assert fingerprint(config) != sealed


@pytest.mark.parametrize('declared', [False, True])
def test_writable_runtime_bind_always_refused_even_with_declaration(tmp_path, monkeypatch, declared):
    monkeypatch.setattr('tools.release.roll.time.time', lambda: 1500)
    config = acceptance_bundle(tmp_path) if declared else bundle(tmp_path)
    config['services']['gateway']['volumes'].append({
        'type': 'bind', 'source': str(tmp_path), 'target': '/var/lib/acceptance/state', 'read_only': False})
    with pytest.raises(Refused, match='writable_runtime_bind'):
        fingerprint(config)


@pytest.mark.parametrize('change', ['undeclared', 'future', 'long_window', 'owner', 'mode', 'uid', 'driver_opts', 'target', 'role', 'subpath'])
def test_acceptance_volume_exceptions_are_narrow(tmp_path, monkeypatch, change):
    monkeypatch.setattr('tools.release.roll.time.time', lambda: 1500)
    config = acceptance_bundle(tmp_path)
    item = config['x-acceptance-controller-state']['state']
    mount = config['services']['gateway']['volumes'][1]
    if change == 'undeclared': del config['x-acceptance-controller-state']['state']
    elif change == 'expired': item['expires_at'] = 1500
    elif change == 'future': item['starts_at'] = 1501
    elif change == 'long_window': item['expires_at'] = 20000
    elif change == 'owner': item['owner'] = 'other'
    elif change == 'mode': item['mode'] = '0777'
    elif change == 'uid': item['uid'] = 0
    elif change == 'driver_opts': config['volumes'][item['volume']]['driver_opts'] = {'device': '/', 'o': 'bind'}
    elif change == 'target': mount['target'] = '/opt/rag'
    elif change == 'role': config['services']['dispatcher']['volumes'].append(mount)
    elif change == 'subpath': mount['volume']['subpath'] = 'nested'
    with pytest.raises(Refused):
        fingerprint(config)


def test_volume_inspection_checks_actual_storage_and_permissions(tmp_path, monkeypatch):
    import stat
    from types import SimpleNamespace

    monkeypatch.setattr('tools.release.roll.time.time', lambda: 1500)
    config = acceptance_bundle(tmp_path)
    backend = backend_for(tmp_path)
    backend.configs = {'baseline': config}
    metadata = {'Driver': 'local', 'Options': None, 'Scope': 'local', 'Mountpoint': '/private-volume',
                'Labels': {'org.makka.owner': 'acceptance-controller'}}
    monkeypatch.setattr('tools.release.roll.command', lambda argv: json.dumps([{**metadata, 'Name': argv[-1]}]))
    monkeypatch.setattr(Path, 'is_symlink', lambda self: False)
    permissions = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=10001, st_gid=10001)
    monkeypatch.setattr(Path, 'stat', lambda self: permissions)
    backend.check_acceptance_volumes()
    for field, bad in [('Driver', 'nfs'), ('Options', {'device': '/', 'o': 'bind'}), ('Labels', {})]:
        original = metadata[field]
        metadata[field] = bad
        with pytest.raises(Refused, match='unsafe_acceptance_volume'):
            backend.check_acceptance_volumes()
        metadata[field] = original
    permissions.st_mode = stat.S_IFDIR | 0o755
    with pytest.raises(Refused, match='unsafe_acceptance_volume_permissions'):
        backend.check_acceptance_volumes()


def test_expired_run_window_does_not_prevent_independent_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr('tools.release.roll.time.time', lambda: 1500)
    config = acceptance_bundle(tmp_path)
    backend = backend_for(tmp_path)
    Path(backend.plan['baseline']).write_text(json.dumps(config))
    backend.plan['bundle_sha256']['baseline'] = fingerprint(config)
    monkeypatch.setattr('tools.release.roll.time.time', lambda: 3000)
    assert fingerprint(config) == backend.plan['bundle_sha256']['baseline']
    recovered = ComposeBackend(backend.plan, backend.state, tmp_path, recovery=True)
    assert recovered.fingerprints['baseline'] == backend.plan['bundle_sha256']['baseline']


def test_config_only_reload_completes_all_roles_with_verified_503():
    backend = Fake([probe(503, 503)])
    backend.config_only = True
    assert roll(backend, BUDGETS) == 0
    assert backend.records[-1]['status'] == 'DEPLOYED'
    assert backend.records[-1]['fresh_upstream_gate'] == 'upstream_unavailable'
    assert backend.records[-1]['strict_verified'] is True
    assert [e for e in backend.events if e.startswith('up:')] == ['up:dispatcher', 'up:gateway']
    assert backend.events.index('guards') < backend.events.index('up:dispatcher')
    assert backend.events.index('strict') < backend.events.index('up:dispatcher')
    assert 'rollback' not in backend.events


@pytest.mark.parametrize('bad', [probe(200, 503), probe(503, 503, pins_match=False), {},
    probe(503, 503, pools={'generation': 'not_ready', 'retrieval': 'not_ready'})])
def test_config_only_never_bypasses_unknown_local_or_retrieval_failures(bad):
    backend = Fake([bad])
    backend.config_only = True
    assert roll(backend, BUDGETS) == 78
    assert backend.records[-1]['reason'] == 'gateway_failure'
    assert not any(e.startswith('up:') for e in backend.events)


@pytest.mark.parametrize('failure', ['guards', 'strict', 'local'])
def test_config_reload_requires_guards_and_local_strict_checks(failure):
    backend = Fake([probe(503, 503)], failure=failure)
    backend.config_only = True
    assert roll(backend, BUDGETS) == 1
    assert not any(e.startswith('up:') for e in backend.events)


def test_config_reload_local_failure_after_mutation_restores_baseline():
    backend = Fake([probe(503, 503)] * 3 + [probe(200, 503)])
    backend.config_only = True
    assert roll(backend, BUDGETS) == 1
    assert backend.records[-1]['status'] == 'ROLLED_BACK'
    assert 'up:gateway' not in backend.events


def config_backend(tmp_path, change):
    backend = backend_for(tmp_path)
    candidate = copy.deepcopy(backend.configs['baseline'])
    change(candidate)
    path = tmp_path / 'candidate.json'
    path.write_text(json.dumps(candidate))
    backend.plan['candidate'] = str(path)
    backend.plan['mode'] = 'config-only'
    backend.plan['bundle_sha256']['candidate'] = fingerprint(candidate)
    return ComposeBackend(backend.plan, backend.state, tmp_path)


def test_config_reload_accepts_keyring_source_and_environment_change(tmp_path):
    keyring = tmp_path / 'new.keyring'
    keyring.write_text('synthetic-config')

    def change(config):
        config['services']['gateway']['volumes'][0]['source'] = str(keyring)
        config['services']['gateway']['environment'] = {'EXAMPLE_KEY_ID': 'v2'}

    assert config_backend(tmp_path, change).config_only


@pytest.mark.parametrize('field,value', [('image', 'sha256:' + '2' * 64), ('command', ['different']),
    ('entrypoint', ['different']), ('user', '0'), ('networks', {'other': None})])
def test_config_reload_refuses_image_and_non_config_changes(tmp_path, field, value):
    with pytest.raises(Refused, match='config_only_bundle_change'):
        config_backend(tmp_path, lambda config: config['services']['gateway'].update({field: value}))


def test_config_reload_refuses_changes_to_unselected_services(tmp_path):
    backend = backend_for(tmp_path)
    candidate = copy.deepcopy(backend.configs['baseline'])
    candidate['services']['gateway']['environment'] = {'OTHER': 'value'}
    from tools.release.roll import config_reload_only
    with pytest.raises(Refused, match='config_only_bundle_change'):
        config_reload_only(backend.configs['baseline'], candidate, ['dispatcher'])


def test_config_reload_preserves_existing_readonly_directory_mounts(tmp_path):
    from tools.release.roll import config_reload_only
    before = bundle(tmp_path)
    before['services']['gateway']['volumes'].append({
        'type': 'bind', 'source': str(tmp_path), 'target': '/run/rag-dr', 'read_only': True})
    after = copy.deepcopy(before)
    after['services']['gateway']['environment'] = {'CONFIG_KEY_ID': 'v2'}
    config_reload_only(before, after, ['gateway'])


def test_existing_non_acceptance_named_data_volumes_remain_supported(tmp_path):
    config = bundle(tmp_path)
    config['services']['library-worker'] = {'volumes': [
        {'type': 'volume', 'source': 'rag-library-originals', 'target': '/var/lib/raven-library/originals'}]}
    assert fingerprint(config)


def test_compose_interpolated_epoch_strings_are_supported(tmp_path, monkeypatch):
    monkeypatch.setattr('tools.release.roll.time.time', lambda: 1500)
    config = acceptance_bundle(tmp_path)
    for item in config['x-acceptance-controller-state'].values():
        item['starts_at'] = '1000'
        item['expires_at'] = '2000'
    assert fingerprint(config)


def test_config_reload_requires_consecutive_outage_observations():
    backend = Fake([probe(503, 503), probe(), probe(503, 503)])
    backend.config_only = True
    assert roll(backend, BUDGETS) == 78
    assert not any(e.startswith('up:') for e in backend.events)


def test_config_reload_rechecks_expired_preflight_before_mutation():
    backend = Fake([probe(503, 503)] * 3 + [probe(503, 503, pins_match=False)])
    backend.config_only = True
    original = backend.verify_bundles

    def stale():
        original()
        backend.now += 121

    backend.verify_bundles = stale
    assert roll(backend, BUDGETS) == 78
    assert not any(e.startswith('up:') for e in backend.events)


def test_config_reload_rejects_upstream_identity_change_after_recreate():
    backend = Fake([probe(503, 503)] * 3 + [probe(503, 503, identity='b' * 64)])
    backend.config_only = True
    assert roll(backend, BUDGETS) == 1
    assert backend.records[-1]['status'] == 'ROLLED_BACK'


def test_storage_overlay_matches_the_guard_contract(tmp_path, monkeypatch):
    import re

    import yaml

    monkeypatch.setattr('tools.release.roll.time.time', lambda: 1500)
    overlay = Path('tools/acceptance_v2/deploy/acceptance-state.compose.yml').read_text()
    env = {'ACCEPTANCE_RUN_ID': 'a' * 32, 'ACCEPTANCE_STARTS_AT': '1000', 'ACCEPTANCE_EXPIRES_AT': '2000'}
    overlay = re.sub(r'\$\{([A-Z_]+):\?[^}]+\}', lambda match: env[match[1]], overlay)
    config = yaml.safe_load(overlay)
    config['name'] = 'rag-assistant'
    assert fingerprint(config)
    assert all(m['volume']['nocopy'] for m in config['services']['gateway']['volumes'])


def test_acceptance_state_and_journal_must_share_the_same_run_window(tmp_path, monkeypatch):
    monkeypatch.setattr('tools.release.roll.time.time', lambda: 1500)
    config = acceptance_bundle(tmp_path)
    config['x-acceptance-controller-state']['state']['expires_at'] += 1
    with pytest.raises(Refused, match='acceptance_window_mismatch'):
        fingerprint(config)


@pytest.mark.parametrize('config_only,require_ready', [(True, False), (False, False), (False, True)])
def test_roll_cli_policy_and_upstream_report(tmp_path, monkeypatch, capsys, config_only, require_ready):
    from tools.release.roll import main

    backend = Fake([probe(503, 503)])
    backend.config_only = config_only
    state = tmp_path / 'state.json'
    record = backend.record

    def durable_record(status, changed, **metadata):
        record(status, changed, **metadata)
        state.write_text(json.dumps({**backend.records[-1], 'mutated': bool(changed)}))

    backend.record = durable_record
    monkeypatch.setattr('tools.release.roll.ComposeBackend', lambda *args, **kwargs: backend)
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps({'state': str(state), 'backup_root': str(tmp_path),
        'scratch_root': str(tmp_path), 'mode': 'config-only',
        'budgets': {'preflight': 3, 'postroll': 3, 'retry': 1, 'successes': 3}}))
    argv = ['roll', '--plan', str(plan), '--strict-probe-timeout', '2']
    if require_ready:
        assert main([*argv, '--require-upstream-ready']) == 78
        assert not any(e.startswith('up:') for e in backend.events)
        assert json.loads(capsys.readouterr().out)['reason'] == 'upstream_unavailable'
        return
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {
        'status': 'DEPLOYED', 'reason': None, 'mutated': True,
        'mode': 'config-only' if config_only else 'image-roll', 'fresh_upstream_gate': 'upstream_unavailable',
        'baseline_upstream_class': 'upstream_unavailable'}


@pytest.mark.parametrize('after', [probe(503, 503), probe()])
def test_image_roll_accepts_outage_baseline_and_same_or_ready_after(after):
    backend = Fake([probe(503, 503)] * 3 + [after])
    assert roll(backend, BUDGETS) == 0
    final = backend.records[-1]
    assert final['status'] == 'DEPLOYED'
    assert final['baseline_upstream_class'] == 'upstream_unavailable'
    assert final['fresh_upstream_gate'] == 'upstream_unavailable'
    assert final['strict_verified'] is True
    assert [e for e in backend.events if e.startswith('up:')] == ['up:dispatcher', 'up:gateway']
    assert backend.events.index('strict') < backend.events.index('up:dispatcher')
    assert 'rollback' not in backend.events


@pytest.mark.parametrize('direct,gateway', [(401, 503), (403, 503), (503, 401), (503, 403)])
def test_outage_to_auth_failure_rolls_back(direct, gateway):
    backend = Fake([probe(503, 503)] * 3 + [probe(direct, gateway)])
    assert roll(backend, BUDGETS) == 1
    assert backend.records[-1]['status'] == 'ROLLED_BACK'
    assert backend.records[-1]['reason'] == 'auth_failure'
    assert 'up:gateway' not in backend.events


def test_strict_probe_failure_after_outage_recreation_rolls_back():
    backend = Fake([probe(503, 503)])
    def strict(upstream_class, timeout):
        assert upstream_class == 'upstream_unavailable'
        assert timeout == 10
        if 'up:dispatcher' in backend.events:
            raise Refused('expired_permit_proof_missing')
    backend.strict_check = strict
    assert roll(backend, BUDGETS) == 1
    assert backend.records[-1]['status'] == 'ROLLED_BACK'


def test_expired_permit_adapter_receives_class_and_bounded_deadline(tmp_path, monkeypatch):
    backend = backend_for(tmp_path)
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout='')
    monkeypatch.setattr('tools.release.roll.subprocess.run', run)
    backend.strict_check('upstream_unavailable', 2)
    assert calls[0][1]['timeout'] == 2
    assert calls[0][1]['env']['RAG_ROLL_UPSTREAM_CLASS'] == 'upstream_unavailable'
    assert calls[0][1]['env']['RAG_ROLL_PROBE_TIMEOUT_SECONDS'] == '2'


def test_expired_permit_timeout_fails_closed_without_logging(tmp_path, monkeypatch, capsys):
    backend = backend_for(tmp_path)
    def timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs['timeout'], output='private-canary')
    monkeypatch.setattr('tools.release.roll.subprocess.run', timeout)
    with pytest.raises(Refused, match='^command_failed$'):
        backend.strict_check('upstream_unavailable', 2)
    assert capsys.readouterr().out == ''


@pytest.mark.parametrize('value', [0, -1, float('nan'), float('inf')])
def test_invalid_strict_probe_timeout_is_refused(value):
    with pytest.raises(Refused):
        Budgets(strict=value)



def test_require_ready_postroll_outage_retains_safe_incomplete_settlement():
    backend = Fake([probe()] * 3 + [probe(503, 503)])
    assert roll(backend, BUDGETS, require_upstream_ready=True) == 78
    assert backend.records[-1]['status'] == 'BLOCKED_UPSTREAM_UNAVAILABLE'
    assert 'rollback' not in backend.events
    assert 'up:gateway' not in backend.events
    assert 'alert' in backend.events


def test_failed_alert_journal_update_cannot_rollback_deployed_outage():
    backend = Fake([probe(503, 503)], failure='alert')
    record = backend.record
    def fail_alert_record(status, changed, **metadata):
        if metadata.get('alert_failed'):
            raise OSError('synthetic_journal_failure')
        record(status, changed, **metadata)
    backend.record = fail_alert_record
    assert roll(backend, BUDGETS) == 0
    assert backend.records[-1]['status'] == 'DEPLOYED'
    assert 'rollback' not in backend.events


def configured_actions(config, tmp_path, actions):
    directory = tmp_path / 'actions'
    directory.mkdir()
    for index, action in enumerate(actions):
        (directory / f'{index}.json').write_text(json.dumps({'action': action, 'signature': 'synthetic'}))
    settings = tmp_path / 'acceptance.json'
    settings.write_text(json.dumps({'actions_directory': '/run/acceptance/actions'}))
    service = config['services']['gateway']
    service['environment'] = {'ASSISTANT_GATEWAY_ACCEPTANCE_FILE': '/run/acceptance/config.json'}
    service['volumes'].extend([
        {'type': 'bind', 'source': str(settings), 'target': '/run/acceptance/config.json', 'read_only': True},
        {'type': 'bind', 'source': str(directory), 'target': '/run/acceptance/actions', 'read_only': True}])


@pytest.mark.parametrize('configured', [False, True])
def test_seal_expired_disarmed_preserves_declaration_and_volumes(tmp_path, monkeypatch, caplog, configured):
    from tools.release.roll import main

    config = acceptance_bundle(tmp_path)
    if configured:
        configured_actions(config, tmp_path, [])
    before = copy.deepcopy(config)
    monkeypatch.setattr('tools.release.roll.time.time', lambda: 3000)
    plan = tmp_path / 'plan.json'
    paths = {}
    for name in ('baseline', 'candidate'):
        path = tmp_path / (name + '.json')
        path.write_text(json.dumps(config))
        paths[name] = str(path)
    plan.write_text(json.dumps(paths))
    assert main(['seal', '--plan', str(plan)]) == 0
    assert set(json.loads(plan.read_text())['bundle_sha256']) == {'baseline', 'candidate'}
    assert config == before
    assert all(json.loads(Path(path).read_text()) == before for path in paths.values())
    assert 'acceptance_window_expired_disarmed' in caplog.text


@pytest.mark.parametrize('clock,run_id,reason', [
    (3000, 'a' * 32, 'acceptance_window_invalid'),
    (1500, 'b' * 32, 'acceptance_window_mismatch')])
def test_armed_expired_or_foreign_window_refuses_seal(tmp_path, monkeypatch, clock, run_id, reason):
    config = acceptance_bundle(tmp_path)
    configured_actions(config, tmp_path, [{'run_id': run_id}])
    monkeypatch.setattr('tools.release.roll.time.time', lambda: clock)
    with pytest.raises(Refused, match=reason):
        fingerprint(config)


def test_unreadable_action_configuration_cannot_claim_disarmed(tmp_path, monkeypatch):
    config = acceptance_bundle(tmp_path)
    config['services']['gateway']['environment'] = {'ASSISTANT_GATEWAY_ACCEPTANCE_FILE': '/unmapped.json'}
    monkeypatch.setattr('tools.release.roll.time.time', lambda: 3000)
    with pytest.raises(Refused, match='unverified_acceptance_actions'):
        fingerprint(config)
