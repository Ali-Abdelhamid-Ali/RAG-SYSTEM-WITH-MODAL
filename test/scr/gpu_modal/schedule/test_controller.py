from datetime import timedelta

import pytest

from scr.gpu_modal.schedule.controller import reconcile
from scr.gpu_modal.schedule.state import closed_hours, read_state
from test.scr.gpu_modal.schedule.test_contract import at, hours

DIGEST = 'a' * 64


class Capacity:
    def __init__(self, path, minimum=1):
        self.path = path
        self.floor = minimum
        self.is_ready = True
        self.is_drained = False
        self.calls = []

    def minimum(self):
        self.calls.append('minimum')
        return self.floor

    def scale(self, minimum):
        assert read_state(self.path).phase != 'open'
        self.calls.append(('scale', minimum))
        self.floor = minimum

    def ready(self):
        self.calls.append('ready')
        return self.is_ready

    def drained(self, closed_since, now):
        assert read_state(self.path).phase == 'draining'
        self.calls.append(('drained', closed_since, now))
        return self.is_drained


def run(path, capacity, now, policy=None):
    return reconcile(policy or hours(), DIGEST, path, capacity, now=now, dry_run=False)


def test_close_barrier_precedes_drain_and_min0_idempotent(tmp_path):
    path = tmp_path / 'state'
    capacity = Capacity(path)
    now = at('2026-10-19T14:00:00Z')
    assert run(path, capacity, now)['phase'] == 'draining'
    assert capacity.calls == ['minimum']  # no readiness/canary off-hours
    capacity.is_drained = True
    assert run(path, capacity, now + timedelta(seconds=1))['phase'] == 'draining'
    assert run(path, capacity, now + timedelta(seconds=2))['phase'] == 'closed'
    assert capacity.floor == 0
    assert run(path, capacity, now + timedelta(seconds=3))['phase'] == 'closed'
    capacity.is_drained = False  # collector sample ages out; never rewarm
    assert run(path, capacity, now + timedelta(hours=1))['phase'] == 'closed'
    assert capacity.floor == 0
    assert capacity.calls.count(('scale', 0)) == 1
    assert 'ready' not in capacity.calls


def test_prewarm_closed_until_window_and_ready_including_late_ready(tmp_path):
    path = tmp_path / 'state'
    capacity = Capacity(path, minimum=0)
    now = at('2026-10-19T05:50:00Z')
    assert run(path, capacity, now)['phase'] == 'prewarm'
    assert capacity.floor == 1
    capacity.is_ready = False
    assert run(path, capacity, now + timedelta(minutes=10))['phase'] == 'prewarm'
    capacity.is_ready = True
    assert run(path, capacity, now + timedelta(minutes=11))['phase'] == 'open'
    env = {'GATEWAY_SCHEDULE_STATE_FILE': str(path), 'GATEWAY_SCHEDULE_SHA256': DIGEST}
    assert not closed_hours(environment=env, now=(now + timedelta(minutes=11, seconds=1)).timestamp())
    assert closed_hours(environment=env, now=(now + timedelta(minutes=12)).timestamp())


def test_restart_preserves_drain_barrier_and_detects_deploy_override_reset(tmp_path):
    path = tmp_path / 'state'
    now = at('2026-10-19T14:00:00Z')
    run(path, Capacity(path), now)
    capacity = Capacity(path)
    capacity.is_drained = True
    run(path, capacity, now + timedelta(seconds=3))
    assert read_state(path).closed_since == now.timestamp()
    assert capacity.floor == 0
    capacity.floor = 1  # redeploy resets the Modal override
    run(path, capacity, now + timedelta(seconds=4))
    assert capacity.floor == 0


def test_restart_corrupt_or_policy_changed_requires_new_drain(tmp_path):
    path = tmp_path / 'state'
    path.write_text('corrupt')
    capacity = Capacity(path, minimum=0)
    capacity.is_drained = True
    now = at('2026-10-19T14:00:00Z')
    assert run(path, capacity, now)['phase'] == 'draining'
    assert capacity.floor == 1
    assert read_state(path).closed_since == now.timestamp()
    reconcile(hours(), 'b' * 64, path, capacity, now=now + timedelta(seconds=3), dry_run=False)
    assert read_state(path).closed_since == (now + timedelta(seconds=3)).timestamp()
    assert capacity.floor == 1


def test_no_accidental_open_lease_past_closing_boundary(tmp_path):
    path = tmp_path / 'state'
    now = at('2026-10-19T13:59:59Z')
    run(path, Capacity(path), now)
    state = read_state(path)
    assert state.admits(now.timestamp())
    assert not state.admits((now + timedelta(seconds=1)).timestamp())


def test_dry_run_has_no_files_sdk_calls_or_lock(tmp_path):
    path = tmp_path / 'state'
    capacity = Capacity(path)
    before = set(tmp_path.iterdir())
    result = reconcile(hours(), DIGEST, path, capacity, now=at('2026-10-19T14:00:00Z'))
    assert result == {'desired': 'closed', 'dry_run': True, 'schedule_enabled': True}
    assert capacity.calls == [] and set(tmp_path.iterdir()) == before


def test_disabled_restores_min1_from_offhours(tmp_path):
    path = tmp_path / 'state'
    capacity = Capacity(path, minimum=0)
    policy = hours().model_copy(update={'enabled': False})
    assert run(path, capacity, at('2026-10-19T14:00:00Z'), policy)['phase'] == 'open'
    assert capacity.floor == 1


def test_sdk_failure_cannot_open_and_closed_crash_is_retried(tmp_path, monkeypatch):
    path = tmp_path / 'state'
    capacity = Capacity(path, minimum=0)
    def crash(_minimum):
        raise RuntimeError('control unavailable')
    monkeypatch.setattr(capacity, 'scale', crash)
    with pytest.raises(RuntimeError):
        run(path, capacity, at('2026-10-19T06:00:00Z'))
    assert read_state(path).phase == 'prewarm'
