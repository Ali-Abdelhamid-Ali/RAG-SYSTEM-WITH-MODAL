"""The locally owned student-identity key, and the retired ERP FK contract.

Identity is resolved through our API, not through a foreign key
--------------------------------------------------------------
``ERP_USER_NAME`` is the column type every owned table uses to *store* a
student or moderator identity.  Its width and collation are deliberately
byte-for-byte what Frappe uses for ``tabUser.name`` -- ``varchar(140)``
``utf8mb4_unicode_ci`` -- so the values already persisted keep working and
nothing has to be re-keyed.  That compatibility is the only thing the two
schemas now share: the type is declared here, in our own database, and no
owned table references ``tabUser`` (or any other ``tab*`` table) any more.

The authority for "is this a real student, and may they see this channel" is
``scr/integrations/`` -- the Raven anti-corruption layer -- which resolves the
identity through our API before a write reaches this package.  A row whose
identity column is set is therefore an assertion that the API resolved it at
write time, not a database-enforced reference.

What this module still provides, and why
----------------------------------------
* ``ERP_USER_NAME`` / ``IDENTITY_USER_KEY`` -- the stored key type.  The first
  name is retained because applied Alembic revisions import it by that name
  and must not be edited; the second is what new code should read.
* ``external_user_table`` -- a *reference-only* DDL description of the one ERP
  column this project's values are compatible with.  It lives in its own
  ``MetaData``, is never passed to ``create_all`` or Alembic, and is no longer
  an FK target.  It survives because tests use it to build a Frappe-shaped
  fixture table, and because the shape is worth stating somewhere explicit.
* ``validate_external_user_name`` / ``ensure_standard_user_name_contract`` --
  retained as an *optional operational diagnostic*.  Nothing in the schema
  path calls them any more.  They are useful for exactly one question: if a
  deployment ever again co-tenants a Frappe database, do the identity values
  in that database still match the width and collation we store?  They read
  ``information_schema`` only and never select a user record.
* ``is_external_erp_table`` -- the single predicate that says whether a table
  name belongs to the ERP rather than to us.  ``scr/DB/migration.py`` uses it
  to keep historical revisions replayable against a standalone database.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Column, MetaData, String, Table, inspect, text
from sqlalchemy.dialects import mysql


# Frappe owns every table whose name begins with this prefix.  Nothing this
# package creates, migrates, references or deletes may match it.
ERP_TABLE_PREFIX = "tab"


def is_external_erp_table(name: str | None) -> bool:
    """Return whether ``name`` is an ERP-owned table rather than one of ours."""

    return bool(name) and str(name).startswith(ERP_TABLE_PREFIX)


@dataclass(frozen=True)
class ExternalUserNameContract:
    length: int | None
    collation: str | None


# Reference-only DDL, never an FK target and never created by this package's
# metadata.  Its independent ``MetaData`` is what makes that structural rather
# than a convention: it is not reachable from ``Base.metadata``.
external_user_metadata = MetaData()
# The stored identity key.  Named ``ERP_USER_NAME`` for the applied revisions
# that import it; ``IDENTITY_USER_KEY`` is the name for new code.  The value
# space is Frappe-compatible on purpose -- see the module docstring.
ERP_USER_NAME = String(140).with_variant(
    mysql.VARCHAR(140, collation="utf8mb4_unicode_ci"), "mysql", "mariadb"
)
IDENTITY_USER_KEY = ERP_USER_NAME
external_user_table = Table(
    "tabUser",
    external_user_metadata,
    Column("name", ERP_USER_NAME, primary_key=True),
)
external_user_name = external_user_table.c.name


def ensure_standard_user_name_contract(contract: ExternalUserNameContract) -> None:
    """Optional diagnostic: does an ERP's user key still match what we store?

    Frappe's standard MariaDB schema defines ``tabUser.name`` as
    ``varchar(140)`` using ``utf8mb4_unicode_ci``, which is exactly the shape
    ``ERP_USER_NAME`` stores.  This is no longer a precondition for creating
    any table -- our schema has no foreign key into the ERP -- but a mismatch
    still means identity strings resolved from that ERP could be truncated or
    compared under a different collation than the one we index on, so the
    check is kept and still fails closed when it is called.
    """

    if contract.length != 140 or contract.collation != "utf8mb4_unicode_ci":
        raise RuntimeError(
            "tabUser.name is not the supported Frappe varchar(140) "
            "utf8mb4_unicode_ci contract; add an explicit ERP mapping before "
            "creating RAG chat tables."
        )


def validate_external_user_name(connection) -> None:
    """Verify a co-tenanted ERP's user key, if there is one.  Metadata only.

    This used to be a *precondition*: it raised unless ``tabUser`` was present,
    and ``20260926_chat_history`` calls it before creating the first table.
    That is what made a standalone deployment impossible, and the condition has
    been reversed -- our schema has no foreign key into the ERP and must create
    cleanly in a database with no ERP object at all.  An applied revision is
    never edited, so the behaviour moved here instead:

    * **No ``tabUser``** -- nothing to verify, and nothing to refuse.  Our
      identity column is ours; its values come from our API.  Returns quietly.
    * **``tabUser`` present** -- this is a co-tenanted database, so the one
      question worth asking is still asked and still fails closed: does that
      ERP's user key have the width and collation our column stores?  A
      mismatch means identities resolved from it could be truncated, or
      compared under a different collation than the one we index on.

    It reads ``information_schema`` only and never selects a user record.
    """

    if not inspect(connection).has_table("tabUser"):
        return

    row = connection.execute(
        text(
            "SELECT CHARACTER_MAXIMUM_LENGTH, COLLATION_NAME "
            "FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tabUser' "
            "AND COLUMN_NAME = 'name'"
        )
    ).one_or_none()
    if row is None:
        raise RuntimeError("ERP column tabUser.name is required before creating RAG chat tables")
    ensure_standard_user_name_contract(
        ExternalUserNameContract(length=row[0], collation=row[1])
    )
