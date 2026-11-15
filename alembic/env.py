"""Migrations for the RAG-owned tables, in our own standalone database.

This file previously *refused* ``--sql`` mode, on the declared ground that
every owned table kept a foreign key to the ERP-owned ``tabUser`` whose column
contract had to be verified against a live server.  That condition has been
reversed: no owned table references any ``tab*`` table, identity is stored
locally and resolved through our API, and ``alembic upgrade head`` must succeed
against an empty MariaDB schema with no ERP object present.  See the module
docstring of ``scr/DB/migration.py`` for the full statement.

Two consequences are implemented here.

1. Offline (``--sql``) mode is supported rather than refused.  Nothing in the
   schema needs a live server to be *validated* any more.  Revisions that
   introspect the live schema still cannot be rendered offline -- several
   applied ones do, and an applied revision must not be edited -- so an
   offline render has to start from a revision past those.  That is a property
   of those revisions, not a policy of this file.

2. ``suppress_external_erp_foreign_keys`` is installed for the duration of a
   migration run.  Applied revisions hard-code ``["tabUser.name"]`` as a
   foreign-key target; replaying them against our own database must not try to
   create a reference to a table that is not there, and must not edit history
   to achieve that.
"""

from logging.config import fileConfig

from sqlalchemy import create_engine
from sqlalchemy import pool

from alembic import context
from scr.DB.config import DatabaseSettings
# ``ChatEvent``, ``ModelRun`` and ``TrainingExample`` left with their tables
# (``20261016_drop_trace_tables``, M8.2): the models no longer exist, and the
# active metadata excludes the dropped tables.
from scr.DB.models import (
    Base, Chat, Message, MessageFeedback, RagChatJob,
    RetrievalResult, UserMemoryFact,
)
# Register the new auth tables without making the platform model facade import a business slice.
import scr.DB.models.browser_session  # noqa: F401
import scr.DB.models.student_feedback_event  # noqa: F401
import scr.DB.models.raven_inbox_cursor  # noqa: F401
import scr.DB.models.mobile_assistant_turn  # noqa: F401
# Slice-owned retirement data is registered here, not from the platform facade.
import scr.DB.models.checkpoint_ownership  # noqa: F401
import scr.DB.models.private_upload_reservation  # noqa: F401
import scr.DB.models.question_image_reservation  # noqa: F401
import scr.DB.models.retirement_raven_manifest  # noqa: F401
import scr.DB.models.retirement_semantic_receipt  # noqa: F401
import scr.DB.models.retirement_checkpoint_receipt  # noqa: F401
import scr.DB.models.retirement_sql_receipt  # noqa: F401
import scr.DB.models.retirement_trace  # noqa: F401
from scr.DB.migration import (
    active_metadata, include_name, include_object, suppress_external_erp_foreign_keys,
)

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
#
# ``disable_existing_loggers`` must stay False.  ``fileConfig`` defaults it to
# True, which sets ``disabled = True`` on every logger that already exists in
# this interpreter and is not named in ``alembic.ini`` -- and ``alembic.ini``
# names only ``root``, ``sqlalchemy`` and ``alembic``.  A migration run inside
# a process that has already imported the application therefore used to
# silence all of this project's loggers, ``rag.identity.retirement`` among
# them.  That logger emits the identity-retirement audit record, which is the
# entire reason the retirement mechanism exists: it replaced fourteen foreign
# keys into the ERP-owned ``tabUser`` whose ``ON DELETE CASCADE`` deleted our
# rows with no record anyone could point at.  Losing the record restores
# exactly that invisibility, and it does so silently, because a disabled
# logger raises nothing.  The same default also silenced ``rag.api``,
# ``rag.metrics``,
# ``rag.library.api``, ``raven.chat_service``, ``raven.job_service`` and the
# uvicorn namespaces; one keyword restores all of them, so no logger is
# rescued at another's expense.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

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
    """Render DDL without connecting, for review or for a DBA to apply.

    The URL is still read through ``DatabaseSettings`` so the rendered script
    is dialect-correct for MariaDB, but no connection is opened.  Credentials
    never reach the output: Alembic uses the URL only to select a dialect.
    """

    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_name=include_name,
        include_object=include_object,
        version_table=VERSION_TABLE,
        compare_type=True,
    )
    restore = suppress_external_erp_foreign_keys()
    try:
        with context.begin_transaction():
            context.run_migrations()
    finally:
        restore()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = create_engine(
        _database_url(), poolclass=pool.NullPool, pool_pre_ping=True, hide_parameters=True
    )
    restore = suppress_external_erp_foreign_keys()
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
        restore()
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
