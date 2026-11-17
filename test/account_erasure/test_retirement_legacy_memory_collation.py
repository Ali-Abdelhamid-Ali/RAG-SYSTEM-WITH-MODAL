"""Database collation aliases are not silently treated as exact ownership."""
from uuid import uuid4
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateTable
from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.stores.access import StudentAccessContext
from scr.stores.access.retirement_legacy_memory import legacy_states


def test_case_insensitive_sql_does_not_merge_other_owner_or_site():
    engine = create_engine('sqlite://')
    try:
        ddl = str(CreateTable(UserMemoryFact.__table__).compile(engine))
        ddl = ddl.replace('user_id VARCHAR(140)', 'user_id VARCHAR(140) COLLATE NOCASE')
        ddl = ddl.replace('raven_site VARCHAR(255)', 'raven_site VARCHAR(255) COLLATE NOCASE')
        with engine.begin() as connection:
            connection.exec_driver_sql(ddl)
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory.begin() as session:
            for owner, site, channel in (('student@example.com', 'site', 'one'),
                                          ('Student@example.com', 'site', 'two'),
                                          ('student@example.com', 'SITE', 'three')):
                ChatMemoryRepository(session).ensure_native_conversation_state(
                    access=StudentAccessContext(user_id=owner, role='student', course_offering_ids=()),
                    state_id=uuid4(), site=site, channel_id=channel, enable_default_title=False)
        with factory.begin() as session:
            rows = legacy_states(session, owner='student@example.com', site='site')
            assert [row.raven_channel_id for row in rows] == ['one']
    finally:
        engine.dispose()
