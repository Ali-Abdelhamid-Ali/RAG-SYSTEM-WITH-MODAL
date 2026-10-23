"""Commission25 regression: real generation may finish after first readback."""
import io
import json
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from scr.DB.models.rag_chat_job import RagChatJob
from scr.exchange import evidence
from scr.exchange.evidence import EvidenceReader
from test.scr.v2_support import World
from test.tools.acceptance_v2.test_delete_preflight import CAP, CONTEXT
from test.tools.acceptance_v2.test_deployment_adapters import B, Setup
from test.tools.acceptance_v2.test_transport import Opener, Response
from tools.acceptance_v2 import transport
from tools.acceptance_v2.deploy import adapters, controller_runner, readback, readback_relay
from tools.acceptance_v2.deploy.completion import CompletionRefused, WaitBudget, failure_envelope, wait_job
from tools.acceptance_v2.deploy.controllers import bounded_process, guarded_main
from tools.acceptance_v2.transport import Live, Refused, Reply


class Clock:
    def __init__(self):
        self.now = 0
    def clock(self):
        return self.now
    def sleep(self, seconds):
        self.now += seconds
    def budget(self, *, expiry=600000, timeout=120):
        return WaitBudget(expires_at_ms=expiry, timeout=timeout, clock=self.clock,
            sleep=self.sleep, wall=lambda: int(self.now * 1000))


def completed():
    return {'binding': B, 'state': 'generated', 'transitions': {'completed_at_ms': 1000},
        'gateway': {'execution_id': 'exec-test', 'request_id': 'request-test', 'http_request_id': 'http-test'},
        'result': {'execution_id': 'exec-test', 'result_id': 'request-test',
            'ciphertext_digest': 'a' * 64, 'aad_digest': 'b' * 64}}


@pytest.mark.parametrize('delay', [0.05, 5, 60])
def test_readback_waits_for_persisted_completion_and_execution_receipt(delay):
    timer = Clock()
    reads = []
    def read():
        reads.append(timer.now)
        value = completed()
        if timer.now < delay:
            value.update(state='generating', gateway=None, result=None, transitions={'completed_at_ms': None})
        return value
    assert wait_job(read, binding=B, budget=timer.budget()) == completed()
    assert reads[0] == 0 and len(reads) > 1 and delay <= timer.now < delay + 0.26


@pytest.mark.parametrize('missing', ['completed_at', 'gateway', 'result', 'mismatch'])
def test_completed_state_alone_never_proves_completion(missing):
    timer = Clock()
    value = completed()
    if missing == 'completed_at': value['transitions']['completed_at_ms'] = None
    elif missing == 'mismatch': value['result']['execution_id'] = 'other-execution'
    else: value[missing] = None
    with pytest.raises(CompletionRefused, match='not_yet_complete') as exc:
        wait_job(lambda: value, binding=B, budget=timer.budget())
    assert exc.value.envelope()['budget_seconds'] == 120 and timer.now == 120


def test_never_completed_times_out_with_pending_reason_and_budget_floor():
    timer = Clock()
    with pytest.raises(CompletionRefused, match='not_yet_complete') as exc:
        wait_job(lambda: {'binding': B, 'state': 'generating'}, binding=B, budget=timer.budget(timeout=1))
    assert exc.value.reason == 'not_yet_complete'
    assert exc.value.stage == 'job' and exc.value.budget_seconds == 120 and timer.now == 120


def test_run_expiry_caps_floor_and_post_read_success():
    timer = Clock()
    budget = timer.budget(expiry=500)
    def read():
        timer.sleep(0.6)
        return completed()
    with pytest.raises(CompletionRefused, match='not_yet_complete') as exc:
        wait_job(read, binding=B, budget=budget)
    assert exc.value.budget_seconds == 0.5


@pytest.mark.parametrize('state', ['refused', 'failed', 'cancelled', 'expired', 'uncertain'])
def test_terminal_refusal_is_immediate_and_explicit(state):
    timer = Clock()
    with pytest.raises(CompletionRefused, match='terminal_failure_' + state) as exc:
        wait_job(lambda: {'binding': B, 'state': state}, binding=B, budget=timer.budget())
    assert exc.value.reason == 'terminal_failure' and timer.now == 0


def test_binding_mismatch_refused_immediately():
    timer = Clock()
    with pytest.raises(CompletionRefused, match='controller_refused'):
        wait_job(lambda: {**completed(), 'binding': {**B, 'job_id': 'foreign'}}, binding=B, budget=timer.budget())
    assert timer.now == 0


@pytest.mark.parametrize('message,expected', [('controller_refused', 'controller_refused'),
    ('completion_required', 'completion_required'), ('private prompt TEST_SECRET', 'diagnostic_redacted')])
def test_relay_surfaces_safe_inner_exception_type_and_message(monkeypatch, message, expected):
    frame = failure_envelope(AssertionError(message))
    monkeypatch.setattr(controller_runner, 'bounded_process', lambda *_a, **_k: (1, json.dumps(frame).encode()))
    with pytest.raises(controller_runner.ControllerFailure) as exc:
        controller_runner.launch(['fixed-relay'])
    assert str(exc.value) == 'controller_refused:AssertionError:' + expected
    assert 'TEST_SECRET' not in json.dumps(exc.value.envelope())


def test_guarded_entrypoint_preserves_pending_budget_without_traceback(capsys):
    def pending():
        raise CompletionRefused('not_yet_complete', budget_seconds=120)
    assert guarded_main(pending) == 1
    frame = json.loads(capsys.readouterr().err)
    assert frame['exception_type'] == 'CompletionRefused' and frame['message'] == 'not_yet_complete'
    assert frame['budget_seconds'] == 120


def test_real_child_failure_reaches_launch_without_secret_or_traceback():
    code = "from tools.acceptance_v2.deploy.controllers import guarded_main\ndef main(): raise AssertionError('completion_required')\nraise SystemExit(guarded_main(main))"
    with pytest.raises(controller_runner.ControllerFailure, match='controller_refused:AssertionError:completion_required'):
        controller_runner.launch([sys.executable, '-c', code])


def native():
    return {'binding': B, 'sealed_result': {'result_id': 'request-test',
        'ciphertext_digest': 'a' * 64, 'aad_digest': 'b' * 64},
        'receipt': {'result_id': 'request-test', 'vault_id': 'vault-test', 'current_gate': 'allow',
            'card_id': 'card-test', 'card_count': 1, 'receipt_count': 1, 'reference_only': True},
        'assistant_creation_metadata': {'verified-test': True}}


def test_record_source_collects_signed_modal_then_vault_then_card_without_regeneration():
    timer, calls = Clock(), []
    def backend(remaining):
        assert remaining > 0
        calls.append('backend')
        return completed()
    def modal(_remaining):
        calls.append('modal')
        return Reply(202, {}) if timer.now < 5 else Reply(200, completed()['gateway'])
    def read_native(_remaining):
        calls.append('native')
        value = native()
        if timer.now < 10: value.update(receipt={}, sealed_result=None)
        elif timer.now < 15: value['assistant_creation_metadata'] = None
        return value
    result = controller_runner.record_source(binding=B, recording=completed()['gateway'],
        expires_at_ms=600000, budget=timer.budget(), read_backend=backend,
        collect_network=lambda *_a: calls.append('network'), collect_modal=lambda *_a: calls.append('observe-modal'),
        read_modal=modal, read_native=read_native)
    assert timer.now == 15 and calls.count('network') == calls.count('observe-modal') == 1
    assert calls.index('network') < calls.index('observe-modal') < calls.index('modal') < calls.index('native')
    assert result['receipt']['vault_id'] == 'vault-test' and result['assistant_creation_metadata']
    assert result['content_free'] is True and 'answer' not in result


@pytest.mark.parametrize('stage', ['modal_execution', 'vault', 'card'])
def test_post_completion_timeout_names_the_missing_evidence_stage(stage):
    timer = Clock()
    value = native()
    if stage == 'vault': value['receipt'] = {}
    if stage == 'card': value['assistant_creation_metadata'] = None
    with pytest.raises(CompletionRefused, match='not_yet_complete') as exc:
        controller_runner.record_source(binding=B, recording=completed()['gateway'],
            expires_at_ms=600000, budget=timer.budget(), read_backend=lambda _: completed(),
            collect_network=lambda *_a: None, collect_modal=lambda *_a: None,
            read_modal=lambda _: Reply(202, {}) if stage == 'modal_execution' else Reply(200, completed()['gateway']),
            read_native=lambda _: value)
    assert exc.value.stage == stage and timer.now == 120


def test_capability_read_is_automatic_first_step_in_the_same_transport_session(monkeypatch):
    calls = []
    monkeypatch.setattr(transport.ServiceAuthSettings, 'from_keyring_file', lambda **_k: SimpleNamespace(signing_key=lambda **_kw: object()))
    monkeypatch.setattr(transport, 'sign_http_request', lambda *_a, **_kw: {})
    async def verify(*_a, **_kw): return SimpleNamespace(owner_user_id='owner-a', channel_id='channel-a')
    monkeypatch.setattr(transport, 'verify_http_request', verify)
    live = Live({'evidence': {'origin': 'https://audit.invalid', 'keyring_file': '/request', 'response_keyring_file': '/response',
        'purpose': 'evidence', 'owner_pseudonym': 'owner-a', 'channel_id': 'channel-a'}, 'admin': {'origin': 'https://native.invalid'}})
    class Wire(Opener):
        def open(self, request, **kwargs):
            calls.append(request.full_url)
            return super().open(request, **kwargs)
    live.opener = Wire(Response(json.dumps(CAP).encode()))
    live.clients['admin'] = SimpleNamespace(request_reply=lambda *_a, **_kw: calls.append('mutation') or Reply(201, {}))
    spec = {'target': 'admin', 'method': 'POST', 'path': '/api/resource/File'}
    assert live.send(spec, CONTEXT).status == 201
    assert calls == ['https://audit.invalid/v2/bridge/evidence/capabilities', 'mutation']
    live.send(spec, CONTEXT)
    assert len(live.opener.calls) == 1
    with pytest.raises(Refused): live.send(spec, {**CONTEXT, 'run_id': 'f' * 32})


def test_writer_relay_uses_stdin_and_surfaces_closed_failure(monkeypatch):
    observed = []
    def run(argv, **kwargs):
        observed.append((argv, kwargs))
        return 1, json.dumps(failure_envelope(AssertionError('completion_required'))).encode()
    monkeypatch.setattr(readback_relay, 'bounded_process', run)
    with pytest.raises(controller_runner.ControllerFailure, match='AssertionError:completion_required'):
        readback_relay.snapshot(['docker', 'exec', '-i', 'fixed-dispatcher', 'python'], mode='binding', value=B, timeout=5)
    argv, kwargs = observed[0]
    assert B['owner_pseudonym'] not in str(argv) and json.loads(kwargs['input_bytes'])['value'] == B
    assert kwargs['timeout'] == 5


def test_untrusted_failure_envelope_cannot_inject_remote_text(monkeypatch):
    frame = failure_envelope(AssertionError())
    frame['message'] = 'private prompt TEST_SECRET'
    monkeypatch.setattr(controller_runner, 'bounded_process', lambda *_a, **_k: (1, json.dumps(frame).encode()))
    with pytest.raises(CompletionRefused, match='^controller_refused$'):
        controller_runner.launch(['fixed-relay'])


def test_sql_reader_ends_transaction_between_polls_and_observes_new_terminal_commit():
    world, timer = World(), Clock()
    try:
        claim = world.accept()
        binding = claim.envelope.binding.model_dump(mode='json')
        reader = EvidenceReader(world.sessions)
        principal = world.principal()
        calls = []
        def read():
            value = reader.job(principal, job_id=binding['job_id'])
            calls.append(value['state'])
            return value
        def sleep(seconds):
            assert world.engine.pool.checkedout() == 0
            with world.sessions.begin() as session:
                row = session.scalar(select(RagChatJob).where(RagChatJob.record_kind == 'job'))
                row.state = 'failed'
            timer.sleep(seconds)
        budget = WaitBudget(clock=timer.clock, sleep=sleep)
        with pytest.raises(CompletionRefused, match='terminal_failure_failed'):
            wait_job(read, binding=binding, budget=budget)
        assert calls == ['processing', 'failed']
    finally:
        world.client.close()
        world.engine.dispose()


def test_readback_cli_waits_by_default_and_snapshot_remains_available(tmp_path, monkeypatch, capsys):
    timer, calls = Clock(), []
    binding_file = tmp_path / 'binding.json'
    binding_file.write_text(json.dumps(B))
    binding_file.chmod(0o600)
    sessions = SimpleNamespace(kw={'bind': SimpleNamespace(dispose=lambda: calls.append('disposed'))})
    monkeypatch.setattr(readback, 'create_session_factory', lambda: sessions)
    def job(*_args, **_kwargs):
        return completed() if timer.now else {'binding': B, 'state': 'generating'}
    monkeypatch.setattr(readback, 'EvidenceReader', lambda _: SimpleNamespace(job=job))
    monkeypatch.setattr(readback, 'WaitBudget', lambda **_kw: timer.budget())
    monkeypatch.setattr(sys, 'argv', ['readback', '--binding-file', str(binding_file), '--deadline-ms', '600000'])
    readback.main()
    assert json.loads(capsys.readouterr().out)['gateway']['execution_id'] == 'exec-test'
    assert timer.now == 0.25 and calls == ['disposed']
    timer.now = 0
    monkeypatch.setattr(sys, 'argv', ['readback', '--binding-file', str(binding_file), '--snapshot'])
    readback.main()
    assert json.loads(capsys.readouterr().out)['state'] == 'generating' and timer.now == 0


def test_complete_recording_adapter_wires_signed_read_before_native_metadata(tmp_path, monkeypatch):
    setup = Setup(tmp_path)
    setup.approve('modal_execution')
    calls = []
    class Signed:
        def __init__(self, targets, **_kwargs): assert 'evidence' in targets
        def start_session(self, context):
            calls.append('capability')
            assert context['run_id'] == setup.run.run_id
        def send(self, spec, context):
            calls.append('signed-modal')
            assert spec['params'] == {'run_id': setup.run.run_id, 'request_id': 'request-test'}
            return Reply(200, completed()['gateway'])
    class Native:
        def __init__(self, *_a): pass
        def request_reply(self, *_a, **kwargs):
            assert 0 < kwargs['timeout'] <= 20
            calls.append('native')
            return Reply(200, {'message': native()})
    monkeypatch.setattr(adapters, 'Live', Signed)
    monkeypatch.setattr(adapters, 'NativeClient', Native)
    monkeypatch.setattr(adapters, 'load_token', lambda *_a: 'synthetic-test-token')
    def launch(argv, **kwargs):
        assert kwargs['timeout'] > 0
        if argv[0] == 'fixed-readback': return completed()
        path = argv[-1]
        with open(path) as stream:
            assert json.load(stream)['gateway'] == completed()['gateway']
        calls.append(argv[0])
    monkeypatch.setattr(adapters, 'launch', launch)
    config = {'binding': B, 'run_id': setup.run.run_id, 'audit_directory': str(setup.dirs['journal']),
        'public_key_file': setup.public_file, 'backend_command': ['fixed-readback', '--snapshot'],
        'state_directory': str(setup.dirs['state']), 'network_command': ['network'], 'modal_command': ['observe-modal'],
        'native': {'origin': 'https://native.invalid', 'token_file': 'unused'}, 'evidence_target': {},
        'modal': {'approved_url': 'https://university.modal.run', 'deployment': {'deployment_id': 'deployment-test'}}}
    adapter = adapters.DeploymentAdapters(setup.run, config, str(tmp_path / 'approval-modal_execution.json'))
    result = adapter.complete_recording(completed()['gateway'])
    assert calls == ['capability', 'network', 'observe-modal', 'signed-modal', 'native', 'native']
    assert result['assistant_creation_metadata'] == native()['assistant_creation_metadata']
    assert not list(setup.dirs['state'].glob('.completion-*'))


def test_bounded_relay_process_receives_private_stdin_bytes():
    value = json.dumps(B).encode()
    status, output = bounded_process([sys.executable, '-c',
        'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())'], input_bytes=value)
    assert status == 0 and output == value


@pytest.mark.parametrize('message,expected', [('completion_required', 'completion_required'),
    ('TEST_SECRET private prompt', 'diagnostic_redacted')])
def test_actual_remote_reader_code_emits_only_safe_failure_metadata(message, expected, monkeypatch, capsys):
    disposed = []
    sessions = SimpleNamespace(kw={'bind': SimpleNamespace(dispose=lambda: disposed.append(True))})
    monkeypatch.setattr(readback, 'create_session_factory', lambda: sessions)
    def job(*_args, **_kwargs): raise AssertionError(message)
    monkeypatch.setattr(evidence, 'EvidenceReader', lambda _: SimpleNamespace(job=job))
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps({'mode': 'binding', 'value': B})))
    with pytest.raises(SystemExit) as exc:
        exec(readback_relay.REMOTE, {})
    assert exc.value.code == 1 and disposed == [True]
    output = capsys.readouterr()
    frame = json.loads(output.out)
    assert frame['exception_type'] == 'AssertionError' and frame['message'] == expected
    assert not output.err and 'TEST_SECRET' not in output.out
