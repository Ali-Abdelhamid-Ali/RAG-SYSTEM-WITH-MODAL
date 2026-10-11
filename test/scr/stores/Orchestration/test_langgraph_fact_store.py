"""Durable, authorized Store reads through real LangGraph runtime injection."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from typing import TypedDict
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.store.base import GetOp, Item, PutOp, SearchItem
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.stores.access.backend_client import StudentAccessContext
from scr.stores.Orchestration.langgraph_fact_store import NativeApprovedFactStore


OWNER = StudentAccessContext("synthetic.student@example.invalid", "student", ())
OTHER = StudentAccessContext("synthetic.reviewer@example.invalid", "student", ())


# `user_memory_facts` carries, on MariaDB only, the two row triggers that
# enforce the owner XOR predicate (`rag_memory_facts_owner_insert` and
# `..._owner_update`) plus a foreign key onto the ERP user table and
# microsecond `DATETIME(6)` columns whose precision the expiry and ordering
# assertions below depend on.  A SQLite file built from ORM metadata has the
# CHECK constraint but none of the triggers, no foreign-key enforcement and
# second-resolution `CURRENT_TIMESTAMP`, so it could not show what production
# stores.  The whole module now runs on the guarded disposable MariaDB schema.
#
# `test_unsupported_or_unowned_operations_open_no_sql` is pure authorization
# logic -- its subject is that no statement is emitted at all -- and would be
# just as valid in memory.  It shares this one fixture rather than earning a
# second, parallel harness; on MariaDB it additionally proves the real driver
# issues nothing.
pytestmark = pytest.mark.non_rag_mariadb


@pytest.fixture
def factory(migrated_native_schema):
    """Session factory on the guarded disposable MariaDB schema.

    Every helper below opens short `with factory() as session, session.begin()`
    blocks, so no transaction outlives its block; an abandoned one would hold
    MariaDB row locks and make the outer fixture's cleanup wait out
    `innodb_lock_wait_timeout`.
    """

    return sessionmaker(migrated_native_schema)


def store(factory, *, owner=OWNER, site="synthetic.test", channel="thread-a"):
    return NativeApprovedFactStore(factory, access=owner, site=site, channel_id=channel)


def approve(factory, *, owner=OWNER, site="synthetic.test", content="Use concise explanations.", fact_id=None):
    fact_id = fact_id or uuid4()
    with factory() as session, session.begin():
        ChatMemoryRepository(session).add_native_approved_fact(
            access=owner, fact_id=fact_id, content=content,
            source=RavenMessageRef(owner_user_id=owner.user_id, site=site,
                channel_id="thread-a", message_id=f"source-{fact_id.hex}"),
        )
    return fact_id


def lifecycle(factory):
    fact_id = approve(factory)
    approve(factory, owner=OTHER, content="Another student's fact.")
    approve(factory, site="another.test", content="Another site's fact.")
    first = store(factory)
    # New objects and SQL sessions see existing rows in another conversation.
    second = store(factory, channel="thread-b")
    items = second.search(second.namespace, limit=24)
    assert [item.key for item in items] == [str(fact_id)]
    assert isinstance(items[0], SearchItem)
    assert items[0].value == {"kind": "preference", "content": "Use concise explanations."}
    assert items[0].created_at == items[0].updated_at
    assert items[0].score is None
    assert isinstance(first.get(first.namespace, str(fact_id)), Item)
    assert store(factory, owner=OTHER).get(store(factory, owner=OTHER).namespace, str(fact_id)) is None
    assert store(factory, site="another.test").get(store(factory, site="another.test").namespace, str(fact_id)) is None
    expiry = datetime.now(UTC) + timedelta(days=1)
    with factory() as session, session.begin():
        ChatMemoryRepository(session).set_native_fact_expiry(
            access=OWNER, site=first.site, fact_id=fact_id,
            expires_at=expiry,
        )
    with patch("scr.DB.crud.memory.utc_now", return_value=(expiry + timedelta(seconds=1)).replace(tzinfo=None)):
        assert second.search(second.namespace) == []
        assert second.get(second.namespace, str(fact_id)) is None
    with factory() as session, session.begin():
        ChatMemoryRepository(session).set_native_fact_expiry(
            access=OWNER, site=first.site, fact_id=fact_id, expires_at=None,
        )
    assert first.get(first.namespace, str(fact_id)) is not None
    with factory() as session, session.begin():
        ChatMemoryRepository(session).delete_native_fact(access=OWNER, site=first.site, fact_id=fact_id)
    assert first.get(first.namespace, str(fact_id)) is None
    assert second.search(second.namespace) == []
    assert second.list_namespaces() == []


def test_mariadb_existing_rows_cross_thread_isolation_expiry_and_delete(factory):
    """The former SQLite twin of this test ran the same `lifecycle` body; with
    the module fixture on MariaDB the two became one test on one backend."""

    lifecycle(factory)


def test_actual_graph_runtime_store_and_async_reads(factory):
    fact_id = approve(factory)
    bound = store(factory, channel="new-thread")
    class State(TypedDict):
        facts: list[str]
    async def load(state: State, runtime: Runtime):
        assert runtime.store is bound
        items = await runtime.store.asearch(bound.namespace, limit=24)
        return {"facts": [item.value["content"] for item in items]}
    graph = StateGraph(State)
    graph.add_node("load", load)
    graph.add_edge(START, "load")
    graph.add_edge("load", END)
    compiled = graph.compile(store=bound)
    assert asyncio.run(compiled.ainvoke({"facts": []})) == {"facts": ["Use concise explanations."]}
    assert asyncio.run(bound.aget(bound.namespace, str(fact_id))).key == str(fact_id)
    assert asyncio.run(bound.alist_namespaces()) == [bound.namespace]


@pytest.mark.parametrize("operation", ["put", "delete", "mixed", "query", "filter", "ttl", "namespace"])
def test_unsupported_or_unowned_operations_open_no_sql(factory, operation):
    bound = store(factory)
    statements = []
    event.listen(factory.kw["bind"], "before_cursor_execute", lambda *args: statements.append(args[2]))
    key = str(uuid4())
    actions = {
        "put": lambda: bound.put(bound.namespace, key, {"content": "unapproved"}),
        "delete": lambda: bound.delete(bound.namespace, key),
        "mixed": lambda: bound.batch([GetOp(bound.namespace, key, False), PutOp(bound.namespace, key, {})]),
        "query": lambda: bound.search(bound.namespace, query="remember me"),
        "filter": lambda: bound.search(bound.namespace, filter={"kind": "preference"}),
        "ttl": lambda: bound.search(bound.namespace, refresh_ttl=True),
        "namespace": lambda: bound.search(("raven", "approved-facts", bound.site, OTHER.user_id)),
    }
    with pytest.raises((PermissionError, ValueError)):
        actions[operation]()
    assert statements == []


def test_bounded_ordering_pages_namespaces_and_immutable_binding(factory):
    ids = [approve(factory, fact_id=UUID(int=i + 1)) for i in range(24)]
    # Identical timestamps exercise the stable secondary ID ordering.
    with factory() as session, session.begin():
        from sqlalchemy import update
        session.execute(update(UserMemoryFact).values(approved_at=datetime(2026, 1, 1, tzinfo=UTC)))
    bound = store(factory)
    assert [item.key for item in bound.search(bound.namespace, limit=100)] == [str(i) for i in reversed(ids)]
    assert [item.key for item in bound.search(bound.namespace, offset=2, limit=2)] == [str(ids[-3]), str(ids[-4])]
    assert bound.search(bound.namespace, limit=0) == []
    assert bound.list_namespaces(prefix=("raven",), max_depth=2) == [("raven", "approved-facts")]
    assert bound.list_namespaces(suffix=(OWNER.user_id,)) == [bound.namespace]
    assert bound.list_namespaces(prefix=("another-owner",)) == []
    assert bound.list_namespaces(offset=1) == []
    with pytest.raises(FrozenInstanceError):
        bound.site = "another.test"
    with pytest.raises(PermissionError):
        bound.search(())
    with pytest.raises(ValueError):
        bound.list_namespaces(prefix=("*",))


@contextmanager
def _owner_triggers_suspended(factory):
    """Drop and faithfully restore the two owner triggers of this one schema.

    The row the caller needs is schema-impossible, so there is no way to write
    it while the constraint is live.  The SQLite version of this test used
    `PRAGMA ignore_check_constraints`, which has no MariaDB equivalent: a
    trigger cannot be suspended per statement.  Each trigger is therefore
    recreated from the exact `information_schema` body it was dropped with,
    in a `finally`, and the restoration is asserted -- a run that left this
    schema without its triggers would quietly stop enforcing them for every
    later test.  This touches only the guarded disposable schema.
    """

    names = ("rag_memory_facts_owner_insert", "rag_memory_facts_owner_update")
    with factory() as session:
        definitions = {
            name: session.execute(
                text(
                    "SELECT ACTION_TIMING, EVENT_MANIPULATION, EVENT_OBJECT_TABLE, ACTION_STATEMENT "
                    "FROM information_schema.TRIGGERS "
                    "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = :name"
                ),
                {"name": name},
            ).one()
            for name in names
        }
        for name in names:
            session.execute(text(f"DROP TRIGGER {name}"))
        session.commit()
    try:
        yield
    finally:
        with factory() as session:
            for name, (timing, event, table, body) in definitions.items():
                session.execute(
                    text(f"CREATE TRIGGER {name} {timing} {event} ON {table} FOR EACH ROW {body}")
                )
            session.commit()
        with factory() as session:
            restored = {
                row[0]
                for row in session.execute(
                    text(
                        "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS "
                        "WHERE TRIGGER_SCHEMA = DATABASE()"
                    )
                )
            }
        assert set(names) <= restored, "owner triggers were not restored"


def test_no_summary_or_missing_approval_is_exposed(factory):
    approved_id = approve(factory)
    invalid_id = approve(factory, content="Not an approval.")
    # An approved fact with no ``approved_at`` is schema-impossible, and on
    # MariaDB that is enforced -- not merely declared.  Prove the refusal
    # first; the SQLite fixture could only assert it in a comment.
    with pytest.raises(OperationalError, match="valid typed owner"):
        with factory() as session, session.begin():
            session.get(UserMemoryFact, invalid_id).approved_at = None
            session.flush()
    # The reader's own defence against such a row is still worth asserting,
    # so write it with the constraint explicitly suspended and restored.
    with _owner_triggers_suspended(factory):
        with factory() as session, session.begin():
            session.get(UserMemoryFact, invalid_id).approved_at = None
            session.flush()
    with factory() as session, session.begin():
        ChatMemoryRepository(session).ensure_native_conversation_state(
            access=OWNER, state_id=uuid4(), site="synthetic.test", channel_id="thread-a",
            enable_default_title=False,
        )
    bound = store(factory)
    assert [item.key for item in bound.search(bound.namespace)] == [str(approved_id)]
