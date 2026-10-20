from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from scr.gpu_modal.schedule.contract import ServiceHours, Window, load_hours


def hours(**updates):
    return ServiceHours.model_validate(dict(enabled=True, timezone='Africa/Cairo',
        operations_owner='ops', budget_owner='university', approval_version='hours-1',
        weekly=[dict(weekday=0, start='09:00', end='17:00')], **updates))


def at(value):
    return datetime.fromisoformat(value).astimezone(UTC)


def test_default_disabled_is_always_open():
    assert ServiceHours().desired(at('2026-10-19T03:00:00Z')) == 'open'


def test_cairo_boundaries_and_lead():
    policy = hours()
    assert policy.desired(at('2026-10-19T05:49:59Z')) == 'closed'
    assert policy.desired(at('2026-10-19T05:50:00Z')) == 'prewarm'
    assert policy.desired(at('2026-10-19T06:00:00Z')) == 'open'
    assert policy.desired(at('2026-10-19T13:59:59Z')) == 'open'
    assert policy.desired(at('2026-10-19T14:00:00Z')) == 'closed'


def test_exception_replaces_weekly_and_holiday_denies_override():
    policy = hours(exceptions={'2026-10-19': [{'start': '10:00', 'end': '12:00'}]})
    assert not policy.is_open(at('2026-10-19T06:00:00Z'))
    assert policy.is_open(at('2026-10-19T07:00:00Z'))
    assert not hours(exceptions={'2026-10-19': []}).is_open(at('2026-10-19T07:00:00Z'))
    assert not hours(holidays=['2026-10-19'], exceptions=policy.model_dump()['exceptions']).is_open(at('2026-10-19T07:00:00Z'))


def test_spring_gap_skips_imaginary_times_and_warms_for_actual_opening():
    policy = ServiceHours.model_validate({**hours().model_dump(), 'timezone': 'America/New_York',
        'weekly': [{'weekday': 6, 'start': '02:30', 'end': '03:30'}]})
    assert policy.desired(at('2026-03-08T06:49:59Z')) == 'closed'
    assert policy.desired(at('2026-03-08T06:50:00Z')) == 'prewarm'
    assert policy.desired(at('2026-03-08T07:00:00Z')) == 'open'  # 03:00 EDT
    assert policy.desired(at('2026-03-08T07:30:00Z')) == 'closed'


def test_fall_fold_both_occurrences_obey_wall_clock():
    policy = ServiceHours.model_validate({**hours().model_dump(), 'timezone': 'America/New_York',
        'weekly': [{'weekday': 6, 'start': '01:30', 'end': '01:45'}]})
    for hour in ('05', '06'):
        assert policy.is_open(at(f'2026-11-01T{hour}:30:00Z'))
        assert not policy.is_open(at(f'2026-11-01T{hour}:45:00Z'))
    assert policy.desired(at('2026-11-01T06:20:00Z')) == 'prewarm'


@pytest.mark.parametrize('update', [dict(timezone='university/local'), dict(operations_owner=''),
    dict(budget_owner=''), dict(approval_version=''), dict(warm_lead_seconds=-1), dict(lease_seconds=61),
    dict(enabled='true'), dict(unrecognized=True)])
def test_invalid_contract_is_refused(update):
    with pytest.raises(ValidationError):
        ServiceHours.model_validate({**hours().model_dump(), **update})


@pytest.mark.parametrize('start,end', [('17:00', '09:00'), ('24:00', '24:00'), ('9:00', '10:00'), ('09:00', '25:00')])
def test_invalid_window_refused(start, end):
    with pytest.raises(ValidationError):
        Window(start=start, end=end)


def test_naive_instants_refused():
    with pytest.raises(ValueError, match='aware'):
        hours().desired(datetime(2026, 1, 1))


def test_contract_digest_pin(tmp_path):
    import hashlib

    path = tmp_path / 'hours.json'
    path.write_text(hours().model_dump_json())
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert load_hours(path, digest) == hours()
    path.write_text('{}')
    with pytest.raises(ValueError, match='digest'):
        load_hours(path, digest)
