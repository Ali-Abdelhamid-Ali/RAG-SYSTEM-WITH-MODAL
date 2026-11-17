"""Durable private trace attempts on the existing subject-barrier volume."""
from hashlib import sha256
import json
import os
import re
from uuid import UUID, uuid4

_HEX = re.compile(r'^[0-9a-f]{64}$')
_DIR = '.retirement-trace-attempts'


def _scope(site, owner, epoch):
    if any(not isinstance(value, str) or not value for value in (site, owner)):
        raise ValueError('trace subject unavailable')
    if not isinstance(epoch, str) or not _HEX.fullmatch(epoch):
        raise ValueError('trace epoch unavailable')
    return sha256(json.dumps(['trace-attempt-v1', site, owner, epoch], separators=(',', ':')).encode()).hexdigest()


class TraceAttemptLedger:
    """One fsynced record per attempt; accepted records remain for cleanup."""
    def __init__(self, root):
        self.root = root

    def _directory(self):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root = os.open(self.root, flags)
        try:
            try:
                os.mkdir(_DIR, 0o700, dir_fd=root)
                os.fsync(root)
            except FileExistsError:
                pass
            return os.open(_DIR, flags, dir_fd=root)
        finally:
            os.close(root)

    @staticmethod
    def _write(directory, name, value):
        data = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            try: os.unlink(name, dir_fd=directory)
            except OSError: pass
            raise

    def begin(self, *, site, owner, epoch, project_fingerprint, root_id, job_id, kind):
        if not _HEX.fullmatch(project_fingerprint) or kind not in ('answer', 'ingestion'):
            raise ValueError('trace attempt binding invalid')
        root_id, job_id = UUID(str(root_id)), UUID(str(job_id))
        name = _scope(site, owner, epoch) + '-' + uuid4().hex + '.json'
        record = dict(version=1, state='unknown', project_fingerprint=project_fingerprint,
                      root_id=str(root_id), job_id=str(job_id), kind=kind)
        directory = self._directory()
        try:
            self._write(directory, name, record)
            os.fsync(directory)
        finally:
            os.close(directory)
        return name, record

    def accepted(self, attempt):
        name, record = attempt
        directory = self._directory()
        temp = '.' + uuid4().hex + '.tmp'
        try:
            self._write(directory, temp, dict(record, state='accepted'))
            os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try: os.unlink(temp, dir_fd=directory)
            except FileNotFoundError: pass
            os.close(directory)

    @staticmethod
    def subject_digest(*, site, owner, epoch):
        return _scope(site, owner, epoch)

    def list_subject(self, *, site, owner, epoch, limit=10000):
        return self.list_scope_digest(self.subject_digest(site=site, owner=owner, epoch=epoch), limit=limit)

    def list_scope_digest(self, scope_digest, *, limit=10000):
        if not isinstance(scope_digest, str) or not _HEX.fullmatch(scope_digest):
            raise ValueError('trace scope digest invalid')
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError('trace attempt limit invalid')
        directory = self._directory()
        try:
            prefix = scope_digest + '-'
            names = sorted(name for name in os.listdir(directory) if name.startswith(prefix) and name.endswith('.json'))
            if len(names) > limit:
                raise ValueError('trace attempts exceed limit')
            result = []
            for name in names:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
                with os.fdopen(fd, 'rb') as stream:
                    data = stream.read(8193)
                if len(data) > 8192:
                    raise ValueError('trace attempt record invalid')
                value = json.loads(data)
                if (not isinstance(value, dict) or value.get('version') != 1
                        or value.get('state') not in ('unknown', 'accepted')
                        or value.get('kind') not in ('answer', 'ingestion')
                        or not isinstance(value.get('project_fingerprint'), str)
                        or not _HEX.fullmatch(value['project_fingerprint'])):
                    raise ValueError('trace attempt record invalid')
                UUID(value['root_id']); UUID(value['job_id'])
                result.append(dict(value, attempt_reference=name))
            return tuple(result)
        finally:
            os.close(directory)

    def require_no_unknown(self, *, site, owner, epoch):
        """Refuse completion while any transport outcome remains unresolved."""
        if any(row['state'] == 'unknown' for row in self.list_subject(site=site, owner=owner, epoch=epoch)):
            raise ValueError('trace delivery outcome requires reconciliation')
