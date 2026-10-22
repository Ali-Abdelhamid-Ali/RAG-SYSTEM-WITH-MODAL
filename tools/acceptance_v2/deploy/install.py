"""Bounded, resumable native install; metadata only, no catalog provisioning.

Only an explicit native catalog_not_ready response is safe to retry. Unknown
command failures remain terminal; native bind_resource itself is idempotent.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
import time

from contracts.assistant_v2.models import AcademicTuple
from contracts.assistant_v2.rules import canonical_json
from scr.gpu_modal.gateway.acceptance import AdapterRefused, now_ms, private_bytes, private_directory, require

REASONS = frozenset({'catalog_not_ready', 'install_refused', 'install_outcome_unknown', 'install_approval_expired'})


class InstallRefused(AdapterRefused):
    def __init__(self, reason):
        require(reason in REASONS)
        self.reason = reason
        RuntimeError.__init__(self, reason)


def index_reply(task, evidence=None):
    """Operator hook projection, BEFORE evidence polling/publishing.

    Pass only this run/source's durable task, under the existing signed hook
    transport. A terminal install can never become empty pending or success.
    Exception names/remote messages are deliberately never returned.
    """
    state = task.get('state', '')
    require(isinstance(state, str))
    if state == 'refused' or state.startswith('refused-'):
        if task.get('retryable') is not True or now_ms() >= task.get('deadline_ms', 0):
            reason = task.get('reason', state.removeprefix('refused-'))
            # 200 carries signed negative evidence, never an index-ready claim.
            # Existing Live transport verifies successful HTTP responses before
            # parsing; HTTP error bodies deliberately cannot carry evidence.
            return 200, {'state': 'refused-' + (reason if reason in REASONS else 'install_refused')}
    if evidence is not None and state == 'finished':
        require(evidence.get('state') == 'index-ready' and evidence.get('readback_verified') is True)
        return 200, evidence
    return 202, {'state': 'pending'}


class InstallController:
    def __init__(self, *, approval, bench, journal, state_directory, timeout=120, interval=1,
                 clock=time.monotonic, sleep=time.sleep, wall=now_ms):
        require(approval.operation == 'install')
        require(type(timeout) in (int, float) and 0 < timeout <= 900)
        require(type(interval) in (int, float) and 0 < interval <= 5)
        self.approval, self.bench, self.journal = approval, bench, journal
        self.root = private_directory(state_directory)
        self.timeout, self.interval, self.clock, self.sleep, self.wall = timeout, interval, clock, sleep, wall

    def _save(self, path, value):
        # Atomic replace preserves the first deadline across controller restarts.
        value['at_ms'] = self.wall()  # Existing local 30-day metadata sweep.
        fd, temporary = tempfile.mkstemp(prefix='.install-', dir=self.root)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(canonical_json(value))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def install(self, data):
        action = self.approval.check()
        require(action['parameters'] == {'pdf_sha256': data['pdf_sha256'], 'lesson': data['lesson']})
        resource = AcademicTuple.model_validate(data['resource']).model_dump(mode='json')
        require(resource['site'] == self.approval.binding['site'])
        source = {'run_id': self.approval.run_id, 'file_id': data['file_id'],
            'pdf_sha256': data['pdf_sha256'], 'resource': resource}
        identity = hashlib.sha256(canonical_json(source)).hexdigest()
        path = self.root / ('install-' + identity + '.json')
        fd = os.open(self.root / ('install-' + identity + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            # A second controller observes durable state, never starts another
            # concurrent native mutation. Do not wait beyond the caller budget.
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {'state': 'pending', 'reason': 'catalog_not_ready', 'task_ref': identity}
            try:
                task = json.loads(private_bytes(path))
                require(task['source'] == source)
            except FileNotFoundError:
                task = {'source': source, 'state': 'waiting', 'deadline_ms': min(
                    self.wall() + int(self.timeout * 1000), action['expires_at_ms']), 'attempts': 0}
                self._save(path, task)
            if task['state'] == 'finished':
                return task['result']
            if task['state'] == 'binding':
                # A crash during a command has an ambiguous outcome. Require
                # independent reconciliation instead of silently replaying it.
                task.update(state='refused', reason='install_outcome_unknown', retryable=False)
                self._save(path, task)
            if task['state'] == 'refused' and not (task.get('reason') == 'catalog_not_ready'
                                                    and task.get('retryable') is True):
                raise InstallRefused(task['reason'])
            deadline = self.clock() + min(self.timeout, max(0, (task['deadline_ms'] - self.wall()) / 1000))
            while True:
                if self.clock() >= deadline or self.wall() >= task['deadline_ms']:
                    self._refuse(path, task, 'catalog_not_ready')
                try:
                    self.approval.check()
                except AdapterRefused:
                    self._refuse(path, task, 'install_approval_expired')
                task.update(state='binding', attempts=task['attempts'] + 1, retryable=False)
                self._save(path, task)
                try:
                    result = self.bench.call('bind_resource', timeout=min(45, max(0.001, deadline - self.clock())), **source)
                    self.approval.check()
                    require(self.clock() < deadline and self.wall() < task['deadline_ms'])
                    require(isinstance(result, dict) and result.get('run_id') == source['run_id']
                        and result.get('resource') == resource and result.get('pdf_sha256') == source['pdf_sha256'])
                    if result.get('state') == 'refused':
                        require(result.get('reason') == 'catalog_not_ready' and result.get('retryable') is True
                            and result.get('catalog_state') == 'missing' and result.get('file_id') == source['file_id'])
                    else:
                        require(result.get('state') is None and result.get('catalog_state') in {'pending', 'accepted', 'complete'})
                        task.update(state='finished', result=result, catalog_state=result['catalog_state'], reason=None, retryable=False)
                        self._save(path, task)
                        self._observe(task)
                        return result
                except Exception:  # noqa: BLE001 -- never persist remote/native exception text
                    self._refuse(path, task, 'install_refused')
                task.update(state='refused', reason='catalog_not_ready', retryable=True, catalog_state='missing')
                self._save(path, task)
                self._observe(task)
                self.sleep(min(self.interval, max(0, deadline - self.clock())))
        finally:
            os.close(fd)

    def _observe(self, task):
        self.journal.append({'event': 'install-state', 'run_id': self.approval.run_id,
            'at_ms': self.wall(), **{key: task[key] for key in ('state', 'attempts')},
            'catalog_state': task.get('catalog_state'), 'reason': task.get('reason'),
            'retryable': task.get('retryable', False)})

    def _refuse(self, path, task, reason):
        task.update(state='refused', reason=reason, retryable=False)
        self._save(path, task)
        self._observe(task)
        raise InstallRefused(reason) from None
