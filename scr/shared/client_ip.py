"""The client address of a request, for the failed-auth limit (2026-11-02).

When a trusted reverse proxy (the university's ``/assistant-api/`` proxy)
names the client in a header, the setting ``ASSISTANT_MOBILE_CLIENT_IP_HEADER``
names that header and its value is used; otherwise the socket peer is.  A
proxy that *appends* to ``X-Forwarded-For`` writes the address it saw last, so
the right-most entry is the one the trusted proxy vouches for; the left-most
entries are client-supplied and are ignored.  A missing or unparsable header
value falls back to the peer.  The result is a normalised IP string or
``"unknown"``.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable

__all__ = ["UNKNOWN_CLIENT_IP", "client_ip"]

UNKNOWN_CLIENT_IP = "unknown"
_MAX_HEADER = 1024


def _normalised(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_HEADER:
        return None
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def client_ip(header_name: str, header: Callable[[str], str | None], peer: str | None) -> str:
    """The trusted header's right-most address when ``header_name`` is set, else the peer."""

    if header_name:
        raw = header(header_name)
        if isinstance(raw, str) and raw.strip():
            trusted = _normalised(raw.split(",")[-1])
            if trusted is not None:
                return trusted
    return _normalised(peer) or UNKNOWN_CLIENT_IP
