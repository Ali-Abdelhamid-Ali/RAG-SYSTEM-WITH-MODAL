"""Backlog-driven scale-out: clamped, expiring, never left raised."""
from __future__ import annotations

import pytest

from scr.gpu_modal.query_path_inference.scale_control import (
    ScaleRequestError,
    apply_scale,
    expire_scale,
    parse_scale_request,
)


class FakeServer:
    def __init__(self) -> None:
        self.calls: list[int] = []

    def update_autoscaler(self, *, min_containers=None, **_kwargs):
        self.calls.append(min_containers)


def test_request_is_clamped_to_the_ceiling() -> None:
    assert parse_scale_request({"min_containers": 9, "ttl_seconds": 600}, ceiling=4) == (4, 600)
    assert parse_scale_request({"min_containers": 0}, ceiling=4) == (0, 600)


@pytest.mark.parametrize("body", [
    None, [], {"min_containers": -1}, {"min_containers": True}, {"min_containers": "3"},
    {"min_containers": 2, "ttl_seconds": 5}, {"min_containers": 2, "ttl_seconds": 99_999},
])
def test_invalid_requests_are_refused(body) -> None:
    with pytest.raises(ScaleRequestError):
        parse_scale_request(body, ceiling=4)


def test_a_raise_expires_and_the_cron_puts_the_floor_back() -> None:
    server, store, now = FakeServer(), {}, [1000.0]
    decision = apply_scale(3, 600, server=server, store=store, clock=lambda: now[0])
    assert decision.min_containers == 3 and server.calls == [3]
    assert expire_scale(server=server, store=store, clock=lambda: now[0]) is False
    now[0] += 601
    assert expire_scale(server=server, store=store, clock=lambda: now[0]) is True
    assert server.calls == [3, 0]
    assert expire_scale(server=server, store=store, clock=lambda: now[0]) is False


def test_a_release_needs_no_expiry() -> None:
    server, store = FakeServer(), {}
    apply_scale(0, 600, server=server, store=store, clock=lambda: 5.0)
    assert store["query_server_floor"] == {"min_containers": 0, "expires_at": 0.0}
    assert expire_scale(server=server, store=store, clock=lambda: 10_000.0) is False
