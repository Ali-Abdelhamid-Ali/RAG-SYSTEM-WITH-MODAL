"""The verified student behind a request (mobile auth hardening, 2026-11-02).

``StudentPrincipal`` is what a token check returns: who the student is
(``sub``, the Frappe user), through which channel the token reached us, the
OAuth client that the token was issued to, and when the token stops being
valid.  It is platform vocabulary so the bearer check (``raven``) and its
consumers (``answering``, ``conversation``) share one type without importing
each other.  It never holds the token.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, get_args

__all__ = ["PRINCIPAL_CHANNELS", "PrincipalChannel", "PrincipalRole", "StudentPrincipal"]

PrincipalChannel = Literal["mobile", "raven", "web"]
PrincipalRole = Literal["student"]
PRINCIPAL_CHANNELS: tuple[str, ...] = get_args(PrincipalChannel)
_MAX_TEXT = 255


@dataclass(frozen=True, slots=True)
class StudentPrincipal:
    """``sub`` is the Frappe user; ``expires_at`` is ``None`` only for the local dev identity."""

    sub: str
    role: PrincipalRole
    channel: PrincipalChannel
    client_id: str
    expires_at: datetime | None
    identity_epoch: str | None = None

    def __post_init__(self) -> None:
        for name in ("sub", "client_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or value != value.strip() or len(value) > _MAX_TEXT:
                raise ValueError(f"principal {name} is invalid")
        if self.identity_epoch is not None and (not isinstance(self.identity_epoch, str) or len(self.identity_epoch) != 64
                or any(c not in "0123456789abcdef" for c in self.identity_epoch)):
            raise ValueError("principal identity epoch is invalid")
        if self.role != "student":
            raise ValueError("principal role is invalid")
        if self.channel not in PRINCIPAL_CHANNELS:
            raise ValueError("principal channel is invalid")
        if self.expires_at is not None and (not isinstance(self.expires_at, datetime) or self.expires_at.tzinfo is None):
            raise ValueError("principal expires_at must be timezone-aware")
