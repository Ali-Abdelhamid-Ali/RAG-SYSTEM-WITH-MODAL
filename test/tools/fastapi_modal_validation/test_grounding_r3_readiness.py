"""Actual SQLAlchemy query proves same-scope barrier before any submission."""
from uuid import uuid4
import pytest
from sqlalchemy import create_engine
from tools.fastapi_modal_validation import scenario_acceptance as s,validate as v
from scr.DB.models.rag_chat_job import RagChatJob
from scr.integrations.raven_job_contract import deterministic_job_id
from tools.fastapi_modal_validation.scenario_profiles import profile

F=dict(site='raven.localhost',owner_user_id='synthetic@example.invalid',channel='synthetic-assistant',lesson='original',question_message_id='baseline',question='baseline')

@pytest.mark.parametrize('state',['pending','processing','generating','uncertain','answered','delivering','failed','delivered'])
def test_actual_bounded_query_blocks_only_unsettled_own_channel(monkeypatch,state):
    engine=create_engine('sqlite://')
    RagChatJob.__table__.create(engine)
    with engine.begin()as connection:
        connection.execute(RagChatJob.__table__.insert().values(id=uuid4(),job_key=uuid4().hex,kind='answer',site=F['site'],owner_user_id=F['owner_user_id'],channel_id=F['channel'],question_message_id='old',state=state))
    monkeypatch.setattr(s,'engine_owned',lambda:engine)
    if state in ('failed','delivered'):s.assert_own_channel_ready(F)
    else:
        with pytest.raises(v.Refused):s.assert_own_channel_ready(F)


def test_other_owner_site_channel_not_barriers(monkeypatch):
    engine=create_engine('sqlite://');RagChatJob.__table__.create(engine)
    with engine.begin()as connection:
        for field in ('site','owner_user_id','channel'):
            row=dict(site=F['site'],owner_user_id=F['owner_user_id'],channel_id=F['channel'])
            row['channel_id'if field=='channel'else field]='different'
            connection.execute(RagChatJob.__table__.insert().values(id=uuid4(),job_key=uuid4().hex,kind='answer',question_message_id=field,state='uncertain',**row))
    monkeypatch.setattr(s,'engine_owned',lambda:engine);s.assert_own_channel_ready(F)


def test_r3_stops_before_any_signed_request(monkeypatch):
    monkeypatch.setattr(s,'snapshot',lambda *args:{'resources':[]})
    def blocked(value):assert value['question_message_id']=='synthetic-deleted-grounding-r3-question';raise v.Refused()
    monkeypatch.setattr(s,'assert_own_channel_ready',blocked)
    seen=[];monkeypatch.setattr(s,'signed',lambda *args,**kwargs:seen.append(args))
    with pytest.raises(v.Refused):s.question(object(),F,'deleted',question_profile='deleted_grounding_r3')
    assert seen==[]


def test_fixed_r3_message_is_distinct():
    row=profile(F,'deleted',question_profile='deleted_grounding_r3')
    assert row['question_message_id']=='synthetic-deleted-grounding-r3-question'
    assert deterministic_job_id(row['site'],row['channel'],row['question_message_id'])!=deterministic_job_id(row['site'],row['channel'],'synthetic-deleted-grounding-r2-question')
