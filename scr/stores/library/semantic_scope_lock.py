"""Cross-process, per-version lock for semantic writers and cleanup workers.

All processes must share this root on a filesystem that honors flock. Lock
files are persistent; unlinking one could split an active lock into two inodes.
"""
from contextlib import contextmanager
import fcntl
import errno
import os
import stat
from uuid import UUID


class SemanticLockBusy(Exception):
    """A nonblocking scoped flock is already held."""


@contextmanager
def semantic_version_lock(root: str, version_id: UUID, *, create_root: bool = False, blocking: bool = True):
    if not isinstance(root, str) or not root.strip() or not isinstance(version_id, UUID):
        raise ValueError("semantic lock scope is invalid")
    if create_root:
        os.makedirs(root, mode=0o700, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    try:
        try:
            os.mkdir(".locks", mode=0o700, dir_fd=root_fd)
        except FileExistsError:
            pass
        locks_fd = os.open(".locks", flags, dir_fd=root_fd)
        try:
            lock_fd = os.open(str(version_id) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=locks_fd)
            try:
                if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                    raise ValueError("semantic lock file is invalid")
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                except OSError as error:
                    if not blocking and error.errno in (errno.EACCES, errno.EAGAIN):
                        raise SemanticLockBusy from error
                    raise
                try:
                    yield
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        finally:
            os.close(locks_fd)
    finally:
        os.close(root_fd)
