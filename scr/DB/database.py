"""Explicit SQLAlchemy engine and session-factory construction."""

from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from .config import DatabaseSettings


def create_database_engine(settings: DatabaseSettings) -> Engine:
    """Build a bounded MariaDB engine without exposing bind parameters in logs."""

    settings.validate()
    return create_engine(
        settings.database_url,
        pool_size=settings.pool_size,
        max_overflow=settings.max_overflow,
        pool_timeout=settings.pool_timeout,
        pool_recycle=settings.pool_recycle,
        pool_pre_ping=True,
        hide_parameters=True,
        # Each repository transaction is short and may retry a deterministic
        # Raven event.  READ COMMITTED avoids InnoDB's stale snapshot/write
        # conflict (error 1020) after another request inserts that same UUID.
        isolation_level="READ COMMITTED",
    )


def create_session_factory(
    settings: DatabaseSettings | None = None,
) -> sessionmaker[Session]:
    """Return a factory; no network connection opens until a session is used."""

    active = settings or DatabaseSettings.from_environment()
    return sessionmaker(
        bind=create_database_engine(active),
        autoflush=False,
        expire_on_commit=False,
    )


def get_db(session_factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    """Optional framework dependency that closes a caller-provided session."""

    session = session_factory()
    try:
        yield session
    finally:
        session.close()
