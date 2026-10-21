"""Opt-in operator signed, exact-job transport faults and metadata observations.

No HTTP control routes. Only the operator can write approvals; the gateway has
only the verification key. Expiry and a persistent consumed-action ledger make
faults one-shot across processes/restarts. Never record bodies, headers or URLs.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from contracts.assistant_v2.models import Binding
from contracts.assistant_v2.rules import canonical_json

DOMAIN = b'acceptance-deployment-action-v1\0'
OPERATIONS = {'failure', 'modal_execution', 'lifecycle', 'hygiene', 'purge', 'install'}


class AdapterRefused(RuntimeError):
    def __init__(self):
        super().__init__('acceptance_adapter_refused')


def require(condition):
    if not condition:
        raise AdapterRefused()


def now_ms():
    return time.time_ns() // 1_000_000


def private_bytes(path, maximum=1_048_576):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_mode & 0o077 == 0 and info.st_size <= maximum)
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            return stream.read(maximum + 1)
    finally:
        os.close(fd)


def private_directory(path):
    path = Path(path)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_mode & 0o077 == 0)
    return path


def exclusive_json(path, value):
    # Publish only complete records. Readers must never race a partially
    # written approval/journal entry. Hard-link preserves exclusive creation.
    path = Path(path)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(canonical_json(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path, follow_symlinks=False)
    finally:
        os.unlink(temporary)


def action_name(operation, binding):
    return operation + '-' + hashlib.sha256(canonical_json(binding)).hexdigest() + '.json'


def verify_action(item, public_key, *, operation, binding=None, clock=now_ms):
    try:
        require(set(item) == {'action', 'signature'})
        value = item['action']
        require(set(value) == {'schema', 'run_id', 'operation', 'action_id', 'starts_at_ms', 'expires_at_ms', 'binding', 'parameters'})
        Ed25519PublicKey.from_public_bytes(public_key).verify(base64.b64decode(item['signature'], validate=True), DOMAIN + canonical_json(value))
        require(value['schema'] == 'acceptance-deployment-action-v1' and value['operation'] == operation and operation in OPERATIONS)
        require(re.fullmatch('[0-9a-f]{32}', value['run_id']) and re.fullmatch('[0-9a-f]{32}', value['action_id']))
        require(type(value['starts_at_ms']) is int and type(value['expires_at_ms']) is int
            and value['starts_at_ms'] <= clock() < value['expires_at_ms'] <= value['starts_at_ms'] + 4 * 3600000)
        actual = Binding.model_validate(value['binding']).model_dump(mode='json')
        require(binding is None or actual == binding)
        require(isinstance(value['parameters'], dict))
        return value
    except (InvalidSignature, ValueError, TypeError, KeyError):
        raise AdapterRefused() from None


class Journal:
    def __init__(self, directory):
        self.root = private_directory(directory)

    def append(self, event):
        # Individual immutable files avoid torn append records and rotation loss.
        exclusive_json(self.root / (secrets.token_hex(16) + '.json'), event)

    def read(self):
        paths = list(self.root.glob('*.json'))
        require(len(paths) <= 10000)
        return [json.loads(private_bytes(path, 16384)) for path in paths]


class GatewayAcceptance:
    def __init__(self, configuration):
        config = json.loads(private_bytes(configuration))
        require(set(config) == {'public_key_file', 'actions_directory', 'state_directory', 'journal_directory'})
        self.key = base64.b64decode(private_bytes(config['public_key_file']), validate=True)
        require(len(self.key) == 32)
        self.actions = private_directory(config['actions_directory'])
        self.state = private_directory(config['state_directory'])
        self.journal = Journal(config['journal_directory'])

    def action(self, operation, binding):
        try:
            item = json.loads(private_bytes(self.actions / action_name(operation, binding)))
        except FileNotFoundError:
            return None
        value = verify_action(item, self.key, operation=operation, binding=binding)
        require(value['parameters'] == {})
        return value

    def consume_fault(self, binding):
        try:
            if self.action('failure', binding) is None:
                return None
        except (AdapterRefused, OSError, ValueError, TypeError, KeyError):
            return None
        # File lock serializes restore vs consume and concurrent gateway workers.
        fd = os.open(self.state / 'lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                action = self.action('failure', binding)
            except (AdapterRefused, OSError, ValueError, TypeError, KeyError):
                # An expired/tampered approval cannot cause any fault. It also
                # cannot grant a different operation or suppress normal traffic.
                return None
            if action is None:
                return None
            try:
                exclusive_json(self.state / (action['action_id'] + '.used'), {'action_id': action['action_id'], 'expires_at_ms': action['expires_at_ms'], 'at_ms': now_ms()})
            except FileExistsError:
                return None
            self.journal.append({'event': 'fault-consumed', 'at_ms': now_ms(), 'binding': binding,
                'run_id': action['run_id'], 'action_id': action['action_id']})
            return action
        finally:
            os.close(fd)

    async def send(self, client, built, *, envelope, http_request_id, stream=False):
        binding = envelope.manifest.binding.model_dump(mode='json')
        fault = self.consume_fault(binding)
        try:
            recording = self.action('modal_execution', binding)
        except (AdapterRefused, OSError, ValueError, TypeError, KeyError):
            recording = None
        action = fault or recording
        if action is None:
            return await client.send(built, stream=stream)
        endpoint = urlsplit(str(built.url))
        base = {'run_id': action['run_id'], 'binding': binding, 'request_id': envelope.request_id,
            'http_request_id': http_request_id, 'action_id': action['action_id'], 'destination': endpoint.hostname, 'port': endpoint.port or 443,
            'started_at_ms': now_ms()}
        self.journal.append({**base, 'event': 'transport-start'})
        try:
            if fault:
                # Deliberately enter an unreachable transport, after permit
                # consumption, rather than a dispatch/admission refusal. No
                # global circuit, DNS, firewall or upstream service is changed.
                async with httpx.AsyncClient(transport=UnreachableTransport(), trust_env=False) as isolated:
                    response = await isolated.send(built, stream=stream)
            else:
                response = await client.send(built, stream=stream)
        except httpx.HTTPError:
            self.journal.append({**base, 'event': 'transport-failed', 'completed_at_ms': now_ms(),
                'fault_injected': bool(fault), 'socket_attempted': not bool(fault)})
            raise
        execution_id = response.headers.get('x-university-execution-id') or response.headers.get('x-modal-call-id')
        # Upstream headers are untrusted. Keep only the platform receipt's
        # closed identifier form; arbitrary header content is never journaled.
        if not isinstance(execution_id, str) or re.fullmatch(r'(?:exec-[0-9a-f]{32}|fc-[A-Za-z0-9_-]{1,128})', execution_id) is None:
            execution_id = None
        self.journal.append({**base, 'event': 'transport-completed', 'completed_at_ms': now_ms(),
            'execution_id': execution_id,
            'status': response.status_code, 'fault_injected': False, 'socket_attempted': True})
        return response


class CanaryUnreachable(httpx.ConnectError):
    """Exact signed synthetic connection failure, isolated from pool health."""


class UnreachableTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        raise CanaryUnreachable('operator_canary_unreachable', request=request)
