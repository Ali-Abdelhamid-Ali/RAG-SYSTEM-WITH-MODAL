"""Move the student/channel identity boundary into our own database.

This is the schema half of a decision taken at the architecture level: our
tables live in a database we own, and identity is resolved through our API
rather than through a foreign key into the university's Frappe schema.

What this revision does
-----------------------
1. **Drops every foreign key from an owned table to an ERP (``tab*``) table.**
   There were fourteen, across ten active tables: nine ``ON DELETE CASCADE``,
   two ``SET NULL`` and three ``RESTRICT``.  The ``RESTRICT`` ones were the
   sharpest problem -- a ``RESTRICT`` reference from our row into
   ``tabUser.name`` means our data could refuse the university's own ``DELETE``
   of its own user, which is precisely the kind of change to their system that
   this project is not permitted to make.

   The identity *columns* and every stored value are untouched.  They keep the
   ``varchar(140)`` ``utf8mb4_unicode_ci`` shape that matches Frappe's
   ``tabUser.name``, so nothing is re-keyed and no data migration is needed for
   this step.  What changes is who enforces the reference: the Raven
   anti-corruption layer in ``scr/integrations/``, through our API, at write
   time -- not InnoDB, against a schema we must not touch.

2. **Replaces the five indexes InnoDB created implicitly for those keys.**
   MariaDB auto-creates a supporting index per foreign key, named after the
   column when no other index already covers it.  Nine of the fourteen keys
   reused an index this schema declares explicitly; five did not, and their
   anonymous index would be left behind by the drop with a name no model
   declares.  Those five are dropped and recreated under declared names
   (``ix_<table>_<role>``), which keeps autogenerate quiet and keeps the
   identity retention sweep -- the explicit replacement for the cascade, in
   ``scr.DB.migration.purge_retired_identity`` -- off a table scan.

3. **Restates ``rag_library_search_leases.expires_at`` as NOT NULL.**  Not
   cosmetic, and not part of the identity change: ``20261005_rag_library_core``
   created the column ``NOT NULL`` and a draft of
   ``20261013_library_utc_default`` listed it among its nullable columns, so
   its ``MODIFY`` relaxed the constraint.  Any schema that applied that draft
   has a search lease that is allowed to have no expiry -- which is a lease
   that never expires, and the fencing in ``scr/stores/library`` reads
   ``expires_at > now`` to decide whether a lease is live.  A ``NULL`` there is
   never live and never reclaimable: the row is invisible to both halves of
   the fence.  ``NOT NULL`` is therefore the correct value and this restores
   it.  Rows with a ``NULL`` expiry are deleted rather than given an invented
   expiry time -- an unexpiring lease is not a lease, and inventing a timestamp
   would make a dead row briefly authoritative.

Why the historical foreign keys can still be replayed
-----------------------------------------------------
Revisions up to ``20261012`` hard-code ``["tabUser.name"]``, and an applied
revision is never edited.  ``alembic/env.py`` installs
``scr.DB.migration.suppress_external_erp_foreign_keys`` for the duration of a
run, which omits exactly those constraints, so a replay from ``base`` against
an empty database never creates them.  This revision therefore has to cope with
both shapes: a database migrated before the cutover (the keys exist) and a
database created after it (they never did).  The online path reflects what is
actually there instead of assuming either.

Downgrade
---------
The downgrade restores the indexes to their pre-cutover anonymous form and
re-relaxes nothing else.  It deliberately does **not** recreate the ERP foreign
keys: they cannot be created in a standalone database at all, and recreating
them where an ERP schema does happen to be present would reintroduce the
``RESTRICT`` keys that can block the university's own deletes.  Going back to a
co-tenanted, ERP-coupled schema is a deployment decision, not a downgrade.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.external_user import is_external_erp_table
from scr.DB.migration import IDENTITY_COLUMNS, owned_table_name

revision = "20261014_local_identity_boundary"
down_revision = "20261013_library_utc_default"
branch_labels = None
depends_on = None


# ``table -> ((column, replacement index name), ...)`` for the five identity
# columns whose only index was the one InnoDB created for the dropped foreign
# key.  The other nine identity columns already lead a declared index.
_REPLACEMENT_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("user_memory_facts", "approved_by_user_id", "ix_user_memory_facts_approved_by"),
    ("training_examples", "reviewer_user_id", "ix_training_examples_reviewer"),
    ("rag_library_versions", "created_by_user_id", "ix_rag_library_versions_created_by"),
    ("rag_library_versions", "approved_by_user_id", "ix_rag_library_versions_approved_by"),
    ("rag_library_audit", "actor_user_id", "ix_rag_library_audit_actor"),
)

# The constraint names an offline (``--sql``) render has to assume, measured
# against a database migrated through the full chain.  Five were named by
# ``20260930_raven_native_refs``; the rest are InnoDB's ``<table>_ibfk_<n>``,
# which is deterministic for a given creation order but is *not* a guarantee.
# An offline script must be checked against the target's own
# ``information_schema.REFERENTIAL_CONSTRAINTS`` before it is applied.  The
# online path never uses this list -- it reflects.
_OFFLINE_KNOWN_ERP_FOREIGN_KEYS: tuple[tuple[str, str], ...] = (
    ("chat_events", "fk_chat_events_raven_owner_user_id_tab_user"),
    ("message_feedback", "fk_message_feedback_raven_owner_user_id_tab_user"),
    ("model_runs", "fk_model_runs_raven_owner_user_id_tab_user"),
    ("retrieval_results", "fk_retrieval_results_raven_owner_user_id_tab_user"),
    ("training_examples", "fk_training_examples_raven_owner_user_id_tab_user"),
    ("training_examples", "training_examples_ibfk_6"),
    ("rag_chat_jobs", "rag_chat_jobs_ibfk_1"),
    ("rag_library_audit", "rag_library_audit_ibfk_4"),
    ("rag_library_resources", "rag_library_resources_ibfk_1"),
    ("rag_library_resources", "rag_library_resources_ibfk_2"),
    ("rag_library_versions", "rag_library_versions_ibfk_2"),
    ("rag_library_versions", "rag_library_versions_ibfk_3"),
    ("user_memory_facts", "user_memory_facts_ibfk_1"),
    ("user_memory_facts", "user_memory_facts_ibfk_2"),
)

_LEASES = "rag_library_search_leases"
_UTC = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")


def _is_mariadb(bind) -> bool:
    return bind is not None and bind.dialect.name in {"mysql", "mariadb"}


def _offline() -> bool:
    return op.get_context().as_sql


def _identity_tables() -> tuple[str, ...]:
    seen: list[str] = []
    for table, _column, _rule in IDENTITY_COLUMNS:
        if table not in seen:
            seen.append(owned_table_name(table))
    return tuple(seen)


def _erp_foreign_keys(bind, table: str) -> tuple[str, ...]:
    """Reflect the foreign keys on ``table`` that point at an ERP table."""

    return tuple(
        key["name"]
        for key in sa.inspect(bind).get_foreign_keys(table)
        if key.get("name") and is_external_erp_table(key.get("referred_table"))
    )


def _index_names(bind, table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(bind).get_indexes(table) if index.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    offline = _offline()

    # 1. Drop every foreign key into the ERP.
    if offline:
        for table, name in _OFFLINE_KNOWN_ERP_FOREIGN_KEYS:
            op.drop_constraint(name, owned_table_name(table), type_="foreignkey")
    else:
        for table in _identity_tables():
            for name in _erp_foreign_keys(bind, table):
                op.drop_constraint(name, table, type_="foreignkey")

    # 2. Give the five orphaned supporting indexes declared names.
    for table, column, index_name in _REPLACEMENT_INDEXES:
        owned = owned_table_name(table)
        if offline:
            op.drop_index(column, table_name=owned)
            op.create_index(index_name, owned, [column])
            continue
        present = _index_names(bind, owned)
        # InnoDB names an auto-created foreign-key index after the column.
        if column in present and column != index_name:
            op.drop_index(column, table_name=owned)
        if index_name not in present:
            op.create_index(index_name, owned, [column])

    # 3. Repair the search-lease expiry drift described in the docstring.
    if offline or _is_mariadb(bind):
        op.execute(sa.text(f"DELETE FROM {owned_table_name(_LEASES)} WHERE expires_at IS NULL"))
        op.alter_column(
            owned_table_name(_LEASES),
            "expires_at",
            existing_type=_UTC,
            type_=mysql.DATETIME(fsp=6),
            existing_nullable=True,
            nullable=False,
            existing_server_default=None,
            server_default=None,
        )


def downgrade() -> None:
    bind = op.get_bind()
    offline = _offline()

    if offline or _is_mariadb(bind):
        op.alter_column(
            owned_table_name(_LEASES),
            "expires_at",
            existing_type=_UTC,
            type_=mysql.DATETIME(fsp=6),
            existing_nullable=False,
            nullable=True,
            existing_server_default=None,
            server_default=None,
        )

    for table, column, index_name in _REPLACEMENT_INDEXES:
        owned = owned_table_name(table)
        if offline:
            op.drop_index(index_name, table_name=owned)
            op.create_index(column, owned, [column])
            continue
        present = _index_names(bind, owned)
        if index_name in present:
            op.drop_index(index_name, table_name=owned)
        if column not in present:
            op.create_index(column, owned, [column])

    # The ERP foreign keys are deliberately not recreated -- see the module
    # docstring.  A database that needs them back is being re-coupled to the
    # university's schema, which is a deployment decision with its own review.
