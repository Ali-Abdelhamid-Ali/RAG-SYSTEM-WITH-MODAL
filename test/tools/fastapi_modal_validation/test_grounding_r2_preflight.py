"""R2 cannot submit or reach catalogue before fixed removed-resource proof."""
import pytest
from tools.fastapi_modal_validation import scenario_acceptance as s,validate as v


def test_r2_missing_removed_resource_stops_before_any_signed_http(monkeypatch):
    fixture=dict(site='raven.localhost',owner_user_id='synthetic@example.invalid',channel='synthetic-assistant',lesson='original-lesson',question_message_id='baseline',question='baseline')
    monkeypatch.setattr(s,'snapshot',lambda *args:{'resources':[]})
    seen=[]
    monkeypatch.setattr(s,'signed',lambda *args,**kwargs:seen.append(args))
    with pytest.raises(v.Refused):
        s.question(object(),fixture,'deleted',question_profile='deleted_grounding_r2')
    assert seen==[]
