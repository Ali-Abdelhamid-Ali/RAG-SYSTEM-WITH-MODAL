"""Add local-memory ownership and protected model request snapshots.

This revision changes only RAG-owned tables.  It never creates, alters, or
reads ERP user records; existing foreign keys to ``tabUser.name`` remain.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name


revision = "20260929_local_memory_prompts"
down_revision = "20260928_chat_analytics"
branch_labels = None
depends_on = None

_FACT_OWNER_CONSTRAINT = (
    "(NEW.user_id IS NOT NULL AND NEW.approved_by_user_id IS NOT NULL AND NEW.dev_session_id IS NULL) OR "
    "(NEW.user_id IS NULL AND NEW.approved_by_user_id IS NULL AND NEW.dev_session_id IS NOT NULL "
    "AND LENGTH(NEW.dev_session_id) = 64)"
)


def _fact_owner_trigger(name: str, event: str) -> str:
    return f"""
    CREATE TRIGGER {name}
    BEFORE {event} ON user_memory_facts
    FOR EACH ROW
    BEGIN
        IF NOT ({_FACT_OWNER_CONSTRAINT}) THEN
            SIGNAL SQLSTATE '45000'
                SET MESSAGE_TEXT = 'user_memory_facts requires exactly one valid owner';
        END IF;
    END
    """


def _has_column(bind, table: str, column: str) -> bool:
    return column in {item["name"] for item in sa.inspect(bind).get_columns(table)}


def _has_index(bind, table: str, index: str) -> bool:
    return index in {item["name"] for item in sa.inspect(bind).get_indexes(table)}


def _trigger_matches(bind, trigger: str, event: str) -> bool:
    row = bind.execute(
        sa.text(
            "SELECT ACTION_TIMING, EVENT_MANIPULATION, EVENT_OBJECT_TABLE, ACTION_STATEMENT "
            "FROM information_schema.TRIGGERS "
            "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = :name LIMIT 1"
        ),
        {"name": trigger},
    ).mappings().one_or_none()
    if row is None:
        return False
    normalized = "".join(str(row["ACTION_STATEMENT"]).upper().split())
    required = (
        "NEW.USER_IDISNOTNULL",
        "NEW.APPROVED_BY_USER_IDISNOTNULL",
        "NEW.DEV_SESSION_IDISNULL",
        "NEW.USER_IDISNULL",
        "NEW.APPROVED_BY_USER_IDISNULL",
        "NEW.DEV_SESSION_IDISNOTNULL",
        "LENGTH(NEW.DEV_SESSION_ID)=64",
        "SIGNALSQLSTATE'45000'",
    )
    return (
        row["ACTION_TIMING"] == "BEFORE"
        and row["EVENT_MANIPULATION"] == event
        and row["EVENT_OBJECT_TABLE"] == "user_memory_facts"
        and all(part in normalized for part in required)
    )


def _assert_existing_fact_rows_are_valid(bind, facts: str) -> None:
    invalid = bind.execute(
        sa.text(
            f"SELECT 1 FROM {facts} WHERE NOT ("
            "(user_id IS NOT NULL AND approved_by_user_id IS NOT NULL AND dev_session_id IS NULL) OR "
            "(user_id IS NULL AND approved_by_user_id IS NULL AND dev_session_id IS NOT NULL "
            "AND LENGTH(dev_session_id) = 64)"
            ") LIMIT 1"
        )
    ).first()
    if invalid is not None:
        raise RuntimeError("existing user_memory_facts rows violate the required owner invariant")


def upgrade() -> None:
    bind = op.get_bind()
    messages = owned_table_name("messages")
    facts = owned_table_name("user_memory_facts")
    runs = owned_table_name("model_runs")

    # Completion-only message counts may be unknown.  Request-wide usage is
    # now recorded from ModelRun provider telemetry instead.
    if not _has_column(bind, messages, "token_count"):
        raise RuntimeError("messages.token_count is required before this migration")
    token = next(column for column in sa.inspect(bind).get_columns(messages) if column["name"] == "token_count")
    if not token["nullable"] or token["default"] is not None:
        op.alter_column(
            messages,
            "token_count",
            existing_type=sa.Integer(),
            existing_nullable=token["nullable"],
            nullable=True,
            server_default=None,
        )

    # Preserve ERP foreign keys while allowing a separate local-session owner.
    # The check prevents a row from being ownerless or simultaneously owned by
    # an ERP user and a development cookie capability digest.
    fact_columns = {column["name"]: column for column in sa.inspect(bind).get_columns(facts)}
    if not fact_columns["user_id"]["nullable"]:
        op.alter_column(facts, "user_id", existing_type=ERP_USER_NAME, existing_nullable=False, nullable=True)
    if not fact_columns["approved_by_user_id"]["nullable"]:
        op.alter_column(
            facts,
            "approved_by_user_id",
            existing_type=ERP_USER_NAME,
            existing_nullable=False,
            nullable=True,
        )
    if "dev_session_id" not in fact_columns:
        op.add_column(
            facts,
            sa.Column(
                "dev_session_id",
                sa.String(length=64).with_variant(mysql.VARCHAR(64, collation="ascii_bin"), "mysql", "mariadb"),
                nullable=True,
            ),
        )
    if not _has_index(bind, facts, "ix_user_memory_facts_dev_approved"):
        op.create_index("ix_user_memory_facts_dev_approved", facts, ["dev_session_id", "approved_at", "id"])
    _assert_existing_fact_rows_are_valid(bind, facts)
    if not _trigger_matches(bind, "rag_memory_facts_owner_insert", "INSERT"):
        existing = bind.execute(
            sa.text(
                "SELECT 1 FROM information_schema.TRIGGERS "
                "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = :name LIMIT 1"
            ),
            {"name": "rag_memory_facts_owner_insert"},
        ).first()
        if existing is not None:
            raise RuntimeError("existing rag_memory_facts_owner_insert trigger does not match this migration")
        op.execute(_fact_owner_trigger("rag_memory_facts_owner_insert", "INSERT"))
    if not _trigger_matches(bind, "rag_memory_facts_owner_update", "UPDATE"):
        existing = bind.execute(
            sa.text(
                "SELECT 1 FROM information_schema.TRIGGERS "
                "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = :name LIMIT 1"
            ),
            {"name": "rag_memory_facts_owner_update"},
        ).first()
        if existing is not None:
            raise RuntimeError("existing rag_memory_facts_owner_update trigger does not match this migration")
        op.execute(_fact_owner_trigger("rag_memory_facts_owner_update", "UPDATE"))

    # Protected JSON snapshots contain only rendered text and an allowlisted
    # request shape.  They are nullable so old telemetry remains valid.
    if not _has_column(bind, runs, "prompt_messages"):
        op.add_column(runs, sa.Column("prompt_messages", sa.JSON(), nullable=True))
    if not _has_column(bind, runs, "request_parameters"):
        op.add_column(runs, sa.Column("request_parameters", sa.JSON(), nullable=True))
    if not _has_column(bind, runs, "input_attachment"):
        op.add_column(runs, sa.Column("input_attachment", sa.JSON(), nullable=True))

    # Legacy chat totals were incremented from completion-only Message rows.
    # Rebuild them exclusively from known provider-reported request totals for
    # every terminal invocation kind.  Unknown usage remains a zero aggregate,
    # never a fabricated estimate.
    op.execute(
        sa.text(
            "UPDATE chats AS c SET total_tokens_used = COALESCE(("
            "SELECT SUM(m.total_tokens) FROM model_runs AS m "
            "WHERE m.chat_id = c.id "
            "AND m.outcome IN ('succeeded', 'failed', 'cancelled', 'uncertain') "
            "AND m.total_tokens IS NOT NULL"
            "), 0)"
        )
    )


def downgrade() -> None:
    connection = op.get_bind()
    messages = owned_table_name("messages")
    facts = owned_table_name("user_memory_facts")
    runs = owned_table_name("model_runs")
    # Do not silently erase local-memory ownership, request snapshots, or the
    # semantic distinction between unknown and zero completion tokens.
    checks = (
        (facts, "dev_session_id IS NOT NULL", "local memory facts"),
        (runs, "prompt_messages IS NOT NULL OR request_parameters IS NOT NULL OR input_attachment IS NOT NULL", "model request snapshots"),
        (runs, "total_tokens IS NOT NULL", "provider-reported model usage"),
        (messages, "token_count IS NULL", "unknown message token counts"),
    )
    for table, predicate, description in checks:
        if connection.execute(sa.text(f"SELECT 1 FROM {table} WHERE {predicate} LIMIT 1")).first():
            raise RuntimeError(f"cannot downgrade while {description} exist")

    op.drop_column(runs, "input_attachment")
    op.drop_column(runs, "request_parameters")
    op.drop_column(runs, "prompt_messages")
    op.execute("DROP TRIGGER IF EXISTS rag_memory_facts_owner_update")
    op.execute("DROP TRIGGER IF EXISTS rag_memory_facts_owner_insert")
    op.drop_index("ix_user_memory_facts_dev_approved", table_name=facts)
    op.drop_column(facts, "dev_session_id")
    op.alter_column(
        facts,
        "approved_by_user_id",
        existing_type=ERP_USER_NAME,
        existing_nullable=True,
        nullable=False,
    )
    op.alter_column(facts, "user_id", existing_type=ERP_USER_NAME, existing_nullable=True, nullable=False)
    op.alter_column(
        messages,
        "token_count",
        existing_type=sa.Integer(),
        existing_nullable=True,
        nullable=False,
        server_default=sa.text("0"),
    )
