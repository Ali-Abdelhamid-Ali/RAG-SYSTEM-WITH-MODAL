"""Drop the four pure logging tables; tracing goes to LangSmith (M8.2).

The decision
------------
The owner's decision of 2026-10-12, in his words: «نشيل جداول التسجيل البحت
بس» -- remove only the tables whose sole role is recording.  Everything that
was traced in them is now exported by the M8.1 trace seam
(``scr/trace_export.py`` → LangSmith) or written as a structured log line:

* ``model_runs`` -- one row per model call.  The call is captured in process
  (``scr/integrations/model_telemetry.TraceModelRunRecorder``) and becomes the
  trace's ``model_run`` span.
* ``chat_events`` -- UI ``open``/``focus``/``blur``/``close`` events.  The
  route still runs (the bridge calls it) and still creates the conversation's
  ``conversation_state`` row and wakes the model; the event itself is a
  structured stage event.
* ``training_examples`` -- administrator training drafts.  The five
  ``/v1/admin/training/*`` routes and ``/v1/admin/analytics/report`` were
  removed with it.
* ``rag_library_audit`` -- library audit rows; now the ``rag.library.audit``
  log line (``scr/stores/library/audit_log.py``).

``retrieval_results`` **stays**: it is product data -- its ``cited`` column is
what shows a student the sources of an answer.  Only its
``model_run_id`` column (a ``SET NULL`` foreign key into ``model_runs``) and
the ``ix_retrieval_results_run_rank`` index on it are dropped.  Its native
provenance triggers do not mention ``model_run_id`` and are untouched.
``message_feedback`` stays too (product data); its only dependent,
``training_examples.source_feedback_id``, leaves with that table.

Upgrade discards recorded trace data
------------------------------------
Dropping a table discards its rows; that is the decision, not a side effect.
The operator backs the database up before running this revision.  The upgrade
is idempotent: a table or column already gone is skipped, and the foreign key
is found by reflection (its name is InnoDB's, ``retrieval_results_ibfk_<n>``,
and differs between databases), so a partially applied run can be resumed.

Downgrade restores the schema, empty
------------------------------------
The downgrade recreates the four tables **empty**, with exactly the columns,
keys, indexes, foreign keys and ``BEFORE INSERT/UPDATE`` triggers they had at
``20261015_retrieval_cited`` (DDL captured from ``SHOW CREATE TABLE`` and
``information_schema.TRIGGERS`` of a MariaDB migrated to that head), and adds
``retrieval_results.model_run_id`` back as a nullable column with its index
and its ``ON DELETE SET NULL`` key.  The discarded rows cannot come back; the
backup is the only copy.

Offline (``--sql``) rendering
-----------------------------
Supported in both directions, without the existence checks.  Offline, the
upgrade names the foreign key ``retrieval_results_ibfk_3``, the name InnoDB
gives it on a schema built by these revisions from ``base``; a DBA applying
the script to an older database must confirm that name with
``SHOW CREATE TABLE retrieval_results`` first.  The online path reflects it.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from scr.DB.migration import (
    drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size,
    owned_table_name,
)


revision = "20261016_drop_trace_tables"
down_revision = "20261015_retrieval_cited"
branch_labels = None
depends_on = None


_RETRIEVAL = "retrieval_results"
_RUN_COLUMN = "model_run_id"
_RUN_INDEX = "ix_retrieval_results_run_rank"
_RUN_FOREIGN_KEY = "retrieval_results_ibfk_3"
# Children before parents: ``training_examples`` references ``model_runs``.
_DROP_ORDER = ("training_examples", "model_runs", "chat_events", "rag_library_audit")


def _offline() -> bool:
    return op.get_context().as_sql


def _tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _columns(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(table)}


def _indexes(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_indexes(table)}


def _upgrade_offline() -> None:
    retrieval = owned_table_name(_RETRIEVAL)
    op.drop_constraint(_RUN_FOREIGN_KEY, retrieval, type_="foreignkey")
    op.drop_index(_RUN_INDEX, table_name=retrieval)
    op.drop_column(retrieval, _RUN_COLUMN)
    for name in _DROP_ORDER:
        op.drop_table(owned_table_name(name))


def upgrade() -> None:
    """Drop ``retrieval_results.model_run_id`` and the four trace tables."""
    if _offline():
        _upgrade_offline()
        return
    bind = op.get_bind()
    retrieval = owned_table_name(_RETRIEVAL)
    if _RUN_COLUMN in _columns(bind, retrieval):
        for foreign_key in sa.inspect(bind).get_foreign_keys(retrieval):
            if foreign_key.get("constrained_columns") == [_RUN_COLUMN] and foreign_key.get("name"):
                op.drop_constraint(foreign_key["name"], retrieval, type_="foreignkey")
        if _RUN_INDEX in _indexes(bind, retrieval):
            op.drop_index(_RUN_INDEX, table_name=retrieval)
        _drop_column_reclaiming_row_size(bind, retrieval, _RUN_COLUMN)
    existing = _tables(bind)
    for name in _DROP_ORDER:
        table = owned_table_name(name)
        if table in existing:
            # A MariaDB trigger is dropped with its table.
            op.drop_table(table)


# ---------------------------------------------------------------------------
# Downgrade: the exact ``20261015_retrieval_cited`` shape, empty.
# ---------------------------------------------------------------------------

_TABLE_DDL = {
    "model_runs": """
CREATE TABLE `model_runs` (
  `id` uuid NOT NULL,
  `chat_id` uuid DEFAULT NULL,
  `triggering_message_id` uuid DEFAULT NULL,
  `answer_message_id` uuid DEFAULT NULL,
  `logical_request_id` varchar(255) DEFAULT NULL,
  `gateway_request_id` varchar(255) DEFAULT NULL,
  `invocation_kind` varchar(16) NOT NULL,
  `outcome` varchar(16) NOT NULL,
  `upstream_http_status` int(11) DEFAULT NULL,
  `failure_kind` varchar(64) DEFAULT NULL,
  `provider` varchar(64) NOT NULL,
  `configured_model` varchar(255) NOT NULL,
  `returned_model` varchar(255) DEFAULT NULL,
  `prompt_version` varchar(255) DEFAULT NULL,
  `started_at` datetime(6) NOT NULL DEFAULT utc_timestamp(6),
  `completed_at` datetime(6) DEFAULT NULL,
  `latency_ms` int(11) DEFAULT NULL,
  `input_tokens` int(11) DEFAULT NULL,
  `output_tokens` int(11) DEFAULT NULL,
  `total_tokens` int(11) DEFAULT NULL,
  `cached_tokens` int(11) DEFAULT NULL,
  `usage_source` varchar(32) DEFAULT NULL,
  `finish_reason` varchar(64) DEFAULT NULL,
  `prompt_messages` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`prompt_messages`)),
  `request_parameters` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`request_parameters`)),
  `input_attachment` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`input_attachment`)),
  `raven_owner_user_id` varchar(140) DEFAULT NULL,
  `raven_site` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  `raven_channel_id` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  `raven_triggering_message_id` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  `raven_provenance_key` varchar(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL,
  `raven_answer_message_id` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  `raven_source_revision` int(11) DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_model_runs_raven_provenance_key` (`raven_provenance_key`),
  KEY `triggering_message_id` (`triggering_message_id`),
  KEY `answer_message_id` (`answer_message_id`),
  KEY `ix_model_runs_started_at` (`started_at`,`id`),
  KEY `ix_model_runs_chat_started` (`chat_id`,`started_at`,`id`),
  KEY `ix_model_runs_outcome_started` (`outcome`,`started_at`,`id`),
  KEY `ix_model_runs_logical_request` (`logical_request_id`),
  KEY `ix_model_runs_gateway_request` (`gateway_request_id`),
  KEY `ix_model_runs_raven_owner_started` (`raven_owner_user_id`,`started_at`,`id`),
  KEY `ix_model_runs_raven_channel_started` (`raven_site`,`raven_channel_id`,`started_at`,`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
""",
    "chat_events": """
CREATE TABLE `chat_events` (
  `id` uuid NOT NULL,
  `chat_id` uuid DEFAULT NULL,
  `ui_session_id` uuid NOT NULL,
  `event_type` varchar(16) NOT NULL,
  `bucket_started_at` datetime(6) NOT NULL,
  `received_at` datetime(6) NOT NULL DEFAULT utc_timestamp(6),
  `raven_owner_user_id` varchar(140) DEFAULT NULL,
  `raven_site` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  `raven_channel_id` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  `raven_provenance_key` varchar(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_chat_events_session_type_bucket` (`chat_id`,`ui_session_id`,`event_type`,`bucket_started_at`),
  UNIQUE KEY `uq_chat_events_raven_provenance_key` (`raven_provenance_key`),
  KEY `ix_chat_events_chat_received` (`chat_id`,`received_at`,`id`),
  KEY `ix_chat_events_chat_bucket` (`chat_id`,`bucket_started_at`,`id`),
  KEY `ix_chat_events_type_received` (`event_type`,`received_at`,`id`),
  KEY `ix_chat_events_session_received` (`ui_session_id`,`received_at`,`id`),
  KEY `ix_chat_events_raven_owner_received` (`raven_owner_user_id`,`received_at`,`id`),
  KEY `ix_chat_events_raven_channel_received` (`raven_site`,`raven_channel_id`,`received_at`,`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
""",
    "training_examples": """
CREATE TABLE `training_examples` (
  `id` uuid NOT NULL,
  `chat_id` uuid DEFAULT NULL,
  `question_message_id` uuid DEFAULT NULL,
  `answer_message_id` uuid DEFAULT NULL,
  `source_feedback_id` uuid DEFAULT NULL,
  `model_run_id` uuid DEFAULT NULL,
  `prompt_snapshot` text NOT NULL,
  `completion_snapshot` text NOT NULL,
  `dataset_version` varchar(64) NOT NULL,
  `eligible` tinyint(1) NOT NULL DEFAULT 0,
  `review_version` int(11) NOT NULL DEFAULT 0,
  `review_state` varchar(16) NOT NULL DEFAULT 'pending',
  `reviewer_user_id` varchar(140) DEFAULT NULL,
  `reviewed_at` datetime(6) DEFAULT NULL,
  `created_at` datetime(6) NOT NULL DEFAULT utc_timestamp(6),
  `updated_at` datetime(6) NOT NULL DEFAULT utc_timestamp(6),
  `raven_owner_user_id` varchar(140) DEFAULT NULL,
  `raven_site` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  `raven_channel_id` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  `raven_provenance_key` varchar(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL,
  `raven_question_message_id` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  `raven_answer_message_id` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_training_examples_answer_message` (`answer_message_id`),
  UNIQUE KEY `uq_training_examples_raven_provenance_key` (`raven_provenance_key`),
  KEY `question_message_id` (`question_message_id`),
  KEY `source_feedback_id` (`source_feedback_id`),
  KEY `model_run_id` (`model_run_id`),
  KEY `ix_training_examples_review_created` (`review_state`,`created_at`,`id`),
  KEY `ix_training_examples_export` (`dataset_version`,`review_state`,`eligible`,`created_at`,`id`),
  KEY `ix_training_examples_chat_created` (`chat_id`,`created_at`,`id`),
  KEY `ix_training_examples_raven_owner_created` (`raven_owner_user_id`,`created_at`,`id`),
  KEY `ix_training_examples_reviewer` (`reviewer_user_id`),
  CONSTRAINT `training_examples_ibfk_4` FOREIGN KEY (`source_feedback_id`) REFERENCES `message_feedback` (`id`) ON DELETE SET NULL,
  CONSTRAINT `training_examples_ibfk_5` FOREIGN KEY (`model_run_id`) REFERENCES `model_runs` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
""",
    "rag_library_audit": """
CREATE TABLE `rag_library_audit` (
  `id` uuid NOT NULL,
  `resource_id` uuid DEFAULT NULL,
  `version_id` uuid DEFAULT NULL,
  `node_id` uuid DEFAULT NULL,
  `actor_user_id` varchar(140) NOT NULL,
  `action` varchar(48) NOT NULL,
  `occurred_at` datetime(6) NOT NULL DEFAULT utc_timestamp(6),
  PRIMARY KEY (`id`),
  KEY `version_id` (`version_id`),
  KEY `node_id` (`node_id`),
  KEY `ix_rag_library_audit_resource` (`resource_id`,`occurred_at`,`id`),
  KEY `ix_rag_library_audit_actor` (`actor_user_id`),
  CONSTRAINT `rag_library_audit_ibfk_1` FOREIGN KEY (`resource_id`) REFERENCES `rag_library_resources` (`id`) ON DELETE SET NULL,
  CONSTRAINT `rag_library_audit_ibfk_2` FOREIGN KEY (`version_id`) REFERENCES `rag_library_versions` (`id`) ON DELETE SET NULL,
  CONSTRAINT `rag_library_audit_ibfk_3` FOREIGN KEY (`node_id`) REFERENCES `rag_library_nodes` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
""",
}
# Parents before children on the way back.
_CREATE_ORDER = ("model_runs", "chat_events", "training_examples", "rag_library_audit")

# ``(legacy, native)`` predicates of the provenance triggers, verbatim from
# ``20260930_raven_native_refs`` (as stored in ``information_schema.TRIGGERS``).
_TRIGGER_PREDICATES = {
    "model_runs": (
        "NEW.chat_id IS NOT NULL AND NEW.raven_owner_user_id IS NULL AND NEW.raven_site IS NULL AND NEW.raven_channel_id IS NULL AND NEW.raven_triggering_message_id IS NULL AND NEW.raven_answer_message_id IS NULL AND NEW.raven_provenance_key IS NULL",
        "NEW.chat_id IS NULL AND NEW.triggering_message_id IS NULL AND NEW.answer_message_id IS NULL AND NEW.raven_owner_user_id IS NOT NULL AND NEW.raven_site IS NOT NULL AND NEW.raven_channel_id IS NOT NULL AND NEW.raven_triggering_message_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL",
    ),
    "chat_events": (
        "NEW.chat_id IS NOT NULL AND NEW.raven_owner_user_id IS NULL AND NEW.raven_site IS NULL AND NEW.raven_channel_id IS NULL AND NEW.raven_provenance_key IS NULL",
        "NEW.chat_id IS NULL AND NEW.raven_owner_user_id IS NOT NULL AND NEW.raven_site IS NOT NULL AND NEW.raven_channel_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL",
    ),
    "training_examples": (
        "NEW.chat_id IS NOT NULL AND NEW.question_message_id IS NOT NULL AND NEW.answer_message_id IS NOT NULL AND NEW.raven_owner_user_id IS NULL AND NEW.raven_site IS NULL AND NEW.raven_channel_id IS NULL AND NEW.raven_question_message_id IS NULL AND NEW.raven_answer_message_id IS NULL AND NEW.raven_provenance_key IS NULL",
        "NEW.chat_id IS NULL AND NEW.question_message_id IS NULL AND NEW.answer_message_id IS NULL AND NEW.raven_owner_user_id IS NOT NULL AND NEW.raven_site IS NOT NULL AND NEW.raven_channel_id IS NOT NULL AND NEW.raven_question_message_id IS NOT NULL AND NEW.raven_answer_message_id IS NOT NULL AND NEW.raven_provenance_key IS NOT NULL",
    ),
}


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


def _create_trace_table(table: str) -> None:
    op.execute(_TABLE_DDL[table])
    predicates = _TRIGGER_PREDICATES.get(table)
    if predicates is not None:
        for event, suffix in (("INSERT", "insert"), ("UPDATE", "update")):
            trigger = f"rag_{table}_provenance_{suffix}"
            op.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            op.execute(_native_row_trigger(trigger, event, table, *predicates))


def _add_run_column() -> None:
    retrieval = owned_table_name(_RETRIEVAL)
    op.execute(f"ALTER TABLE {retrieval} ADD COLUMN `{_RUN_COLUMN}` uuid DEFAULT NULL AFTER `retrieval_request_id`")


def downgrade() -> None:
    """Recreate the four tables empty, with their triggers, and the run column."""
    if _offline():
        for name in _CREATE_ORDER:
            _create_trace_table(owned_table_name(name))
        _add_run_column()
        retrieval = owned_table_name(_RETRIEVAL)
        op.create_index(_RUN_INDEX, retrieval, [_RUN_COLUMN, "selected_rank", "id"])
        op.create_foreign_key(
            _RUN_FOREIGN_KEY, retrieval, owned_table_name("model_runs"), [_RUN_COLUMN], ["id"], ondelete="SET NULL",
        )
        return
    bind = op.get_bind()
    existing = _tables(bind)
    for name in _CREATE_ORDER:
        table = owned_table_name(name)
        if table in existing:
            continue
        _create_trace_table(table)
    retrieval = owned_table_name(_RETRIEVAL)
    if _RUN_COLUMN not in _columns(bind, retrieval):
        _add_run_column()
    if _RUN_INDEX not in _indexes(bind, retrieval):
        op.create_index(_RUN_INDEX, retrieval, [_RUN_COLUMN, "selected_rank", "id"])
    if not any(
        foreign_key.get("constrained_columns") == [_RUN_COLUMN]
        for foreign_key in sa.inspect(bind).get_foreign_keys(retrieval)
    ):
        op.create_foreign_key(
            _RUN_FOREIGN_KEY, retrieval, owned_table_name("model_runs"), [_RUN_COLUMN], ["id"], ondelete="SET NULL",
        )
