"""Site-bound Raven identifiers, the native schema contract and its read-only check.

This module deliberately has no FastAPI route, Raven hook registration, or
browser-facing API.

What is left here after the legacy (non-native) persistence mode was retired:

* ``RavenPersistenceAdapter`` -- the server-owned site binding and the
  deterministic ``chat_id_for_channel`` derivation that the bridge-routed chat
  resources (``chat_access``) and the native training resolver still use.  It
  no longer writes anything: the projection writers it used to front
  (``persist_question``/``persist_reply``/``recent_history``) and the
  ``message_id_for_source`` derivation only they and the legacy dispatcher
  used went with the ``chats``/``messages`` tables that
  ``20261002_retire_legacy_chat_projection`` dropped.
* ``SQLAlchemyRavenChatCrud`` -- one ``SELECT 1`` and the read-only native
  schema check used by readiness and by every dispatcher before it polls.
* ``_REQUIRED_NATIVE_SCHEMA`` and its revisions -- the column contract that
  ``tools/verify_chat_schema_postflight.py`` reuses rather than copying.
* ``require_native_persistence_mode`` -- the one reader of
  ``RAVEN_NATIVE_PERSISTENCE_ENABLED``, which can now only confirm the mode.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from typing import Any
from uuid import UUID, uuid5


# This value is a durable schema identifier, not a secret.  Changing it would
# create a different ID space and sever existing Raven-to-chat mappings.
RAVEN_PERSISTENCE_NAMESPACE = UUID("6e0b4d40-0dfd-5a56-9760-1df29b4e380b")

# The post-cutover native shape.  ``chats`` and ``messages`` are absent on
# purpose: the isolated native cutover removed both tables after every
# retained native row was checked for a NULL legacy reference.  This mapping
# was previously derived from a legacy contract that also listed those two
# tables; it is now written out directly, table for table and column for
# column the same value, so ``tools/verify_chat_schema_postflight.py`` (which
# imports it) checks exactly what it checked before.
#
# M8.2 (2026-10-12): ``model_runs``, ``chat_events`` and ``training_examples``
# (and ``rag_library_audit``) were dropped by ``20261016_drop_trace_tables``,
# and ``retrieval_results.model_run_id`` with them; model calls, UI events and
# library audit are traced, not stored.
_REQUIRED_NATIVE_SCHEMA: dict[str, set[str]] = {
    # Admission and fencing load these mapped rows before private writes.
    "rag_identity_retirement_subjects": {"site", "owner_user_id", "active_reference"},
    "rag_identity_retirement_operations": {"reference", "site", "owner_user_id", "identity_epoch", "state"},
    "rag_retirement_completions": {
        "reference", "site", "epoch_digest", "binding_sha256", "proofs_sha256", "ready_digest", "state",
        "college_completion_digest", "request_sha256", "trace_scope_digest", "ready_at", "completed_at",
    },
    "rag_mobile_assistant_turns": {
        "job_id", "owner_user_id", "request_id", "site", "channel_id", "course", "lesson", "mode",
        "question_digest", "created_at", "conversation_id",
    },
    "rag_raven_inbox_cursors": {
        "consumer", "site", "cursor_modified", "cursor_message_id", "lease_owner", "lease_expires_at", "updated_at",
    },
    "rag_student_feedback_gate": {"id"},
    "rag_student_feedback_events": {
        "id", "job_id", "revision", "rating", "event_state", "supersedes",
        "accepted_at", "traceparent", "created_at", "status", "available_at",
        "lease_expires_at", "fence", "attempts", "destination_scope", "delivered_at", "failure_code",
    },
    "user_memory_facts": {
        "id", "user_id", "source_chat_id", "source_message_id", "content",
        "record_type", "raven_site", "raven_channel_id", "raven_source_message_id",
        "raven_provenance_key", "display_title", "title_source", "summary",
        "summary_version", "summary_token_count", "summary_watermark_message_id", "state_updated_at",
        "rag_library_selection_scope_digest", "rag_library_course_selection", "owner_identity_epoch",
    },
    "rag_chat_jobs": {
        "id", "job_key", "kind", "owner_user_id", "site", "channel_id",
        "question_message_id", "state", "lease_fence", "generation_started_at",
        "summary_coalesce_version", "raven_reply_message_id", "answer_content", "answer_content_digest",
        "native_feedback_source_revision", "native_feedback_source_digest",
        "source_revision", "request_id", "trace_id", "traceparent", "answer_decision_json", "owner_identity_epoch",
    },
    "message_feedback": {
        "id", "chat_id", "message_id", "feedback", "updated_at", "raven_owner_user_id",
        "raven_site", "raven_channel_id", "raven_message_id", "raven_provenance_key",
    },
    "retrieval_results": {
        "id", "chat_id", "retrieval_request_id", "provider",
        "collection_name", "chunk_id", "selected_rank", "raven_owner_user_id", "raven_site",
        "raven_channel_id", "raven_query_message_id", "raven_provenance_key",
        "rag_library_pages_json", "rag_library_source_spans_json", "cited",
    },
}
# Native answer evidence reads and writes ``retrieval_results.cited`` (added
# by ``20261015_retrieval_cited``) as well as both span columns.  Every older
# head -- ``20261012_library_multicourse``, ``20261013_library_utc_default``
# and ``20261014_local_identity_boundary`` -- lacks ``cited``, so accepting one
# would report ready and then fail the first retrieval read or write.
# ``20261015_retrieval_cited`` still has the trace tables and the nullable
# ``retrieval_results.model_run_id``.  This code would run on it (it never
# names them), but readiness pins the schema the code is written for, so a
# deployment that has not applied ``20261016_drop_trace_tables`` reports not
# ready.  The compatible set is therefore the new head alone.
#
# M13 (``20261017_library_lms_content``): the library ORM now reads and
# writes the LMS columns of ``rag_library_nodes`` and
# ``rag_library_resources``, so a schema at ``20261016`` would fail the
# first library query; the head moves with it.
#
# M13 T15 (``20261018_course_selection``): acceptance and the
# dispatcher read and write ``user_memory_facts.rag_library_course_selection``
# (the courses a student picked by chat command), so ``20261017`` would fail
# the first conversation-state read; the head moves again.
#
# M13 T12 (``20261019_library_lms_sync_job``): the library ORM maps
# ``rag_library_jobs.lms_sync_targets`` (the LMS sync job's scope), so
# ``20261018`` would fail the first library job query.
# Browser sessions and durable feedback extend the owned schema; exact head is required.
# WS2 (``20261022_raven_inbox_cursor``): the Raven REST inbox poller keeps its
# cursor in ``rag_raven_inbox_cursors``; the head moves with it.
# WS3 (``20261023_mobile_assistant_turns``): the mobile API keeps its turns
# (``request_id`` -> answer job) in ``rag_mobile_assistant_turns``.
# M1 (``20261024_mobile_conversations``, 2026-11-05): each turn keeps its
# ``conversation_id`` for ``GET /v1/assistant/conversations``.
# Release 2026-11-08 (``20261109_*``, head ``20261109_owner_epoch``): LMS sync options,
# search-lease holder index, private content keys, PDF component, pending file keys
# and the owner identity epoch are all read by the ORM, so the head moves with them.
# Retirement admission also reads completion tombstones before private writes.
_REQUIRED_NATIVE_SCHEMA_REVISION = "20261115_retire_completion"
_COMPATIBLE_NATIVE_SCHEMA_REVISIONS = frozenset({
    _REQUIRED_NATIVE_SCHEMA_REVISION,
})

NATIVE_PERSISTENCE_FLAG = "RAVEN_NATIVE_PERSISTENCE_ENABLED"
# The exact truthy set the irreversible migration gate
# ``alembic/versions/20261002_retire_legacy_chat_projection.py`` accepts for
# this variable.  That revision is applied history and cannot change, so the
# runtime accepts the same spellings: a value that let the schema reach the
# head can never be refused by the process that serves it, and vice versa.
_NATIVE_PERSISTENCE_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_NATIVE_PERSISTENCE_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


class LegacyPersistenceModeRetired(RuntimeError):
    """The environment asked for a persistence mode this code no longer has."""


def require_native_persistence_mode() -> None:
    """Refuse to start unless the environment agrees the mode is native.

    Native persistence is the only mode.  The variable is kept, rather than
    deleted, so that a deployment which still says ``false`` is refused loudly
    at startup instead of silently starting in native mode while its
    environment file claims otherwise.

    * unset -- native, the only mode;
    * ``1``/``true``/``yes``/``on`` (case-insensitive, surrounding whitespace
      ignored) -- native;
    * ``0``/``false``/``no``/``off`` -- refused: that value selected the
      retired legacy projection;
    * anything else, including an empty value -- refused, never coerced.  This
      is the strict-boolean rule of ``scr.shared.env_flags``: an unrecognised
      spelling is a startup error, not a silent default.

    The value is never echoed: the messages name the variable only.
    """

    raw = os.getenv(NATIVE_PERSISTENCE_FLAG)
    if raw is None:
        return
    normalized = raw.strip().lower()
    if normalized in _NATIVE_PERSISTENCE_TRUE_VALUES:
        return
    if normalized in _NATIVE_PERSISTENCE_FALSE_VALUES:
        raise LegacyPersistenceModeRetired(
            f"{NATIVE_PERSISTENCE_FLAG} selects the legacy (non-native) persistence mode, which was "
            "retired: it cannot serve any Alembic revision. Set it to true or remove it."
        )
    raise LegacyPersistenceModeRetired(f"{NATIVE_PERSISTENCE_FLAG} must be true or unset")


class RavenPersistenceError(RuntimeError):
    """Base error for a trusted Raven persistence call."""


class InvalidRavenTranscript(RavenPersistenceError):
    """The trusted server provided an invalid Raven identifier."""


@dataclass(frozen=True)
class RavenPersistenceSettings:
    """Server-owned, immutable binding for one Raven site.

    Construct this only from the Raven/Frappe site's trusted configuration.
    Neither ``site`` nor ``namespace`` may be selected by browser input.
    """

    site: str
    namespace: UUID = RAVEN_PERSISTENCE_NAMESPACE

    def __post_init__(self) -> None:
        if not isinstance(self.site, str) or not self.site.strip():
            raise ValueError("Raven persistence settings require a non-empty site")
        if not isinstance(self.namespace, UUID):
            raise TypeError("Raven persistence namespace must be a UUID")


class SQLAlchemyRavenChatCrud:
    """Connectivity and read-only schema checks for the native assistant tables.

    Each check opens one fresh synchronous SQLAlchemy session and never keeps
    a DB connection while a model request runs.
    """

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def ping(self) -> None:
        from sqlalchemy import text

        with self._session_factory() as session:
            session.execute(text("SELECT 1"))

    def verify_schema(self) -> None:
        """Read schema metadata only; readiness never creates or migrates tables."""

        from sqlalchemy import bindparam, inspect, text

        required_schema = _REQUIRED_NATIVE_SCHEMA

        with self._session_factory() as session:
            # Acquire exactly one connection for this probe.  In particular,
            # inspecting an Engine separately from the Session would check out
            # another connection and add a pool-pre-ping across an SSH tunnel.
            connection = session.connection()
            if connection.dialect.name in {"mysql", "mariadb"}:
                # MariaDB's inspector issues a query for each has_table() and
                # get_columns() invocation.  Read all allowlisted columns at
                # once instead: this is two read-only SQL statements total
                # (metadata plus migration revision) on the same connection.
                column_query = text(
                    "SELECT table_name, column_name "
                    "FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name IN :table_names"
                ).bindparams(bindparam("table_names", expanding=True))
                actual_by_table: dict[str, set[str]] = {
                    table: set() for table in required_schema
                }
                for table_name, column_name in session.execute(
                    column_query, {"table_names": tuple(required_schema)}
                ):
                    if table_name in actual_by_table:
                        actual_by_table[table_name].add(column_name)
                for table, columns in required_schema.items():
                    actual = actual_by_table[table]
                    if not actual:
                        raise RuntimeError(f"required persistence table {table} is missing")
                    if not columns.issubset(actual):
                        raise RuntimeError(f"required persistence columns are missing from {table}")
                revision = session.execute(
                    text("SELECT version_num FROM rag_alembic_version")
                ).scalar_one_or_none()
                if revision not in _COMPATIBLE_NATIVE_SCHEMA_REVISIONS:
                    raise RuntimeError("persistence schema is not at the required migration head")
                return

            # SQLite is used by isolated tests.  Keep its dialect-neutral
            # inspection path, but bind it to this Session's connection so it
            # never opens an additional Engine checkout.
            inspector = inspect(connection)
            for table, columns in required_schema.items():
                if not inspector.has_table(table):
                    raise RuntimeError(f"required persistence table {table} is missing")
                actual = {column["name"] for column in inspector.get_columns(table)}
                if not columns.issubset(actual):
                    raise RuntimeError(f"required persistence columns are missing from {table}")


class RavenPersistenceAdapter:
    """The server-owned Raven site binding and its deterministic identifiers."""

    def __init__(self, *, settings: RavenPersistenceSettings) -> None:
        self._settings = settings

    @property
    def site(self) -> str:
        return self._settings.site

    def chat_id_for_channel(self, channel_id: str) -> UUID:
        """Return the stable chat UUID for a Raven channel in this site."""

        return uuid5(
            self._settings.namespace,
            _canonical_identifier("raven-chat-v1", self.site, _required_text(channel_id, "channel_id")),
        )


def _canonical_identifier(*parts: str) -> str:
    """Encode UUID5 inputs without delimiter ambiguity or field reordering."""

    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def _required_text(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidRavenTranscript(f"{field} must be a non-empty string")
    return value
