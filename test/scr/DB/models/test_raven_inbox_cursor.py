"""``RavenInboxCursor`` (WS2): operational state only -- no identity column, no free text."""
from __future__ import annotations

import sqlalchemy as sa

from scr.DB.external_user import ERP_USER_NAME
from scr.DB.models.base import Base
from scr.DB.models.raven_inbox_cursor import RAVEN_INBOX_CURSOR_TABLE, RavenInboxCursor


def test_the_model_is_registered_with_its_owned_table_name() -> None:
    assert RavenInboxCursor.__tablename__ == RAVEN_INBOX_CURSOR_TABLE == "rag_raven_inbox_cursors"
    assert Base.metadata.tables[RAVEN_INBOX_CURSOR_TABLE] is RavenInboxCursor.__table__


def test_no_column_is_an_identity_or_a_text_body() -> None:
    dialect = sa.dialects.mysql.dialect()
    identity = str(ERP_USER_NAME.compile(dialect=dialect))
    for column in RavenInboxCursor.__table__.columns:
        compiled = str(column.type.compile(dialect=dialect))
        assert compiled != identity, column.name
        if column.name == "scan_json":
            # A validated ChannelScan continuation, stored off-page to avoid
            # the inline row-size limit; no student text or identity fields.
            assert compiled == "TEXT"
        else:
            assert not compiled.startswith(("TEXT", "LONGTEXT", "MEDIUMTEXT", "JSON")), column.name
    nullable = {column.name for column in RavenInboxCursor.__table__.columns if column.nullable}
    assert nullable == {"cursor_message_id", "lease_owner", "lease_expires_at", "scan_json", "reply_key",
                        "reply_channel_id", "delivery_state", "delivery_final_started"}
