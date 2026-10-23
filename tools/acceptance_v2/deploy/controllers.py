"""Fixed operator controllers bound to independently signed actions.

Configuration is local/private. No remote URL can choose a command, function or
service. Commands are argv arrays, never shell source; stdout stays in memory.
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from urllib.parse import quote

from contracts.assistant_v2.models import TupleFilter
from scr.gpu_modal.gateway.acceptance import (
    AdapterRefused,
    GatewayAcceptance,
    action_name,
    exclusive_json,
    now_ms,
    private_bytes,
    private_directory,
    require,
    verify_action,
)
from tools.acceptance_v2.deploy.completion import failure_envelope
from tools.acceptance_v2.deploy.install import InstallController
from tools.acceptance_v2.deploy.kwargs_contract import FORMATS, PYTHON_LITERAL, KwargsRefused, TransportFailure, encode, rpc_failure, validate


class Approval:
    def __init__(self, path, public_key_file, *, operation, run_id, binding):
        self.item = json.loads(private_bytes(path))
        self.key = base64.b64decode(private_bytes(public_key_file), validate=True)
        self.operation, self.run_id, self.binding = operation, run_id, binding
        self.check()

    def check(self):
        action = verify_action(self.item, self.key, operation=self.operation, binding=self.binding)
        require(action['run_id'] == self.run_id)
        return action

    def claim(self, directory):
        action = self.check()
        exclusive_json(private_directory(directory) / (action['action_id'] + '.claimed'), {'action_id': action['action_id'], 'expires_at_ms': action['expires_at_ms'], 'at_ms': now_ms()})
        return action


def guarded_main(main):
    """Never let operator/provider/native diagnostics reach a service journal."""
    def terminate(_signal, _frame):
        raise RuntimeError('acceptance_adapter_stopped')
    signal.signal(signal.SIGTERM, terminate)
    try:
        result = main()
        return 0 if result is None else result
    except Exception as exc:  # noqa: BLE001 -- closed metadata at the operator CLI boundary
        print(json.dumps(failure_envelope(exc)), file=sys.stderr)
        return 1


def bounded_process(argv, *, timeout=45, include_stderr=False, maximum=4 * 1024 * 1024, input_bytes=None):
    require(isinstance(argv, list) and bool(argv) and all(isinstance(s, str) and s and '\0' not in s for s in argv))
    try:
        # A private anonymous file avoids blocking writes to a child stdin pipe.
        with tempfile.TemporaryFile() as incoming:
            if input_bytes is not None:
                require(isinstance(input_bytes, bytes) and len(input_bytes) <= maximum)
                incoming.write(input_bytes)
                incoming.seek(0)
            process = subprocess.Popen(argv, stdin=incoming if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        raise TransportFailure('rpc_unavailable', side_effects='none') from None
    deadline = time.monotonic() + timeout
    output = bytearray()
    total = 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stderr, selectors.EVENT_READ)
            while selector.get_map():
                require(time.monotonic() < deadline)
                for key, _ in selector.select(timeout=min(0.1, max(0, deadline - time.monotonic()))):
                    data = os.read(key.fileobj.fileno(), 65536)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    total += len(data)
                    require(total <= maximum)
                    if include_stderr or key.fileobj is process.stdout:
                        output.extend(data)
        status = process.wait(timeout=max(0.01, deadline - time.monotonic()))
        return status, bytes(output)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdout.close()
        process.stderr.close()


def command(argv, *, timeout=45):
    status, output = bounded_process(argv, timeout=timeout)
    if status == 2 and len(argv) == 3 and argv[0].endswith('/supervisorctl') and argv[1] == 'start':
        # Verify supervisor's already-started case against the exact program.
        result, current = bounded_process([argv[0], 'status', argv[2]], timeout=timeout)
        require(result == 0 and b' RUNNING ' in current)
        return b''
    require(status == 0)
    return output


def bench_kwargs(value, *, depth=0):
    """Compatibility helper for the direct Frappe Python-literal transport."""
    try:
        validate(value, depth=depth)
        return encode(value, contract=PYTHON_LITERAL)
    except KwargsRefused:
        require(False)


def bench_command(argv, *, timeout=45):
    try:
        status, output = bounded_process(argv, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired, AdapterRefused):
        raise TransportFailure('rpc_failed') from None
    if status:
        try:
            rpc_failure(json.loads(output))
        except (ValueError, UnicodeError):
            pass
        # A nonzero exit alone does not prove that the native method never ran.
        raise TransportFailure('rpc_failed')
    return output


class Bench:
    """Run on the native authority host via bench/Press's approved exec prefix."""
    METHODS = {'bind_resource', 'purge_vaults', 'redeliver', 'release_fault', 'release_recording'}

    def __init__(self, prefix, *, kwargs_format, invoke=bench_command):
        require(kwargs_format in FORMATS)
        self.prefix, self.invoke, self.kwargs_format = prefix, invoke, kwargs_format

    def call(self, method, *, timeout=None, **kwargs):
        require(method in self.METHODS)
        try:
            payload = encode(kwargs, contract=self.kwargs_format)
        except KwargsRefused:
            require(False)
        argv = [*self.prefix, 'execute', 'raven_chat_bridge.commissioning.' + method,
            '--kwargs', payload]
        raw = self.invoke(argv, timeout=timeout) if timeout is not None else self.invoke(argv)
        # bench execute prints the return value as JSON. No eval/last-line
        # guessing: extra stdout is a commissioning failure.
        try:
            return rpc_failure(json.loads(raw)) if raw.strip() else None
        except (ValueError, UnicodeError):
            raise TransportFailure('rpc_response_invalid') from None


class FaultController:
    def __init__(self, gateway_configuration, approval, native_read):
        self.gateway = GatewayAcceptance(gateway_configuration)
        self.approval = approval
        self.native_read = native_read
        self.action = approval.check()
        require(self.action['operation'] == 'failure' and self.action['parameters'] == {})

    def arm(self, binding):
        require(binding == self.approval.binding)
        self.approval.check()
        require(not (self.gateway.state / (self.action['action_id'] + '.used')).exists())
        exclusive_json(self.gateway.actions / action_name('failure', binding), self.approval.item)
        self.gateway.journal.append({'event': 'fault-armed', 'at_ms': now_ms(), 'binding': binding,
            'run_id': self.action['run_id'], 'action_id': self.action['action_id']})

    def restore(self, binding):
        require(binding == self.approval.binding)
        fd = os.open(self.gateway.state / 'lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            path = self.gateway.actions / action_name('failure', binding)
            if path.exists():
                require(json.loads(private_bytes(path)) == self.approval.item)
                path.unlink()
            # Disarmed actions cannot be reinstalled/replayed, even if they
            # never reached transport before a timeout or controller failure.
            try:
                exclusive_json(self.gateway.state / (self.action['action_id'] + '.used'),
                    {'action_id': self.action['action_id'], 'expires_at_ms': self.action['expires_at_ms'], 'at_ms': now_ms()})
            except FileExistsError:
                pass
            self.gateway.journal.append({'event': 'fault-restored', 'at_ms': now_ms(), 'binding': binding,
                'run_id': self.action['run_id'], 'action_id': self.action['action_id']})
        finally:
            os.close(fd)

    def inspect_fault(self, binding):
        require(binding == self.approval.binding)
        records = [r for r in self.gateway.journal.read() if r.get('binding') == binding and r.get('run_id') == self.action['run_id']]
        restored = any(r['event'] == 'fault-restored' and r.get('action_id') == self.action['action_id'] for r in records)
        failures = [r for r in records if r['event'] == 'transport-failed' and r.get('fault_injected') and r.get('action_id') == self.action['action_id']]
        require(restored and not (self.gateway.actions / action_name('failure', binding)).exists())
        native = self.native_read('/api/method/raven_chat_bridge.commissioning.acceptance_chain',
            {'source_id': binding['source_id'], 'source_revision': binding['source_revision']})['message']
        require(native['binding'] == binding)
        events = native['status_evidence']['events']
        require(bool(events) and all(not e['payload']['answer_id'] and not e['payload']['card_id'] for e in events))
        return {'binding': binding, 'restored': True, 'kind': 'modal-unreachable', 'scope': 'canary-job',
            'authorised': True, 'card_plaintext': False, 'transport_failures': len(failures)}


class ProcessController:
    def __init__(self, *, approval, bench, read, restart_command, ensure_command, journal, state_directory, invoke=command, timeout=45):
        self.approval, self.bench, self.read = approval, bench, read
        self.restart_command, self.ensure_command = restart_command, ensure_command
        self.journal, self.state, self.invoke, self.timeout = journal, state_directory, invoke, timeout
        require(approval.operation == 'lifecycle')
        # Exact supervisor program from Press inspection, or an isolated canary
        # systemd unit. Wildcard/group restarts and global services are refused.
        for argv, verb in ((restart_command, 'restart'), (ensure_command, 'start')):
            require(len(argv) == 3 and argv[1] == verb and re.fullmatch(r'[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)?', argv[2]) is not None)
            require((argv[0].endswith('/supervisorctl') and 'ai_chat' in argv[2])
                or (argv[0].endswith('/systemctl') and argv[2].startswith('acceptance-canary-') and argv[2].endswith('.service')))
        require(restart_command[0] == ensure_command[0] and restart_command[2] == ensure_command[2])

    def snapshot(self, binding):
        require(binding == self.approval.binding)
        data = self.read('/api/method/raven_chat_bridge.commissioning.acceptance_chain',
            {'kind': 'process', 'run_id': self.approval.run_id, 'source_id': binding['source_id'],
             'source_revision': binding['source_revision']})['message']
        require(data['binding'] == binding)
        return data

    def restart(self, binding):
        require(binding == self.approval.binding)
        action = self.approval.claim(self.state)
        before = self.snapshot(binding)
        self.journal.append({'event': 'restart-start', 'at_ms': now_ms(), 'binding': binding, 'action_id': action['action_id']})
        try:
            self.approval.check()
            self.bench.call('redeliver', run_id=self.approval.run_id, source_id=binding['source_id'], source_revision=binding['source_revision'])
            self.approval.check()
            self.invoke(self.restart_command)
            deadline = time.monotonic() + self.timeout
            while True:
                self.approval.check()
                after = self.snapshot(binding)
                if after['instance'] != before['instance']:
                    break
                require(time.monotonic() < deadline)
                time.sleep(0.25)
            require(after['sequence'] >= before['sequence'] and after['cursor'] >= before['cursor'])
        finally:
            self.invoke(self.ensure_command)
            self.journal.append({'event': 'restart-restored', 'at_ms': now_ms(), 'binding': binding, 'action_id': action['action_id']})

    def reconnect(self, binding):
        return self.snapshot(binding)['durable_snapshot']


class PurgeController:
    def __init__(self, *, approval, bench, native, writer, journal, state_directory):
        require(approval.operation == 'purge')
        self.approval, self.bench, self.native, self.writer = approval, bench, native, writer
        self.journal, self.state = journal, state_directory

    def collect(self, operator, scope):
        scope = TupleFilter.model_validate(scope)
        action = self.approval.check()
        require(len(scope.any_of) == 1 and action['parameters'] == {'resource': scope.any_of[0].model_dump(mode='json')})
        current = self.native('/api/method/raven_chat_bridge.commissioning.acceptance_chain',
            {'kind': 'purge', 'run_id': self.approval.run_id})['message']
        require(current['resource'] == action['parameters']['resource'] and current['run_id'] == self.approval.run_id)
        # Never call a writer mutation or infer deletion from SQL alone.
        proof = self.writer.evidence(scope=scope)
        require(proof['readback_verified'] is True and proof['vector_count'] == 0 and bool(proof['resources']))
        require(all(r['state'] == 'purged' and r['writer_fenced'] and r['producers_drained']
            and r['text_count'] == r['encrypted_chunk_count'] == 0 for r in proof['resources']))
        self.approval.claim(self.state)
        try:
            self.bench.call('purge_vaults', run_id=self.approval.run_id)
            native = self.native('/api/method/raven_chat_bridge.commissioning.acceptance_chain',
                {'kind': 'purge', 'run_id': self.approval.run_id})['message']
            require(native['vault_count'] == 0 and native['resource'] == action['parameters']['resource'])
            return operator.purge(scope=scope, writer=self.writer, native=native)
        finally:
            self.journal.append({'event': 'purge-finished', 'at_ms': now_ms(), 'action_id': action['action_id']})


@contextmanager
def fresh_file(*, approval, native, bench, pdf, lesson, resource, journal, state_directory, timeout=300):
    """Normal operator REST creation; reconcile ambiguous writes, never retry.

    The harness may own creation instead: call bind_resource after its File
    create/catalog step. This context is for independent commissioning drills.
    """
    import hashlib  # noqa: PLC0415 -- standard library only
    action = approval.check()
    require(approval.operation == 'install' and action['parameters'] == {'pdf_sha256': hashlib.sha256(pdf).hexdigest(), 'lesson': lesson})
    approval.claim(state_directory)
    name = 'acceptance-' + approval.run_id + '.pdf'
    preexisting = native.request('GET', '/api/resource/File', params={'filters': json.dumps({'file_name': name,
        'attached_to_doctype': 'Course Lesson', 'attached_to_name': lesson}), 'fields': '["name"]'})['data']
    require(preexisting == [])
    created = None
    try:
        reply = native.request('POST', '/api/resource/File', data={'file_name': name, 'content': base64.b64encode(pdf).decode(),
            'decode': 1, 'is_private': 1, 'attached_to_doctype': 'Course Lesson', 'attached_to_name': lesson, 'attached_to_field': 'body'})
        created = reply['data']['name']
        approval.check()
        # resource is a fixed catalog reader, not a caller-selected native RPC.
        selected = resource(created, action['parameters']['pdf_sha256'])
        approval.check()
        InstallController(approval=approval, bench=bench, journal=journal, state_directory=state_directory,
            timeout=timeout).install({'file_id': created, 'pdf_sha256': action['parameters']['pdf_sha256'],
                'lesson': lesson, 'resource': selected})
        yield selected
    finally:
        # If POST timed out, find exactly the run-named attachment before any
        # retry. A duplicate/foreign match is deliberately a hard failure.
        if created is None:
            found = native.request('GET', '/api/resource/File', params={'filters': json.dumps({'file_name': name,
                'attached_to_doctype': 'Course Lesson', 'attached_to_name': lesson}), 'fields': '["name"]'})['data']
            require(len(found) <= 1)
            created = found[0]['name'] if found else None
        if created is not None:
            native.request('DELETE', '/api/resource/File/' + quote(created, safe=''))
        journal.append({'event': 'file-cleanup', 'at_ms': now_ms(), 'action_id': action['action_id']})
