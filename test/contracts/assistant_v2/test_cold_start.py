"""Closed warming state and explicit signed native extension budget."""
import pytest
from pydantic import ValidationError

from contracts.assistant_v2.models import JobStatus
from test.scr.v2_support import binding, envelope


@pytest.mark.parametrize('budget', [-1, 600_001, True, '600000'])
def test_invalid_cold_budgets_are_refused(budget):
    with pytest.raises(ValidationError): envelope(cold_start_budget_ms=budget)


def test_extension_is_default_off_and_cannot_change_legacy_serialization():
    assert envelope().cold_start_budget_ms == 0
    assert 'cold_start_budget_ms' not in envelope().model_dump(mode='json')
    assert envelope(cold_start_budget_ms=600_000, status_protocol="question-card-v1").model_dump()['cold_start_budget_ms'] == 600_000


def test_warming_is_a_closed_sequenced_status_and_never_ready():
    with pytest.raises(ValidationError): JobStatus(event_id='wake', binding=binding(), status='warming')
    assert JobStatus(event_id='wake', binding=binding(), status='warming', sequence=13).status == 'warming'
    for status in ['ready', 'starting', 'capacity_wait']:
        with pytest.raises(ValidationError): JobStatus(event_id='wake', binding=binding(), status=status, sequence=13)
