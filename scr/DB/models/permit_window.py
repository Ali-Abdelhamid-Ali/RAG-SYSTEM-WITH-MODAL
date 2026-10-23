"""Versioned permit CHECK DDL and a read-only, fail-closed serving preflight."""
from __future__ import annotations

import re

from sqlalchemy import Boolean, inspect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement

from contracts.assistant_v2.models import OPERATION_PERMIT_TTL_MS, RUNNER_PERMIT_TTL_MS

PERMIT_SCHEMA_REVISION = "20261023_permit_window"
PERMIT_WINDOW_CHECK = "v2_permit_max_window"
# A contract change needs a new reviewed migration, never a changed old revision.
if (RUNNER_PERMIT_TTL_MS, OPERATION_PERMIT_TTL_MS) != (30_000, 1_000):
    raise RuntimeError("permit_window_contract_changed: add a migration before changing the serving window")


def elapsed_microseconds(dialect):
    if dialect in {"mysql", "mariadb"}:
        return "TIMESTAMPDIFF(MICROSECOND, issued_at, start_before)"
    if dialect == "postgresql":
        return "EXTRACT(EPOCH FROM (start_before - issued_at)) * 1000000"
    if dialect == "sqlite":
        # Avoid julianday floating point rounding at the security boundary.
        def micros(column):
            return (f"(CAST(strftime('%s', substr({column}, 1, 19)) AS INTEGER) * 1000000 + "
                    f"CAST(substr(substr({column}, 21) || '000000', 1, 6) AS INTEGER))")
        return f"({micros('start_before')} - {micros('issued_at')})"
    raise RuntimeError("permit_window_dialect_unsupported")


def permit_window_sql(dialect, *, legacy=False):
    ceiling = str(OPERATION_PERMIT_TTL_MS * 1000) if legacy else (
        f"CASE WHEN stage IN ('scope', 'text-rerank') THEN {RUNNER_PERMIT_TTL_MS * 1000} "
        f"ELSE {OPERATION_PERMIT_TTL_MS * 1000} END")
    return f"{elapsed_microseconds(dialect)} <= {ceiling}"


class PermitWindow(FunctionElement):
    """Dialect-aware SQL expression shared by metadata and the migration."""

    type = Boolean()
    inherit_cache = False


@compiles(PermitWindow)
def compile_permit_window(_element, compiler, **_kwargs):
    return permit_window_sql(compiler.dialect.name)


def _normalized(clause):
    return re.sub(r"[\s`()]+", "", clause).lower()


def validate_permit_schema(connection):
    """Inspect the actual CHECK, not just an Alembic stamp; never modify rows."""
    dialect = connection.dialect.name
    try:
        checks = inspect(connection).get_check_constraints("rag_stage_permits")
    except Exception:  # noqa: BLE001 -- expose only a fixed, content-free startup reason
        raise RuntimeError("permit_window_schema_unreadable: migrate before serving") from None
    actual = next((c["sqltext"] for c in checks if c["name"] == PERMIT_WINDOW_CHECK), "")
    if _normalized(actual) != _normalized(permit_window_sql(dialect)):
        observed = "1000ms" if _normalized(actual) == _normalized(permit_window_sql(dialect, legacy=True)) else "missing_or_unrecognized"
        raise RuntimeError(
            f"permit_window_schema_incompatible: schema_runner_window={observed} "
            f"required_runner_window={RUNNER_PERMIT_TTL_MS}ms "
            f"required_operation_window={OPERATION_PERMIT_TTL_MS}ms; "
            f"run alembic upgrade {PERMIT_SCHEMA_REVISION} before serving")
