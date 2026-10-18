"""Plan rule ق-أ: raw events only -- no column stores a pre-aggregated rate or count.

How the allowlist was built (2026-10-06, P11)
--------------------------------------------
1. Every column of every table in ``Base.metadata`` was listed (13 tables, all
   of ``OWNED_NATIVE_TABLES_IN_DELETE_ORDER``; 9 since M8.2, 2026-10-12, which
   dropped ``model_runs``, ``chat_events``, ``training_examples`` and
   ``rag_library_audit`` with their reviews).
   Browser authentication adds six operational tables; immutable feedback delivery
   adds two owned tables (2026-10-16), bringing the reviewed schema to 17.
2. Each column was read in its model file and given exactly one category
   below.  No column was given ``aggregate``: none stores a value summarised
   over more than one event (a rate, a mean, a per-window count, a rank of a
   student among students).
3. Every column whose *name* looks like an aggregate (``AGGREGATE_NAME``) was
   then re-reviewed individually and its reason written into
   ``REVIEWED_AGGREGATE_LOOKING_COLUMNS``.  They are per-event facts (one
   call's token total, one candidate's rank or score) or per-row control state
   the claim protocol needs (lease attempts) -- not business rollups.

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

_REVIEWED = {'rag_chat_jobs': {'configuration': ('rag_library_selection_version',),
                   'content': ('ack_json',
                               'answer_content',
                               'answer_decision_json',
                               'envelope_json',
                               'question',
                               'rag_library_selection_json'),
                   'correlation': ('request_id', 'trace_id', 'traceparent'),
                   'digest': ('answer_content_digest',
                              'native_feedback_source_digest',
                              'payload_digest',
                              'question_digest',
                              'rag_library_selection_digest'),
                   'key': ('event_id', 'id', 'job_key', 'wire_job_id'),
                   'locator': ('answer_message_id',
                               'channel_id',
                               'chat_id',
                               'owner_user_id',
                               'question_message_id',
                               'raven_reply_message_id',
                               'reply_message_id',
                               'site'),
                   'measurement': ('source_revision',),
                   'operational_control': ('attempts',
                                           'lease_expires_at',
                                           'lease_fence',
                                           'native_feedback_source_revision',
                                           'pre_dispatch_retry_count',
                                           'stream_generation',
                                           'stream_sequence',
                                           'summary_coalesce_version'),
                   'state': ('answer_reason',
                             'failure_kind',
                             'idempotency_key',
                             'kind',
                             'purpose',
                             'record_kind',
                             'state',
                             'v2_channel',
                             'v2_owner',
                             'v2_site'),
                   'time': ('accepted_at',
                            'available_at',
                            'completed_at',
                            'deadline_at',
                            'expires_at',
                            'first_pre_dispatch_at',
                            'generation_started_at',
                            'updated_at')},
 'rag_checkpoint_requests': {'content': ('dependencies_json',),
                             'digest': ('dependency_hash',),
                             'key': ('channel_id', 'checkpoint_id', 'event_id', 'job_id', 'site'),
                             'operational_control': ('job_fence', 'source_revision', 'stream_sequence'),
                             'state': ('owner_pseudonym', 'policy_version', 'refusal_code', 'stage', 'state'),
                             'time': ('created_at', 'deadline_at', 'decided_at')},
 'rag_derivative_texts': {'content': ('ciphertext', 'nonce', 'resource_json'),
                          'digest': ('digest',),
                          'key': ('dependency_id', 'key_id', 'site'),
                          'operational_control': ('generation', 'version'),
                          'state': ('state',),
                          'time': ('created_at', 'expires_at')},
 'rag_library_jobs': {'content': ('lms_sync_targets', 'v2_bytes', 'v2_catalog_json', 'v2_nonce'),
                      'correlation': ('request_id', 'trace_id', 'traceparent'),
                      'digest': ('v2_digest',),
                      'key': ('id', 'job_key', 'v2_key_id', 'v2_resource_id', 'v2_upload_id'),
                      'locator': ('resource_id', 'version_id'),
                      'operational_control': ('attempts',
                                              'lease_expires_at',
                                              'lease_fence',
                                              'max_attempts',
                                              'v2_catalog_version',
                                              'v2_generation',
                                              'v2_part_no'),
                      'state': ('failure_code', 'kind', 'state', 'v2_site'),
                      'time': ('available_at', 'completed_at', 'created_at', 'v2_expires_at')},
 'rag_library_nodes': {'content': ('display_title', 'title'),
                       'digest': ('source_digest',),
                       'key': ('id',),
                       'locator': ('course_ref',
                                   'course_source_id',
                                   'lms_course_ref',
                                   'local_alias',
                                   'parent_id',
                                   'semester_ref',
                                   'source_context',
                                   'source_id',
                                   'source_system'),
                       'state': ('kind', 'sort_order', 'study_level'),
                       'time': ('imported_at', 'source_modified')},
 'rag_library_resources': {'content': ('title',),
                           'digest': ('request_digest', 'source_digest'),
                           'key': ('id', 'idempotency_key', 'lms_source_key'),
                           'locator': ('active_version_id',
                                       'chapter_ref',
                                       'course_ref',
                                       'created_by_user_id',
                                       'lesson_ref',
                                       'owner_user_id'),
                           'state': ('component', 'publication_state', 'scope'),
                           'time': ('created_at', 'source_modified', 'updated_at')},
 'rag_library_search_leases': {'key': ('id',),
                               'locator': ('holder', 'resource_id', 'version_id'),
                               'operational_control': ('expires_at',),
                               'time': ('created_at',)},
 'rag_library_tombstones': {'digest': ('journal_digest',),
                            'key': ('resource_id', 'site'),
                            'operational_control': ('catalog_version', 'generation'),
                            'state': ('reason', 'resource_version', 'state'),
                            'time': ('drained_at', 'occurred_at', 'purged_at')},
 'rag_library_versions': {'configuration': ('index_profile',),
                          'content': ('extracted_text', 'extraction_manifest', 'source_name'),
                          'digest': ('indexed_text_digest',
                                     'original_digest',
                                     'request_digest',
                                     'text_digest'),
                          'key': ('id', 'idempotency_key'),
                          'locator': ('approved_by_user_id',
                                      'created_by_user_id',
                                      'original_relative_path',
                                      'resource_id',
                                      'source_url'),
                          'measurement': ('version_number',),
                          'state': ('original_retention', 'source_kind', 'source_media_type', 'state'),
                          'time': ('approved_at', 'created_at', 'index_verified_at', 'original_deleted_at')},
 'rag_prompt_dependencies': {'content': ('derived_from_json',),
                             'digest': ('dependency_hash', 'digest'),
                             'key': ('course_id',
                                     'dependency_id',
                                     'job_id',
                                     'lesson_id',
                                     'placement_id',
                                     'resource_id',
                                     'semester_id',
                                     'site'),
                             'operational_control': ('dependency_version', 'ordinal', 'source_revision'),
                             'state': ('kind', 'owner_pseudonym', 'resource_kind', 'resource_version'),
                             'time': ('expires_at',)},
 'rag_result_outbox': {'content': ('ciphertext', 'manifest_json', 'nonce'),
                       'digest': ('aad_digest', 'ciphertext_digest', 'dependency_hash', 'receipt_digest'),
                       'key': ('card_id',
                               'channel_id',
                               'event_id',
                               'job_id',
                               'key_id',
                               'receipt_event_id',
                               'result_id',
                               'site',
                               'vault_id'),
                       'operational_control': ('source_revision', 'stream_sequence'),
                       'state': ('algorithm', 'owner_pseudonym', 'state'),
                       'time': ('created_at', 'expires_at', 'next_attempt_at', 'receipted_at')},
 'rag_stage_permits': {'digest': ('dependency_hash',),
                       'key': ('channel_id',
                               'checkpoint_id',
                               'consumption_id',
                               'job_id',
                               'permit_id',
                               'site'),
                       'operational_control': ('job_fence', 'source_revision'),
                       'state': ('consumer', 'owner_pseudonym', 'policy_version', 'stage'),
                       'time': ('consumed_at', 'issued_at', 'start_before')}}

#: Column, table and JSON-field names that look like a summary statistic.
AGGREGATE_NAME = re.compile(
    r"(^|_)(count|counts|counter|rate|rates|ratio|ratios|avg|average|mean|median|sum|sums|total|totals|pct|"
    r"percent|percentage|per|hourly|daily|weekly|monthly|frequency|histogram|rank|ranking|score|scores|stats|"
    r"statistics|aggregate|aggregated|rollup|attempts|retries|retry)(_|$)"
)

REVIEWED_AGGREGATE_LOOKING_COLUMNS = {('rag_chat_jobs', 'attempts'): 'per-row lease-claim counter the fenced claim protocol reads; operational, '
                                'never a business statistic',
 ('rag_chat_jobs', 'pre_dispatch_retry_count'): 'per-row pre-dispatch retry budget enforced by the claim '
                                                'protocol; operational',
 ('rag_library_jobs', 'attempts'): 'per-row lease-claim counter of one ingestion job; operational',
 ('rag_library_jobs', 'max_attempts'): 'per-row retry ceiling (configuration of one job), not a count of '
                                       'events'}

#: ``rag_chat_jobs.answer_decision_json`` is ``NativeAnswerDecision`` serialised.
REVIEWED_AGGREGATE_LOOKING_DECISION_FIELDS: dict[str, str] = {
    "valid_citation_count": "citations in THIS one answer that resolved to a selected source",
    "unknown_citation_count": "citations in THIS one answer that did not resolve",
    "source_count": "sources selected for THIS one answer's prompt",
    "cited_sentence_count": "sentences of THIS one answer that carry a citation",
    "answer_sentence_count": "sentences in THIS one answer",
    "sentence_count_overflow": "flag: THIS answer's sentence count exceeded the bounded counter",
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
    from scr.DB.models.base import Base

    from scr.DB.alembic_ownership import ACTIVE_OWNED_TABLES
    return {name: {column.name for column in table.columns} for name, table in Base.metadata.tables.items() if name in ACTIVE_OWNED_TABLES}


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
    assert len(columns) == 12 and sum(len(names) for names in columns.values()) > 150, "anti-vacuity"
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
        ("rag_result_outbox", "citation_rate"),
        ("rag_prompt_dependencies", "like_ratio"),
        ("rag_stage_permits", "student_rank"),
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
    columns["rag_library_jobs"] = columns["rag_library_jobs"] - {"attempts"}
    findings = aggregate_findings(columns)
    assert any("rag_library_jobs.attempts" in finding and "stale" in finding for finding in findings), findings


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
