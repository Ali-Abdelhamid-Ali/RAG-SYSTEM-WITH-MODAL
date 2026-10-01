"""Add native Raven provenance without removing legacy projections.

The revision owns only assistant tables.  It never creates or changes Raven
objects or ERP users; native identifiers are supplied later by a verified
server-side bridge in an isolated environment.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name


revision = "20260930_raven_native_refs"
down_revision = "20260929_local_memory_prompts"
branch_labels = None
depends_on = None

UTC = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")
RAVEN_ID = sa.String(255).with_variant(mysql.VARCHAR(255, collation="utf8mb4_bin"), "mysql", "mariadb")
RAVEN_KEY = sa.String(64).with_variant(mysql.VARCHAR(64, collation="ascii_bin"), "mysql", "mariadb")


def _fact_owner_trigger(name: str, event: str) -> str:
    approved_owner = (
        "(NEW.user_id IS NOT NULL AND NEW.approved_by_user_id IS NOT NULL "
        "AND NEW.dev_session_id IS NULL) OR "
        "(NEW.user_id IS NULL AND NEW.approved_by_user_id IS NULL "
        "AND NEW.dev_session_id IS NOT NULL AND LENGTH(NEW.dev_session_id) = 64)"
    )
    approved_provenance = (
        "((NEW.source_chat_id IS NOT NULL AND NEW.source_message_id IS NOT NULL) "
        "AND NEW.raven_site IS NULL AND NEW.raven_channel_id IS NULL "
        "AND NEW.raven_source_message_id IS NULL AND NEW.raven_provenance_key IS NULL) OR "
        "((NEW.source_chat_id IS NULL AND NEW.source_message_id IS NULL) "
        "AND NEW.raven_site IS NOT NULL AND NEW.raven_channel_id IS NOT NULL "
        "AND NEW.raven_source_message_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL)"
    )
    state = (
        "NEW.user_id IS NOT NULL AND NEW.approved_by_user_id IS NULL "
        "AND NEW.dev_session_id IS NULL AND NEW.raven_site IS NOT NULL "
        "AND NEW.raven_channel_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL "
        "AND NEW.approved_at IS NULL AND NEW.source_chat_id IS NULL "
        "AND NEW.source_message_id IS NULL"
    )
    return f"""
    CREATE TRIGGER {name}
    BEFORE {event} ON user_memory_facts
    FOR EACH ROW
    BEGIN
        IF NOT ((NEW.record_type = 'approved_fact' AND ({approved_owner}) AND ({approved_provenance}) AND NEW.approved_at IS NOT NULL) OR
                (NEW.record_type = 'conversation_state' AND ({state}))) THEN
            SIGNAL SQLSTATE '45000'
                SET MESSAGE_TEXT = 'user_memory_facts requires a valid typed owner';
        END IF;
    END
    """


def _columns(bind, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def _add(bind, table: str, column: sa.Column) -> None:
    if column.name not in _columns(bind, table):
        op.add_column(table, column)


def _index(bind, table: str, name: str, columns: list[str], *, unique: bool = False) -> None:
    if name not in {index["name"] for index in sa.inspect(bind).get_indexes(table)}:
        op.create_index(name, table, columns, unique=unique)


def _owner_fk(bind, table: str, column: str) -> None:
    names = {item.get("name") for item in sa.inspect(bind).get_foreign_keys(table)}
    name = f"fk_{table}_{column}_tab_user"
    if name not in names:
        op.create_foreign_key(name, table, "tabUser", [column], ["name"], ondelete="CASCADE", onupdate="CASCADE")


def _native_common(
    bind, table: str, *, message_column: str | None = None,
    owner_index: tuple[str, list[str]], channel_index: tuple[str, list[str]] | None = None,
) -> None:
    _add(bind, table, sa.Column("raven_owner_user_id", ERP_USER_NAME, nullable=True))
    _add(bind, table, sa.Column("raven_site", RAVEN_ID, nullable=True))
    _add(bind, table, sa.Column("raven_channel_id", RAVEN_ID, nullable=True))
    if message_column:
        _add(bind, table, sa.Column(message_column, RAVEN_ID, nullable=True))
    _add(bind, table, sa.Column("raven_provenance_key", RAVEN_KEY, nullable=True))
    _owner_fk(bind, table, "raven_owner_user_id")
    _index(bind, table, f"uq_{table}_raven_provenance_key", ["raven_provenance_key"], unique=True)
    _index(bind, table, owner_index[0], owner_index[1])
    if channel_index is not None:
        _index(bind, table, channel_index[0], channel_index[1])


def _native_row_trigger(name: str, event: str, table: str, legacy: str, native: str) -> str:
    return f"""
    CREATE TRIGGER {name}
    BEFORE {event} ON {table}
    FOR EACH ROW
    BEGIN
        IF NOT (({legacy}) OR ({native})) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{table} requires legacy or complete native provenance';
        END IF;
    END
    """


def _install_native_row_triggers(table: str, legacy: str, native: str) -> None:
    for event, suffix in (("INSERT", "insert"), ("UPDATE", "update")):
        name = f"rag_{table}_provenance_{suffix}"
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
        op.execute(_native_row_trigger(name, event, table, legacy, native))


def upgrade() -> None:
    bind = op.get_bind()
    facts = owned_table_name("user_memory_facts")
    jobs = owned_table_name("rag_chat_jobs")
    runs = owned_table_name("model_runs")
    events = owned_table_name("chat_events")
    feedback = owned_table_name("message_feedback")
    retrieval = owned_table_name("retrieval_results")
    training = owned_table_name("training_examples")

    # Facts carry the one-per-conversation assistant state, distinct from an
    # explicitly approved fact. Legacy provenance remains intact and nullable
    # native fields preserve old/local rows.
    for column in (
        sa.Column("record_type", sa.String(32), nullable=False, server_default=sa.text("'approved_fact'")),
        sa.Column("raven_site", RAVEN_ID, nullable=True),
        sa.Column("raven_channel_id", RAVEN_ID, nullable=True),
        sa.Column("raven_source_message_id", RAVEN_ID, nullable=True),
        sa.Column("raven_provenance_key", RAVEN_KEY, nullable=True),
        sa.Column("display_title", sa.String(255), nullable=True),
        sa.Column("title_source", sa.String(16), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("summary_version", sa.Integer(), nullable=True),
        sa.Column("summary_token_count", sa.Integer(), nullable=True),
        sa.Column("summary_watermark_message_id", RAVEN_ID, nullable=True),
        sa.Column("state_updated_at", UTC, nullable=True),
    ):
        _add(bind, facts, column)
    op.alter_column(facts, "source_chat_id", existing_type=sa.Uuid(as_uuid=True), existing_nullable=False, nullable=True)
    op.alter_column(facts, "source_message_id", existing_type=sa.Uuid(as_uuid=True), existing_nullable=False, nullable=True)
    op.alter_column(facts, "content", existing_type=sa.Text(), existing_nullable=False, nullable=True)
    op.alter_column(
        facts, "approved_at", existing_type=UTC, existing_nullable=False,
        nullable=True, server_default=None,
    )
    _index(bind, facts, "uq_user_memory_facts_raven_provenance_key", ["raven_provenance_key"], unique=True)
    _index(bind, facts, "ix_user_memory_facts_raven_owner_channel", ["user_id", "raven_site", "raven_channel_id", "id"])
    op.execute("DROP TRIGGER IF EXISTS rag_memory_facts_owner_update")
    op.execute("DROP TRIGGER IF EXISTS rag_memory_facts_owner_insert")
    op.execute(_fact_owner_trigger("rag_memory_facts_owner_insert", "INSERT"))
    op.execute(_fact_owner_trigger("rag_memory_facts_owner_update", "UPDATE"))

    _add(bind, jobs, sa.Column("raven_reply_message_id", RAVEN_ID, nullable=True))
    _add(bind, jobs, sa.Column("answer_content", sa.Text(), nullable=True))
    _add(bind, jobs, sa.Column("answer_content_digest", RAVEN_KEY, nullable=True))

    _native_common(
        bind, runs, message_column="raven_triggering_message_id",
        owner_index=("ix_model_runs_raven_owner_started", ["raven_owner_user_id", "started_at", "id"]),
        channel_index=("ix_model_runs_raven_channel_started", ["raven_site", "raven_channel_id", "started_at", "id"]),
    )
    _add(bind, runs, sa.Column("raven_answer_message_id", RAVEN_ID, nullable=True))
    _native_common(
        bind, events,
        owner_index=("ix_chat_events_raven_owner_received", ["raven_owner_user_id", "received_at", "id"]),
        channel_index=("ix_chat_events_raven_channel_received", ["raven_site", "raven_channel_id", "received_at", "id"]),
    )
    _native_common(
        bind, feedback, message_column="raven_message_id",
        owner_index=("ix_message_feedback_raven_owner_updated", ["raven_owner_user_id", "updated_at", "id"]),
    )
    _native_common(
        bind, retrieval, message_column="raven_query_message_id",
        owner_index=("ix_retrieval_results_raven_owner_recorded", ["raven_owner_user_id", "recorded_at", "id"]),
    )
    _native_common(
        bind, training,
        owner_index=("ix_training_examples_raven_owner_created", ["raven_owner_user_id", "created_at", "id"]),
    )
    _add(bind, training, sa.Column("raven_question_message_id", RAVEN_ID, nullable=True))
    _add(bind, training, sa.Column("raven_answer_message_id", RAVEN_ID, nullable=True))

    for table, columns in (
        (runs, ("chat_id",)),
        (events, ("chat_id",)),
        (feedback, ("chat_id", "message_id")),
        (retrieval, ("chat_id",)),
        (training, ("chat_id", "question_message_id", "answer_message_id")),
    ):
        for column in columns:
            op.alter_column(table, column, existing_type=sa.Uuid(as_uuid=True), existing_nullable=False, nullable=True)

    _install_native_row_triggers(
        runs,
        "NEW.chat_id IS NOT NULL AND NEW.raven_owner_user_id IS NULL AND NEW.raven_site IS NULL AND NEW.raven_channel_id IS NULL AND NEW.raven_triggering_message_id IS NULL AND NEW.raven_answer_message_id IS NULL AND NEW.raven_provenance_key IS NULL",
        "NEW.chat_id IS NULL AND NEW.triggering_message_id IS NULL AND NEW.answer_message_id IS NULL AND NEW.raven_owner_user_id IS NOT NULL AND NEW.raven_site IS NOT NULL AND NEW.raven_channel_id IS NOT NULL AND NEW.raven_triggering_message_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL",
    )
    _install_native_row_triggers(
        events,
        "NEW.chat_id IS NOT NULL AND NEW.raven_owner_user_id IS NULL AND NEW.raven_site IS NULL AND NEW.raven_channel_id IS NULL AND NEW.raven_provenance_key IS NULL",
        "NEW.chat_id IS NULL AND NEW.raven_owner_user_id IS NOT NULL AND NEW.raven_site IS NOT NULL AND NEW.raven_channel_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL",
    )
    _install_native_row_triggers(
        feedback,
        "NEW.chat_id IS NOT NULL AND NEW.message_id IS NOT NULL AND NEW.raven_owner_user_id IS NULL AND NEW.raven_site IS NULL AND NEW.raven_channel_id IS NULL AND NEW.raven_message_id IS NULL AND NEW.raven_provenance_key IS NULL",
        "NEW.chat_id IS NULL AND NEW.message_id IS NULL AND NEW.raven_owner_user_id IS NOT NULL AND NEW.raven_site IS NOT NULL AND NEW.raven_channel_id IS NOT NULL AND NEW.raven_message_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL",
    )
    _install_native_row_triggers(
        retrieval,
        "NEW.chat_id IS NOT NULL AND NEW.raven_owner_user_id IS NULL AND NEW.raven_site IS NULL AND NEW.raven_channel_id IS NULL AND NEW.raven_query_message_id IS NULL AND NEW.raven_provenance_key IS NULL",
        "NEW.chat_id IS NULL AND NEW.query_message_id IS NULL AND NEW.raven_owner_user_id IS NOT NULL AND NEW.raven_site IS NOT NULL AND NEW.raven_channel_id IS NOT NULL AND NEW.raven_query_message_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL",
    )
    _install_native_row_triggers(
        training,
        "NEW.chat_id IS NOT NULL AND NEW.question_message_id IS NOT NULL AND NEW.answer_message_id IS NOT NULL AND NEW.raven_owner_user_id IS NULL AND NEW.raven_site IS NULL AND NEW.raven_channel_id IS NULL AND NEW.raven_question_message_id IS NULL AND NEW.raven_answer_message_id IS NULL AND NEW.raven_provenance_key IS NULL",
        "NEW.chat_id IS NULL AND NEW.question_message_id IS NULL AND NEW.answer_message_id IS NULL AND NEW.raven_owner_user_id IS NOT NULL AND NEW.raven_site IS NOT NULL AND NEW.raven_channel_id IS NOT NULL AND NEW.raven_question_message_id IS NOT NULL AND NEW.raven_answer_message_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL",
    )


def downgrade() -> None:
    bind = op.get_bind()
    guarded = {
        "user_memory_facts": "raven_site IS NOT NULL OR record_type <> 'approved_fact'",
        "rag_chat_jobs": "raven_reply_message_id IS NOT NULL OR answer_content IS NOT NULL OR answer_content_digest IS NOT NULL",
        "model_runs": "raven_site IS NOT NULL",
        "chat_events": "raven_site IS NOT NULL",
        "message_feedback": "raven_site IS NOT NULL",
        "retrieval_results": "raven_site IS NOT NULL",
        "training_examples": "raven_site IS NOT NULL",
    }
    for table, predicate in guarded.items():
        if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {predicate} LIMIT 1")).first():
            raise RuntimeError(f"cannot downgrade while native Raven provenance exists in {table}")
    raise RuntimeError("native-reference downgrade is intentionally blocked; restore a verified legacy backup instead")
