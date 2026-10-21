# ruff: noqa: F811 -- imported pytest fixture
"""UTC acceptance windows over native, naive site-local Error Log creation."""
import importlib
import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bridge.tests.v2_double import site as site

RUN = 'b' * 32


@pytest.fixture
def reader(site, monkeypatch):
    module = importlib.import_module('raven_chat_bridge.commissioning')
    monkeypatch.setattr(module, 'run', lambda run_id: {'run_id': run_id})
    state = {'timezone': 'UTC', 'records': [], 'after': 590}
    monkeypatch.setattr(site.f.utils, 'get_system_timezone', lambda: state['timezone'], raising=False)
    monkeypatch.setattr(site.f, 'get_system_settings', lambda _key: state['timezone'], raising=False)
    monkeypatch.setattr(site.f.db, 'count', lambda _dt: state['after'], raising=False)

    def collect(doctype, *, filters, fields, limit_page_length):
        assert doctype == 'Error Log' and fields == ['method', 'creation']
        assert limit_page_length == 10001
        op, (lower, upper) = filters['creation']
        assert op == 'between' and lower.tzinfo is upper.tzinfo is None
        return [r for r in state['records'] if lower <= r['creation'] <= upper][:limit_page_length]

    monkeypatch.setattr(site.f, 'get_all', collect)

    def window(start, finish):
        started, finished = (site.storage.milliseconds(stamp) for stamp in (start, finish))
        monkeypatch.setattr(site.storage, 'now_ms', lambda: finished)
        monkeypatch.setattr(site.storage, 'row', lambda *_args: {'committed_at': site.storage.utc(started), 'fence': 590})
        return module.error_window(RUN)

    return state, window


@pytest.mark.parametrize('timezone', ['Africa/Cairo', 'Asia/Riyadh', 'UTC'])
@pytest.mark.parametrize('string_creation', [False, True])
def test_native_boundaries_are_compared_in_utc_at_microsecond_precision(reader, site, monkeypatch, timezone, string_creation):
    state, window = reader
    state['timezone'] = timezone
    start = datetime(2026, 10, 21, 12, tzinfo=UTC)
    finish = start + timedelta(hours=1)
    instants = [start - timedelta(microseconds=1), start, start + timedelta(microseconds=1),
        finish - timedelta(microseconds=1), finish, finish + timedelta(microseconds=1)]
    state['records'] = [{'creation': stamp.astimezone(ZoneInfo(timezone)).replace(tzinfo=None),
        'method': 'Session Stopped' if i == 1 else 'PRIVATE ERROR CANARY'} for i, stamp in enumerate(instants)]
    if string_creation:
        original = site.f.get_all
        def collect(*args, **kwargs):
            return [{**row, 'creation': row['creation'].isoformat(' ')} for row in original(*args, **kwargs)]
        monkeypatch.setattr(site.f, 'get_all', collect)
    state['after'] = 594
    evidence = window(start, finish)
    assert evidence == {'run_id': RUN, 'started_at_ms': int(start.timestamp() * 1000),
        'finished_at_ms': int(finish.timestamp() * 1000), 'site_timezone': timezone,
        'started_at_utc': start.isoformat(), 'finished_at_utc': finish.isoformat(),
        'error_count_before': 590, 'error_count_after': 594,
        'error_groups': [{'method': 'Session Stopped', 'n': 1}, {'method': 'other', 'n': 3}]}
    assert 'PRIVATE ERROR CANARY' not in json.dumps(evidence)


def test_cairo_spring_transition_uses_each_records_offset(reader):
    state, window = reader
    state['timezone'] = 'Africa/Cairo'
    start = datetime(2026, 4, 23, 21, 59, tzinfo=UTC)
    finish = datetime(2026, 4, 23, 22, 1, tzinfo=UTC)
    state['records'] = [{'creation': stamp.astimezone(ZoneInfo('Africa/Cairo')).replace(tzinfo=None),
        'method': 'Session Stopped'} for stamp in (start, finish)]
    assert [r['creation'].hour for r in state['records']] == [23, 1]
    state['after'] = 592
    assert window(start, finish)['error_groups'] == [{'method': 'Session Stopped', 'n': 2}]


def test_cairo_fall_transition_counts_repeated_hour_when_both_instants_are_inside(reader):
    state, window = reader
    state['timezone'] = 'Africa/Cairo'
    state['records'] = [{'creation': datetime(2026, 10, 29, 23, 30), 'method': 'Session Stopped'}]
    state['after'] = 591
    assert window(datetime(2026, 10, 29, 20, tzinfo=UTC), datetime(2026, 10, 29, 22, tzinfo=UTC))[
        'error_groups'] == [{'method': 'Session Stopped', 'n': 1}]


def test_cairo_fall_transition_refuses_ambiguous_boundary_membership(reader):
    state, window = reader
    state['timezone'] = 'Africa/Cairo'
    state['records'] = [{'creation': datetime(2026, 10, 29, 23, 30), 'method': 'Session Stopped'}]
    # Local finish (23:15) precedes local start (23:45) during the rollback.
    # 23:30 has one candidate outside each boundary: neither belongs.
    assert window(datetime(2026, 10, 29, 20, 45, tzinfo=UTC),
        datetime(2026, 10, 29, 21, 15, tzinfo=UTC))['error_groups'] == []
    state['after'] = 591
    with pytest.raises(PermissionError):
        window(datetime(2026, 10, 29, 20, 15, tzinfo=UTC), datetime(2026, 10, 29, 21, 15, tzinfo=UTC))


@pytest.mark.parametrize('timezone', [None, '', 'Unknown/Site'])
def test_unresolved_timezone_refuses_even_an_empty_window(reader, timezone):
    state, window = reader
    state['timezone'] = timezone
    with pytest.raises(PermissionError):
        window(datetime(2026, 10, 21, tzinfo=UTC), datetime(2026, 10, 21, 1, tzinfo=UTC))


def test_frappe_default_without_configured_timezone_is_not_evidence(reader, site, monkeypatch):
    state, window = reader
    state['timezone'] = 'Asia/Kolkata'
    monkeypatch.setattr(site.f, 'get_system_settings', lambda _key: None)
    with pytest.raises(PermissionError):
        window(datetime(2026, 10, 21, tzinfo=UTC), datetime(2026, 10, 21, 1, tzinfo=UTC))


@pytest.mark.parametrize('creation', [datetime(2026, 4, 24, 0, 30), None, 'bad timestamp'])
def test_nonexistent_or_invalid_native_time_refuses(reader, site, monkeypatch, creation):
    state, window = reader
    state['timezone'] = 'Africa/Cairo'
    monkeypatch.setattr(site.f, 'get_all', lambda *_args, **_kwargs: [{'creation': creation, 'method': 'private'}])
    with pytest.raises(PermissionError):
        window(datetime(2026, 4, 23, 21, tzinfo=UTC), datetime(2026, 4, 23, 23, tzinfo=UTC))


@pytest.mark.parametrize('after,records', [(591, []), (590, [{'creation': datetime(2026, 10, 21, 0, 30),
    'method': 'Session Stopped'}]), (10591, [{'creation': datetime(2026, 10, 21, 0, 30), 'method': 'private'}] * 10001)])
def test_count_mismatch_and_truncation_still_refuse(reader, after, records):
    state, window = reader
    state.update(after=after, records=records)
    with pytest.raises(PermissionError):
        window(datetime(2026, 10, 21, tzinfo=UTC), datetime(2026, 10, 21, 1, tzinfo=UTC))
