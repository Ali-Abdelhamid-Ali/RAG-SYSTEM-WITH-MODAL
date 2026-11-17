"""Remove one DB-authorized semantic checkpoint scope without following links.

Call only after the owning version is fenced against further writes. An absent
or changed historical root is not evidence that no other copy exists.
"""
import os
import re
import stat
from uuid import UUID

from scr.stores.library.semantic_checkpoint import semantic_scope_directory

_ENTRY = re.compile(r"(?:[0-9a-f]{64}\.json|\.pending-[A-Za-z0-9_-]+)\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def remove_semantic_checkpoint_scope(*, root: str, version_id: UUID, original_digest: str | None) -> None:
    """Idempotently remove only the fixed directory for this version/digest."""
    if not isinstance(root, str) or not root.strip() or not isinstance(version_id, UUID):
        raise ValueError("semantic checkpoint scope is invalid")
    if original_digest is not None and (not isinstance(original_digest, str) or not _DIGEST.fullmatch(original_digest)):
        raise ValueError("semantic checkpoint digest is invalid")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    # A missing configured root may be an unavailable mount, not an empty store.
    root_fd = os.open(root, flags)
    try:
        name = semantic_scope_directory(version_id, original_digest)
        try:
            scope_fd = os.open(name, flags, dir_fd=root_fd)
        except FileNotFoundError:
            return
        try:
            names = os.listdir(scope_fd)
            for entry in names:
                if not _ENTRY.fullmatch(entry) or not stat.S_ISREG(os.stat(entry, dir_fd=scope_fd, follow_symlinks=False).st_mode):
                    raise ValueError("semantic checkpoint scope contains an unsafe entry")
            for entry in names:
                os.unlink(entry, dir_fd=scope_fd)
            os.fsync(scope_fd)
        finally:
            os.close(scope_fd)
        os.rmdir(name, dir_fd=root_fd)
        os.fsync(root_fd)
    finally:
        os.close(root_fd)
