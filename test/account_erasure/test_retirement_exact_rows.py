"""SQL collation candidates never broaden the byte-exact retirement target."""
from sqlalchemy import Column, Integer, String, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from scr.stores.access.retirement_exact_rows import exact_owned_rows

Base = declarative_base()


class Row(Base):
    __tablename__ = 'synthetic_owned_rows'
    id = Column(Integer, primary_key=True)
    owner_user_id = Column(String(collation='NOCASE'))
    site = Column(String(collation='NOCASE'))
    identity_epoch = Column(String(collation='NOCASE'))


def test_case_insensitive_sql_candidates_return_only_exact_locked_rows():
    engine = create_engine('sqlite://')
    try:
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine)
        with factory.begin() as session:
            session.add_all([Row(id=1, owner_user_id='owner', site='site', identity_epoch='abc'),
                             Row(id=2, owner_user_id='OWNER', site='site', identity_epoch='abc'),
                             Row(id=3, owner_user_id='owner', site='SITE', identity_epoch='abc'),
                             Row(id=4, owner_user_id='owner', site='site', identity_epoch='ABC')])
        with factory.begin() as session:
            rows = exact_owned_rows(session, Row, owner='owner', site='site', epoch='abc')
            assert [row.id for row in rows] == [1]
            for row in rows: session.delete(row)
        with factory() as session:
            assert [row.id for row in session.query(Row).order_by(Row.id)] == [2, 3, 4]
    finally:
        engine.dispose()
