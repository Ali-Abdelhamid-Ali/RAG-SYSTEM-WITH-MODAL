"""Approved pin changes keep the old DR bundle and refuse unrelated identity drift."""
from __future__ import annotations

import copy
import hashlib
import json
import tempfile
from pathlib import Path

import pytest

from infrastructure.production import dr, runtime_guard
from test.tools.release.test_roll import BUDGETS, Fake, probe
from tools.release import roll as controller

OLD, NEW = 'a' * 64, 'b' * 64
OLD_PROBE, NEW_PROBE = 'c' * 64, 'd' * 64


def write(path, value):
    path.write_text(value if isinstance(value, str) else json.dumps(value))
    path.chmod(0o600)
    return path


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def staged(tmp_path, monkeypatch):
    state = tmp_path / 'dr'
    state.mkdir(mode=0o700)
    write(state / 'tombstones.jsonl', '')
    journal = tmp_path / 'audit'
    journal.mkdir(mode=0o700)
    release = tmp_path / 'release'
    release.mkdir(mode=0o700)
    key = write(tmp_path / 'transition.key', 'ab' * 32)
    retrieval = write(tmp_path / 'retrieval.json', {})
    roles = ['dispatcher', 'gateway', 'mediated-writer']
    bundles, pin_hashes = {}, {}
    for name, identity, approval in [('baseline', OLD, 'old-owner'), ('candidate', NEW, 'new-owner')]:
        pins = write(tmp_path / (name + '-pins.json'), {
            'pins': {'image_digest': identity, **{key: 'e' * 64 for key in ('model_digest', 'tokenizer_digest',
                'template_digest', 'policy_digest', 'embedding_digest', 'reranker_digest')},
                'template_version': 'fixture-template', 'policy_version': 'fixture-policy'},
            'deployment': {'workspace_id': 'fixture-workspace', 'app_id': 'fixture-app', 'deployment_id': 'fixture-deployment',
                'compute_region': 'us-east', 'routing_region': 'us-east', 'data_class': 'approved-fixture', 'approval_version': approval}})
        manifest = write(tmp_path / (name + '-modal.toml'), approval)
        pin_hashes[name] = dict(zip(controller.PIN_NAMES, [sha(pins), sha(retrieval)], strict=True))
        config = {'name': 'rag-assistant', 'services': {}}
        for role in roles:
            environment = {'ASSISTANT_PIN_MANIFEST_FILE': '/run/config/pins.json',
                'ASSISTANT_RETRIEVAL_MANIFEST_FILE': '/run/config/retrieval.json',
                'ASSISTANT_MODAL_MANIFEST': '/run/config/modal.toml'}
            mounts = [(state, '/run/rag-dr'), (pins, environment[controller.PIN_NAMES[0]]),
                      (retrieval, environment[controller.PIN_NAMES[1]]), (manifest, environment['ASSISTANT_MODAL_MANIFEST'])]
            config['services'][role] = {'image': 'sha256:' + '1' * 64, 'user': '10001:10001',
                'environment': environment, 'volumes': [dict(type='bind', source=str(p), target=t, read_only=True) for p, t in mounts]}
        bundles[name] = write(tmp_path / (name + '.json'), config)
    proof = {**dr.journal_state(state), 'format': dr.READINESS_FORMAT,
             'schema_revision': dr.SCHEMA_REVISION, 'pins': pin_hashes['baseline']}
    write(state / 'readers-ready.json', proof)
    plan = {'mode': 'config-only', **{k: str(v) for k, v in bundles.items()}, 'roles': roles,
        'state': str(tmp_path / 'roll-state.json'), 'backup_root': str(tmp_path), 'scratch_root': str(tmp_path),
        'pools': ['generation', 'retrieval'], 'generation_pool': 'generation',
        'budgets': {'preflight': 3, 'postroll': 3, 'retry': 1, 'successes': 3},
        **{k: ['/bin/true'] for k in ('local_check', 'strict_check', 'watchdog_check', 'alert')},
        'pin_transition': {'roll_id': 'pin-test-1', 'marker': str(release / 'readers-ready.json'),
            'dr_directory': str(state), 'journal_directory': str(journal), 'signing_key': str(key)}}
    path = write(tmp_path / 'plan.json', plan)
    fixture = {'path': path, 'plan': plan, 'pins': pin_hashes, 'events': [], 'gateway_identity': OLD_PROBE,
               'state': state, 'key': key, 'journal': journal, 'failed': None, 'running': roles.copy(), 'loaded': OLD}

    def command(argv, **kwargs):
        fixture['events'].append(argv)
        if '-f' not in argv:
            if argv[:3] == ['docker', 'image', 'inspect']:
                return json.dumps([{'Config': {'User': '10001:10001'}}])
            return ''
        config = json.loads(Path(argv[argv.index('-f') + 1]).read_bytes())
        args = argv[argv.index('-f') + 2:]
        if args[0] == 'ps':
            return '\n'.join(fixture['running'])
        if args[0] == 'stop':
            records = dr.transition_journal(journal, dr.transition_key(key))
            assert records[-1]['declaration']['phase'] == 'requested'
            fixture['running'] = []
            return ''
        if args[0] == 'up':
            role = args[-1]
            if role not in fixture['running']:
                fixture['running'].append(role)
            service = config['services'][role]
            pins_path = controller.host_file(service, '/run/config/pins.json')
            identity = json.loads(pins_path.read_bytes())['pins']['image_digest']
            # Exercise the actual packaged guard with the resolved mounts.
            marker = controller.host_file(service, controller.MARKER_TARGET)
            guard = tmp_path / ('guard-' + role)
            guard.mkdir(exist_ok=True)
            write(guard / 'tombstones.jsonl', (state / 'tombstones.jsonl').read_text())
            write(guard / 'readers-ready.json', json.loads(marker.read_bytes()))
            monkeypatch.setenv('ASSISTANT_PIN_MANIFEST_FILE', str(pins_path))
            monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_FILE', str(retrieval))
            runtime_guard.check(guard)
            fixture['loaded'] = identity
            if role == 'gateway':
                fixture['gateway_identity'] = OLD_PROBE if identity == OLD else NEW_PROBE
            return ''
        if args[0] == 'run' and args[-2:] == ['attest', '/run/rag-dr']:
            assert not fixture['running']
            if fixture['failed'] == 'attest':
                raise controller.Refused('schema_incompatible')
            service = config['services']['mediated-writer']
            actual = {key: sha(controller.host_file(service, service['environment'][key])) for key in controller.PIN_NAMES}
            return json.dumps({**proof, 'pins': actual})
        if args[0] == 'run' and args[-1] == controller.PIN_EVIDENCE:
            service = config['services']['gateway']
            assert service['network_mode'] == 'none' and service['read_only'] is True
            identity = json.loads(controller.host_file(service, '/run/config/pins.json').read_bytes())['pins']['image_digest']
            return json.dumps({'identity': OLD_PROBE if identity == OLD else NEW_PROBE,
                'deployment': {'image_digest': identity, 'approval_version': 'old-owner' if identity == OLD else 'new-owner'}})
        if args[0] == 'exec':
            if kwargs.get('data') == controller.PROBE:
                identity = fixture['gateway_identity']
                if fixture['failed'] == 'foreign-probe' and identity == NEW_PROBE:
                    identity = 'f' * 64
                return json.dumps(probe(503, 503, identity=identity))
            if args[-1] == controller.PIN_EVIDENCE:
                identity = OLD if fixture['gateway_identity'] == OLD_PROBE else NEW
                return json.dumps({'identity': fixture['gateway_identity'],
                    'deployment': {'image_digest': identity, 'approval_version': 'old-owner' if identity == OLD else 'new-owner'}})
            if args[-1] == controller.WORKER_PINS:
                service = config['services'][args[2]]
                path = controller.host_file(service, service['environment'][controller.PIN_NAMES[0]])
                identity = json.loads(path.read_bytes())['pins']['image_digest']
                approval = 'old-owner' if identity == OLD else 'new-owner'
                return json.dumps({'image_digest': identity,
                    'approval_version': 'wrong-owner' if fixture['failed'] == 'worker' else approval, 'sha256': sha(path)})
        return ''

    monkeypatch.setattr(controller, 'command', command)
    monkeypatch.setattr(controller.ComposeBackend, 'sleep', staticmethod(lambda seconds: None))
    yield fixture


def invoke(staged, **updates):
    values = dict(from_identity=OLD, to_identity=NEW, approval='new-owner', operator='reviewed-operator')
    values.update(updates)
    return controller.main(['pin-transition', '--plan', str(staged['path']),
        '--from', values['from_identity'], '--to', values['to_identity'],
        '--approval', values['approval'], '--operator', values['operator']])


def test_declared_transition_attests_and_reloads_all_consumers_preserving_rollback(staged):
    baseline = Path(staged['plan']['baseline']).read_bytes()
    marker = (staged['state'] / 'readers-ready.json').read_bytes()
    assert invoke(staged) == 0
    plan = json.loads(staged['path'].read_bytes())
    assert json.loads(Path(plan['state']).read_bytes())['status'] == 'DEPLOYED'
    assert staged['gateway_identity'] == NEW_PROBE
    assert Path(plan['baseline']).read_bytes() == baseline
    assert (staged['state'] / 'readers-ready.json').read_bytes() == marker
    records = dr.transition_journal(staged['journal'], dr.transition_key(staged['key']))
    assert len(records) == 2
    assert records[0]['declaration']['phase'] == 'requested'
    declaration = records[1]['declaration']
    assert declaration['phase'] == 'attested'
    assert declaration['request_signature'] == records[0]['signature']
    assert declaration['from_pin_hashes'] == staged['pins']['baseline']
    assert declaration['to_pin_hashes'] == staged['pins']['candidate']
    assert declaration['approval'] == 'new-owner'
    assert declaration['operator'] == 'reviewed-operator'
    assert declaration['from_probe_identity'] == OLD_PROBE
    assert declaration['to_probe_identity'] == NEW_PROBE
    assert len([a for a in staged['events'] if a[-1:] == [controller.WORKER_PINS]]) == 2
    with tempfile.TemporaryDirectory(dir=Path(plan['state']).parent) as temp:
        backend = controller.ComposeBackend(plan, Path(plan['state']), Path(temp), recovery=True)
        backend.rollback(180)  # Old packaged guard still starts with the old pins.
    assert staged['gateway_identity'] == OLD_PROBE


@pytest.mark.parametrize('approval', ['wrong-owner', '', 'contains spaces'])
def test_mismatched_or_missing_approval_refuses_before_stopping(staged, approval):
    assert invoke(staged, approval=approval) == 1
    assert not any('stop' in event or 'up' in event for event in staged['events'])
    assert not (staged['journal'] / 'pin-transitions.jsonl').exists()


@pytest.mark.parametrize('failure', ['attest', 'foreign-probe', 'worker'])
def test_failures_restore_independently_guarded_baseline(staged, failure):
    original = (staged['state'] / 'readers-ready.json').read_bytes()
    staged['failed'] = failure
    assert invoke(staged) == 1
    assert json.loads(Path(staged['plan']['state']).read_bytes())['status'] == 'ROLLED_BACK'
    assert staged['gateway_identity'] == OLD_PROBE
    assert (staged['state'] / 'readers-ready.json').read_bytes() == original
    if failure == 'attest':
        assert not Path(staged['plan']['pin_transition']['marker']).exists()
        records = dr.transition_journal(staged['journal'], dr.transition_key(staged['key']))
        assert [r['declaration']['phase'] for r in records] == ['requested']


@pytest.mark.parametrize('defect', ['approval', 'signature', 'marker', 'journal', 'state', 'bundle'])
def test_declaration_binds_approval_marker_journal_and_exact_roll(staged, defect, tmp_path):
    assert invoke(staged) == 0
    plan = json.loads(staged['path'].read_bytes())
    if defect in {'approval', 'signature'}:
        plan['pin_transition'][defect] = 'tampered'
    elif defect == 'state':
        plan['state'] += '-another-roll'
    elif defect == 'marker':
        write(Path(plan['pin_transition']['marker']), {})
    elif defect == 'journal':
        write(staged['state'] / 'tombstones.jsonl', json.dumps({'sequence': 1, 'resource_ref': 'deleted-resource'}) + '\n')
    else:
        plan['bundle_sha256']['candidate'] = '0' * 64
    scratch = tmp_path / 'verify'
    scratch.mkdir()
    with pytest.raises((ValueError, KeyError)):
        controller.ComposeBackend(plan, Path(plan['state']), scratch)


def test_undeclared_transition_cannot_be_sealed_or_bypass_normal_reload(staged):
    assert controller.main(['seal', '--plan', str(staged['path'])]) == 1
    # The original rejection remains in the default controller path.
    backend = Fake([probe(identity=OLD_PROBE)] * 3 + [probe(identity=NEW_PROBE)])
    backend.config_only = True
    assert controller.roll(backend, BUDGETS) == 1
    assert backend.records[-1]['status'] == 'ROLLED_BACK'


def test_expected_change_only_happens_after_gateway_and_never_to_third_identity():
    for role, post, expected in [('dispatcher', NEW_PROBE, 1), ('gateway', 'f' * 64, 1), ('gateway', NEW_PROBE, 0)]:
        backend = Fake([probe(identity=OLD_PROBE)] * 3 + [probe(identity=OLD_PROBE)] * 3 + [probe(identity=post)])
        if role == 'dispatcher':
            backend = Fake([probe(identity=OLD_PROBE)] * 3 + [probe(identity=post)])
        backend.transition = {'from_probe_identity': OLD_PROBE, 'to_probe_identity': NEW_PROBE}
        backend.verify_pin_consumers = lambda: None
        assert controller.roll(backend, BUDGETS) == expected


def test_reverse_transition_requires_a_fresh_signed_declaration(staged):
    assert invoke(staged) == 0
    records = dr.transition_journal(staged['journal'], dr.transition_key(staged['key']))
    forward = records[1]['declaration']
    reverse = {**forward, 'roll_id': 'reverse-pin-test-2', 'state': forward['state'] + '-reverse',
        'from_identity': NEW, 'to_identity': OLD, 'from_probe_identity': NEW_PROBE, 'to_probe_identity': OLD_PROBE,
        'from_pin_hashes': forward['to_pin_hashes'], 'to_pin_hashes': forward['from_pin_hashes'],
        'approval': 'old-owner'}
    dr.declare_pin_transition(staged['journal'], dr.transition_key(staged['key']), reverse)
    assert len(dr.transition_journal(staged['journal'], dr.transition_key(staged['key']))) == 3
    backend = Fake([probe(identity=NEW_PROBE)] * 6 + [probe(identity=OLD_PROBE)])
    backend.transition = reverse
    backend.verify_pin_consumers = lambda: None
    assert controller.roll(backend, BUDGETS) == 0
    with pytest.raises(dr.Refused, match='already_declared'):
        dr.declare_pin_transition(staged['journal'], dr.transition_key(staged['key']), reverse)


def test_operator_reverse_command_attests_a_new_marker_without_rewriting_either_old_marker(staged, tmp_path):
    assert invoke(staged) == 0
    forward = json.loads(staged['path'].read_bytes())
    original_marker = (staged['state'] / 'readers-ready.json').read_bytes()
    forward_marker = Path(forward['pin_transition']['marker']).read_bytes()
    reverse = copy.deepcopy(forward)
    reverse.pop('attestation_running_roles')
    reverse.pop('bundle_sha256')
    reverse['state'] = str(tmp_path / 'reverse-state.json')
    reverse['baseline'] = forward['candidate']
    candidate = json.loads(Path(forward['candidate']).read_bytes())
    old = json.loads(Path(forward['baseline']).read_bytes())
    for role in reverse['roles']:
        for mount in candidate['services'][role]['volumes']:
            if mount['target'] in {'/run/config/pins.json', '/run/config/modal.toml'}:
                mount['source'] = next(m['source'] for m in old['services'][role]['volumes'] if m['target'] == mount['target'])
    reverse['candidate'] = str(write(tmp_path / 'reverse-candidate.json', candidate))
    release = tmp_path / 'reverse-release'
    release.mkdir(mode=0o700)
    settings = reverse['pin_transition']
    settings['roll_id'] = 'reverse-pin-test-2'
    settings['marker'] = str(release / 'readers-ready.json')
    for key in ('signature', 'from_identity', 'to_identity', 'approval', 'operator'):
        settings.pop(key)
    write(staged['path'], reverse)
    assert invoke(staged, from_identity=NEW, to_identity=OLD, approval='old-owner') == 0
    assert staged['gateway_identity'] == OLD_PROBE
    assert (staged['state'] / 'readers-ready.json').read_bytes() == original_marker
    assert Path(forward['pin_transition']['marker']).read_bytes() == forward_marker
    declarations = dr.transition_journal(staged['journal'], dr.transition_key(staged['key']))
    assert [r['declaration']['to_identity'] for r in declarations] == [NEW, NEW, OLD, OLD]


@pytest.mark.parametrize('defect', ['pins', 'journal', 'schema', 'format', 'existing-marker', 'baseline-journal'])
def test_no_marker_can_be_rewritten_without_matching_dr_attestation(staged, defect, tmp_path):
    directory = staged['state']
    baseline = (directory / 'readers-ready.json').read_bytes()
    marker = tmp_path / 'candidate-ready.json'
    proof = {**json.loads(baseline), 'pins': staged['pins']['candidate']}
    if defect == 'pins':
        proof['pins'] = staged['pins']['baseline']
    elif defect == 'journal':
        proof['sequence'] = 1
    elif defect in {'schema', 'format'}:
        proof['schema_revision' if defect == 'schema' else 'format'] = 'legacy'
    elif defect == 'existing-marker':
        write(marker, 'do-not-overwrite')
    else:
        write(directory / 'tombstones.jsonl', json.dumps({'sequence': 1, 'resource_ref': 'later-delete'}) + '\n')
    with pytest.raises(dr.Refused, match='attestation_invalid'):
        dr.approve_pin_transition(directory, marker, staged['pins']['candidate'], proof)
    assert (directory / 'readers-ready.json').read_bytes() == baseline
    if defect == 'existing-marker':
        assert marker.read_text() == 'do-not-overwrite'
    else:
        assert not marker.exists()


@pytest.mark.parametrize('defect', ['signature', 'chain', 'operator', 'truncated', 'wrong-key', 'permissions'])
def test_signed_dr_transition_journal_cannot_be_tampered_or_truncated(staged, defect):
    assert invoke(staged) == 0
    path = staged['journal'] / 'pin-transitions.jsonl'
    key = dr.transition_key(staged['key'])
    lines = path.read_text().splitlines()
    value = json.loads(lines[-1])
    if defect in {'operator', 'chain'}:
        value['declaration']['operator' if defect == 'operator' else 'previous_sha256'] = 'tampered'
        write(path, lines[0] + '\n' + json.dumps(value) + '\n')
    elif defect == 'signature':
        value['signature'] = '0' * 64
        write(path, lines[0] + '\n' + json.dumps(value) + '\n')
    elif defect == 'truncated':
        write(path, path.read_text().rstrip('\n'))
    elif defect == 'wrong-key':
        key = b'x' * 32
    else:
        path.chmod(0o644)
    with pytest.raises(ValueError):
        dr.transition_journal(staged['journal'], key)


@pytest.mark.parametrize('defect', ['environment', 'endpoint-secret-source', 'image', 'command', 'retrieval'])
def test_pin_transition_cannot_hide_unrelated_configuration_changes(staged, defect, tmp_path):
    plan = staged['plan']
    config = json.loads(Path(plan['candidate']).read_bytes())
    service = config['services']['gateway']
    if defect == 'environment':
        service['environment']['GATEWAY_GENERATION_MODE'] = 'disabled'
    elif defect == 'endpoint-secret-source':
        service['volumes'][0]['source'] = str(tmp_path)
    elif defect == 'image':
        service['image'] = 'sha256:' + '2' * 64
    elif defect == 'command':
        service['command'] = ['python', '-c', 'pass']
    else:
        changed = write(tmp_path / 'changed-retrieval.json', {'different': True})
        for mount in service['volumes']:
            if mount['target'] == '/run/config/retrieval.json':
                mount['source'] = str(changed)
    write(Path(plan['candidate']), config)
    assert invoke(staged) == 1
    assert not any('stop' in event or 'up' in event for event in staged['events'])


def test_worker_evidence_executes_real_contract_loaders(staged, monkeypatch, capsys):
    candidate = json.loads(Path(staged['plan']['candidate']).read_bytes())
    path = controller.host_file(candidate['services']['dispatcher'], '/run/config/pins.json')
    monkeypatch.setenv('ASSISTANT_PIN_MANIFEST_FILE', str(path))
    exec(controller.WORKER_PINS, {})
    assert json.loads(capsys.readouterr().out) == {
        'image_digest': NEW, 'approval_version': 'new-owner', 'sha256': sha(path)}


def test_watchdog_restores_transition_baseline_without_candidate_key_or_audit(staged):
    assert invoke(staged) == 0
    plan = json.loads(staged['path'].read_bytes())
    state = Path(plan['state'])
    write(state, {'status': 'ROLLBACK_REQUIRED', 'changed_roles': plan['roles']})
    for path in (Path(plan['candidate']), Path(plan['pin_transition']['marker']), staged['key'],
                 staged['journal'] / 'pin-transitions.jsonl'):
        path.unlink()
    assert controller.main(['recover', '--plan', str(staged['path'])]) == 0
    assert staged['gateway_identity'] == OLD_PROBE
    assert json.loads(state.read_bytes())['status'] == 'ROLLED_BACK'
