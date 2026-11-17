"""Remove only one reserved private version's original and crash tempfiles."""
import os
import re
import stat
from uuid import UUID
from scr.stores.library.contracts import validate_relative_original_path

_TEMP = re.compile(r"\.library-[A-Za-z0-9_-]+\Z")


def remove_reserved_private_files(*, root: str, relative_path: str, resource_id: UUID, version_id: UUID) -> None:
    """Delete a DB-authorized version directory's known regular files only."""
    if not isinstance(resource_id, UUID) or not isinstance(version_id, UUID):
        raise ValueError("private upload recovery identifiers are invalid")
    parts = validate_relative_original_path(relative_path).split("/", 3)
    if len(parts) != 4 or parts[:3] != ["private", str(resource_id), str(version_id)]:
        raise ValueError("private upload recovery path conflicts")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    opened = [root_fd]
    try:
        current = root_fd
        for name in parts[:3]:
            try:
                current = os.open(name, flags, dir_fd=current)
            except FileNotFoundError:
                return
            opened.append(current)
        names = os.listdir(current)
        for name in names:
            if name != parts[3] and not _TEMP.fullmatch(name):
                raise ValueError("private upload directory contains an unexpected entry")
            if not stat.S_ISREG(os.stat(name, dir_fd=current, follow_symlinks=False).st_mode):
                raise ValueError("private upload directory contains an unsafe entry")
        for name in names:
            os.unlink(name, dir_fd=current)
        os.fsync(current)
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)
