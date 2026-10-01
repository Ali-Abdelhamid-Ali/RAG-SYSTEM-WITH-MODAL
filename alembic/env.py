"""Online-only migrations for the RAG-owned chat tables."""

from logging.config import fileConfig

from sqlalchemy import create_engine
from sqlalchemy import pool

from alembic import context
from scr.DB.config import DatabaseSettings
from scr.DB.models import (
    Base, Chat, ChatEvent, Message, MessageFeedback, ModelRun, RagChatJob,
    RetrievalResult, TrainingExample, UserMemoryFact,
)
from scr.DB.migration import active_metadata, include_name, include_object

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Keep compatibility models in Base.metadata for historical fixtures, while
# excluding retired projections from live Alembic comparison.
target_metadata = active_metadata(Base.metadata)
VERSION_TABLE = "rag_alembic_version"

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def _database_url() -> str:
    """Load the validated DB-only configuration without exposing credentials."""

    return DatabaseSettings.from_environment().database_url


def run_migrations_offline() -> None:
    raise RuntimeError(
        "Offline migrations are unsupported: tabUser.name requires live ERP validation."
    )


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = create_engine(
        _database_url(), poolclass=pool.NullPool, pool_pre_ping=True, hide_parameters=True
    )
    try:
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                include_name=include_name,
                include_object=include_object,
                version_table=VERSION_TABLE,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
