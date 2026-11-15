"""Private, atomic dense-window checkpoints, isolated by immutable version."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
import json
import math
import os
import tempfile

_scope = ContextVar('semantic_checkpoint_scope', default=None)


def semantic_scope_directory(version_id, original_digest):
    """Stable directory key shared by semantic checkpoint writes and cleanup."""
    return sha256(f"{version_id}:{original_digest}".encode()).hexdigest()

@contextmanager
def checkpoint_scope(version_id, original_digest):
    token = _scope.set(semantic_scope_directory(version_id, original_digest))
    try:
        yield
    finally:
        _scope.reset(token)

class SemanticCheckpoint:
    def __init__(self, root, profile):
        self.root = Path(root) if root else None
        self.profile = profile

    def path(self, texts):
        scope = _scope.get()
        if self.root is None or scope is None:
            return None
        key = sha256(json.dumps([self.profile, texts], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        return self.root / scope / (key + '.json')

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
        if path is None or not path.exists():
            return None
        # Refuse corruption rather than silently reissue paid work.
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
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        raw = json.dumps(values, separators=(',', ':'), allow_nan=False).encode()
        data = json.dumps({'key': path.stem, 'digest': sha256(raw).hexdigest(), 'vectors': values}, separators=(',', ':'), allow_nan=False)
        fd, name = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
        try:
            with os.fdopen(fd, 'w') as f:
                f.write(data); f.flush(); os.fsync(f.fileno())
            os.replace(name, path)
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try: os.fsync(directory_fd)
            finally: os.close(directory_fd)
        finally:
            if os.path.exists(name): os.unlink(name)
