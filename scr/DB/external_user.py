"""Validation for the ERP-owned Frappe user key used by the chat FK."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Column, MetaData, String, Table, inspect, text
from sqlalchemy.dialects import mysql


@dataclass(frozen=True)
class ExternalUserNameContract:
    length: int | None
    collation: str | None


# This is an explicit DDL reference, not an ORM model.  Its independent
# metadata is never passed to create_all or Alembic, so this package cannot
# create or manage ERP users while its Column object still resolves the FK.
external_user_metadata = MetaData()
ERP_USER_NAME = String(140).with_variant(
    mysql.VARCHAR(140, collation="utf8mb4_unicode_ci"), "mysql", "mariadb"
)
external_user_table = Table(
    "tabUser",
    external_user_metadata,
    Column("name", ERP_USER_NAME, primary_key=True),
)
external_user_name = external_user_table.c.name


def ensure_standard_user_name_contract(contract: ExternalUserNameContract) -> None:
    """Fail closed until a custom ERP mapping is explicitly adapted.

    Frappe's standard MariaDB schema defines ``tabUser.name`` as
    ``varchar(140)`` using ``utf8mb4_unicode_ci``.  A different type or
    collation must be reviewed before it becomes an FK target.
    """

    if contract.length != 140 or contract.collation != "utf8mb4_unicode_ci":
        raise RuntimeError(
            "tabUser.name is not the supported Frappe varchar(140) "
            "utf8mb4_unicode_ci contract; add an explicit ERP mapping before "
            "creating RAG chat tables."
        )


def validate_external_user_name(connection) -> None:
    """Read metadata only; never queries ERP user records."""

    if not inspect(connection).has_table("tabUser"):
        raise RuntimeError("ERP table tabUser is required before creating RAG chat tables")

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
