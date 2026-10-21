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
    assert run(path, capacity, now + timedelta(seconds=2))['phase'] == 'open'
    assert capacity.floor == 0
    assert run(path, capacity, now + timedelta(seconds=3))['phase'] == 'open'
    capacity.is_drained = False  # collector sample ages out; never rewarm
    assert run(path, capacity, now + timedelta(hours=1))['phase'] == 'open'
    assert capacity.floor == 0
    assert capacity.calls.count(('scale', 0)) == 1
    assert 'ready' not in capacity.calls


def test_peak_warms_only_inside_window_and_late_ready_stays_closed(tmp_path):
    path = tmp_path / 'state'
    capacity = Capacity(path, minimum=0)
    now = at('2026-10-19T05:50:00Z')
    assert run(path, capacity, now)['phase'] == 'open'
    assert capacity.floor == 0
    assert 'ready' not in capacity.calls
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
    assert read_state(path).closed_since is None
    assert capacity.floor == 0
    capacity.floor = 1  # redeploy resets the Modal override
    assert run(path, capacity, now + timedelta(seconds=4))['phase'] == 'draining'
    run(path, capacity, now + timedelta(seconds=7))
    assert capacity.floor == 0


def test_restart_corrupt_or_policy_changed_requires_new_drain(tmp_path):
    path = tmp_path / 'state'
    path.write_text('corrupt')
    capacity = Capacity(path, minimum=1)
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
    assert result == {'desired': 'baseline', 'dry_run': True, 'schedule_enabled': True}
    assert capacity.calls == [] and set(tmp_path.iterdir()) == before


def test_disabled_never_restores_min1_from_offhours(tmp_path):
    path = tmp_path / 'state'
    capacity = Capacity(path, minimum=0)
    policy = hours().model_copy(update={'enabled': False})
    assert run(path, capacity, at('2026-10-19T14:00:00Z'), policy)['phase'] == 'open'
    assert capacity.floor == 0
    assert 'ready' not in capacity.calls


def test_sdk_failure_cannot_open_and_closed_crash_is_retried(tmp_path, monkeypatch):
    path = tmp_path / 'state'
    capacity = Capacity(path, minimum=0)
    def crash(_minimum):
        raise RuntimeError('control unavailable')
    monkeypatch.setattr(capacity, 'scale', crash)
    with pytest.raises(RuntimeError):
        run(path, capacity, at('2026-10-19T06:00:00Z'))
    assert read_state(path).phase == 'prewarm'


def test_wake_measurement_survives_restart_without_probing(tmp_path):
    from scr.gpu_modal.schedule.contract import ServiceHours, WakeMeasurement

    path = tmp_path / 'state'
    capacity = Capacity(path, minimum=0)
    now = at('2026-10-19T14:00:00Z')
    wake = WakeMeasurement(wake_id='wake-1', requested_at=now.timestamp() - 75,
                           allocated_at=now.timestamp() - 25, ready_at=now.timestamp())
    result = reconcile(ServiceHours(), DIGEST, path, capacity, now=now, dry_run=False, wake=wake)
    assert result['cold_start']['time_to_ready_seconds'] == 75
    assert result['cold_start']['capacity_wait_seconds'] == 50
    result = reconcile(ServiceHours(), DIGEST, path, Capacity(path, minimum=0),
                       now=now + timedelta(seconds=5), dry_run=False)
    assert result['cold_start']['wake_id'] == 'wake-1'
    assert 'ready' not in capacity.calls
    with pytest.raises(ValueError, match='future'):
        reconcile(ServiceHours(), DIGEST, path, capacity, now=now - timedelta(seconds=1), wake=wake)


def test_peak_end_drains_then_reopens_all_day_without_readiness(tmp_path):
    path = tmp_path / 'state'
    capacity = Capacity(path)
    now = at('2026-10-19T13:59:59Z')
    run(path, capacity, now)
    capacity.is_drained = True
    assert run(path, capacity, now + timedelta(seconds=1))['phase'] == 'draining'
    capacity.is_ready = False
    assert run(path, capacity, now + timedelta(seconds=3))['phase'] == 'open'
    assert capacity.floor == 0


def test_disabling_peak_drains_existing_warm_floor_without_rewarming(tmp_path):
    from scr.gpu_modal.schedule.contract import ServiceHours

    path = tmp_path / 'state'
    capacity = Capacity(path)
    now = at('2026-10-19T06:00:00Z')
    assert run(path, capacity, now, ServiceHours())['phase'] == 'draining'
    capacity.is_drained = True
    assert run(path, capacity, now + timedelta(seconds=2), ServiceHours())['phase'] == 'open'
    assert capacity.floor == 0
    assert ('scale', 1) not in capacity.calls
    assert 'ready' not in capacity.calls


def test_older_wake_cannot_replace_latest_evidence(tmp_path):
    from scr.gpu_modal.schedule.contract import ServiceHours, WakeMeasurement

    path = tmp_path / 'state'
    capacity = Capacity(path, minimum=0)
    now = at('2026-10-19T14:00:00Z')
    latest = WakeMeasurement(wake_id='latest', requested_at=100, ready_at=175)
    older = WakeMeasurement(wake_id='older', requested_at=1, ready_at=75)
    for wake in (latest, latest, older):
        result = reconcile(ServiceHours(), DIGEST, path, capacity, now=now, dry_run=False, wake=wake)
        assert result['cold_start']['wake_id'] == 'latest'
