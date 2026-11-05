"""``MobileAssistantTurn`` (WS3): one identity column, no free text, unique per (student, request_id)."""
from __future__ import annotations

import sqlalchemy as sa

from scr.DB.external_user import ERP_USER_NAME
from scr.DB.models.base import Base
from scr.DB.models.mobile_assistant_turn import MOBILE_ASSISTANT_TURN_TABLE, MobileAssistantTurn


def test_the_model_is_registered_with_its_owned_table_name() -> None:
    assert MobileAssistantTurn.__tablename__ == MOBILE_ASSISTANT_TURN_TABLE == "rag_mobile_assistant_turns"
    assert Base.metadata.tables[MOBILE_ASSISTANT_TURN_TABLE] is MobileAssistantTurn.__table__


def test_the_owner_is_the_only_identity_and_nothing_stores_student_text() -> None:
    dialect = sa.dialects.mysql.dialect()
    identity = str(ERP_USER_NAME.compile(dialect=dialect))
    identities = set()
    for column in MobileAssistantTurn.__table__.columns:
        compiled = str(column.type.compile(dialect=dialect))
        if compiled == identity:
            identities.add(column.name)
        assert not compiled.startswith(("TEXT", "LONGTEXT", "MEDIUMTEXT", "JSON")), column.name
    assert identities == {"owner_user_id"}
    assert {column.name for column in MobileAssistantTurn.__table__.columns if column.nullable} == {"lesson", "conversation_id"}


def test_a_request_id_is_unique_per_student_and_turns_list_by_time() -> None:
    table = MobileAssistantTurn.__table__
    unique = [tuple(column.name for column in constraint.columns)
              for constraint in table.constraints if isinstance(constraint, sa.UniqueConstraint)]
    assert unique == [("owner_user_id", "request_id")]
    assert [tuple(column.name for column in index.columns) for index in table.indexes] == [
        ("owner_user_id", "created_at", "job_id")
    ]
    assert not any(column.foreign_keys for column in table.columns)
