"""``client_ip``: a trusted proxy header when configured, else the socket peer (2026-11-02)."""

from __future__ import annotations

import pytest

from scr.shared.client_ip import UNKNOWN_CLIENT_IP, client_ip


@pytest.mark.parametrize(("name", "headers", "peer", "expected"), [
    ("", {"x-real-ip": "198.51.100.4"}, "10.0.0.5", "10.0.0.5"),
    ("x-real-ip", {"x-real-ip": " 198.51.100.4 "}, "10.0.0.5", "198.51.100.4"),
    ("x-forwarded-for", {"x-forwarded-for": "6.6.6.6, 198.51.100.9"}, "10.0.0.5", "198.51.100.9"),
    ("x-real-ip", {"x-real-ip": "2001:db8::0001"}, None, "2001:db8::1"),
    ("x-real-ip", {"x-real-ip": "garbage"}, "10.0.0.5", "10.0.0.5"),
    ("x-real-ip", {"x-real-ip": "x" * 2000}, "10.0.0.5", "10.0.0.5"),
    ("x-real-ip", {}, "testclient", UNKNOWN_CLIENT_IP),
    ("", {}, None, UNKNOWN_CLIENT_IP),
])
def test_the_address(name, headers, peer, expected) -> None:
    assert client_ip(name, headers.get, peer) == expected
