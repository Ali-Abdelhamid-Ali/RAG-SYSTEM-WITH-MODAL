"""Private, atomic dense-window checkpoints, isolated by immutable version."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import shutil
from time import monotonic, time
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
import json
import math
import os
import tempfile

@dataclass(frozen=True, slots=True)
class CheckpointSettings:
    ttl_seconds: int = 7 * 24 * 60 * 60
    max_bytes: int = 1024 * 1024 * 1024
    sweep_seconds: int = 300

    def __post_init__(self):
        if type(self.ttl_seconds) is not int or not 1 <= self.ttl_seconds <= 365 * 24 * 60 * 60:
            raise ValueError("checkpoint TTL is invalid")
        if type(self.max_bytes) is not int or not 128 <= self.max_bytes <= 100 * 1024**3:
            raise ValueError("checkpoint quota is invalid")
        if type(self.sweep_seconds) is not int or not 1 <= self.sweep_seconds <= 86400:
            raise ValueError("checkpoint sweep interval is invalid")

    @classmethod
    def from_environment(cls):
        return cls(ttl_seconds=int(os.getenv("RAVEN_LIBRARY_CHECKPOINT_TTL_SECONDS", str(7 * 24 * 60 * 60))),
                   max_bytes=int(os.getenv("RAVEN_LIBRARY_CHECKPOINT_MAX_BYTES", str(1024**3))),
                   sweep_seconds=int(os.getenv("RAVEN_LIBRARY_CHECKPOINT_SWEEP_SECONDS", "300")))


def _scope_name(version_id, original_digest):
    return sha256(f'{version_id}:{original_digest}'.encode()).hexdigest()


_scope = ContextVar('semantic_checkpoint_scope', default=None)

@contextmanager
def checkpoint_scope(version_id, original_digest):
    token = _scope.set(f'{version_id}:{original_digest}')
    try:
        yield
    finally:
        _scope.reset(token)

class SemanticCheckpoint:
    def __init__(self, root, profile, *, settings=None):
        self.root = Path(root) if root else None
        self.profile = profile
        self.settings = settings or CheckpointSettings()
        self._next_sweep = 0.0

    @contextmanager
    def _locked(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / '.checkpoint.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _files(self):
        for directory in self.root.iterdir():
            if directory.is_symlink() or not directory.is_dir():
                continue
            for path in directory.iterdir():
                if not path.is_symlink() and path.is_file() and (path.suffix == '.json' or path.name.startswith('.pending-')):
                    yield path

    def _prune(self, incoming=0, replaced=None):
        files = []
        for path in self._files():
            stat = path.stat()
            if time() - stat.st_mtime > self.settings.ttl_seconds:
                path.unlink(missing_ok=True)
            elif path != replaced:
                files.append((stat.st_mtime, path, stat.st_size))
        total = sum(item[2] for item in files) + incoming
        for _, path, size in sorted(files):
            if total <= self.settings.max_bytes:
                break
            path.unlink(missing_ok=True)
            total -= size
        for directory in self.root.iterdir():
            if not directory.is_symlink() and directory.is_dir() and len(directory.name) == 64 and all(c in '0123456789abcdef' for c in directory.name):
                try:
                    directory.rmdir()
                except OSError:
                    pass  # Nonempty, or another worker recreated an entry.
        return total <= self.settings.max_bytes

    def maintain(self):
        if self.root is None:
            return
        now = monotonic()
        if now < self._next_sweep:
            return
        self._next_sweep = now + self.settings.sweep_seconds
        with self._locked():
            self._prune()

    def remove_version(self, version_id, original_digest):
        if self.root is None:
            return
        with self._locked():
            directory = self.root / _scope_name(version_id, original_digest)
            if directory.is_symlink():
                raise ValueError('invalid semantic checkpoint directory')
            if directory.exists():
                shutil.rmtree(directory)


    def path(self, texts):
        scope = _scope.get()
        if self.root is None or scope is None:
            return None
        key = sha256(json.dumps([self.profile, texts], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        return self.root / sha256(scope.encode()).hexdigest() / (key + '.json')

    @staticmethod
    def validate(values, count):
        if not isinstance(values, list) or len(values) != count or not values:
            raise ValueError('invalid semantic checkpoint rows')
        dimension = len(values[0]) if isinstance(values[0], list) else 0
        if not 1 <= dimension <= 8192:
            raise ValueError('invalid semantic checkpoint dimension')
        for row in values:
            if not isinstance(row, list) or len(row) != dimension or not all(type(x) in (int, float) and math.isfinite(x) for x in row) or not any(row):
                raise ValueError('invalid semantic checkpoint vector')

    def read(self, texts):
        path = self.path(texts)
        if path is None:
            return None
        with self._locked():
            self._prune()
            if not path.exists():
                return None
            if path.is_symlink() or path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError('invalid semantic checkpoint file')
            envelope = json.loads(path.read_text())
            values = envelope['vectors']
            raw = json.dumps(values, separators=(',', ':'), allow_nan=False).encode()
            if envelope.get('key') != path.stem or envelope.get('digest') != sha256(raw).hexdigest():
                raise ValueError('semantic checkpoint digest mismatch')
            self.validate(values, len(texts))
            return values

    def write(self, texts, values):
        path = self.path(texts)
        if path is None:
            return
        self.validate(values, len(texts))
        raw = json.dumps(values, separators=(',', ':'), allow_nan=False).encode()
        data = json.dumps({'key': path.stem, 'digest': sha256(raw).hexdigest(), 'vectors': values}, separators=(',', ':'), allow_nan=False).encode()
        with self._locked():
            if not self._prune(incoming=len(data), replaced=path):
                return
            if path.parent.is_symlink():
                raise ValueError('invalid semantic checkpoint directory')
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
            try:
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(data); handle.flush(); os.fsync(handle.fileno())
                os.replace(name, path)
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try: os.fsync(directory_fd)
                finally: os.close(directory_fd)
            finally:
                if os.path.exists(name): os.unlink(name)
