"""The client address of a request, for the failed-auth limit (2026-11-02).

When a trusted reverse proxy (the university's ``/assistant-api/`` proxy)
names the client in a header, the setting ``ASSISTANT_MOBILE_CLIENT_IP_HEADER``
names that header and its value is used; otherwise the socket peer is.  A
proxy that *appends* to ``X-Forwarded-For`` writes the address it saw last, so
the right-most entry is the one the trusted proxy vouches for; the left-most
entries are client-supplied and are ignored.  A missing or unparsable header
value falls back to the peer.  The result is a normalised IP string or
``"unknown"``.

When *several* trusted proxies append in a chain (capacity plan 2026-11-09:
for example a front proxy, then the bench's nginx), the right-most entry is
the front proxy's own address, the same for every student, so one student's
failed checks would throttle all of them.  ``trusted_hops``
(``ASSISTANT_MOBILE_CLIENT_IP_TRUSTED_HOPS``) is the number of trusted
proxies that append; the client is that many entries from the right.  A
header with fewer entries yields its left-most one.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable

__all__ = ["MAX_TRUSTED_HOPS", "UNKNOWN_CLIENT_IP", "client_ip"]

UNKNOWN_CLIENT_IP = "unknown"
_MAX_HEADER = 1024
#: The longest trusted proxy chain ``trusted_hops`` may name.
MAX_TRUSTED_HOPS = 8


def _normalised(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_HEADER:
        return None
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def client_ip(
    header_name: str, header: Callable[[str], str | None], peer: str | None, *, trusted_hops: int = 1,
) -> str:
    """The address ``trusted_hops`` entries from the right of the trusted header, else the peer."""

    if isinstance(trusted_hops, bool) or not isinstance(trusted_hops, int) or not 1 <= trusted_hops <= MAX_TRUSTED_HOPS:
        raise ValueError(f"trusted_hops must be between 1 and {MAX_TRUSTED_HOPS}")
    if header_name:
        raw = header(header_name)
        if isinstance(raw, str) and raw.strip():
            entries = raw.split(",")
            trusted = _normalised(entries[-min(trusted_hops, len(entries))])
            if trusted is not None:
                return trusted
    return _normalised(peer) or UNKNOWN_CLIENT_IP
