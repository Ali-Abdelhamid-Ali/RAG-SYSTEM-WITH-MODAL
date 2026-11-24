"""The one redaction boundary in front of every outbound trace exporter.

Why this exists (plan rule ق-ج)
------------------------------
The most important security property of this system is *zero student data in
labels and logs*.  A hosted tracing service is a third party, and sending a
medical student's question or the model's answer to it moves sensitive
educational data out of scope.  So every outbound trace payload passes through
:meth:`TraceRedactor.redact_trace`, and an exporter can only ever receive a
:class:`RedactedTrace`, which nothing but that method can construct.

Two modes, one boundary
-----------------------
``identifiers_only`` (the default)
    Our own UUIDs, keyed pseudonyms, integers, finite floats, booleans, UTC
    timestamps, and values from closed vocabularies (outcome codes, model
    names, prompt versions).  **No free text at all.**  There is no
    "identifier-shaped string" kind: a regex such as ``[A-Za-z0-9._-]+``
    accepts a one-word question or a file name, so every string that leaves
    is a canonical UUID, a hex digest this module computed, a W3C id, a
    timestamp this module formatted, or a member of a finite set.
``full``
    The same allowlist plus a closed set of text keys (question, answer,
    prompt messages, search query, rewrite, retrieved and ingested chunk
    text, source titles).  Allowed on a self-hosted endpoint, and on a cloud
    endpoint **only** with the data owner's explicit approval literal (below).

Unknown keys are dropped in both modes: this is an allowlist, not a denylist.

The cloud rule (refuse to start)
--------------------------------
:func:`classify_trace_endpoint` calls an endpoint ``cloud`` unless it is
provably ours, and ``full`` with a ``cloud`` endpoint refuses startup:

1. A host under a known hosted-tracing domain (``langchain.com`` — which
   covers ``api.smith.langchain.com`` and ``eu.api.smith.langchain.com`` —
   ``langchain.dev``, ``langsmith.com``) is ``cloud`` even when the operator
   declares it self-hosted.  A declaration cannot turn a SaaS host into ours.
2. ``localhost`` and loopback or RFC 1918/4193 private IP literals are
   ``self_hosted``.  Link-local (``169.254.0.0/16``, ``fe80::/10``) is not:
   it is where cloud metadata services live.
3. Every other host is ``cloud`` unless ``RAG_TRACE_ENDPOINT_SELF_HOSTED=true``
   explicitly declares it self-hosted.

The owner's opt-in for cloud full text (M8.1, 2026-10-12)
----------------------------------------------------------
The data owner (the project owner) explicitly approved sending full student
text to hosted LangSmith on 2026-10-12, replacing the earlier decision ق-ش
("identifiers only").  The approval is an opt-in, not a loosened default:
``full`` with a ``cloud`` endpoint still refuses startup unless
``RAG_TRACE_CLOUD_FULL_TEXT`` holds exactly
``student-text-to-langsmith-approved``.  Any other non-empty value (``true``,
``1``, ``yes``, a near miss) refuses startup in every mode, so a typo is loud
rather than silently ignored.  A self-hosted endpoint needs no approval.

Endpoint resolution: ``RAG_TRACE_ENDPOINT``, else ``LANGSMITH_ENDPOINT``, else
(only when export is enabled) the hosted default ``https://api.smith.langchain.com``.
When both variables are set they must name the same URL, so the classified
endpoint is always the one the exporter sends to.

Pseudonymous identity
---------------------
A student is a keyed HMAC-SHA256 of the ERP user name; the key is read from a
private file named by configuration and is never logged (it is excluded from
every ``repr``).  The name is canonicalised exactly the way the identity layer
compares it.  Stored identities are ``VARCHAR(140) COLLATE utf8mb4_unicode_ci``
(``scr/DB/external_user.py``), whose comparison ignores trailing spaces (PAD
SPACE), so ``"student "`` and ``"student"`` are one identity to every index and
``WHERE`` clause (CLAUDE.md §5.6).  Canonicalisation therefore strips trailing
U+0020 only — the one equivalence the collation adds — and then applies
``scr.DB.validation.validate_access_user_id``, the single shape rule
``scr/integrations/library_access.py:_owner`` and
``scr/stores/access/identity_retirement.py`` both use.  A name that rule
refuses gets no pseudonym; the field is dropped.  Case is not folded, because
the identity layer does not fold it either: Frappe stores the canonical
spelling and the API resolves it, so folding here would invent an equivalence
the identity layer never applies.

Field policy reuse (plan rule ق-د)
----------------------------------
This is not a second safe-logging policy.  Every key that
``scr/observability.py`` already defines is validated by
:func:`scr.observability.safe_field_value` first, and the trace vocabulary can
only *narrow* it (for example ``job_id`` must also be a canonical UUID here).
The trace-only keys below are typed by the same kinds the logging policy uses
— integers, booleans, finite sets — plus UUIDs, finite floats and keyed
pseudonyms, which the logging policy does not need.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import hmac
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from scr.DB.validation import (
    VALID_MESSAGE_FEEDBACK_VALUES,
    VALID_MODEL_RUN_KINDS,
    VALID_MODEL_RUN_OUTCOMES,
    VALID_MODEL_RUN_USAGE_SOURCES,
    VALID_RAG_CHAT_JOB_KINDS,
    VALID_RAG_CHAT_JOB_STATES,
    validate_access_user_id,
)
from scr.observability import safe_field_value, validate_traceparent
from scr.shared.env_flags import strict_boolean

TraceRedactionMode = Literal["identifiers_only", "full"]
TraceEndpointClass = Literal["cloud", "self_hosted"]

IDENTIFIERS_ONLY: TraceRedactionMode = "identifiers_only"
FULL: TraceRedactionMode = "full"
TRACE_REDACTION_MODES: frozenset[str] = frozenset({IDENTIFIERS_ONLY, FULL})

#: Hosted tracing domains that are ``cloud`` whatever the operator declares.
KNOWN_HOSTED_TRACE_DOMAINS: frozenset[str] = frozenset({"langchain.com", "langchain.dev", "langsmith.com"})

ENV_ENABLED = "RAG_TRACE_EXPORT_ENABLED"
ENV_MODE = "RAG_TRACE_REDACTION_MODE"
ENV_ENDPOINT = "RAG_TRACE_ENDPOINT"
ENV_SELF_HOSTED = "RAG_TRACE_ENDPOINT_SELF_HOSTED"
ENV_KEY_FILE = "RAG_TRACE_PSEUDONYM_KEY_FILE"
ENV_QUEUE_CAPACITY = "RAG_TRACE_QUEUE_CAPACITY"
#: Plan 2026-11-11 wave 5: jobs exported at once (1 = one by one, as before).
ENV_EXPORT_CONCURRENCY = "RAG_TRACE_EXPORT_CONCURRENCY"
ENV_MAX_AGE = "RAG_TRACE_MAX_AGE_SECONDS"
#: The data owner's explicit opt-in for ``full`` on a cloud endpoint (M8.1).
ENV_CLOUD_FULL_TEXT = "RAG_TRACE_CLOUD_FULL_TEXT"
#: The only value that opts in.  Compared exactly: no case folding, no strip.
CLOUD_FULL_TEXT_APPROVAL = "student-text-to-langsmith-approved"
#: The LangSmith SDK's own endpoint variable, honoured as a fallback.
ENV_LANGSMITH_ENDPOINT = "LANGSMITH_ENDPOINT"
DEFAULT_LANGSMITH_ENDPOINT = "https://api.smith.langchain.com"

_MIN_KEY_BYTES = 32
_MAX_KEY_BYTES = 4_096
_DEFAULT_QUEUE_CAPACITY = 256
_MAX_QUEUE_CAPACITY = 10_000
_DEFAULT_MAX_AGE_SECONDS = 300.0
_MAX_TEXT_CHARACTERS = 32_768
_MAX_PROMPT_MESSAGES = 64
_PSEUDONYM_HEX_CHARACTERS = 32
_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_MAX_INTEGER = 2**53
_MAX_INTEGER_TUPLE = 256

# ---------------------------------------------------------------------------
# Closed vocabularies owned elsewhere.  The ``scr/DB/validation.py`` sets are
# platform and imported directly.  The answer-decision sets are private to the
# ``library`` slice (``scr/DB/schemas/native_library.py``), which platform may
# not import, so they are mirrored here and pinned to their source by
# ``test/scr/test_trace_redaction.py`` (a subset check: a new upstream value
# that is missing here fails that test rather than being silently dropped).
# ---------------------------------------------------------------------------
_ANSWER_OUTCOMES = frozenset({"model", "no_context", "clarification", "outside_sources"})
_CITATION_STATUSES = frozenset({"valid", "missing", "unknown_stripped", "unknown_stripped_overflow", "not_applicable"})
_PROMPT_VERSIONS = frozenset({
    "raven-native-answer-v1", "raven-native-answer-v2", "raven-native-library-answer-v1", "raven-native-library-answer-v2",
    "raven-native-library-answer-v3", "raven-native-library-answer-v4", "raven-native-library-answer-v5",
    "raven-native-library-answer-v6", "raven-native-library-answer-v7", "raven-native-library-answer-v8",
    "raven-native-library-answer-v9", "raven-native-library-answer-v10",
    "raven-native-chat-v10", "raven-native-question-plan-v1",
    "raven-native-social-v1", "raven-native-clarify-v1", "raven-native-turn-analysis-v1", "raven-native-turn-analysis-v2",
    # Plan 2026-11-08 (track A): the language rule in the user turn (A5), the
    # turn analysis v3/v4 (A2/A7), the course outline (A7) and the pivot (A8).
    "raven-native-library-answer-v11", "raven-native-answer-v3", "raven-native-social-v2", "raven-native-clarify-v2", "raven-native-library-answer-v12", "raven-native-answer-v4", "raven-native-image-v6",
    "raven-native-turn-analysis-v3", "raven-native-turn-analysis-v4", "raven-native-turn-analysis-v5", "raven-native-turn-analysis-v6", "raven-native-turn-analysis-v7", "raven-native-course-outline-v1",
    "raven-native-attachment-reference-v1",
    "raven-native-answer-pivot-v1",
    "raven-native-image-interpretation-v3", "raven-native-image-interpretation-mixed-v3",
    "raven-native-image-interpretation-v4", "raven-native-image-interpretation-mixed-v4",
    "raven-native-image-interpretation-v5", "raven-native-image-interpretation-mixed-v5",
    # The rewrite and title versions stay for older rows (both retired 2026-11-02).
    "raven-native-image-observation-v1", "raven-native-image-educational-v1", "raven-native-image-educational-v2", "raven-native-image-educational-mixed-v1", "raven-library-query-rewrite-v1", "raven-native-summary-v1", "raven-native-summary-v2", "raven-native-title-v1",
})
_MODEL_NAMES = frozenset({"bge-m3", "bge-m3-hybrid-v1", "bge-reranker-v2-m3", "medmo", "medmo-8b", "medmo-8b-fp8", "rag-query-medmo"})
_LIBRARY_SCOPES = frozenset({"public", "private"})
# hybrid-v1 is the only index profile since release track D1 (dense-v1 removed).
_SCORE_BASES = frozenset({"rrf-v1", "weighted-v1"})
# ``NativeAnswerDecision.query_status`` (``scr/DB/schemas/native_library.py``).
_QUERY_STATUSES = frozenset({
    "deterministic_baseline", "rewrite_used", "rewrite_unavailable_fallback", "rewrite_fallback", "not_applicable",
})
_INDEX_PROFILES = frozenset({"hybrid-v1"})
_SOURCE_KINDS = frozenset({"file", "url"})
_INGESTION_KINDS = frozenset({"index", "reindex"})
_INGESTION_OUTCOMES = frozenset({"completed", "failed"})
# The library worker's literal failure codes (``scr/stores/library/worker.py``)
# plus ``DocumentExtractionRejected._SAFE_CODES``.
_INGESTION_FAILURE_CODES = frozenset({
    "cleanup_unavailable", "embedding_unavailable", "extraction_unavailable", "gateway_backpressure",
    "library_contract", "paid_budget_unavailable", "qdrant_unavailable", "worker_failure",
    "extraction_rejected", "extraction_invalid_document", "extraction_unsupported_content",
    "extraction_resource_limit", "extraction_timeout", "extraction_quality_uncertain",
    # M13 T12: an LMS file with too little readable text, and the LMS sync
    # job's own failure codes (``scr/stores/library/lms_sync.py``).
    "extraction_needs_review", "lms_reader_unavailable", "lms_reader_rejected", "lms_catalogue_rejected",
    "lms_lesson_rejected", "lms_file_rejected", "lms_catalogue_suspicious",
})
# M13 T12: why a page of an LMS file was left out
# (``scr.stores.documents.extraction.LMS_PAGE_SKIP_REASONS``; pinned equal by
# ``test/scr/test_trace_redaction.py``).  Each is a count key ``skipped_<reason>``.
LMS_PAGE_SKIP_REASONS = (
    "no_text", "quality_uncertain", "unreadable_page", "replacement_character", "too_short",
    "low_letter_ratio", "mojibake", "presentation_forms", "low_word_ratio",
)
# M13 T12: per-item failure codes of one LMS sync run
# (``scr.stores.library.lms_sync.LMS_SYNC_FAILURE_CODES``; pinned equal).
# Each is a count key ``lms_failure_<code>``.
LMS_SYNC_FAILURE_CODES = (
    "lesson_body_rejected", "lms_lesson_rejected", "lms_lesson_mismatch", "lms_file_rejected",
    "lms_file_invalid", "lms_invalid_source_key", "lms_source_conflict", "lms_withdrawal_pending",
    "lms_index_retry_exhausted",
)
_TEXT_ORIGINS = frozenset({"extraction_manifest", "unavailable"})
# Tracing coverage (2026-11-01).  Where a question came from
# (``scr.shared.mobile_channel.is_mobile_channel``), who put a library file
# in (admin upload, a student's private upload, the LMS sync), and what the
# reranker did with each candidate.
_REQUEST_CHANNELS = frozenset({"raven", "mobile"})
_UPLOAD_CHANNELS = frozenset({"admin_upload", "student_upload", "lms_sync"})
_RERANK_DECISIONS = frozenset({"kept", "dropped"})
_RERANK_DROP_REASONS = frozenset({"keep_limit", "threshold", "duplicate", "other"})
#: The search that decided a kept candidate (plan 2026-11-19, 4.1).
_RERANK_DECIDED_BY = frozenset({"main", *(f"extra_{index}" for index in range(1, 17))})
#: At most this many records in one structured list attribute.
MAX_TRACE_RECORDS = 50
_TRACE_FAILURE_KINDS = frozenset({
    # The logging policy's ``failure_kind`` set ...
    "cancelled", "gateway_admission", "incomplete_provider_output", "invalid_provider_response", "source_denied",
    "timeout", "transport", "unknown",
    # ... plus the literal durable job/run failure kinds written under ``scr/``
    # (2026-10-06, ``grep -rn 'failure_kind="' scr``).  A computed kind (for
    # example an exception class name) is not listed and is therefore dropped.
    "analytics_unavailable", "channel_busy", "channel_lease_unavailable", "delivery_source_gone", "gateway_admission_rejected",
    "gateway_http_rejection", "gateway_signing_unavailable", "generation_lease_expired", "invalid_delivery",
    "invalid_delivery_receipt", "invalid_library_citation_output", "invalid_model_answer",
    "invalid_structured_answer_output", "library_context_failure", "library_context_invalid",
    "library_context_transient", "library_context_unavailable", "missing_persisted_answer",
    "native_history_unavailable", "native_library_e2e_deadline_after_dispatch",
    "native_library_e2e_deadline_exceeded", "native_source_stale", "native_summary_coverage_deferred",
    "owner_serialization", "paid_budget_refused", "paid_budget_unavailable", "pre_dispatch_retry_exhausted",
    "provider_output_too_large", "query_rewrite_failed", "stale_source",
    # The durable answer queue (2026-11-01): a model wait, and a job that
    # failed at the queue deadline while waiting.
    "model_cold_start", "model_capacity",
    # B9 (release 2026-11-08): the answer waited for a file sent with its
    # question, and a file it waited for was refused by indexing.
    "file_staging", "file_staging_failed",
})

#: Span names an exporter may receive.  Anything else is dropped.
SPAN_NAMES: frozenset[str] = frozenset({
    # answer job (P11, extended by M8.1 with the per-stage children)
    "job", "queue_wait", "model_run", "evidence", "feedback",
    "retrieval", "embedding", "qdrant_search", "rerank", "neighbor_lookup", "prompt_build", "delivery",
    # library ingestion job (M8.1)
    "ingestion_job", "extraction", "chunking", "chunk", "embeddings", "qdrant_upsert", "publish",
    # LMS sync job (M13 T12): one span, counts only
    "lms_sync_job",
    # Tracing coverage (2026-11-01): the cold-model wait of an answer, and an
    # ingestion's queue wait and OCR pass.
    "model_cold_start_wait", "ocr",
    # Plan P3 (2026-11-02): the v10 answer check under the answer run.
    "answer_check",
})
#: The only names a trace root may carry.
ROOT_SPAN_NAMES: frozenset[str] = frozenset({"job", "ingestion_job", "lms_sync_job"})

# Kinds.  ``obs`` delegates to ``scr.observability.safe_field_value`` alone;
# ``obs+uuid`` and ``obs+hex16`` must pass the logging policy AND the narrower
# trace type.  Everything else is a trace-only key.
_FieldKind = str
_PSEUDONYM_OUTPUT: Mapping[str, tuple[str, str]] = MappingProxyType({
    # input key -> (HMAC domain, output key).  The raw input never leaves.
    "student_user_id": ("student-v1", "student_pseudonym"),
    "conversation_ref": ("conversation-v1", "conversation_pseudonym"),
    "question_ref": ("question-v1", "question_pseudonym"),
})

IDENTIFIER_FIELDS: Mapping[str, _FieldKind] = MappingProxyType({
    # -- validated by the logging policy, unchanged --
    "trace_id": "obs",
    "outcome": "obs",
    "kind": "obs",
    "provider": "obs",
    "finish_reason": "obs",
    "has_image": "obs",
    "cache_hit": "obs",
    "duration_ms": "obs",
    "latency_ms": "obs",
    "prompt_tokens": "obs",
    "completion_tokens": "obs",
    "total_tokens": "obs",
    "cached_tokens": "obs",
    "http_status": "obs",
    "attempts": "obs",
    "retry_count": "obs",
    "retrieved_candidates": "obs",
    "input_candidates": "obs",
    "chunk_count": "obs",
    "selected": "obs",
    "queue_delay_ms": "obs",
    "source_revision": "obs",
    # -- logging policy AND narrowed to a canonical UUID / W3C span id --
    "job_id": "obs+uuid",
    "run_id": "obs+uuid",
    "request_id": "obs+uuid",
    "source_id": "obs+uuid",
    "span_id": "obs+hex16",
    # -- trace-only keys --
    "resource_id": "uuid",
    "version_id": "uuid",
    "model_run_id": "uuid",
    "input_tokens": "int",
    "output_tokens": "int",
    "upstream_http_status": "int",
    "selected_rank": "int",
    "page": "int",
    "evidence_selected": "int",
    "valid_citation_count": "int",
    "unknown_citation_count": "int",
    "cited_sentence_count": "int",
    "answer_sentence_count": "int",
    "vector_score": "float",
    "sparse_score": "float",
    "fused_rank_score": "float",
    "reranker_score": "float",
    "refused": "bool",
    "rated": "bool",
    # -- M8.1: retrieval, prompt and ingestion shape (numbers and flags only) --
    "cited": "bool",
    "chunk_index": "int",
    "chunk_characters": "int",
    "token_count": "int",
    "extracted_characters": "int",
    "prompt_message_count": "int",
    # M8.2: the model call's request parameters, captured in process.
    "max_tokens": "int",
    "temperature": "float",
    "min_tokens": "int",
    "pages": "int_tuple",
    "query_rewrite_status": "enum:query_status",
    "prompt_snapshot_complete": "bool",
    "index_profile": "enum:index_profile",
    "source_kind": "enum:source_kind",
    "ingestion_kind": "enum:ingestion_kind",
    "ingestion_outcome": "enum:ingestion_outcome",
    "ingestion_failure_code": "enum:ingestion_failure_code",
    "text_origin": "enum:text_origin",
    "job_kind": "enum:job_kind",
    "job_state": "enum:job_state",
    "invocation_kind": "enum:invocation_kind",
    "run_outcome": "enum:run_outcome",
    "usage_source": "enum:usage_source",
    "answer_outcome": "enum:answer_outcome",
    "citation_status": "enum:citation_status",
    "response_kind": "enum:image_response_kind",
    "service_grounding_outcome": "enum:image_grounding_outcome",
    "regeneration_reason": "enum:regeneration_reason",
    # Plan 2026-11-08 A3/A6: the incomplete flag and the citation-support
    # record (the status and counts are scr/observability.py's own fields).
    "answer_incomplete": "bool",
    "citation_support_status": "obs",
    "citation_supported_count": "obs",
    "citation_low_support_count": "obs",
    "pivot_status": "enum:pivot_status",
    "prompt_version": "enum:prompt_version",
    "configured_model": "enum:model_name",
    "returned_model": "enum:model_name",
    "library_scope": "enum:library_scope",
    "score_basis": "enum:score_basis",
    "feedback": "enum:feedback",
    # Named apart from the logging policy's ``failure_kind`` on purpose: the
    # durable job/run failure vocabulary is wider than the log vocabulary,
    # and a trace key may only narrow, never widen, a logging key.
    "job_failure_kind": "enum:failure_kind",
    "run_failure_kind": "enum:failure_kind",
    # -- M13 T12: tolerant LMS extraction and the LMS sync (counts and flags only) --
    "source_page_count": "int",
    "skipped_page_count": "int",
    "skipped_pages": "int_tuple",
    **{f"skipped_{reason}": "int" for reason in LMS_PAGE_SKIP_REASONS},
    "lms_sync_full": "bool",
    "lms_catalogue_courses": "int",
    "lms_catalogue_chapters": "int",
    "lms_catalogue_lessons": "int",
    "lms_lessons_read": "int",
    "lms_staged": "int",
    "lms_unchanged": "int",
    "lms_reindexed": "int",
    "lms_withdrawn": "int",
    "lms_failed": "int",
    **{f"lms_failure_{code}": "int" for code in LMS_SYNC_FAILURE_CODES},
    # -- tracing coverage (2026-11-01) --
    # Answer root: where the question came from and when, so end-to-end
    # latency from the student's action is visible; the wait before
    # generation measured from the first acceptance.
    "request_channel": "enum:request_channel",
    "message_created_at": "timestamp",
    "job_accepted_at": "timestamp",
    "message_to_accept_ms": "int",
    "message_to_complete_ms": "int",
    "pre_generation_wait_ms": "int",
    "reschedule_count": "int",
    # ``model_cold_start_wait``: the whole model wait (cold start and
    # capacity), with a count of each kind of requeue.
    "cold_start_wait_ms": "int",
    "cold_start_reschedules": "int",
    "capacity_reschedules": "int",
    # Retrieval: the evidence row's Qdrant point, every search candidate,
    # every rerank decision and every neighbour merge.  A record's text
    # sub-field leaves only in ``full`` mode (``_RECORD_SCHEMAS``).
    "point_id": "uuid",
    "search_candidate_count": "int",
    "search_candidates": "records:search_candidate",
    "rerank_candidates": "records:rerank_candidate",
    "neighbor_merges": "records:neighbor_merge",
    # Ingestion root, queue wait and OCR.
    "upload_channel": "enum:upload_channel",
    "source_byte_size": "int",
    "job_age_ms": "int",
    "ocr_page_count": "int",
    # Plan P3 (2026-11-02): the v10 answer check (counts, flags, scripts).
    # Every key but the per-section tuple is also an ``answer_check`` metric
    # field, so the logging policy validates it first.
    "plan_sub_question_count": "obs",
    "answer_section_count": "obs",
    "uncited_section_count": "obs",
    "citation_marker_count": "obs",
    "sections_match_plan": "obs",
    "script_matches": "obs",
    "question_script": "obs",
    "answer_script": "obs",
    "section_citation_counts": "int_tuple",
    **{key: "pseudonym" for key in _PSEUDONYM_OUTPUT},
})

#: The only extra keys ``full`` mode adds.  Still an allowlist.
FULL_TEXT_FIELDS: Mapping[str, _FieldKind] = MappingProxyType({
    "question_text": "text",
    "raw_completion": "text",
    "answer_text": "text",
    "prompt_messages": "messages",
    "prompt_context": "context",
    "verification_expectation": "verification",
    # M8.1 (the owner's approval, 2026-10-12): the rest of the RAG path.
    "search_query": "text",
    "rewritten_query": "text",
    "chunk_text": "text",
    "source_title": "text",
    "source_name": "text",
    "source_media_type": "text",
    # Tracing coverage (2026-11-01): an ingestion's placement and title.  A
    # course/chapter/lesson ref can be an LMS document name, which is often a
    # title, so it is text, not an identifier.
    "course_ref": "text",
    "chapter_ref": "text",
    "lesson_ref": "text",
    "resource_title": "text",
})

_ENUMS: Mapping[str, frozenset[str]] = MappingProxyType({
    "job_kind": VALID_RAG_CHAT_JOB_KINDS,
    "job_state": VALID_RAG_CHAT_JOB_STATES,
    "invocation_kind": VALID_MODEL_RUN_KINDS,
    "run_outcome": VALID_MODEL_RUN_OUTCOMES,
    "usage_source": VALID_MODEL_RUN_USAGE_SOURCES,
    "feedback": VALID_MESSAGE_FEEDBACK_VALUES,
    "answer_outcome": _ANSWER_OUTCOMES,
    "citation_status": _CITATION_STATUSES,
    "image_grounding_outcome": frozenset({"material_rejected"}),
    # Mirrors ``native_library.REGENERATION_REASONS`` (2026-11-08), pinned by a test.
    "regeneration_reason": frozenset({"empty", "repetitive", "echo", "incomplete", "foreign_script", "template_echo"}),
    # Mirrors ``native_library.PIVOT_STATUSES`` (plan 2026-11-08 A8), pinned by a test.
    "pivot_status": frozenset({"translated", "rejected", "failed"}),
    "image_response_kind": frozenset({"image_interpretation", "answer", "clarification"}),
    "prompt_version": _PROMPT_VERSIONS,
    "model_name": _MODEL_NAMES,
    "library_scope": _LIBRARY_SCOPES,
    "score_basis": _SCORE_BASES,
    "failure_kind": _TRACE_FAILURE_KINDS,
    "query_status": _QUERY_STATUSES,
    "index_profile": _INDEX_PROFILES,
    "source_kind": _SOURCE_KINDS,
    "ingestion_kind": _INGESTION_KINDS,
    "ingestion_outcome": _INGESTION_OUTCOMES,
    "ingestion_failure_code": _INGESTION_FAILURE_CODES,
    "text_origin": _TEXT_ORIGINS,
    "request_channel": _REQUEST_CHANNELS,
    "upload_channel": _UPLOAD_CHANNELS,
    "rerank_decision": _RERANK_DECISIONS,
    "rerank_drop_reason": _RERANK_DROP_REASONS,
    "rerank_decided_by": _RERANK_DECIDED_BY,
})
#: The sub-fields one structured record may carry, each with its narrowest
#: kind.  ``text`` sub-fields leave only in ``full`` mode; unknown sub-fields
#: are dropped, exactly like unknown keys.
_RECORD_SCHEMAS: Mapping[str, Mapping[str, _FieldKind]] = MappingProxyType({
    "search_candidate": MappingProxyType({
        "rank": "int", "point_id": "uuid", "resource_id": "uuid", "version_id": "uuid",
        "chunk_index": "int", "page": "int", "pages": "int_tuple",
        "vector_score": "float", "sparse_score": "float", "fused_rank_score": "float",
        "chunk_text": "text",
    }),
    "rerank_candidate": MappingProxyType({
        "rank": "int", "rerank_rank": "int", "point_id": "uuid", "resource_id": "uuid", "version_id": "uuid",
        "chunk_index": "int", "page": "int", "reranker_score": "float", "reranker_relevance": "float",
        "decision": "enum:rerank_decision", "drop_reason": "enum:rerank_drop_reason", "selected_rank": "int",
        "decided_by": "enum:rerank_decided_by",
    }),
    "neighbor_merge": MappingProxyType({
        "selected_rank": "int", "point_id": "uuid", "resource_id": "uuid", "version_id": "uuid",
        "seed_chunk_index": "int", "merged_chunk_indexes": "int_tuple", "chunk_indexes": "int_tuple",
    }),
})
_MESSAGE_ROLES = frozenset({"system", "user", "assistant"})


class TraceConfigurationRefused(RuntimeError):
    """Tracing configuration that must stop the process from starting.

    Messages name the variable and the rule, never a value read from it.
    """


# ---------------------------------------------------------------------------
# Endpoint classification
# ---------------------------------------------------------------------------


def _hostname(endpoint: str) -> str:
    try:
        parts = urlsplit(endpoint)
        host = parts.hostname
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError as error:
        raise TraceConfigurationRefused(f"{ENV_ENDPOINT} must be an absolute http(s) URL") from error
    if parts.scheme not in {"https", "http"} or not host:
        raise TraceConfigurationRefused(f"{ENV_ENDPOINT} must be an absolute http(s) URL")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise TraceConfigurationRefused(f"{ENV_ENDPOINT} must not carry credentials")
    if parts.query or parts.fragment:
        raise TraceConfigurationRefused(f"{ENV_ENDPOINT} must not carry a query or fragment")
    return host.lower().rstrip(".")


def _is_known_hosted_domain(host: str) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in KNOWN_HOSTED_TRACE_DOMAINS)


def _is_private_address(host: str) -> bool | None:
    """``True``/``False`` for an IP literal, ``None`` for a DNS name."""

    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None
    if address.is_loopback:
        return True
    if address.is_link_local or address.is_multicast or address.is_unspecified or address.is_reserved:
        return False
    return bool(address.is_private)


def classify_trace_endpoint(endpoint: str, *, self_hosted_declared: bool) -> TraceEndpointClass:
    """Return ``cloud`` unless the endpoint is provably ours (see module docstring)."""

    host = _hostname(endpoint)
    if _is_known_hosted_domain(host):
        return "cloud"
    if host == "localhost" or host.endswith(".localhost"):
        return "self_hosted"
    private = _is_private_address(host)
    if private is not None:
        return "self_hosted" if private else "cloud"
    return "self_hosted" if self_hosted_declared is True else "cloud"


def _require_plain_http_only_for_private(endpoint: str, endpoint_class: TraceEndpointClass) -> None:
    if urlsplit(endpoint).scheme == "http" and endpoint_class != "self_hosted":
        raise TraceConfigurationRefused(f"{ENV_ENDPOINT} must use https for a non-private host")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TraceExportSettings:
    """Frozen tracing configuration, read once at a process entry point."""

    enabled: bool = False
    mode: TraceRedactionMode = IDENTIFIERS_ONLY
    endpoint: str | None = None
    endpoint_class: TraceEndpointClass | None = None
    queue_capacity: int = _DEFAULT_QUEUE_CAPACITY
    max_age_seconds: float = _DEFAULT_MAX_AGE_SECONDS
    export_concurrency: int = 1
    pseudonym_key: bytes = field(default=b"", repr=False, compare=False)
    #: True only when ``RAG_TRACE_CLOUD_FULL_TEXT`` held the exact approval
    #: literal.  A boolean, so it can never carry the text it guards.
    cloud_full_text_approved: bool = False

    def __post_init__(self) -> None:
        if self.mode not in TRACE_REDACTION_MODES:
            raise TraceConfigurationRefused(f"{ENV_MODE} must be identifiers_only or full")
        if not isinstance(self.cloud_full_text_approved, bool):
            raise TraceConfigurationRefused(f"{ENV_CLOUD_FULL_TEXT} must be unset or the exact approval literal")
        if self.mode == FULL and self.endpoint_class == "cloud" and self.cloud_full_text_approved is not True:
            raise TraceConfigurationRefused(
                f"{ENV_MODE}=full is refused for a cloud trace endpoint; full mode is allowed only on a "
                f"self-hosted endpoint, or on a cloud endpoint when {ENV_CLOUD_FULL_TEXT} holds the data "
                "owner's exact approval literal"
            )
        if self.enabled:
            if self.endpoint is None or self.endpoint_class is None:
                raise TraceConfigurationRefused(f"{ENV_ENDPOINT} is required when {ENV_ENABLED}=true")
            if not isinstance(self.pseudonym_key, bytes) or not _MIN_KEY_BYTES <= len(self.pseudonym_key) <= _MAX_KEY_BYTES:
                raise TraceConfigurationRefused(
                    f"{ENV_KEY_FILE} must name a private file holding {_MIN_KEY_BYTES}..{_MAX_KEY_BYTES} bytes"
                )
        if not isinstance(self.queue_capacity, int) or isinstance(self.queue_capacity, bool) or not (
            1 <= self.queue_capacity <= _MAX_QUEUE_CAPACITY
        ):
            raise TraceConfigurationRefused(f"{ENV_QUEUE_CAPACITY} must be an integer in 1..{_MAX_QUEUE_CAPACITY}")
        if not isinstance(self.export_concurrency, int) or isinstance(self.export_concurrency, bool) or not (
            1 <= self.export_concurrency <= 32
        ):
            raise TraceConfigurationRefused(f"{ENV_EXPORT_CONCURRENCY} must be an integer in 1..32")
        if not isinstance(self.max_age_seconds, float) or not math.isfinite(self.max_age_seconds) or not (
            0 < self.max_age_seconds <= 86_400
        ):
            raise TraceConfigurationRefused(f"{ENV_MAX_AGE} must be a number of seconds in (0, 86400]")

    def __repr__(self) -> str:  # the key never appears, not even its length
        return (
            f"TraceExportSettings(enabled={self.enabled!r}, mode={self.mode!r}, "
            f"endpoint_class={self.endpoint_class!r}, queue_capacity={self.queue_capacity!r}, "
            f"cloud_full_text_approved={self.cloud_full_text_approved!r})"
        )

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "TraceExportSettings":
        """Read and validate the tracing variables; raise to refuse startup.

        The mode/endpoint rule is checked even while tracing is disabled, so a
        refused combination is loud the day it is written rather than the day
        someone flips ``RAG_TRACE_EXPORT_ENABLED``.  The key file is read only
        when tracing is enabled.
        """

        env = os.environ if environ is None else environ
        enabled = strict_boolean(ENV_ENABLED, env.get(ENV_ENABLED), default=False)
        raw_mode = (env.get(ENV_MODE) or "").strip() or IDENTIFIERS_ONLY
        if raw_mode not in TRACE_REDACTION_MODES:
            raise TraceConfigurationRefused(f"{ENV_MODE} must be identifiers_only or full")
        declared = strict_boolean(ENV_SELF_HOSTED, env.get(ENV_SELF_HOSTED), default=False)
        approved = _cloud_full_text_approval(env.get(ENV_CLOUD_FULL_TEXT))
        endpoint = _resolve_endpoint(env, enabled=enabled)
        endpoint_class: TraceEndpointClass | None = None
        if endpoint is not None:
            endpoint_class = classify_trace_endpoint(endpoint, self_hosted_declared=declared)
            _require_plain_http_only_for_private(endpoint, endpoint_class)
        capacity = _bounded_int(env.get(ENV_QUEUE_CAPACITY), ENV_QUEUE_CAPACITY, _DEFAULT_QUEUE_CAPACITY)
        max_age = _bounded_float(env.get(ENV_MAX_AGE), ENV_MAX_AGE, _DEFAULT_MAX_AGE_SECONDS)
        if enabled and endpoint is None:
            raise TraceConfigurationRefused(f"{ENV_ENDPOINT} is required when {ENV_ENABLED}=true")
        key = _read_key_file(env.get(ENV_KEY_FILE)) if enabled else b""
        return cls(
            enabled=enabled,
            mode=raw_mode,  # type: ignore[arg-type]
            endpoint=endpoint,
            endpoint_class=endpoint_class,
            queue_capacity=capacity,
            max_age_seconds=max_age,
            export_concurrency=_bounded_int(env.get(ENV_EXPORT_CONCURRENCY), ENV_EXPORT_CONCURRENCY, 1),
            pseudonym_key=key,
            cloud_full_text_approved=approved,
        )


def _cloud_full_text_approval(raw: str | None) -> bool:
    """``True`` only for the exact literal; refuse every other non-empty value.

    The value is compared byte for byte and is never echoed: a near miss is a
    configuration error, not a quiet "no".
    """

    if raw is None or raw == "":
        return False
    if hmac.compare_digest(raw.encode("utf-8", "surrogatepass"), CLOUD_FULL_TEXT_APPROVAL.encode("ascii")):
        return True
    raise TraceConfigurationRefused(
        f"{ENV_CLOUD_FULL_TEXT} must be unset or exactly the data owner's approval literal; any other value is refused"
    )


def _resolve_endpoint(env: Mapping[str, str], *, enabled: bool) -> str | None:
    """``RAG_TRACE_ENDPOINT``, else ``LANGSMITH_ENDPOINT``, else the hosted default when enabled.

    A disagreement between the two is refused only while export is enabled:
    then it would be ambiguous where student text goes.  While disabled the
    first one set is still classified, so ``full`` on a cloud endpoint stays
    loud the day it is written.
    """

    own = (env.get(ENV_ENDPOINT) or "").strip() or None
    langsmith = (env.get(ENV_LANGSMITH_ENDPOINT) or "").strip() or None
    if enabled and own is not None and langsmith is not None and own.rstrip("/") != langsmith.rstrip("/"):
        raise TraceConfigurationRefused(
            f"{ENV_ENDPOINT} and {ENV_LANGSMITH_ENDPOINT} must name the same endpoint when both are set"
        )
    if own is not None:
        return own
    if langsmith is not None:
        return langsmith
    return DEFAULT_LANGSMITH_ENDPOINT if enabled else None


def _bounded_int(raw: str | None, name: str, default: int) -> int:
    value = (raw or "").strip()
    if not value:
        return default
    if not value.isdigit():
        raise TraceConfigurationRefused(f"{name} must be an integer")
    return int(value)


def _bounded_float(raw: str | None, name: str, default: float) -> float:
    value = (raw or "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError as error:
        raise TraceConfigurationRefused(f"{name} must be a number") from error


def _read_key_file(raw_path: str | None) -> bytes:
    """Read the HMAC key from a private regular file; never echo it."""

    refused = TraceConfigurationRefused(
        f"{ENV_KEY_FILE} must name a private regular file holding {_MIN_KEY_BYTES}..{_MAX_KEY_BYTES} bytes"
    )
    path_text = (raw_path or "").strip()
    if not path_text:
        raise refused
    path = Path(path_text)
    try:
        status = path.lstat()
    except OSError as error:
        raise refused from error
    if not stat.S_ISREG(status.st_mode) or status.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise refused
    if status.st_size > _MAX_KEY_BYTES + 2:
        raise refused
    try:
        key = path.read_bytes().rstrip(b"\r\n")
    except OSError as error:
        raise refused from error
    if not _MIN_KEY_BYTES <= len(key) <= _MAX_KEY_BYTES:
        raise refused
    return key


# ---------------------------------------------------------------------------
# Pseudonyms
# ---------------------------------------------------------------------------


def canonical_erp_user_name(value: object) -> str | None:
    """The identity the database compares, or ``None`` when the layer refuses it.

    Strips trailing U+0020 only (``utf8mb4_unicode_ci`` is PAD SPACE), then
    applies ``validate_access_user_id`` -- the identity layer's single rule.
    """

    if not isinstance(value, str):
        return None
    candidate = value.rstrip(" ")
    try:
        return validate_access_user_id(candidate)
    except ValueError:
        return None


def _canonical_reference(value: object) -> str | None:
    """A conversation or question locator: a tuple of identifiers and integers."""

    if not isinstance(value, tuple) or not 1 <= len(value) <= 6:
        return None
    parts: list[str] = []
    for item in value:
        if isinstance(item, bool):
            return None
        if isinstance(item, int):
            if not 0 <= item < _MAX_INTEGER:
                return None
            parts.append(str(item))
            continue
        if not isinstance(item, str):
            return None
        # Same collation (and the same PAD SPACE) as every stored locator.
        stripped = item.rstrip(" ")
        if not stripped or len(stripped) > 255 or any(not ch.isprintable() for ch in stripped):
            return None
        parts.append(stripped)
    return "\x1f".join(parts)


@dataclass(frozen=True)
class _PseudonymKey:
    secret: bytes = field(repr=False)

    def digest(self, domain: str, canonical: str) -> str:
        message = domain.encode("ascii") + b"\x00" + canonical.encode("utf-8")
        return hmac.new(self.secret, message, hashlib.sha256).hexdigest()[:_PSEUDONYM_HEX_CHARACTERS]

    def __repr__(self) -> str:
        return "_PseudonymKey(<redacted>)"


# ---------------------------------------------------------------------------
# Spans
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RawSpan:
    """An unredacted span assembled from recorded facts.  Never exported."""

    name: str
    span_id: str
    parent_span_id: str | None
    start: datetime | None
    end: datetime | None
    attributes: Mapping[str, Any] = field(repr=False)


@dataclass(frozen=True)
class RawTrace:
    """An unredacted trace: a root span first, then its descendants."""

    trace_id: str
    spans: tuple[RawSpan, ...]


_MINT = object()


@dataclass(frozen=True)
class RedactedSpan:
    """A span that has passed the boundary.  Only the redactor constructs one."""

    name: str
    span_id: str
    parent_span_id: str | None
    start_time_utc: str | None
    end_time_utc: str | None
    attributes: Mapping[str, Any] = field(repr=False)
    _mint: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint is not _MINT:
            raise TypeError("RedactedSpan is constructed only by TraceRedactor.redact_trace")


@dataclass(frozen=True)
class RedactedTrace:
    """The only payload type a trace exporter accepts."""

    trace_id: str
    mode: TraceRedactionMode
    spans: tuple[RedactedSpan, ...]
    _mint: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint is not _MINT:
            raise TypeError("RedactedTrace is constructed only by TraceRedactor.redact_trace")

    @property
    def root(self) -> RedactedSpan:
        return self.spans[0]


def _utc_text(value: object) -> str | None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _canonical_uuid(value: object) -> str | None:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        try:
            parsed = UUID(value)
        except (ValueError, AttributeError):
            return None
        return str(parsed) if str(parsed) == value.lower() else None
    return None


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < _MAX_INTEGER:
        return None
    return value


def _int_tuple(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, (list, tuple)) or len(value) > _MAX_INTEGER_TUPLE:
        return None
    result: list[int] = []
    for item in value:
        number = _non_negative_int(item)
        if number is None:
            return None
        result.append(number)
    return tuple(result)


def _bounded_text(value: object) -> str | None:
    return value[:_MAX_TEXT_CHARACTERS] if isinstance(value, str) else None


def _messages(value: object) -> tuple[Mapping[str, str], ...] | None:
    if not isinstance(value, (list, tuple)) or len(value) > _MAX_PROMPT_MESSAGES:
        return None
    rendered: list[Mapping[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping):
            return None
        role, content = item.get("role"), item.get("content")
        if role not in _MESSAGE_ROLES or not isinstance(content, str):
            return None
        rendered.append(MappingProxyType({"role": role, "content": content[:_MAX_TEXT_CHARACTERS]}))
    return tuple(rendered)


MAX_CONTEXT_SOURCES = 20


MAX_PARTS_PER_SOURCE = 3


MAX_CONTEXT_PARTS = 60


MAX_CONTEXT_BYTES = 65_535


MAX_CONTEXT_TEXT_CHARS = 32_768


MAX_CONTEXT_PROVENANCE_ITEMS = 256


def _uint(value):
    if type(value) is not int or not 0 <= value < 2**53:
        raise ValueError("invalid context integer")
    return value


def _page(value):
    return None if value is None else _uint(value)


def _text(value, *, optional=False, limit=512):
    if optional and value is None:
        return None
    if type(value) is not str or len(value) > limit:
        raise ValueError("invalid context text")
    return value


def _uuid(value):
    if type(value) is not UUID:
        raise ValueError("invalid context identity")
    return str(value)


def _score(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("invalid context score")
    return value


def text_expectation(text):
    if type(text) is not str:
        raise ValueError("invalid captured text")
    encoded = text.encode("utf-8")
    return {"characters": len(text), "utf8_bytes": len(encoded), "sha256": hashlib.sha256(encoded).hexdigest()}


@dataclass(frozen=True, repr=False)
class ContextSpan:
    page: int | None
    start: int
    end: int

    def payload(self):
        page, start, end = _page(self.page), _uint(self.start), _uint(self.end)
        if end <= start:
            raise ValueError("invalid context span")
        return {"page": page, "start": start, "end": end}


def _provenance(page, pages, spans):
    if type(pages) is not tuple or type(spans) is not tuple:
        raise ValueError("invalid context provenance shape")
    if len(pages) > MAX_CONTEXT_PROVENANCE_ITEMS or len(spans) > MAX_CONTEXT_PROVENANCE_ITEMS:
        raise ValueError("context provenance exceeds limit")
    rendered_pages = [_uint(item) for item in pages]
    if rendered_pages != sorted(set(rendered_pages)):
        raise ValueError("invalid context pages")
    if any(type(item) is not ContextSpan for item in spans):
        raise ValueError("invalid context span type")
    rendered_spans = [item.payload() for item in spans]
    if any(left["end"] > right["start"] for left, right in zip(rendered_spans, rendered_spans[1:])):
        raise ValueError("unordered context spans")
    return {"page": _page(page), "pages": rendered_pages, "source_spans": rendered_spans}


@dataclass(frozen=True, repr=False)
class ContextPart:
    chunk_index: int
    start: int
    end: int
    page: int | None
    pages: tuple[int, ...]
    source_spans: tuple[ContextSpan, ...]

    def payload(self, source_text, seed_index):
        start, end = _uint(self.start), _uint(self.end)
        if not start < end <= len(source_text):
            raise ValueError("invalid context part range")
        excerpt = source_text[start:end]
        return {"chunk_index": _uint(self.chunk_index), "seed": self.chunk_index == seed_index,
                "start": start, "end": end, "text": excerpt, **text_expectation(excerpt),
                **_provenance(self.page, self.pages, self.source_spans)}


@dataclass(frozen=True, repr=False)
class ContextSource:
    rank: int
    label: str
    resource_id: UUID
    version_id: UUID
    seed_point_id: UUID
    seed_chunk_index: int
    collection_name: str
    scope: str
    course_ref: str
    chapter_ref: str | None
    owner_user_id: str | None
    text: str = field(repr=False)
    parts: tuple[ContextPart, ...] = field(repr=False)
    page: int | None
    pages: tuple[int, ...]
    source_spans: tuple[ContextSpan, ...]
    source_name: str | None
    resource_title: str | None
    lesson_title: str | None
    course_title: str | None
    component: str | None
    seed_text_digest: str
    vector_score: float | None
    reranker_score: float | None
    reranker_relevance: float | None
    reranker_relevance_transform: str | None
    sparse_score: float | None
    fused_rank_score: float | None
    score_basis: str
    collection_policy_version: str

    def payload(self, *, owner_pseudonym):
        # Only a boundary-owned pseudonym callback is accepted by composition;
        # raw owner names never enter the returned context payload.
        text = _text(self.text, limit=MAX_CONTEXT_TEXT_CHARS)
        if type(self.parts) is not tuple or not 1 <= len(self.parts) <= MAX_PARTS_PER_SOURCE:
            raise ValueError("invalid context parts")
        if any(type(part) is not ContextPart for part in self.parts):
            raise ValueError("invalid context part type")
        seed = _uint(self.seed_chunk_index)
        parts = [part.payload(text, seed) for part in self.parts]
        indexes = [part["chunk_index"] for part in parts]
        if indexes != sorted(set(indexes)) or sum(part["seed"] for part in parts) != 1:
            raise ValueError("invalid context part order")
        if any(left["end"] > right["start"] for left, right in zip(parts, parts[1:])):
            raise ValueError("overlapping context ranges")
        rank = _uint(self.rank)
        if not 1 <= rank <= MAX_CONTEXT_SOURCES or self.label != f"S{rank}":
            raise ValueError("invalid context label")
        owner = _text(self.owner_user_id, optional=True, limit=140)
        owner_key = None if owner is None else owner_pseudonym(owner)
        if owner is not None and (type(owner_key) is not str or len(owner_key) != _PSEUDONYM_HEX_CHARACTERS or any(c not in "0123456789abcdef" for c in owner_key)):
            raise ValueError("invalid context owner pseudonym")
        metadata = {
            "resource_id": _uuid(self.resource_id), "version_id": _uuid(self.version_id),
            "seed_point_id": _uuid(self.seed_point_id), "seed_chunk_index": seed,
            "collection_name": _text(self.collection_name), "scope": _text(self.scope),
            "course_ref": _text(self.course_ref), "chapter_ref": _text(self.chapter_ref, optional=True),
            "owner_key": owner_key,
            "source_name": _text(self.source_name, optional=True),
            "resource_title": _text(self.resource_title, optional=True),
            "lesson_title": _text(self.lesson_title, optional=True),
            "course_title": _text(self.course_title, optional=True),
            "component": _text(self.component, optional=True),
            "seed_text_digest": _text(self.seed_text_digest, limit=64),
            "vector_score": _score(self.vector_score), "reranker_score": _score(self.reranker_score),
            "reranker_relevance": _score(self.reranker_relevance),
            "reranker_relevance_transform": _text(self.reranker_relevance_transform, optional=True),
            "sparse_score": _score(self.sparse_score), "fused_rank_score": _score(self.fused_rank_score),
            "score_basis": _text(self.score_basis), "collection_policy_version": _text(self.collection_policy_version),
            **_provenance(self.page, self.pages, self.source_spans),
        }
        return {"rank": rank, "label": self.label, "text": text, **text_expectation(text),
                "metadata": metadata, "parts": parts}


@dataclass(frozen=True, repr=False)
class PromptContextCapture:
    sources: tuple[ContextSource, ...] = field(repr=False)
    original_source_count: int
    original_part_count: int
    original_text_bytes: int
    complete: bool
    failure_code: str | None = None

    def payload(self, *, owner_pseudonym):
        if self.complete is not True or self.failure_code is not None:
            raise ValueError("context capture is incomplete")
        if type(self.sources) is not tuple or len(self.sources) > MAX_CONTEXT_SOURCES:
            raise ValueError("context source count exceeds limit")
        if any(type(source) is not ContextSource for source in self.sources):
            raise ValueError("invalid context source type")
        values = [source.payload(owner_pseudonym=owner_pseudonym) for source in self.sources]
        parts = sum(len(value["parts"]) for value in values)
        byte_count = sum(value["utf8_bytes"] for value in values)
        if parts > MAX_CONTEXT_PARTS or byte_count > MAX_CONTEXT_BYTES:
            raise ValueError("context total exceeds limit")
        if [value["rank"] for value in values] != list(range(1, len(values) + 1)):
            raise ValueError("context sources are unordered")
        expected = tuple(_uint(value) for value in (self.original_source_count, self.original_part_count, self.original_text_bytes))
        if (len(values), parts, byte_count) != expected:
            raise ValueError("context capture counts differ")
        return values


def context_text_expectation(sources):
    """Pre-bound counts and text hashes; no text or raw owner identities."""
    if type(sources) is not tuple or any(type(source) is not ContextSource for source in sources):
        raise ValueError("invalid context expectation source")
    if len(sources) > MAX_CONTEXT_SOURCES:
        raise ValueError("context expectation exceeds source limit")
    values = []
    for source in sources:
        rank = _uint(source.rank)
        if not 1 <= rank <= MAX_CONTEXT_SOURCES or source.label != f"S{rank}":
            raise ValueError("invalid context expectation label")
        if type(source.parts) is not tuple or len(source.parts) > MAX_PARTS_PER_SOURCE:
            raise ValueError("context expectation exceeds part limit")
        if any(type(part) is not ContextPart for part in source.parts):
            raise ValueError("invalid context expectation part")
        values.append({"rank": rank, "label": f"S{rank}", **text_expectation(source.text),
                       "parts": [{"chunk_index": _uint(part.chunk_index), "start": _uint(part.start), "end": _uint(part.end),
                                  **text_expectation(source.text[part.start:part.end])} for part in source.parts],
                       "pages_count": len(source.pages), "source_spans_count": len(source.source_spans)})
    encoded = json.dumps(values, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    return {"source_count": len(sources), "part_count": sum(len(source.parts) for source in sources),
            "text_utf8_bytes": sum(len(source.text.encode("utf-8")) for source in sources),
            "ordered_text_sha256": hashlib.sha256(encoded).hexdigest(), "items": values}


def copy_context_source(source, rank):
    """Copy only declared LibrarySource fields; never retain the live source."""
    def spans(values):
        if type(values) is not tuple:
            raise ValueError("invalid context source spans")
        if len(values) > MAX_CONTEXT_PROVENANCE_ITEMS:
            raise ValueError("context source spans exceed limit")
        return tuple(ContextSpan(value.page, value.start, value.end) for value in values)

    text = source.text
    parts = source.merged_parts
    if type(parts) is not tuple or len(parts) > MAX_PARTS_PER_SOURCE:
        raise ValueError("context source parts exceed limit")
    copied_parts = tuple(ContextPart(part.chunk_index, part.start, part.end, part.page,
        tuple(part.pages), spans(part.source_spans)) for part in parts)
    if not copied_parts:
        copied_parts = (ContextPart(source.chunk_index, 0, len(text), source.page,
            tuple(source.pages or ()), spans(source.source_spans)),)
    return ContextSource(rank=rank, label=source.label, resource_id=source.resource_id,
        version_id=source.version_id, seed_point_id=source.point_id, seed_chunk_index=source.chunk_index,
        collection_name=source.collection_name, scope=source.scope, course_ref=source.course_ref,
        chapter_ref=source.chapter_ref, owner_user_id=source.owner_user_id, text=text, parts=copied_parts,
        page=source.page, pages=tuple(source.pages or ()), source_spans=spans(source.source_spans),
        source_name=source.source_name, resource_title=source.resource_title, lesson_title=source.lesson_title,
        course_title=source.course_title, component=source.component, seed_text_digest=source.text_digest,
        vector_score=source.score, reranker_score=source.reranker_score,
        reranker_relevance=source.reranker_relevance, reranker_relevance_transform=source.reranker_relevance_transform,
        sparse_score=source.sparse_score, fused_rank_score=source.fused_rank_score,
        score_basis=source.score_basis, collection_policy_version=source.collection_policy_version)


def capture_prompt_context(sources):
    """Best-effort full-mode snapshot of the already-budgeted prompt sources."""
    count = parts_count = byte_count = None
    try:
        if type(sources) is not tuple:
            raise ValueError("invalid context source collection")
        count = len(sources)
        # Once the outer cap is exceeded, unmeasured totals remain unknown.
        if count > MAX_CONTEXT_SOURCES:
            raise ValueError("context source count exceeds limit")
        parts_count = sum(len(source.merged_parts) or 1 for source in sources)
        byte_count = sum(len(source.text.encode("utf-8")) for source in sources)
        copied = tuple(copy_context_source(source, rank) for rank, source in enumerate(sources, 1))
        captured = PromptContextCapture(copied, count, parts_count, byte_count, True)
        # Structural validation only; the real redactor still owns pseudonymization.
        captured.payload(owner_pseudonym=lambda _: "0" * _PSEUDONYM_HEX_CHARACTERS)
        return captured
    except Exception:
        return PromptContextCapture((), count, parts_count, byte_count, False, "capture_incomplete")


def prompt_context_expectation(captured):
    if type(captured) is not PromptContextCapture:
        return None
    if not captured.complete:
        return {"source_count": captured.original_source_count,
                "part_count": captured.original_part_count,
                "text_utf8_bytes": captured.original_text_bytes,
                "ordered_text_sha256": None, "items": []}
    return context_text_expectation(captured.sources)


def _verification_shape(value, keys):
    if not isinstance(value, Mapping) or set(value) != set(keys):
        raise ValueError("invalid verification shape")
    return value


def _verification_digest(value, *, nullable=False):
    if value is None and nullable:
        return None
    value = _verification_shape(value, ("characters", "utf8_bytes", "sha256"))
    characters, byte_count = _uint(value["characters"]), _uint(value["utf8_bytes"])
    if not characters <= byte_count <= characters * 4:
        raise ValueError("invalid verification text lengths")
    digest = value["sha256"]
    if type(digest) is not str or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("invalid verification digest")
    return {"characters": characters, "utf8_bytes": byte_count, "sha256": digest}


def _verification_id(value, *, nullable=False):
    if value is None and nullable:
        return None
    if type(value) is not str or len(value) != 36 or str(UUID(value)) != value:
        raise ValueError("invalid verification identity")
    return value


def _verification_list(value, limit):
    if type(value) not in (tuple, list) or len(value) > limit:
        raise ValueError("invalid verification count")
    return value


def _verification_context(value):
    if value is None:
        return None
    value = _verification_shape(value, ("source_count", "part_count", "text_utf8_bytes", "ordered_text_sha256", "items"))
    items = []
    for source in _verification_list(value["items"], MAX_CONTEXT_SOURCES):
        source = _verification_shape(source, ("rank", "label", "characters", "utf8_bytes", "sha256",
                                              "parts", "pages_count", "source_spans_count"))
        rank = _uint(source["rank"])
        if not 1 <= rank <= MAX_CONTEXT_SOURCES or source["label"] != f"S{rank}":
            raise ValueError("invalid verification rank")
        parts = []
        for part in _verification_list(source["parts"], MAX_PARTS_PER_SOURCE):
            part = _verification_shape(part, ("chunk_index", "start", "end", "characters", "utf8_bytes", "sha256"))
            parts.append({"chunk_index": _uint(part["chunk_index"]), "start": _uint(part["start"]),
                          "end": _uint(part["end"]), **_verification_digest({key: part[key] for key in ("characters", "utf8_bytes", "sha256")})})
        items.append({"rank": rank, "label": f"S{rank}", "parts": parts,
                      "pages_count": _uint(source["pages_count"]), "source_spans_count": _uint(source["source_spans_count"]),
                      **_verification_digest({key: source[key] for key in ("characters", "utf8_bytes", "sha256")})})
    digest = value["ordered_text_sha256"]
    if digest is not None and (type(digest) is not str or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest)):
        raise ValueError("invalid verification context digest")
    return {"source_count": None if value["source_count"] is None else _uint(value["source_count"]),
            "part_count": None if value["part_count"] is None else _uint(value["part_count"]),
            "text_utf8_bytes": None if value["text_utf8_bytes"] is None else _uint(value["text_utf8_bytes"]),
            "ordered_text_sha256": digest, "items": items}


def verification_expectation_payload(value):
    """Explicit shape, enums, numeric counts and hashes only; no text fallback."""
    base_keys = ("lifecycle_started", "loss_detected", "expected_final_invocation_id",
        "final_binding_id", "no_answer_reason", "question", "final_answer", "starts", "completions")
    # ``rejected_answer_ids`` (2026-11-08) is optional so older receipts verify.
    value = _verification_shape(value, base_keys + (("rejected_answer_ids",) if
        isinstance(value, Mapping) and "rejected_answer_ids" in value else ()))
    rejected = [_verification_id(item) for item in _verification_list(value.get("rejected_answer_ids", ()), 2)]
    if type(value["lifecycle_started"]) is not bool or type(value["loss_detected"]) is not bool:
        raise ValueError("invalid verification flags")
    reason = value["no_answer_reason"]
    if reason not in (None, "clarification", "course_choice"):
        raise ValueError("invalid verification reason")
    starts, completions = [], []
    for start in _verification_list(value["starts"], 16):
        start = _verification_shape(start, ("run_id", "kind", "prompt_snapshot_complete", "prompt", "context"))
        if start["kind"] not in ("answer", "answer_plan", "query_rewrite", "title", "summary") or type(start["prompt_snapshot_complete"]) is not bool:
            raise ValueError("invalid verification invocation")
        prompt = None
        if start["prompt"] is not None:
            prompt = []
            for message in _verification_list(start["prompt"], 64):
                message = _verification_shape(message, ("role", "characters", "utf8_bytes", "sha256"))
                if message["role"] not in ("system", "user", "assistant", "tool"):
                    raise ValueError("invalid verification role")
                prompt.append({"role": message["role"], **_verification_digest({key: message[key] for key in ("characters", "utf8_bytes", "sha256")})})
        starts.append({"run_id": _verification_id(start["run_id"]), "kind": start["kind"],
                       "prompt_snapshot_complete": start["prompt_snapshot_complete"], "prompt": prompt,
                       "context": _verification_context(start["context"])})
    for completed in _verification_list(value["completions"], 16):
        completed = _verification_shape(completed, ("run_id", "kind", "outcome", "raw_completion"))
        if completed["kind"] not in ("answer", "answer_plan", "query_rewrite", "title", "summary") \
                or completed["outcome"] not in ("succeeded", "failed", "cancelled", "uncertain"):
            raise ValueError("invalid verification completion")
        completions.append({"run_id": _verification_id(completed["run_id"]), "kind": completed["kind"],
                            "outcome": completed["outcome"], "raw_completion": _verification_digest(completed["raw_completion"], nullable=True)})
    return {"lifecycle_started": value["lifecycle_started"], "loss_detected": value["loss_detected"],
            "expected_final_invocation_id": _verification_id(value["expected_final_invocation_id"], nullable=True),
            "final_binding_id": _verification_id(value["final_binding_id"], nullable=True), "no_answer_reason": reason,
            "rejected_answer_ids": rejected,
            "question": _verification_digest(value["question"], nullable=True),
            "final_answer": _verification_digest(value["final_answer"], nullable=True), "starts": starts, "completions": completions}


class TraceRedactor:
    """The single function every outbound trace payload passes through."""

    def __init__(self, *, mode: TraceRedactionMode, pseudonym_key: bytes) -> None:
        if mode not in TRACE_REDACTION_MODES:
            raise TraceConfigurationRefused(f"{ENV_MODE} must be identifiers_only or full")
        if not isinstance(pseudonym_key, bytes) or not _MIN_KEY_BYTES <= len(pseudonym_key) <= _MAX_KEY_BYTES:
            raise TraceConfigurationRefused(f"{ENV_KEY_FILE} must hold {_MIN_KEY_BYTES}..{_MAX_KEY_BYTES} bytes")
        self._mode: TraceRedactionMode = mode
        self._key = _PseudonymKey(pseudonym_key)
        self._fields: Mapping[str, _FieldKind] = (
            MappingProxyType({**IDENTIFIER_FIELDS, **FULL_TEXT_FIELDS}) if mode == FULL else IDENTIFIER_FIELDS
        )

    @classmethod
    def from_settings(cls, settings: TraceExportSettings) -> "TraceRedactor":
        return cls(mode=settings.mode, pseudonym_key=settings.pseudonym_key)

    @property
    def mode(self) -> TraceRedactionMode:
        return self._mode

    def __repr__(self) -> str:
        return f"TraceRedactor(mode={self._mode!r})"

    # -- pseudonyms ---------------------------------------------------------

    def student_pseudonym(self, user_name: object) -> str | None:
        canonical = canonical_erp_user_name(user_name)
        return None if canonical is None else self._key.digest("student-v1", canonical)

    def _pseudonym(self, key: str, value: object) -> tuple[str, str] | None:
        domain, output_key = _PSEUDONYM_OUTPUT[key]
        canonical = canonical_erp_user_name(value) if key == "student_user_id" else _canonical_reference(value)
        if canonical is None:
            return None
        return output_key, self._key.digest(domain, canonical)

    # -- fields -------------------------------------------------------------

    def _value(self, key: str, kind: _FieldKind, value: object) -> object | None:
        if kind == "obs":
            return safe_field_value(key, value)
        if kind == "obs+uuid":
            uuid_text = _canonical_uuid(value)
            return uuid_text if uuid_text is not None and safe_field_value(key, uuid_text) == uuid_text else None
        if kind == "obs+hex16":
            return value if isinstance(value, str) and _HEX16.fullmatch(value) and safe_field_value(key, value) == value else None
        if kind == "uuid":
            return _canonical_uuid(value)
        if kind == "int":
            return _non_negative_int(value)
        if kind == "int_tuple":
            return _int_tuple(value)
        if kind == "float":
            return _finite_float(value)
        if kind == "bool":
            return value if isinstance(value, bool) else None
        if kind.startswith("enum:"):
            allowed = _ENUMS[kind.removeprefix("enum:")]
            return value if isinstance(value, str) and value in allowed else None
        if kind == "text":
            return _bounded_text(value)
        if kind == "timestamp":
            return _utc_text(value)
        if kind.startswith("records:"):
            return self._records(_RECORD_SCHEMAS[kind.removeprefix("records:")], value)
        if kind == "messages":
            return _messages(value)
        if kind == "verification":
            try:
                return verification_expectation_payload(value)
            except (TypeError, ValueError, OverflowError):
                return None
        if kind == "context":
            if type(value) is not PromptContextCapture:
                return None
            try:
                return value.payload(owner_pseudonym=self.student_pseudonym)
            except (TypeError, ValueError, OverflowError):
                return None
        return None

    def _records(self, schema: Mapping[str, _FieldKind], value: object) -> tuple[Mapping[str, Any], ...] | None:
        """A bounded list of flat records, each through its own sub-allowlist.

        A ``text`` sub-field is kept only in ``full`` mode, so
        ``identifiers_only`` exports the numbers and ids of every candidate
        and none of its text.  A record left with nothing is dropped.
        """

        if not isinstance(value, (list, tuple)) or len(value) > MAX_TRACE_RECORDS:
            return None
        rendered: list[Mapping[str, Any]] = []
        for item in value:
            if not isinstance(item, Mapping):
                return None
            kept: dict[str, Any] = {}
            for key, sub_value in item.items():
                kind = schema.get(key) if isinstance(key, str) else None
                if kind is None or sub_value is None:
                    continue
                if kind == "text" and self._mode != FULL:
                    continue
                safe = self._value(key, kind, sub_value)
                if safe is not None:
                    kept[key] = safe
            if kept:
                rendered.append(MappingProxyType(kept))
        return tuple(rendered)

    def redact_attributes(self, attributes: Mapping[str, Any]) -> dict[str, Any]:
        """Apply the allowlist: unknown keys and invalid values are dropped."""

        result: dict[str, Any] = {}
        if not isinstance(attributes, Mapping):
            return result
        for key, value in attributes.items():
            if not isinstance(key, str):
                continue
            kind = self._fields.get(key)
            if kind is None or value is None:
                continue
            if kind == "pseudonym":
                produced = self._pseudonym(key, value)
                if produced is not None:
                    result[produced[0]] = produced[1]
                continue
            safe = self._value(key, kind, value)
            if safe is not None:
                result[key] = safe
        return result

    def redact_trace(self, trace: RawTrace) -> RedactedTrace | None:
        """Redact a whole trace, or return ``None`` when it has no valid root.

        Span names and ids are structural and checked too: a span with an
        unknown name, a malformed id or a parent outside this trace is dropped
        (with its subtree, since its children then have no parent).
        """

        if not isinstance(trace, RawTrace) or not isinstance(trace.trace_id, str) or not _HEX32.fullmatch(trace.trace_id):
            return None
        if trace.trace_id == "0" * 32:
            return None
        accepted: list[RedactedSpan] = []
        known: set[str] = set()
        for index, span in enumerate(trace.spans):
            if not isinstance(span, RawSpan) or span.name not in SPAN_NAMES:
                continue
            if not isinstance(span.span_id, str) or not _HEX16.fullmatch(span.span_id) or span.span_id == "0" * 16:
                continue
            if span.span_id in known:
                continue
            if index == 0:
                if span.parent_span_id is not None or span.name not in ROOT_SPAN_NAMES:
                    return None
            elif span.parent_span_id not in known:
                continue
            known.add(span.span_id)
            accepted.append(
                RedactedSpan(
                    name=span.name,
                    span_id=span.span_id,
                    parent_span_id=span.parent_span_id,
                    start_time_utc=_utc_text(span.start),
                    end_time_utc=_utc_text(span.end),
                    attributes=MappingProxyType(self.redact_attributes(span.attributes)),
                    _mint=_MINT,
                )
            )
        if not accepted:
            return None
        return RedactedTrace(trace_id=trace.trace_id, mode=self._mode, spans=tuple(accepted), _mint=_MINT)


def trace_id_from_traceparent(value: object) -> str | None:
    """The 32-hex trace id of a valid stored ``traceparent``, else ``None``."""

    parent = validate_traceparent(value if isinstance(value, str) else None)
    return parent.split("-")[1] if parent else None


__all__ = [
    "FULL",
    "FULL_TEXT_FIELDS",
    "IDENTIFIERS_ONLY",
    "IDENTIFIER_FIELDS",
    "CLOUD_FULL_TEXT_APPROVAL",
    "DEFAULT_LANGSMITH_ENDPOINT",
    "ENV_CLOUD_FULL_TEXT",
    "KNOWN_HOSTED_TRACE_DOMAINS",
    "ROOT_SPAN_NAMES",
    "RawSpan",
    "RawTrace",
    "RedactedSpan",
    "RedactedTrace",
    "SPAN_NAMES",
    "TRACE_REDACTION_MODES",
    "TraceConfigurationRefused",
    "TraceExportSettings",
    "TraceRedactionMode",
    "TraceRedactor",
    "canonical_erp_user_name",
    "classify_trace_endpoint",
    "trace_id_from_traceparent",
]
