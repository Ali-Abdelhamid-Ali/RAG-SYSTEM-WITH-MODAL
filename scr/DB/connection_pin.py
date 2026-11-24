"""Reuse one pooled connection across a database-only stretch (plan 2026-11-23, Part 3 (أ)).

Every ``with session_factory() as session`` checks a connection out of the
pool, and every checkout costs a pre-ping and a reset ``ROLLBACK`` on return.
Measured per question: about 49 checkouts against about 102 statements, so
roughly half of the round trips are checkout overhead.

``PinnableSessionFactory`` wraps the shared ``sessionmaker``.  Outside a pin
scope it is exactly the wrapped factory.  Inside ``pinned()`` /
``pinned_async()`` each new session is bound to one connection held for the
scope, so the stretch pays one checkout:

* Every session still owns its own transaction: it begins on the pinned
  connection and commits or rolls back exactly as before, so fences and lease
  checks keep their commit points.  A session is handed the connection only
  when no transaction is open on it; otherwise, and when another thread is
  using it, the caller gets an ordinary pooled session.
* An exception inside a session, an invalidated connection, or a transaction
  left open discards the pinned connection; the next session checks out a
  fresh, pre-pinged one.
* A scope must wrap database work only -- never a call to the model gateway,
  Frappe, Qdrant or Redis, or the connection would sit idle in the pool's
  budget while that call waits.  The scope's lifetime is logged
  (``stage_end`` / ``db_connection_pin``), so a stretch that held a connection
  for longer than its own SQL shows up.
* Explicit connection work (``GET_LOCK``, ``AUTOCOMMIT``) stays outside any
  scope by construction: callers that pass factory arguments get the plain
  factory.

``RAVEN_DB_CONNECTION_PIN_ENABLED`` (default false) turns scopes on; off, a
scope is a no-op and the factory never pins.
"""

from __future__ import annotations

import threading
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import anyio
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, sessionmaker

from scr.observability import log_metric

__all__ = [
    "CONNECTION_PIN_ENABLED_ENV",
    "ConnectionPinSettings",
    "PinnableSessionFactory",
    "pin_scope_active",
]

CONNECTION_PIN_ENABLED_ENV = "RAVEN_DB_CONNECTION_PIN_ENABLED"
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"", "0", "false", "no", "off"})


@dataclass(frozen=True, slots=True)
class ConnectionPinSettings:
    """Whether pin scopes reuse a connection (off: every session checks out its own)."""

    enabled: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError(f"{CONNECTION_PIN_ENABLED_ENV} must be a boolean")

    @classmethod
    def from_environment(cls, environment: Mapping[str, str] | None = None) -> "ConnectionPinSettings":
        import os

        raw = (environment if environment is not None else os.environ).get(CONNECTION_PIN_ENABLED_ENV, "")
        value = raw.strip().lower()
        if value in _TRUE:
            return cls(enabled=True)
        if value in _FALSE:
            return cls(enabled=False)
        raise ValueError(f"{CONNECTION_PIN_ENABLED_ENV} must be true or false")


class _PinScope:
    """One held connection, lent to one session at a time."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._connection: Connection | None = None
        self._lent = threading.Lock()
        self._opened = time.monotonic()
        self.sessions = 0
        self.checkouts = 0

    def lend(self) -> Connection | None:
        """The pinned connection, or ``None`` when another session holds it (use a pooled one)."""

        if not self._lent.acquire(blocking=False):
            return None
        try:
            connection = self._connection
            if connection is not None and (
                connection.closed or connection.invalidated or connection.in_transaction()
            ):
                self._discard()
                connection = None
            if connection is None:
                connection = self._engine.connect()
                self._connection = connection
                self.checkouts += 1
            self.sessions += 1
            return connection
        except BaseException:
            self._lent.release()
            raise

    def give_back(self, *, failed: bool) -> None:
        try:
            connection = self._connection
            if failed or connection is None or connection.invalidated or connection.in_transaction():
                self._discard()
        finally:
            self._lent.release()

    def _discard(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            with suppress(Exception):
                connection.close()

    def close(self) -> None:
        # A session that was never closed keeps the lock; its connection is
        # still returned here, exactly as a leaked pooled session's would be.
        held = self._lent.acquire(timeout=1.0)
        try:
            self._discard()
        finally:
            if held:
                self._lent.release()
        if self.sessions:
            log_metric(
                "stage_end", stage="db_connection_pin", outcome="success",
                duration_ms=int((time.monotonic() - self._opened) * 1000),
                count=self.sessions, attempts=self.checkouts,
            )


_SCOPE: ContextVar[_PinScope | None] = ContextVar("rag_db_connection_pin", default=None)


def pin_scope_active() -> bool:
    """``True`` inside a pin scope (tests use it to prove no remote call runs inside one)."""

    return _SCOPE.get() is not None


class _PinnedSession(Session):
    """A session on the scope's connection; closing it lends the connection back."""

    def __init__(self, scope: _PinScope, connection: Connection, **options: Any) -> None:
        super().__init__(bind=connection, **options)
        self._pin_scope: _PinScope | None = scope
        self._pin_failed = False

    def __exit__(self, type_: Any, value: Any, traceback: Any) -> None:
        if type_ is not None:
            self._pin_failed = True
        super().__exit__(type_, value, traceback)

    def close(self) -> None:
        scope, self._pin_scope = self._pin_scope, None
        failed = self._pin_failed
        try:
            super().close()
        except BaseException:
            failed = True
            raise
        finally:
            if scope is not None:
                scope.give_back(failed=failed)


class PinnableSessionFactory:
    """The shared ``sessionmaker``, able to pin one connection for a database-only stretch."""

    def __init__(self, factory: sessionmaker[Session], settings: ConnectionPinSettings | None = None) -> None:
        self._factory = factory
        self._settings = settings or ConnectionPinSettings()
        self._options = {key: value for key, value in factory.kw.items() if key != "bind"}

    @property
    def kw(self) -> dict[str, Any]:
        return self._factory.kw

    @property
    def enabled(self) -> bool:
        return self._settings.enabled

    def begin(self) -> Any:
        return self._factory.begin()

    def __call__(self, **options: Any) -> Session:
        scope = _SCOPE.get()
        if scope is None or options:
            return self._factory(**options)
        connection = scope.lend()
        if connection is None:
            return self._factory()
        try:
            return _PinnedSession(scope, connection, **self._options)
        except BaseException:
            scope.give_back(failed=True)
            raise

    @contextmanager
    def pinned(self) -> Iterator[None]:
        """Pin one connection for this (synchronous) stretch; nested scopes reuse the outer one."""

        if not self._settings.enabled or _SCOPE.get() is not None:
            yield
            return
        scope = _PinScope(self._factory.kw["bind"])
        token = _SCOPE.set(scope)
        try:
            yield
        finally:
            _SCOPE.reset(token)
            scope.close()

    @asynccontextmanager
    async def pinned_async(self) -> AsyncIterator[None]:
        """The same for an async stretch whose database calls run in worker threads.

        The scope is visible inside ``anyio.to_thread.run_sync`` (it copies the
        context).  The connection is returned from a worker thread, since that
        is a blocking ``ROLLBACK``.
        """

        if not self._settings.enabled or _SCOPE.get() is not None:
            yield
            return
        scope = _PinScope(self._factory.kw["bind"])
        token = _SCOPE.set(scope)
        try:
            yield
        finally:
            _SCOPE.reset(token)
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(scope.close)
