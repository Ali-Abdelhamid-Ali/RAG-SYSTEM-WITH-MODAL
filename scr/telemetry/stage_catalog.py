"""Journey contracts extracted from production stage emitters.

`required` is the successful fixture path. `conditional` lists real branch,
transport and SQL stages, not a promise that every request takes every branch.
Root spans and internal LangSmith-only timings are named separately.
"""
from dataclasses import dataclass
from types import MappingProxyType

__all__ = ["JourneyStages", "JOURNEYS", "STAGE_SOURCES"]


@dataclass(frozen=True, slots=True)
class JourneyStages:
    required: tuple[str, ...]
    conditional: tuple[str, ...] = ()
    roots: tuple[str, ...] = ()
    evidence: str = ""


_SQL = ("sql_connection_acquire", "sql_query", "sql_transaction_scope", "db_connection_pin")
_MODEL = ("admission", "generation", "upstream_headers", "first_content_received", "stream_closed", "body_received")
_RETRIEVAL = ("library_retrieval", "query_embedding", "qdrant_query", "rerank", "neighbor_lookup", "rerank_grouped", "qdrant_request")
_WORKER = ("job_accept", "job_generation", "job_delivery")
_BRANCHES = ("turn_analysis", "attachment_reference", "stream", "redis_request", "retry")

JOURNEYS = MappingProxyType({
    "mobile_text": JourneyStages(("http_request", *_WORKER, "generation"), (*_SQL, *_MODEL, *_BRANCHES), evidence="test_81_assistant_mobile.py:course optional + material none"),
    "mobile_course": JourneyStages(("http_request", *_WORKER, "generation", "library_retrieval", "query_embedding", "qdrant_query", "rerank"), (*_SQL, *_MODEL, *_RETRIEVAL, *_BRANCHES), evidence="test_81_assistant_mobile.py:token_ask_poll"),
    "mobile_selection": JourneyStages(("http_request", *_WORKER, "generation", "library_retrieval", "query_embedding", "qdrant_query", "rerank"), (*_SQL, *_MODEL, *_RETRIEVAL, *_BRANCHES), evidence="test_81_assistant_mobile.py:chats_selection"),
    "mobile_image": JourneyStages(("http_request", *_WORKER, "generation"), (*_SQL, *_MODEL, *_BRANCHES), evidence="test_81_assistant_mobile.py:question_with_an_image"),
    "mobile_files": JourneyStages(("http_request", "preparing", "extraction", "indexing", "embeddings", "qdrant_upsert", "publish"), (*_SQL, "qdrant_request", "redis_request"), ("library_worker",), "_journey.py:mobile_upload_files"),
    "raven_question": JourneyStages((*_WORKER, "generation", "library_retrieval", "query_embedding", "qdrant_query", "rerank"), (*_SQL, *_MODEL, *_RETRIEVAL, *_BRANCHES), evidence="test_80_raven_rest_inbox.py:_ask after course selection"),
    "raven_command": JourneyStages(_WORKER, (*_SQL, "stream", "redis_request"), evidence="test_80_raven_rest_inbox.py:/مواد dispatcher fixed answer"),
    "raven_thread": JourneyStages((*_WORKER, "generation", "library_retrieval", "query_embedding", "qdrant_query", "rerank"), (*_SQL, *_MODEL, *_RETRIEVAL, *_BRANCHES), evidence="test_82_raven_threads_and_files.py:thread of DM"),
    "raven_file": JourneyStages(("preparing", "extraction", "indexing", "embeddings", "qdrant_upsert", "publish"), (*_SQL, "qdrant_request"), ("library_worker",), "test_82_raven_threads_and_files.py:file sent in DM"),
    # record_native_delivery_receipt_and_enqueue_followups copies the answer's
    # traceparent into the summary job. Its trace therefore includes the
    # original API acceptance/delivery, plus Redis preview/notification calls.
    "summary": JourneyStages(("job_generation", "generation"), (*_SQL, *_MODEL, "stream", "http_request", "job_accept", "job_delivery", "redis_request"), ("job_generation",), "test_60_first_question_fixes.py:summary_runs_once; jobs.py:record_native_delivery_receipt_and_enqueue_followups"),
    "library_index": JourneyStages(("http_request", "preparing", "extraction", "indexing", "embeddings", "qdrant_upsert", "publish"), (*_SQL, "qdrant_request"), ("library_worker",), "_journey.py:submit_document"),
    # SQL log detail is configurable; the service's own steps are the contract.
    # This fixture has two eligible lessons; withdrawal is a separate branch.
    "lms_sync": JourneyStages(("lms_sync", "lms_catalogue_read", "lms_catalogue_import", "lms_resource_sync", "lms_reindex"), (*_SQL, "lms_withdrawal", "preparing", "extraction", "indexing", "embeddings", "qdrant_upsert", "publish", "qdrant_request"), ("library_worker", "lms_sync_run"), "test_72_manual_upload_gate.py:lms_sync_runs; lms_sync.py:LmsSyncService.run"),
})

# Literal names and the dynamic `_stage_timing` mapping, verified by source scan.
STAGE_SOURCES = MappingProxyType({
    "scr/main.py": ("http_request",),
    "scr/gpu_modal/gateway/app.py": ("http_request", "admission", "readiness", "upstream_headers", "upstream_response", "first_transport_byte", "stream_closed", "retry"),
    "scr/integrations/raven_job_service.py": (*_WORKER, "stream", "turn_analysis", "attachment_reference", "generation", "library_retrieval", "rerank", "retry"),
    "scr/integrations/raven_chat_service.py": _MODEL,
    "scr/stores/library/search_pipeline.py": ("query_embedding", "qdrant_query"),
    "scr/stores/library/retrieval_context.py": ("library_retrieval", "rerank", "rerank_grouped", "neighbor_lookup"),
    "scr/stores/library/worker.py": ("preparing", "indexing", "extraction", "publish"),
    "scr/stores/library/lms_sync.py": ("lms_sync", "lms_catalogue_read", "lms_catalogue_import", "lms_resource_sync", "lms_withdrawal", "lms_reindex"),
    "scr/stores/library/pipeline.py": ("embeddings", "qdrant_upsert"),
    "scr/DB/database.py": ("sql_connection_acquire", "sql_query", "sql_transaction_scope"),
    "scr/DB/connection_pin.py": ("db_connection_pin",),
    "scr/telemetry/redis.py": ("redis_request",),
    "scr/stores/library/hybrid_qdrant.py": ("qdrant_request",),
})
