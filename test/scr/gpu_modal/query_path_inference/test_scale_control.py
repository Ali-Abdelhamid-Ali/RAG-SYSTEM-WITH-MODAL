"""Backlog-driven scale-out: clamped, expiring, never left raised."""
from __future__ import annotations

import pytest

from scr.gpu_modal.query_path_inference.scale_control import (
    ScaleRequestError,
    GUARD_BUDGET_SECONDS,
    apply_scale,
    claim_guard,
    expire_scale,
    run_expiry_guard,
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


def test_a_raise_expires_and_expire_scale_puts_the_floor_back() -> None:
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
    assert store["query_server_floor"]["min_containers"] == 0
    assert store["query_server_floor"]["expires_at"] == 0.0
    assert store["query_server_floor"]["version"]
    assert expire_scale(server=server, store=store, clock=lambda: 10_000.0) is False


class FakeClock:
    """A clock that ``sleep`` advances, so the guard runs in no real time."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_the_guard_sleeps_until_the_expiry_then_resets_and_ends() -> None:
    server, store, clock = FakeServer(), {}, FakeClock()
    apply_scale(3, 600, server=server, store=store, clock=clock)
    assert claim_guard(store=store, clock=clock) is True
    assert run_expiry_guard(server=server, store=store, sleep=clock.sleep, clock=clock) == "reset"
    assert server.calls == [3, 0]
    assert len(clock.sleeps) == 1 and clock.sleeps[0] == 605   # one wake, just after the expiry
    assert store["expiry_guard_until"] == 0.0                  # the next raise starts a new guard
    assert claim_guard(store=store, clock=clock) is True


def test_a_renewal_moves_the_wait_and_one_guard_is_enough() -> None:
    server, store, clock = FakeServer(), {}, FakeClock()
    apply_scale(2, 600, server=server, store=store, clock=clock)
    assert claim_guard(store=store, clock=clock) is True
    assert claim_guard(store=store, clock=clock) is False       # renewals do not start a second guard

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if len(clock.sleeps) == 1:                               # the dispatcher renewed meanwhile
            apply_scale(2, 600, server=server, store=store, clock=clock)

    assert run_expiry_guard(server=server, store=store, sleep=sleep, clock=clock) == "reset"
    assert server.calls == [2, 2, 0] and len(clock.sleeps) == 2


def test_a_release_by_the_dispatcher_ends_the_guard_without_touching_the_floor() -> None:
    server, store, clock = FakeServer(), {}, FakeClock()
    apply_scale(3, 600, server=server, store=store, clock=clock)
    claim_guard(store=store, clock=clock)

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        apply_scale(0, 600, server=server, store=store, clock=clock)

    assert run_expiry_guard(server=server, store=store, sleep=sleep, clock=clock) == "released"
    assert server.calls == [3, 0]


def test_a_guard_out_of_budget_says_so_for_a_fresh_one() -> None:
    server, store, clock = FakeServer(), {}, FakeClock()
    apply_scale(4, 1800, server=server, store=store, clock=clock)

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        apply_scale(4, 1800, server=server, store=store, clock=clock)   # renewed for ever

    assert run_expiry_guard(server=server, store=store, sleep=sleep, clock=clock, budget_seconds=3000) == "budget"
    assert server.calls[-1] == 4
    assert GUARD_BUDGET_SECONDS >= 1800


def test_no_raise_means_no_guard_work() -> None:
    server, store, clock = FakeServer(), {}, FakeClock()
    assert run_expiry_guard(server=server, store=store, sleep=clock.sleep, clock=clock) == "released"
    assert server.calls == [] and clock.sleeps == []


def test_expiry_interleaved_with_renewal_keeps_renewed_floor_and_lease():
    store = {}
    class RacingServer:
        floor = 0
        raced = False
        def update_autoscaler(self, *, min_containers=None, **_kwargs):
            self.floor = min_containers
            if min_containers == 0 and not self.raced:
                self.raced = True
                apply_scale(4, 600, server=self, store=store, clock=lambda: 1001.0)
    server = RacingServer()
    apply_scale(2, 30, server=server, store=store, clock=lambda: 1.0)
    expire_scale(server=server, store=store, clock=lambda: 1000.0)
    assert server.floor == 4
    assert store['query_server_floor']['min_containers'] == 4


def test_reconcile_retries_desired_floor_after_partial_failure():
    from scr.gpu_modal.query_path_inference.scale_control import reconcile_scale
    class FlakyServer(FakeServer):
        def update_autoscaler(self, *, min_containers=None, **kwargs):
            super().update_autoscaler(min_containers=min_containers, **kwargs)
            if len(self.calls) == 1:
                raise RuntimeError('temporary failure')
    server, store = FlakyServer(), {}
    with pytest.raises(RuntimeError):
        apply_scale(4, 600, server=server, store=store, clock=lambda: 1.0)
    reconcile_scale(server=server, store=store, clock=lambda: 2.0)
    assert server.calls == [4, 4]
    assert store['query_server_floor']['min_containers'] == 4


def test_stale_expiry_version_cannot_reset_a_renewal():
    server, store = FakeServer(), {}
    apply_scale(2, 30, server=server, store=store, clock=lambda: 0.0)
    old_version = store['query_server_floor']['version']
    apply_scale(4, 600, server=server, store=store, clock=lambda: 100.0)
    assert store['query_server_floor']['version'] != old_version
    assert not expire_scale(server=server, store=store, clock=lambda: 1000.0, expected_version=old_version)
    assert store['query_server_floor']['min_containers'] == 4
    assert server.calls == [2, 4]


def test_modal_controller_serializes_updates_and_schedules_reconciliation():
    import ast
    from pathlib import Path
    source = Path(__file__).resolve().parents[4] / 'scr/gpu_modal/query_path_inference/deployment.py'
    tree = ast.parse(source.read_text())
    actor = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'ScaleController')
    decorators = ast.unparse(ast.Module(body=actor.decorator_list, type_ignores=[]))
    assert 'max_containers=1' in decorators and 'max_inputs=1' in decorators
    assert 'schedule=modal.Period(seconds=_settings.scale_reconcile_seconds)' in source.read_text()


def test_every_cpu_scale_function_idles_out_below_the_reconcile_interval():
    import ast
    from pathlib import Path
    source = Path(__file__).resolve().parents[4] / 'scr/gpu_modal/query_path_inference/deployment.py'
    tree = ast.parse(source.read_text())
    names = {'ScaleController', 'gpu_scale', 'gpu_scale_guard'}
    found = {}
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names:
            found[node.name] = ast.unparse(ast.Module(body=node.decorator_list, type_ignores=[]))
    assert set(found) == names
    for name, decorators in found.items():
        assert 'scaledown_window=_settings.scale_control_scaledown_seconds' in decorators, name
