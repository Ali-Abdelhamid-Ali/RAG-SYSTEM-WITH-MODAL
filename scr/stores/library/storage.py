"""Path-safe atomic storage for source originals outside the database."""
from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path
import tempfile
from uuid import UUID

from scr.helper import MAX_DOCUMENT_SOURCE_BYTES

from .contracts import LibraryConflict, LibraryNotFound, validate_relative_original_path


class LibraryOriginalStore:
    """Own an explicitly configured library-original root.

    The database stores only a relative path.  Private originals are retained;
    academic originals may be removed only by the verified-index workflow.
    """

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    @property
    def root(self) -> Path:
        """The configured storage root used for coordinated reservation locks."""
        return self._root

    def write_private_original(self, *, resource_id: UUID, version_id: UUID, filename: str, content: bytes) -> tuple[str, str]:
        return self._write(
            retention="private", resource_id=resource_id, version_id=version_id, filename=filename, content=content
        )

    def write_academic_original(self, *, resource_id: UUID, version_id: UUID, filename: str, content: bytes) -> tuple[str, str]:
        return self._write(
            retention="academic", resource_id=resource_id, version_id=version_id, filename=filename, content=content
        )

    def relative_path_for(self, *, retention: str, resource_id: UUID, version_id: UUID, filename: str) -> str:
        """Plan a safe deterministic path without touching the filesystem."""
        directory = "private" if retention == "private" else "academic" if retention == "academic_ephemeral" else None
        if directory is None:
            raise LibraryConflict("original retention is invalid")
        normalized_filename = filename.replace("\\", "/")
        safe_name = Path(normalized_filename).name
        if not safe_name or safe_name in {".", ".."} or normalized_filename != safe_name:
            raise LibraryConflict("original filename is unsafe")
        return validate_relative_original_path(f"{directory}/{resource_id}/{version_id}/{safe_name}")

    def remove_verified_academic_original(self, relative_path: str) -> None:
        relative_path = validate_relative_original_path(relative_path)
        if not relative_path.startswith("academic/"):
            raise LibraryConflict("private originals are retained")
        path = self._resolve(relative_path)
        try:
            path.unlink()
        except FileNotFoundError:
            return

    def remove_uncommitted_original(self, *, relative_path: str, resource_id: UUID, version_id: UUID) -> None:
        """Compensate only the exact just-written path after its DB transaction fails."""
        relative_path = validate_relative_original_path(relative_path)
        parts = relative_path.split("/", 3)
        if len(parts) != 4 or parts[0] not in {"private", "academic"} or parts[1] != str(resource_id) or parts[2] != str(version_id):
            raise LibraryConflict("uncommitted original path does not match its resource/version")
        try:
            self._resolve(relative_path).unlink()
        except FileNotFoundError:
            return

    def remove_authorized_cleanup_original(self, *, relative_path: str | None, retention: str) -> None:
        """Idempotently remove only a DB-authorized version path during cleanup."""
        if relative_path is None or retention not in {"private", "academic_ephemeral"}:
            raise LibraryConflict("cleanup original authorization is invalid")
        relative_path = validate_relative_original_path(relative_path)
        expected_prefix = "private/" if retention == "private" else "academic/"
        if not relative_path.startswith(expected_prefix):
            raise LibraryConflict("cleanup original retention does not match path")
        try:
            self._resolve(relative_path).unlink()
        except FileNotFoundError:
            return

    def read_original(self, *, relative_path: str, max_bytes: int) -> bytes:
        """Read one staged original through the same path guard used for writes."""
        if not 1 <= max_bytes <= MAX_DOCUMENT_SOURCE_BYTES:
            raise LibraryConflict("original read limit is invalid")
        path = self._resolve(relative_path)
        try:
            size = path.stat().st_size
        except FileNotFoundError as error:
            raise LibraryNotFound("staged original is unavailable") from error
        if size <= 0 or size > max_bytes:
            raise LibraryConflict("staged original exceeds its read limit")
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
        if len(data) != size or len(data) > max_bytes:
            raise LibraryConflict("staged original changed during bounded read")
        return data

    def copy_private_original(
        self, *, source_relative_path: str, expected_digest: str, resource_id: UUID, version_id: UUID,
    ) -> tuple[str, str]:
        """Copy one private original to a new version's own path, proving its bytes (B8).

        A re-extraction stages a new version of the same file.  The old
        version's cleanup removes the old path, so the new version needs its
        own copy; a copy whose digest differs from ``expected_digest`` (the
        version row's ``original_digest``) is refused and nothing is written.
        """
        source_relative_path = validate_relative_original_path(source_relative_path)
        parts = source_relative_path.split("/", 3)
        if len(parts) != 4 or parts[0] != "private" or parts[1] != str(resource_id):
            raise LibraryConflict("only a private original of this resource is copied")
        content = self.read_original(relative_path=source_relative_path, max_bytes=MAX_DOCUMENT_SOURCE_BYTES)
        if sha256(content).hexdigest() != expected_digest:
            raise LibraryConflict("private original digest does not match its version", code="source_digest_mismatch")
        return self._write(retention="private", resource_id=resource_id, version_id=version_id,
                           filename=parts[3], content=content)

    def _write(self, *, retention: str, resource_id: UUID, version_id: UUID, filename: str, content: bytes) -> tuple[str, str]:
        if not isinstance(content, bytes) or not content:
            raise LibraryConflict("original content is required")
        relative = self.relative_path_for(
            retention="private" if retention == "private" else "academic_ephemeral",
            resource_id=resource_id,
            version_id=version_id,
            filename=filename,
        )
        target = self._resolve(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".library-", dir=target.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, target)
        except BaseException:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
            raise
        return relative, sha256(content).hexdigest()

    def _resolve(self, relative_path: str) -> Path:
        relative_path = validate_relative_original_path(relative_path)
        resolved = (self._root / relative_path).resolve()
        if self._root != resolved and self._root not in resolved.parents:
            raise LibraryConflict("original path escapes library storage")
        return resolved
