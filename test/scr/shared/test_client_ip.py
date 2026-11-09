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


@pytest.mark.parametrize(("hops", "header", "expected"), [
    # One trusted proxy (the default): the address it saw, never the client-supplied left part.
    (1, "6.6.6.6, 198.51.100.9", "198.51.100.9"),
    # Capacity plan 2026-11-09: a front proxy, then the bench nginx.  The
    # right-most entry is the front proxy itself, the same for every student.
    (2, "6.6.6.6, 198.51.100.9, 203.0.113.1", "198.51.100.9"),
    (2, "198.51.100.9, 203.0.113.1", "198.51.100.9"),
    # Fewer entries than trusted hops: the left-most one.
    (3, "198.51.100.9, 203.0.113.1", "198.51.100.9"),
    (2, "garbage, 203.0.113.1", "10.0.0.5"),
])
def test_a_chain_of_trusted_proxies_names_the_student_not_the_front_proxy(hops, header, expected) -> None:
    assert client_ip("x-forwarded-for", {"x-forwarded-for": header}.get, "10.0.0.5", trusted_hops=hops) == expected


def test_two_students_behind_two_proxies_get_two_addresses() -> None:
    first = client_ip("x-forwarded-for", {"x-forwarded-for": "198.51.100.1, 203.0.113.1"}.get, "10.0.0.5", trusted_hops=2)
    second = client_ip("x-forwarded-for", {"x-forwarded-for": "198.51.100.2, 203.0.113.1"}.get, "10.0.0.5", trusted_hops=2)
    assert first != second


@pytest.mark.parametrize("hops", [0, 9, True])
def test_the_trusted_hops_are_bounded(hops) -> None:
    with pytest.raises(ValueError, match="trusted_hops"):
        client_ip("x-forwarded-for", {}.get, None, trusted_hops=hops)
