"""Bounded lifecycle for the pinned LangGraph MySQL checkpointer.

Checkpoint tables are installed explicitly by the deployment setup command.
The request path never creates tables or resumes a model-generation graph.
"""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from importlib.metadata import version
import json
from typing import Iterator

from langgraph.checkpoint.mysql.pymysql import PyMySQLSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from sqlalchemy import Engine

_MYSQL_CHECKPOINT_VERSION = version("langgraph-checkpoint-mysql")

class NativePyMySQLSaver(PyMySQLSaver):
    """Pinned vendor saver with byte-exact checkpoint channel identity.

    MariaDB 11.8 can assign JSON_TABLE's explicit utf8mb4 channel a different
    default collation than an existing database's checkpoint_blobs.channel.
    Protocol channel identifiers require exact bytes, not collation equality.
    Keep the vendor query otherwise unchanged and fail on upstream drift.
    """

    @staticmethod
    def _select_sql(where: str) -> str:
        if _MYSQL_CHECKPOINT_VERSION != "3.0.0":
            raise RuntimeError("native checkpoint package version changed")
        query = PyMySQLSaver._select_sql(where)
        original = "on bl.channel = channel_versions.channel"
        if query.count(original) != 1:
            raise RuntimeError("pinned native checkpoint query contract changed")
        return query.replace(original, "on BINARY bl.channel = BINARY channel_versions.channel", 1)


def memory_thread_prefix(*, owner_user_id: str, site: str, channel_id: str) -> str:
    if any(not isinstance(value, str) or not value for value in (owner_user_id, site, channel_id)):
        raise ValueError("native memory scope is required")
    scope = json.dumps(["raven-memory-v1", owner_user_id, site, channel_id], separators=(",", ":"))
    return "raven-memory-" + sha256(scope.encode()).hexdigest() + ":"


def memory_thread_id(*, owner_user_id: str, site: str, channel_id: str, selection_epoch: int) -> str:
    if type(selection_epoch) is not int or selection_epoch < 0:
        raise ValueError("native memory selection epoch is invalid")
    return memory_thread_prefix(owner_user_id=owner_user_id, site=site, channel_id=channel_id) + str(selection_epoch)


class NativeMySQLCheckpoints:
    def __init__(self, session_factory) -> None:
        engine = getattr(session_factory, "kw", {}).get("bind")
        if not isinstance(engine, Engine) or engine.dialect.name not in {"mysql", "mariadb"}:
            raise ValueError("native checkpoints require the existing MariaDB engine")
        self._engine = engine

    @contextmanager
    def open(self) -> Iterator[PyMySQLSaver]:
        # Reuse the existing configured engine/tunnel; never rebuild a DSN or
        # log credentials. A saver owns only this checked-out connection.
        with self._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            yield NativePyMySQLSaver(
                connection.connection.driver_connection,
                serde=JsonPlusSerializer(pickle_fallback=False, allowed_json_modules=None, allowed_msgpack_modules=None),
            )

    @staticmethod
    def purge_other_epochs(saver: PyMySQLSaver, *, prefix: str, current_thread: str) -> None:
        # Only server-derived opaque scope prefixes enter this query. Purging
        # through the library removes checkpoint metadata, blobs, and writes.
        with saver.conn.cursor() as cursor:
            cursor.execute("SELECT DISTINCT thread_id FROM checkpoints WHERE thread_id LIKE %s AND thread_id <> %s", (prefix + "%", current_thread))
            obsolete = [row[0] for row in cursor.fetchall()]
        current_epoch = int(current_thread.removeprefix(prefix))
        for thread in obsolete:
            suffix = thread.removeprefix(prefix)
            if thread.startswith(prefix) and suffix.isdecimal() and int(suffix) < current_epoch:
                saver.delete_thread(thread)

    def setup(self) -> None:
        """Explicit deployment-only vendor migrations; never called by a turn."""
        with self.open() as saver:
            saver.setup()

    def check_ready(self) -> None:
        NativePyMySQLSaver._select_sql("WHERE 1 = 0")
        with self.open() as saver:
            with saver.conn.cursor() as cursor:
                cursor.execute("SELECT MAX(v) FROM checkpoint_migrations")
                row = cursor.fetchone()
            if row is None or row[0] != len(saver.MIGRATIONS) - 1:
                raise ValueError("native checkpoint schema setup is required")
