"""Plan rule ق-أ: no column stores pre-aggregated business rates or counts.

How the allowlist was built (2026-10-06, P11)
--------------------------------------------
1. Every column of every table in ``Base.metadata`` was listed (13 tables, all
   of ``OWNED_NATIVE_TABLES_IN_DELETE_ORDER``; 9 since M8.2, 2026-10-12, which
   dropped ``model_runs``, ``chat_events``, ``training_examples`` and
   ``rag_library_audit`` with their reviews).
   Browser authentication adds six operational tables; immutable feedback delivery
   adds two owned tables (2026-10-16), bringing the reviewed schema to 17; the
   Raven inbox cursor (WS2, 2026-10-29) makes it 18, and the mobile assistant's
   turns (WS3, 2026-10-29) 19. Account erasure adds operational
   ownership, reservation, completion and per-store receipt tables.
2. Each column was read in its model file and given exactly one category
   below.  No column was given ``aggregate``: none stores a value summarised
   as a business metric (a rate, a mean, a per-window count, a rank of a
   student among students). One erasure SQL receipt records deletion effects
   for that operation as operational evidence, not a business rollup.
3. Every column whose *name* looks like an aggregate (``AGGREGATE_NAME``) was
   then re-reviewed individually and its reason written into
   ``REVIEWED_AGGREGATE_LOOKING_COLUMNS``.  They are per-event facts (one
   call's token total, one candidate's rank or score) or per-row control state
   the claim protocol needs (lease attempts), plus the one-operation erasure
   receipt -- not business rollups.

What fails
----------
* A column added to the schema without being reviewed here (exact set
  equality per table, both in the ORM and -- under ``non_rag_mariadb`` -- at
  the migrated MariaDB head).
* A column, table or answer-decision field whose name looks like an aggregate
  and that has no written review.
* A reviewed entry for a column that no longer exists (a stale review).

Derived figures -- questions per hour, mean latency, citation rate, cost per
student -- are never stored.  Since M8.2 there is no reporting repository in
the database at all: model-call figures (tokens, latency) live in the
LangSmith traces, and any report is computed there or at query time.
"""

from __future__ import annotations

from dataclasses import fields as dataclass_fields
import re

import pytest

CATEGORIES = frozenset({
    "key",                 # surrogate/natural/idempotency key of this row
    "locator",             # reference to another row, ERP identity or catalogue node
    "correlation",         # request/trace correlation identifiers
    "time",                # when this one event happened
    "measurement",         # a raw number observed for this one event
    "state",               # lifecycle state, enum, flag or outcome code of this row
    "configuration",       # which model/prompt/policy/profile produced the row
    "content",             # text or JSON payload of this row (not a statistic)
    "digest",              # content hash of this row's own payload
    "operational_control", # lease/claim/fencing state the work ledger needs
    "aggregate",           # FORBIDDEN: a value summarised over several events
})

_REVIEWED: dict[str, dict[str, tuple[str, ...]]] = {
    # Erasure records bind one approved account operation, its per-store receipts,
    # and the exact resources or provider roots handled by that operation.
    "rag_identity_retirement_operations": {
        "key": ("reference",), "locator": ("site", "owner_user_id"),
        "digest": ("identity_epoch",), "state": ("state",),
    },
    "rag_identity_retirement_subjects": {
        "key": ("site", "owner_user_id"), "operational_control": ("active_reference",),
    },
    "rag_checkpoint_ownership": {
        "key": ("prefix",), "locator": ("site", "owner_user_id", "channel_id"),
        "digest": ("identity_epoch",),
    },
    "rag_private_upload_reservations": {
        "key": ("version_id",), "locator": ("resource_id", "site", "owner_user_id", "relative_path"),
        "digest": ("identity_epoch",), "state": ("state",),
    },
    "rag_mobile_image_reservations": {
        "key": ("id",), "locator": ("site", "owner_user_id", "channel_id", "message_id"),
        "digest": ("identity_epoch",), "measurement": ("image_index",), "state": ("state",),
    },
    "rag_retirement_cache_drains": {
        "key": ("reference",), "time": ("revoked_at", "started_at", "not_before"),
    },
    "rag_retirement_checkpoint_receipts": {"key": ("reference", "prefix")},
    "rag_retirement_semantic_receipts": {
        "key": ("reference", "version_id"), "digest": ("root_fingerprint",),
    },
    "rag_retirement_raven_manifest": {
        "key": ("reference", "job_id"),
        "locator": ("site", "owner_user_id", "channel_id", "question_message_id", "raven_reply_message_id"),
        "digest": ("identity_epoch",), "state": ("source_kind",),
    },
    "rag_retirement_raven_receipts": {
        "key": ("reference",), "digest": ("manifest_digest",), "content": ("signed_ack",),
    },
    "rag_retirement_sql_receipts": {
        "key": ("reference",), "operational_control": ("counts_json",),
    },
    "rag_retirement_completions": {
        "key": ("reference",), "locator": ("site",), "state": ("state",),
        "time": ("ready_at", "completed_at"),
        "digest": ("epoch_digest", "binding_sha256", "proofs_sha256", "ready_digest",
                   "college_completion_digest", "request_sha256", "trace_scope_digest"),
    },
    "rag_retirement_trace_inventory": {
        "key": ("reference",), "digest": ("snapshot_sha256",), "content": ("snapshot_json",),
    },
    "rag_retirement_trace_provider_inventory": {
        "key": ("reference",), "locator": ("project_id",),
        "digest": ("project_fingerprint", "roots_sha256", "snapshot_sha256"), "content": ("roots_json",),
    },
    "rag_retirement_trace_receipts": {
        "key": ("reference", "root_id"), "state": ("phase",),
        "digest": ("project_fingerprint", "snapshot_sha256", "plan_sha256"), "content": ("plan_json",),
    },
    "rag_retirement_trace_scope_receipts": {
        "key": ("reference",), "digest": ("snapshot_sha256", "project_fingerprint", "roots_sha256"),
    },
    # Browser rows are opaque authentication lifecycle/control facts, not analytics.
    "rag_browser_auth_transactions": {
        "digest": ("state_hash", "scope_hash"), "content": ("sealed_verifier",),
        "time": ("created", "expires"), "state": ("status",),
    },
    "rag_browser_auth_identities": {
        "digest": ("identity_hash", "owner_binding_hash"),
        "locator": ("issuer", "subject", "owner_user_id"),
    },
    "rag_browser_auth_families": {
        "key": ("id",), "locator": ("issuer", "subject", "owner_user_id"),
        "digest": ("scope_hash",), "time": ("created", "expires"), "state": ("revoked",),
    },
    "rag_browser_auth_refresh": {
        "digest": ("token_hash",), "locator": ("family_id",), "state": ("status",),
    },
    "rag_browser_auth_access": {
        "digest": ("token_hash",), "locator": ("family_id",), "time": ("expires",),
    },
    "rag_browser_auth_gate": {
        "key": ("id",), "time": ("window_start",), "operational_control": ("count",),
    },
    # Each immutable feedback row is one revision plus its fenced delivery intent.
    "rag_student_feedback_events": {
        "key": ("id",), "locator": ("job_id", "supersedes"),
        "measurement": ("revision",), "state": ("rating", "event_state", "status", "failure_code"),
        "time": ("accepted_at", "created_at", "available_at", "delivered_at"),
        "correlation": ("traceparent",), "digest": ("destination_scope",),
        "operational_control": ("lease_expires_at", "fence", "attempts"),
    },
    "rag_student_feedback_gate": {"key": ("id",)},
    # WS2 (2026-10-29): the Raven inbox poller's one cursor row and its lease.
    # ``cursor_modified``/``cursor_message_id`` point at ONE Raven message (the
    # last one handled); nothing here counts or summarises messages.
    "rag_raven_inbox_cursors": {
        "key": ("consumer",), "locator": ("site", "cursor_message_id"),
        "time": ("cursor_modified", "updated_at"),
        "operational_control": ("lease_owner", "lease_expires_at"),
    },
    # WS3 (2026-10-29): one row per mobile question.  It names ONE answer job
    # (``job_id``) and the client's idempotency key; the course and lesson are
    # the LMS names the student chose, ``question_digest`` the SHA-256 of that
    # one question.  Nothing here counts or summarises turns.
    "rag_mobile_assistant_turns": {
        "key": ("job_id", "request_id"),
        # M1 (2026-11-05): ``conversation_id`` is the app's id of the conversation
        # the turn went to, a locator like the channel it hashes into.
        "locator": ("owner_user_id", "site", "channel_id", "course", "lesson", "conversation_id"),
        "configuration": ("mode",),
        "digest": ("question_digest",),
        "time": ("created_at",),
    },
    "rag_chat_jobs": {
        "key": ("id", "job_key"),
        "locator": ("owner_user_id", "site", "channel_id", "question_message_id", "chat_id", "reply_message_id",
                    "answer_message_id", "raven_reply_message_id"),
        "correlation": ("request_id", "trace_id", "traceparent"),
        "time": ("first_pre_dispatch_at", "generation_started_at", "available_at", "accepted_at", "updated_at",
                 "completed_at"),
        "measurement": ("source_revision",),
        "state": ("kind", "state", "answer_reason", "failure_kind"),
        "configuration": ("rag_library_selection_version",),
        # ``pending_file_keys_json`` (B9): the staging keys of THIS question's files.
        "content": ("question", "rag_library_selection_json", "answer_content", "answer_decision_json",
                    "pending_file_keys_json"),
        "digest": ("question_digest", "rag_library_selection_digest", "answer_content_digest", "native_feedback_source_digest", "owner_identity_epoch"),
        "operational_control": ("summary_coalesce_version", "attempts", "pre_dispatch_retry_count", "lease_fence",
                                "lease_expires_at", "native_feedback_source_revision"),
    },
    "retrieval_results": {
        "key": ("id", "raven_provenance_key", "retrieval_request_id"),
        "locator": ("chat_id", "raven_owner_user_id", "raven_site", "raven_channel_id", "raven_query_message_id",
                    "rag_library_resource_id", "rag_library_version_id", "query_message_id",
                    "collection_name", "document_id", "chunk_id"),
        "time": ("recorded_at",),
        "measurement": ("raven_source_revision", "rag_library_page", "selected_rank", "vector_score", "sparse_score",
                        "fused_rank_score", "reranker_score"),
        # ``cited`` is a per-row flag: did THIS delivered answer cite THIS
        # candidate's label.  It is not a count or a rate over answers.
        "state": ("rag_library_scope", "cited"),
        "configuration": ("provider", "score_basis", "collection_policy_version"),
        "content": ("rag_library_pages_json", "rag_library_source_spans_json"),
    },
    "message_feedback": {
        "key": ("id", "raven_provenance_key"),
        "locator": ("chat_id", "message_id", "raven_owner_user_id", "raven_site", "raven_channel_id",
                    "raven_message_id"),
        "time": ("created_at", "updated_at"),
        "state": ("feedback", "reason_code"),
        "content": ("detail", "suggested_answer"),
    },
    "user_memory_facts": {
        "key": ("id", "raven_provenance_key"),
        "locator": ("user_id", "approved_by_user_id", "dev_session_id", "source_chat_id", "source_message_id",
                    "raven_site", "raven_channel_id", "raven_source_message_id", "summary_watermark_message_id",
                    "rag_library_course_ref"),
        "time": ("approved_at", "last_used_at", "expires_at", "state_updated_at"),
        "measurement": ("summary_token_count",),
        # ``rag_library_course_selection`` (M13 T15): the courses ONE
        # conversation chose and the menu snapshot their numbers refer to --
        # opaque keys and display titles, not a count or a rate.
        "state": ("record_type", "kind", "title_source", "rag_library_course_selection"),
        "configuration": ("rag_library_selection_version",),
        "content": ("content", "display_title", "summary"),
        "digest": ("rag_library_selection_scope_digest", "owner_identity_epoch"),
        "operational_control": ("summary_version",),
    },
    "rag_library_nodes": {
        "key": ("id",),
        # ``lms_course_ref`` (M13): the stable key of the node's LMS Course.
        "locator": ("source_system", "source_id", "source_context", "local_alias", "parent_id", "course_ref",
                    "course_source_id", "semester_ref", "lms_course_ref"),
        # ``source_modified``: the LMS ``modified`` timestamp of THIS node.
        "time": ("imported_at", "source_modified"),
        # ``sort_order``: THIS node's position among its siblings in the LMS,
        # a property of one catalogue row, not a ranking or a count.
        "state": ("kind", "study_level", "sort_order"),
        "content": ("title", "display_title"),
        "digest": ("source_digest",),
    },
    "rag_library_resources": {
        # ``lms_source_key`` (M13): the UNIQUE natural key of the LMS field
        # this resource mirrors.
        "key": ("id", "idempotency_key", "lms_source_key"),
        "locator": ("owner_user_id", "course_ref", "chapter_ref", "active_version_id", "created_by_user_id",
                    "lesson_ref"),
        "time": ("created_at", "updated_at", "source_modified"),
        # ``component``: closed vocabulary (notes|slides|document|video_transcript).
        "state": ("scope", "publication_state", "component"),
        "content": ("title",),
        # ``private_content_key`` (B3): sha256 of THIS file's owner/course/bytes.
        # ``owner_identity_epoch`` (B10): sha256 of THIS file's owner account.
        "digest": ("request_digest", "source_digest", "private_content_key", "owner_identity_epoch"),
    },
    # B3: one more staging key of one private resource.
    "rag_library_resource_key_aliases": {
        "key": ("id", "idempotency_key"),
        "locator": ("resource_id",),
        "time": ("created_at",),
    },
    "rag_library_versions": {
        "key": ("id", "idempotency_key"),
        "locator": ("resource_id", "original_relative_path", "source_url", "created_by_user_id",
                    "approved_by_user_id"),
        "time": ("index_verified_at", "original_deleted_at", "approved_at", "created_at"),
        "measurement": ("version_number",),
        "state": ("state", "source_kind", "source_media_type", "original_retention"),
        "configuration": ("index_profile",),
        "content": ("extracted_text", "source_name", "extraction_manifest"),
        "digest": ("text_digest", "original_digest", "request_digest", "indexed_text_digest"),
    },
    "rag_library_jobs": {
        "key": ("id", "job_key"),
        "locator": ("resource_id", "version_id"),
        "correlation": ("request_id", "trace_id", "traceparent"),
        "time": ("available_at", "created_at", "completed_at"),
        "state": ("kind", "state", "failure_code"),
        "operational_control": ("attempts", "max_attempts", "lease_fence", "lease_expires_at", "lms_sync_options"),
        # M13 T12: an ``lms_sync`` job's scope -- LMS document names to re-read.
        "content": ("lms_sync_targets",),
    },
    "rag_library_search_leases": {
        "key": ("id",),
        "locator": ("resource_id", "version_id", "holder"),
        "time": ("created_at",),
        "operational_control": ("expires_at",),
    },
    # Release 2026-11-08 (B3): one row per extra staging key of a private file.
    "rag_library_resource_key_aliases": {
        "key": ("id", "idempotency_key"),
        "locator": ("resource_id",),
        "time": ("created_at",),
    },
}

#: Column, table and JSON-field names that look like a summary statistic.
AGGREGATE_NAME = re.compile(
    r"(^|_)(count|counts|counter|rate|rates|ratio|ratios|avg|average|mean|median|sum|sums|total|totals|pct|"
    r"percent|percentage|per|hourly|daily|weekly|monthly|frequency|histogram|rank|ranking|score|scores|stats|"
    r"statistics|aggregate|aggregated|rollup|attempts|retries|retry)(_|$)"
)

REVIEWED_AGGREGATE_LOOKING_COLUMNS: dict[tuple[str, str], str] = {
    ("rag_retirement_sql_receipts", "counts_json"): "counts of effects from one account erasure pass, retained as operational deletion evidence; not periodic business reporting",
    ("rag_browser_auth_gate", "count"): "bounded login-start admission counter in one rate window; operational security control, never student analytics",
    ("rag_student_feedback_events", "attempts"): "lease claim attempts for this immutable feedback revision delivery, never business statistics",
    ("rag_chat_jobs", "attempts"): "per-row lease-claim counter the fenced claim protocol reads; operational, never a business statistic",
    ("rag_chat_jobs", "pre_dispatch_retry_count"): "per-row pre-dispatch retry budget enforced by the claim protocol; operational",
    ("rag_library_jobs", "attempts"): "per-row lease-claim counter of one ingestion job; operational",
    ("rag_library_jobs", "max_attempts"): "per-row retry ceiling (configuration of one job), not a count of events",
    ("retrieval_results", "selected_rank"): "this candidate's position in ONE retrieval's prompt selection, not a ranking of students",
    ("retrieval_results", "vector_score"): "raw dense similarity of ONE candidate for ONE query",
    ("retrieval_results", "sparse_score"): "raw sparse score of ONE candidate for ONE query",
    ("retrieval_results", "fused_rank_score"): "RRF fusion value of ONE candidate for ONE query, kept as ordering evidence",
    ("retrieval_results", "reranker_score"): "cross-encoder score of ONE candidate for ONE query",
    ("retrieval_results", "score_basis"): "names which score family the row holds (configuration), not a score",
    ("user_memory_facts", "summary_token_count"): "token length of THIS row's stored summary text, a property of one value",
}

#: ``rag_chat_jobs.answer_decision_json`` is ``NativeAnswerDecision`` serialised.
REVIEWED_AGGREGATE_LOOKING_DECISION_FIELDS: dict[str, str] = {
    "valid_citation_count": "citations in THIS one answer that resolved to a selected source",
    "unknown_citation_count": "citations in THIS one answer that did not resolve",
    "source_count": "sources selected for THIS one answer's prompt",
    "cited_sentence_count": "sentences of THIS one answer that carry a citation",
    "answer_sentence_count": "sentences in THIS one answer",
    "sentence_count_overflow": "flag: THIS answer's sentence count exceeded the bounded counter",
    # Plan 2026-11-08 A6: the record-only citation-support check of THIS answer.
    "citation_supported_count": "cited sentence-source pairs of THIS one answer its source supports",
    "citation_low_support_count": "cited sentence-source pairs of THIS one answer under the support floor",
}

TABLE_ROLLUP_NAME = re.compile(r"(^|_)(daily|hourly|weekly|monthly|stats|statistics|summary|summaries|rollup|aggregates?|metrics|totals)(_|$)")


def _reviewed_columns() -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for table, by_category in _REVIEWED.items():
        columns: dict[str, str] = {}
        for category, names in by_category.items():
            assert category in CATEGORIES, (table, category)
            for name in names:
                assert name not in columns, f"{table}.{name} is reviewed twice"
                columns[name] = category
        result[table] = columns
    return result


def _orm_columns() -> dict[str, set[str]]:
    import scr.DB.models  # noqa: F401  -- registers every model on Base.metadata
    import scr.DB.models.rag_library  # noqa: F401
    # The owned models ``scr.DB.models`` does not import itself (as
    # ``alembic/env.py`` lists them), so this test does not depend on which
    # other test happened to import them first (WS2: it did, until now).
    import scr.DB.models.browser_session  # noqa: F401
    import scr.DB.models.raven_inbox_cursor  # noqa: F401
    import scr.DB.models.mobile_assistant_turn  # noqa: F401
    import scr.DB.models.student_feedback_event  # noqa: F401
    import scr.DB.models.checkpoint_ownership  # noqa: F401
    import scr.DB.models.private_upload_reservation  # noqa: F401
    import scr.DB.models.question_image_reservation  # noqa: F401
    import scr.DB.models.retirement_raven_manifest  # noqa: F401
    import scr.DB.models.retirement_semantic_receipt  # noqa: F401
    import scr.DB.models.retirement_checkpoint_receipt  # noqa: F401
    import scr.DB.models.retirement_sql_receipt  # noqa: F401
    import scr.DB.models.retirement_trace  # noqa: F401
    from scr.DB.models.base import Base

    return {name: {column.name for column in table.columns} for name, table in Base.metadata.tables.items()}


def aggregate_findings(columns: dict[str, set[str]]) -> list[str]:
    """Every reason the given schema breaks rule ق-أ.  Empty means it holds."""

    reviewed = _reviewed_columns()
    findings: list[str] = []
    for table in sorted(set(columns) | set(reviewed)):
        actual = columns.get(table)
        expected = reviewed.get(table)
        if actual is None:
            findings.append(f"reviewed table {table} is not in the schema (stale review)")
            continue
        if expected is None:
            findings.append(f"table {table} has no column review")
            expected = {}
        if TABLE_ROLLUP_NAME.search(table):
            findings.append(f"table {table} is named like a rollup")
        for column in sorted(actual - set(expected)):
            findings.append(f"{table}.{column} is not reviewed")
        for column in sorted(set(expected) - actual):
            findings.append(f"{table}.{column} is reviewed but not in the schema (stale review)")
        for column in sorted(actual):
            if expected.get(column) == "aggregate":
                findings.append(f"{table}.{column} is an aggregate")
            if AGGREGATE_NAME.search(column) and (table, column) not in REVIEWED_AGGREGATE_LOOKING_COLUMNS:
                findings.append(f"{table}.{column} looks like an aggregate and has no written review")
    for table, column in sorted(REVIEWED_AGGREGATE_LOOKING_COLUMNS):
        if column not in columns.get(table, set()):
            findings.append(f"aggregate-looking review for {table}.{column} names no column (stale review)")
        elif not AGGREGATE_NAME.search(column):
            findings.append(f"{table}.{column} is reviewed as aggregate-looking but its name does not match")
    return findings


def test_every_orm_column_is_reviewed_and_none_stores_an_aggregate() -> None:
    columns = _orm_columns()
    assert len(columns) == 36 and sum(len(names) for names in columns.values()) > 150, "anti-vacuity"
    assert aggregate_findings(columns) == []


def test_the_reviewed_tables_are_exactly_the_owned_native_tables() -> None:
    from scr.DB.migration import ACTIVE_OWNED_TABLES

    # Cleanup omits migration-seeded gate rows intentionally; inventory must not.
    assert set(_REVIEWED) == set(ACTIVE_OWNED_TABLES)


def test_no_category_is_aggregate_and_every_review_has_a_reason() -> None:
    assert all("aggregate" not in by_category for by_category in _REVIEWED.values())
    assert all(reason.strip() for reason in REVIEWED_AGGREGATE_LOOKING_COLUMNS.values())
    assert all(reason.strip() for reason in REVIEWED_AGGREGATE_LOOKING_DECISION_FIELDS.values())


def test_the_answer_decision_json_holds_per_answer_facts_only() -> None:
    from scr.DB.schemas.native_library import NativeAnswerDecision

    names = {item.name for item in dataclass_fields(NativeAnswerDecision)}
    looking = {name for name in names if AGGREGATE_NAME.search(name)}
    assert looking == set(REVIEWED_AGGREGATE_LOOKING_DECISION_FIELDS)
    assert len(names) >= 10, "anti-vacuity"


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("rag_chat_jobs", "questions_per_hour"),
        ("rag_chat_jobs", "avg_latency_ms"),
        ("rag_library_versions", "daily_question_count"),
        ("retrieval_results", "citation_rate"),
        ("message_feedback", "like_ratio"),
        ("user_memory_facts", "student_rank"),
    ],
)
def test_the_check_fails_on_a_planted_aggregate_column(table: str, column: str) -> None:
    """Mutation check: plant an aggregate, the checker must report it."""

    columns = _orm_columns()
    columns[table] = {*columns[table], column}
    findings = aggregate_findings(columns)
    assert any(f"{table}.{column}" in finding for finding in findings), findings


def test_the_check_fails_on_an_unreviewed_neutral_column_and_on_a_rollup_table() -> None:
    columns = _orm_columns()
    columns["rag_chat_jobs"] = {*columns["rag_chat_jobs"], "brand_new_column"}
    columns["question_stats_daily"] = {"id", "day", "questions"}
    findings = aggregate_findings(columns)
    assert "rag_chat_jobs.brand_new_column is not reviewed" in findings
    assert "table question_stats_daily is named like a rollup" in findings


def test_the_check_fails_on_a_stale_review() -> None:
    columns = _orm_columns()
    columns["retrieval_results"] = columns["retrieval_results"] - {"selected_rank"}
    findings = aggregate_findings(columns)
    assert any("retrieval_results.selected_rank" in finding and "stale" in finding for finding in findings), findings


@pytest.mark.non_rag_mariadb
def test_the_migrated_mariadb_head_stores_no_unreviewed_or_aggregate_column(migrated_native_schema) -> None:
    """The same review against the schema Alembic actually builds.

    The ORM can drift from the applied revisions; MariaDB is the target
    (CLAUDE.md §5.2).  Only our owned tables are compared -- ``tabUser``, the
    disposable sentinel and ``rag_alembic_version`` belong to the harness.
    """

    from sqlalchemy import inspect

    from scr.DB.migration import ACTIVE_OWNED_TABLES

    with migrated_native_schema.connect() as connection:
        inspector = inspect(connection)
        columns = {
            table: {column["name"] for column in inspector.get_columns(table)}
            for table in ACTIVE_OWNED_TABLES
        }
        rollups = [name for name in inspector.get_table_names() if TABLE_ROLLUP_NAME.search(name)]
        views = inspector.get_view_names()
    assert sum(len(names) for names in columns.values()) > 150, "anti-vacuity"
    assert aggregate_findings(columns) == []
    assert rollups == []
    assert views == [], "a VIEW may derive figures, but it must be reviewed here first"
