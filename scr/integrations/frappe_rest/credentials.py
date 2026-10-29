"""Load one Frappe API credential (``api_key:api_secret``) from a file.

The value never reaches ``repr``, ``str``, an exception or a log.  The file
must be a regular file (not a symlink) that only its owner can read.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["FrappeApiCredential", "FrappeCredentialError", "load_api_credential"]

_MAX_FILE_BYTES = 4096


class FrappeCredentialError(ValueError):
    """The key file is missing, unsafe or malformed.  Names no value."""


@dataclass(frozen=True, slots=True)
class FrappeApiCredential:
    """``Authorization: token <key>:<secret>``; both halves stay out of repr."""

    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)

    def __post_init__(self) -> None:
        for half in (self.api_key, self.api_secret):
            if not isinstance(half, str) or not half or ":" in half or any(ord(c) < 33 or ord(c) == 127 for c in half):
                raise FrappeCredentialError("Frappe API credential is malformed")

    def authorization(self) -> str:
        return f"token {self.api_key}:{self.api_secret}"

    def __repr__(self) -> str:
        return "FrappeApiCredential(<redacted>)"


def load_api_credential(path: Path, *, label: str) -> FrappeApiCredential:
    """Read ``key:secret`` from ``path``; ``label`` names the setting in errors."""

    try:
        info = os.lstat(path)
    except OSError:
        raise FrappeCredentialError(f"{label} is not readable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise FrappeCredentialError(f"{label} must be a regular file")
    if info.st_mode & 0o077:
        raise FrappeCredentialError(f"{label} must be readable by its owner only (mode 0600)")
    if info.st_size > _MAX_FILE_BYTES:
        raise FrappeCredentialError(f"{label} is too large")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise FrappeCredentialError(f"{label} is not readable") from None
    value = raw.strip()
    if value.count(":") != 1 or "\n" in value:
        raise FrappeCredentialError(f"{label} must hold exactly one key:secret line")
    key, secret = value.split(":", 1)
    try:
        return FrappeApiCredential(api_key=key, api_secret=secret)
    except FrappeCredentialError:
        raise FrappeCredentialError(f"{label} must hold exactly one key:secret line") from None
