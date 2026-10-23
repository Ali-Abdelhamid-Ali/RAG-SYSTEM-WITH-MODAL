"""AST-only inventory for the standalone non-RAG verification suite.

The generator deliberately does not import application modules, read settings,
or connect to a database. Its output distinguishes authored behaviour tests
from a static symbol inventory; it never claims code coverage or execution.
"""
from __future__ import annotations

import ast
import hashlib
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DB_ROOT = PROJECT_ROOT / "scr" / "DB"
MIGRATIONS_ROOT = PROJECT_ROOT / "alembic" / "versions"
BRIDGE_ROOT = PROJECT_ROOT / "infrastructure" / "frappe_raven_chat_bridge"
ARTIFACT_ROOT = PROJECT_ROOT / "infrastructure"

CLASSIFICATION_BY_PREFIX = {
    "scr/integrations/library_writer.py": "library_writer_composition",
    "scr/stores/library/push_v2.py": "assistant_v2_library_push",
    "scr/stores/library/sandbox.py": "isolated_extraction",
    "scr/stores/library/writer_runtime.py": "library_writer_composition",
    "scr/shared/secret_keys.py": "purpose_bound_aes_keys",
    "scr/DB/clock.py": "database_clock",
    "scr/stores/library/sql_v2.py": "assistant_v2_sql_ledger",
    "scr/shared/v2_http.py": "assistant_v2_http_refusal",
    "scr/gpu_modal/manifest.py": "model_deployment_contract",
    "scr/shared/assistant_v2.py": "assistant_v2_identity",
    "scr/stores/library/v2_runtime.py": "assistant_v2_library",
    "scr/stores/library/retrieval_v2.py": "assistant_v2_library",
    "scr/stores/library/tuple_schema.py": "assistant_v2_library",
    "scr/stores/library/reindex_v2.py": "assistant_v2_library",
    "scr/stores/library/qdrant_boundary.py": "assistant_v2_library",
    "scr/stores/library/mediated_writer.py": "assistant_v2_library",
    "scr/stores/library/indexing_v2.py": "assistant_v2_library",
    "scr/stores/library/encrypted_text.py": "assistant_v2_library",
    "scr/runner/": "assistant_v2_runner",
    "scr/exchange/": "assistant_v2_exchange",
    "scr/permits/": "assistant_v2_authority",
    "scr/DB/config.py": "database_configuration",
    "scr/DB/__init__.py": "package_marker",
    "scr/DB/database.py": "database_session",
    "scr/DB/external_user.py": "external_erp_contract",
    "scr/DB/alembic_ownership.py": "migration_ownership",
    # Still a real file: a re-export shim for 21 applied Alembic revisions.
    "scr/DB/migration.py": "migration_ownership",
    "scr/DB/models/": "database_model",
    "scr/DB/schemas/": "database_validation",
    "scr/DB/crud/": "database_repository",
    "scr/DB/validation.py": "database_validation",
    "scr/DB/diagnose.py": "database_test_support",
    "scr/gpu_modal/gateway/": "gateway_http",
    "scr/gpu_modal/schedule/": "generation_service_hours",
    "scr/gpu_modal/shared/": "model_runtime_support",
    "scr/integrations/chat_": "canonical_chat_api",
    "scr/integrations/browser_auth/": "raven_browser_auth",
    "scr/stores/browser_sessions/": "raven_browser_auth",
    "scr/integrations/api_contracts.py": "api_contract",
    "scr/integrations/model_telemetry.py": "model_telemetry",
    # Ledger-free ``GET /readyz`` client: cold-start wait and wake-on-open.
    "scr/integrations/model_gateway_readiness.py": "model_gateway_readiness_client",
    "scr/integrations/service_auth.py": "service_auth_adapter",
    # M13: the pure LMS read contract between the bridge and the API (no I/O).
    "scr/integrations/lms_contract.py": "lms_read_contract",
    # M13: the signed API client of the bridge's LMS read methods (T6/T7).
    "scr/integrations/lms_reader.py": "lms_bridge_reader",
    # M13 T15: the student's course commands (/مواد ...): parser, the fixed
    # Arabic replies and the state transition.  Pure; no I/O.
    "scr/integrations/assistant_commands.py": "assistant_course_commands",
    # M13 T13: the bridge's signed LMS change notice route.
    "scr/integrations/lms_sync_api.py": "lms_sync_notice_route",
    "scr/integrations/raven_": "raven_native_chat",
    "scr/integrations/frappe_native_reader.py": "raven_native_chat",
    "scr/integrations/streaming/": "stream_transport",
    "scr/observability.py": "observability",
    # Technical infrastructure, gateway-importable under the infrastructure
    # exemption. The evaluation *policy* ledger stays in scr/stores/library.
    "scr/model_cost_ledger.py": "paid_call_cost_governance",
    "scr/main.py": "application_lifecycle",
    # The Raven chat composition (API wiring + the standalone chat app).
    "scr/integrations/raven_chat_app.py": "application_lifecycle",
    # M13 T12: the LMS sync wiring (reader -> service, requester on app.state)
    # and the LMS-enabled worker run mode.
    "scr/integrations/lms_sync_app.py": "application_lifecycle",
    "scr/controllers/": "legacy_controller",
    # The HTTP surface ``scr/main.py`` mounts through ``register_rag_routes``.
    # Every route here is the isolated library API (CLAUDE.md section 5.8); the
    # "legacy_api_*" names they carried until 2026-10-06 predate the
    # retirement of the legacy branches, which left these modules live.
    "scr/routes/__init__.py": "http_route_composition",
    "scr/routes/base.py": "health_route",
    "scr/routes/uploads.py": "upload_size_guard",
    "scr/routes/schemes/common.py": "shared_http_contract",
    "scr/routes/schemes/": "library_http_contract",
    "scr/routes/": "library_http_route",
    "scr/gpu_modal/__init__.py": "model_runtime_support",
    # The Modal account-preparation CLI (``prepare2*.py``, a string prefix) and
    # its pure name table (2026-10-11, GPU pass).  Run by an operator, never
    # imported by a serving app, so they are tooling like ``tools/``.
    "scr/gpu_modal/prepare2": "operational_tooling",
    "scr/gpu_modal/prepare_retrieval.py": "operational_tooling",
    "scr/gpu_modal/account_names.py": "operational_tooling",
    "scr/helper/__init__.py": "environment_settings",
    "scr/integrations/__init__.py": "package_marker",
    "scr/integrations/student_feedback_delivery.py": "chat_activity_runtime",
    "scr/DB/crud/student_feedback_events.py": "chat_activity_runtime",
    "scr/DB/models/student_feedback_event.py": "chat_activity_runtime",
    "scr/shared/__init__.py": "package_marker",
    "scr/shared/env_flags.py": "environment_settings",
    "scr/stores/Orchestration/memory_store.py": "chat_memory_runtime",
    "scr/stores/access/": "access_context",
    # ``token_count`` is also used by the active chat-memory prompt builder.
    # The rest of this package is the library worker's document ingestion and
    # chunking (``scr/stores/library/semantic_ingestion.py`` builds
    # ``ingestion_graph``), plus the public-URL guard ``library_api.py`` uses.
    "scr/stores/documents/token_count.py": "shared_token_budget",
    "scr/stores/documents/safe_web.py": "public_web_fetch_guard",
    "scr/stores/documents/": "document_processing",
    "scr/stores/llm/": "model_runtime_support",
    # Live gateway clients for the library's embedding and rerank calls (see
    # the ``RAG_ONLY_PATH_PARTS`` note): reached from ``scr/main.py``, the
    # library pipeline and worker, and ``raven_job_service.py``.
    "scr/stores/embeddings/": "embedding_gateway_client",
    "scr/stores/embeddings/batching.py": "gateway_batching_policy",
    "scr/stores/embeddings/gateway_admission.py": "gateway_admission_contract",
    "scr/stores/rerankers/": "reranker_gateway_client",
    "scr/shared/service_auth.py": "service_auth_core",
    "scr/shared/build/lib/raven_service_auth/": "generated_distribution",
    # --- P1: the 47 paths that silently returned "unclassified" ---------
    # `classification()` fell through to "unclassified" for 47 of 210 files and
    # no test noticed, so moving a file degraded its classification with no
    # signal. `test_no_source_path_is_unclassified` now fails on a fall-through.
    "scr/gpu_modal/bge_m3_hybrid_inference/": "model_serving",
    "scr/gpu_modal/query_path_inference/": "model_serving",
    "scr/gpu_modal/retrieval_server/": "model_serving",
    "scr/integrations/api_documentation.py": "api_documentation",
    "scr/integrations/library_access.py": "library_access_adapter",
    "scr/integrations/library_api.py": "library_api",
    "scr/integrations/library_browser.py": "library_api",
    "scr/integrations/vision_context_policy.py": "vision_context_policy",
    # The `LibraryError` taxonomy, relocated out of
    # `scr/stores/library/contracts.py` so that `scr/prompt_budget.py` --
    # technical infrastructure, and a *raiser* of `LibraryConflict` -- stops
    # importing upward into the `library` slice. Same concern as the module it
    # came from, so it keeps that module's `library_contract` classification:
    # the behaviour did not move, only its owning file.
    "scr/library_errors.py": "library_contract",
    "scr/operational_metrics.py": "operational_metrics_export",
    # P11 (2026-10-06): the outbound-trace redaction boundary and the
    # exporter seam behind it.  Technical infrastructure beside
    # ``scr/observability.py``, whose field policy the boundary reuses.
    "scr/trace_redaction.py": "trace_redaction_boundary",
    "scr/trace_export.py": "trace_export_seam",
    # M8.1 (2026-10-12): the LangSmith backend behind the boundary, and the
    # composition-root reader that loads one delivered answer for its trace.
    "scr/trace_langsmith.py": "trace_exporter_backend",
    "scr/integrations/raven_job_trace_loader.py": "trace_job_loader",
    "scr/prompt_budget.py": "prompt_budget_governance",
    "scr/stores/Orchestration/langgraph_fact_store.py": "chat_memory_runtime",
    "scr/stores/Orchestration/native_checkpoint.py": "chat_memory_runtime",
    "scr/stores/Orchestration/native_langgraph_memory.py": "chat_memory_runtime",
    "scr/stores/library/__init__.py": "library_core",
    "scr/stores/library/academic_import.py": "library_catalogue",
    "scr/stores/library/academic_snapshot.py": "library_catalogue",
    "scr/stores/library/answer_contract.py": "answer_contract",
    "scr/stores/library/literal_grounding.py": "answer_contract",
    "scr/stores/library/chunk_provenance.py": "library_provenance",
    "scr/stores/library/contracts.py": "library_contract",
    "scr/stores/library/core.py": "library_core",
    # M8.2: library audit as a structured log line (``rag_library_audit`` dropped).
    "scr/stores/library/audit_log.py": "library_core",
    "scr/stores/library/evaluation.py": "evaluation_runner",
    # The durable dispatch cap. Same governance concern as
    # `scr/model_cost_ledger.py`; the *policy* ledger stays here on purpose.
    "scr/stores/library/evaluation_budget.py": "paid_call_cost_governance",
    "scr/stores/library/evaluation_calibration.py": "retrieval_calibration",
    "scr/stores/library/evaluation_entrypoint.py": "evaluation_runner",
    "scr/stores/library/evaluation_runtime.py": "evaluation_runner",
    "scr/stores/library/hybrid_qdrant.py": "library_vector_storage",
    "scr/stores/library/lms_import.py": "library_catalogue",
    # M13 T12: the LMS sync job (catalogue, lesson bodies and files -> staged
    # versions) and its debounced notice requester.
    "scr/stores/library/lms_sync.py": "library_ingestion",
    # M13: the library's read port onto the LMS, satisfied by lms_reader.py.
    "scr/stores/library/lms_ports.py": "library_contract",
    # M13 T13: the library's LMS sync requester port, satisfied by T12.
    "scr/stores/library/lms_sync_ports.py": "library_contract",
    "scr/stores/library/management.py": "library_core",
    "scr/stores/library/medmo_prompt_tokenizer.py": "prompt_budget_governance",
    "scr/stores/library/neighbors.py": "library_retrieval",
    "scr/stores/library/pipeline.py": "library_ingestion",
    "scr/stores/library/qdrant.py": "library_vector_storage",
    "scr/stores/library/query_rewriter.py": "query_rewriting",
    "scr/stores/library/reranker_calibration.py": "retrieval_calibration",
    "scr/stores/library/retrieval_context.py": "library_retrieval",
    "scr/stores/library/search_pipeline.py": "library_retrieval",
    "scr/stores/library/semantic_ingestion.py": "library_ingestion",
    "scr/stores/library/ingestion_construction.py": "library_ingestion",
    "scr/stores/library/source_spans.py": "library_provenance",
    "scr/stores/library/storage.py": "library_core",
    "scr/stores/library/worker.py": "library_ingestion",
    "infrastructure/frappe_raven_chat_bridge/": "raven_bridge",
    "tools/": "operational_tooling",
}
# These are path-level runtime exclusions. Shared files remain inventoried;
# a future test can mark an individual shared symbol as excluded in policy.
RAG_ONLY_PATH_PARTS = (
    # ``scr/routes/{nlp,data,process,project}.py``, their four schemes and
    # ``scr/stores/documents/{__init__,chunker,ingestion_graph,loader_router,safe_web}.py``
    # left this list on 2026-10-06 for the same reason as the two trees below:
    # all of them are live.  ``scr/main.py`` mounts the routes through
    # ``register_rag_routes``; the library worker reaches ``ingestion_graph``
    # (and through it ``loader_router``, ``chunker`` and ``safe_web``) via
    # ``scr/stores/library/semantic_ingestion.py``; ``library_api.py`` imports
    # ``safe_web`` directly.  They are classified above, not excluded.
    # ``scr/routes/nlp.py`` and its scheme were deleted on 2026-10-11 (the
    # unused-code pass): no caller reached ``POST /v1/nlp/search``.
    # ``scr/stores/embeddings/`` and ``scr/stores/rerankers/`` left this list on
    # 2026-10-06: what remains of both trees (the two BGE embedding providers,
    # the BGE reranker, both interfaces, ``batching.py`` and
    # ``gateway_admission.py``) is live -- ``scr/main.py``, the library
    # pipeline and worker, ``hybrid_qdrant.py`` and ``raven_job_service.py``
    # import it -- so it is classified below, not excluded as RAG runtime.
    # The unused-code pass (2026-10-11) deleted the separately deployed BGE
    # serving apps: ``bge_m3_embedding_inference/`` went whole, and the
    # reranker tree kept only ``__init__.py`` and ``model_provenance.py``
    # (live: the library's reranker calibration and ``prepare2`` read them).
    # Moving that remainder into a classified scope changes what the mirror
    # rule requires, so it stays excluded here until that is reviewed.
    "scr/gpu_modal/bge_reranker_v2_m3_inference/",
)
# Distribution/build copies are not a second source tree.  Their canonical
# modules remain inventoried from ``scr/shared/service_auth`` et al.
GENERATED_PATH_PARTS = (
    "/build/",
    "/dist/",
    "/node_modules/",
    "/__pycache__/",
    "/vendor/",
    ".egg-info/",
)
# Load simulations are intentionally deferred to their own measured phase;
# they are neither ordinary non-RAG pytest targets nor RAG exclusions.
DEFERRED_LOAD_PATH_PARTS = ("tools/loadtests/",)
RAG_ONLY_ARTIFACT_PATH_PARTS = (
    "infrastructure/qdrant/",
    "embedding",
    "reranker",
)
# Symbol-level exclusions for shared modules whose paths are not safely
# excludable wholesale.  Empty since 2026-10-06: its last three entries
# (``scr/routes/__init__.py:register_rag_routes``, ``scr/routes/uploads.py:``
# and ``scr/routes/schemes/common.py:``) serve the live library routes above
# and left with them; ``scr/stores/access/request_context.py`` was deleted
# earlier the same day.  The mechanism stays for a future shared module.
RAG_ONLY_SYMBOL_PREFIXES: tuple[str, ...] = ()
# These symbols require the dropped ``chats``/``messages`` projection tables.
# They stay visible in the inventory as retirement candidates, but current
# native-head tests must not recreate the retired schema merely to exercise
# them.
#
# 2026-10-06: the legacy (non-native) persistence mode was retired.  Its
# repositories (``crud/chat.py``, ``crud/messages.py``,
# ``crud/chat_resources.py``, ``crud/dev_session.py``), the projection-only
# ``ChatMemoryRepository`` methods, ``tools/live_local_chat_flow.py`` and the
# local-anonymous chat were deleted, so their prefixes left this list.  The
# whole-class ``SQLAlchemyRavenChatCrud`` / ``RavenPersistenceAdapter``
# prefixes left too: what remains of both classes is native and live (schema
# check, site binding, ``chat_id_for_channel``).  ``touch_facts_used_in_prompt``
# was misclassified here -- it queries only ``user_memory_facts`` and native
# generation calls it -- and now has an authored test.  The two ORM models
# remain retired-but-present for one reason only: ``alembic/env.py`` imports
# ``Chat`` and ``Message`` by name, and no application module reads them since
# the legacy RAG controller path was retired (2026-10-06).  ``DevSessionOwner`` moved to ``crud/ownership.py`` and was never in
# this list.
RETIRED_NATIVE_HEAD_SYMBOL_PREFIXES = (
    "scr/DB/models/chat.py:",
    "scr/DB/models/messages.py:",
)
# Explicitly mapped authored tests. Everything else remains planned or
# structurally inapplicable; this is not a coverage approximation.
AUTHORED_BEHAVIOR_TESTS = {'infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/transport_tls.py:bridge_tls_verify': ('test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_transport_tls.py::test_default_and_none_verify',
                                                                                                  'test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_transport_tls.py::test_invalid_config_is_safe_and_closed',
                                                                                                  'test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_transport_tls.py::test_spaces_apostrophe_valid_bundle'),
 'scr/DB/alembic_ownership.py:owned_table_name': 'test/scr/DB/test_alembic_ownership.py::test_owned_table_name_rejects_erp_tables',
 'scr/DB/config.py:DatabaseConfigurationError': 'test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values',
 'scr/DB/config.py:DatabaseSettings': ('test/scr/DB/test_config.py::test_connection_modes_enforce_loopback_boundary',
                                       'test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values'),
 'scr/DB/config.py:DatabaseSettings.__post_init__': 'test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values',
 'scr/DB/config.py:DatabaseSettings.from_environment': 'test/scr/DB/test_config.py::test_from_environment_reads_only_database_keys',
 'scr/DB/config.py:DatabaseSettings.validate': 'test/scr/DB/test_config.py::test_connection_modes_enforce_loopback_boundary',
 'scr/DB/config.py:_database_values_from_file': 'test/scr/DB/test_config.py::test_from_environment_reads_only_database_keys',
 'scr/DB/config.py:_environment_int': 'test/scr/DB/test_config.py::test_environment_process_values_override_file_and_reject_invalid_pool_or_mode',
 'scr/DB/config.py:_is_loopback_host': 'test/scr/DB/test_config.py::test_connection_modes_enforce_loopback_boundary',
 'scr/DB/config.py:_non_negative_int': 'test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values',
 'scr/DB/config.py:_normalized_connection_mode': 'test/scr/DB/test_config.py::test_environment_process_values_override_file_and_reject_invalid_pool_or_mode',
 'scr/DB/config.py:_positive_int': 'test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values',
 'scr/DB/config.py:_validate_connection_mode': 'test/scr/DB/test_config.py::test_connection_modes_enforce_loopback_boundary',
 'scr/DB/crud/answer_read_model.py:AnswerReadModel.require_delivered_answer': 'test/scr/DB/crud/test_answer_read_model.py::test_delivered_answer_is_verified_against_state_kind_owner_text_and_digest',
 'scr/DB/crud/conversation_activity.py:ConversationActivityConflict': 'test/scr/DB/crud/test_conversation_activity.py::test_conversation_activity_errors_keep_the_base_classes_the_routes_map',
 'scr/DB/crud/conversation_activity.py:ConversationActivityNotFound': 'test/scr/DB/crud/test_conversation_activity.py::test_conversation_activity_errors_keep_the_base_classes_the_routes_map',
 'scr/DB/crud/conversation_activity.py:ConversationActivityRateLimited': 'test/scr/DB/crud/test_conversation_activity.py::test_conversation_activity_errors_keep_the_base_classes_the_routes_map',
 'scr/DB/crud/conversation_activity.py:NativeConversationEventLedger.admit': ('test/scr/DB/crud/test_conversation_activity.py::test_the_event_ledger_keeps_the_dropped_unique_keys_rules',),
 'scr/DB/crud/conversation_activity.py:NativeConversationEventLedger.forget': ('test/scr/DB/crud/test_conversation_activity.py::test_the_event_ledger_forgets_an_uncommitted_admission_and_evicts_oldest_first',),
 'scr/DB/crud/memory.py:ChatMemoryRepository.add_native_approved_fact': 'test/scr/DB/crud/test_memory.py::test_native_approved_fact_replays_exactly_and_cross_owner_expiry_is_denied',
 'scr/DB/crud/memory.py:ChatMemoryRepository.compare_and_set_native_summary': 'test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced',
 'scr/DB/crud/memory.py:ChatMemoryRepository.delete_native_fact': 'test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced',
 'scr/DB/crud/memory.py:ChatMemoryRepository.ensure_native_conversation_state': 'test/scr/DB/crud/test_memory.py::test_ensure_native_state_commits_default_title_without_approval',
 'scr/DB/crud/memory.py:ChatMemoryRepository.ensure_native_conversation_state_locked': 'test/scr/DB/crud/test_memory.py::test_native_state_lock_promotes_only_neutral_state_and_rejects_conflicting_upsert',
 'scr/DB/crud/memory.py:ChatMemoryRepository.invalidate_native_summary_if_fenced': 'test/scr/DB/crud/test_memory.py::test_native_summary_invalidation_is_owner_channel_watermark_cas_and_preserves_other_state',
 'scr/DB/crud/memory.py:ChatMemoryRepository.list_active_native_facts': 'test/scr/DB/crud/test_memory.py::test_native_fact_cap_and_expiry_validation_preserve_existing_facts',
 'scr/DB/crud/memory.py:ChatMemoryRepository.load_native_conversation_memory': 'test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced',
 'scr/DB/crud/memory.py:ChatMemoryRepository.set_native_title_if_not_manual': 'test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced',
 'scr/DB/crud/memory.py:ChatMemoryRepository.touch_facts_used_in_prompt': 'test/scr/DB/crud/test_memory.py::test_prompt_fact_touch_marks_only_the_students_own_rendered_facts',
 'scr/DB/crud/memory.py:ChatMemoryRepository.upsert_native_conversation_state': 'test/scr/DB/crud/test_memory.py::test_native_state_lock_promotes_only_neutral_state_and_rejects_conflicting_upsert',
 'scr/DB/crud/native_answer_evidence.py:NativeAnswerEvidenceRepository._validated_cited_labels': ('test/scr/DB/crud/test_native_answer_evidence.py::test_cited_labels_are_a_duplicate_free_subset_of_the_sent_labels',
                                                                                                  'test/scr/DB/crud/test_native_answer_evidence.py::test_a_source_label_must_equal_its_rank_label'),
 'scr/DB/crud/native_answer_evidence.py:NativeAnswerEvidenceRepository.list_delivered_native_library_citations': ('test/scr/DB/crud/test_native_answer_evidence.py::test_only_the_cited_candidate_is_read_back_and_the_rest_stay_for_audit',
                                                                                                                  'test/scr/DB/crud/test_native_answer_evidence.py::test_an_answer_that_cites_nothing_displays_no_citation'),
 'scr/DB/crud/native_answer_evidence.py:NativeAnswerEvidenceRepository.list_delivered_native_library_citations_for_reply': ('test/scr/DB/crud/test_native_answer_evidence.py::test_only_the_cited_candidate_is_read_back_and_the_rest_stay_for_audit',
                                                                                                                            'test/scr/DB/crud/test_native_answer_evidence.py::test_an_answer_that_cites_nothing_displays_no_citation'),
 'scr/DB/crud/native_answer_evidence.py:NativeAnswerEvidenceRepository.native_library_citation_state_for_reply': 'test/scr/DB/crud/test_native_answer_evidence.py::test_reply_citation_state_retries_only_a_selected_answer_before_delivery_receipt',
 'scr/DB/crud/native_answer_evidence.py:NativeAnswerEvidenceRepository.record_native_library_retrieval_results': ('test/scr/DB/crud/test_native_answer_evidence.py::test_native_library_retrieval_readback_preserves_per_hit_qdrant_provenance',
                                                                                                                  'test/scr/DB/crud/test_native_answer_evidence.py::test_native_library_cross_page_provenance_round_trips_replays_and_rejects_changed_spans',
                                                                                                                  'test/scr/DB/crud/test_native_answer_evidence.py::test_only_the_cited_candidate_is_read_back_and_the_rest_stay_for_audit',
                                                                                                                  'test/scr/DB/crud/test_native_answer_evidence.py::test_invalid_cited_labels_write_no_row',
                                                                                                                  'test/scr/DB/crud/test_native_answer_evidence.py::test_cited_labels_are_required_with_no_default'),
 'scr/DB/crud/ownership.py:ChatNotFound': 'test/scr/DB/crud/test_ownership.py::test_chat_not_found_is_still_the_permission_error_routes_map_to_404',
 'scr/DB/crud/ownership.py:DevSessionOwner.__post_init__': 'test/scr/DB/crud/test_ownership.py::test_dev_session_owner_normalizes_only_a_sha256_digest',
 'scr/DB/crud/raven_provenance.py:canonical_raven_provenance_key': 'test/scr/DB/crud/test_raven_provenance.py::test_provenance_key_is_order_sensitive_and_rejects_empty_identity',
 'scr/DB/database.py:create_database_engine': 'test/scr/DB/test_database.py::test_engine_factory_builds_a_hidden_parameter_mariadb_engine_without_connecting',
 'scr/DB/database.py:create_session_factory': 'test/scr/DB/test_database.py::test_session_factory_uses_read_committed_without_opening_a_connection',
 'scr/DB/diagnose.py:main': 'test/scr/DB/test_diagnose.py::test_diagnostic_checks_only_select_one_then_disposes',
 'scr/DB/external_user.py:ExternalUserNameContract': 'test/scr/DB/test_external_user.py::test_standard_external_user_contract_accepts_only_frappe_name_shape',
 'scr/DB/external_user.py:ensure_standard_user_name_contract': 'test/scr/DB/test_external_user.py::test_standard_external_user_contract_accepts_only_frappe_name_shape',
 'scr/DB/external_user.py:validate_external_user_name': 'test/scr/DB/test_external_user.py::test_validate_external_user_name_reads_schema_metadata_only',
 'scr/DB/schemas/conversation_activity.py:NativeChatEventCreate': 'test/scr/DB/schemas/test_conversation_activity.py::test_native_event_accepts_only_bounded_ui_event_kinds',
 'scr/DB/schemas/conversation_activity.py:NativeMessageFeedbackUpsert': 'test/scr/DB/schemas/test_conversation_activity.py::test_native_feedback_rejects_an_unbounded_reason_code',
 'scr/DB/schemas/native_library.py:outside_sources_declared': ('test/scr/DB/schemas/test_native_library.py::test_outside_sources_declarations_are_stripped_from_the_start_only',),
 'scr/DB/schemas/native_library.py:strip_outside_sources_declarations': ('test/scr/DB/schemas/test_native_library.py::test_outside_sources_declarations_are_stripped_from_the_start_only',),
 'scr/DB/schemas/raven_provenance.py:RavenConversationRef': 'test/scr/DB/schemas/test_raven_provenance.py::test_native_reference_rejects_whitespace_and_control_identifier_forms',
 'scr/DB/schemas/raven_provenance.py:RavenMessageRef': 'test/scr/DB/schemas/test_raven_provenance.py::test_native_reference_rejects_whitespace_and_control_identifier_forms',
 'scr/DB/validation.py:validate_access_user_id': 'test/scr/DB/test_validation.py::test_validate_access_user_id_enforces_erp_key_limit',
 'scr/DB/validation.py:validate_analytics_choice': 'test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices',
 'scr/DB/validation.py:validate_analytics_detail': 'test/scr/DB/test_validation.py::test_memory_and_analytics_detail_limits_are_independent',
 'scr/DB/validation.py:validate_analytics_identifier': 'test/scr/DB/test_validation.py::test_validate_analytics_identifier_distinguishes_nullable_from_required',
 'scr/DB/validation.py:validate_bounded_identifier': 'test/scr/DB/test_validation.py::test_validate_bounded_identifier_enforces_per_field_ceiling',
 'scr/DB/validation.py:validate_chat_title': 'test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices',
 'scr/DB/validation.py:validate_dev_session_digest': 'test/scr/DB/test_validation.py::test_dev_session_digest_is_normalized_but_never_accepts_a_raw_token',
 'scr/DB/validation.py:validate_job_failure_kind': 'test/scr/DB/test_validation.py::test_validate_job_failure_kind_keeps_null_distinct_from_empty',
 'scr/DB/validation.py:validate_job_site': 'test/scr/DB/test_validation.py::test_validate_job_site_requires_nonempty_bounded_site',
 'scr/DB/validation.py:validate_job_source_identifier': 'test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices',
 'scr/DB/validation.py:validate_memory_fact_content': 'test/scr/DB/test_validation.py::test_memory_and_analytics_detail_limits_are_independent',
 'scr/DB/validation.py:validate_memory_fact_kind': 'test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices',
 'scr/DB/validation.py:validate_non_negative_int': 'test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices',
 'scr/DB/validation.py:validate_raven_identifier': 'test/scr/DB/test_validation.py::test_validate_raven_identifier_is_the_native_reference_rule_bounded_in_characters',
 'scr/DB/validation.py:validate_text_content': 'test/scr/DB/test_validation.py::test_text_validation_is_utf8_byte_bounded',
 'scr/DB/validation.py:validate_uuid': 'test/scr/DB/test_validation.py::test_validate_uuid_requires_uuid_instance',
 'scr/controllers/basecontroller.py:BadRequest': 'test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code',
 'scr/controllers/basecontroller.py:DependencyUnavailable': 'test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code',
 'scr/controllers/basecontroller.py:DomainError': 'test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code',
 'scr/controllers/basecontroller.py:Forbidden': 'test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code',
 'scr/gpu_modal/gateway/app.py:_timed_upstream_stream': ('test/scr/gpu_modal/gateway/test_app.py::test_timed_stream_logs_first_byte_and_clean_terminal_totals',
                                                         'test/scr/gpu_modal/gateway/test_app.py::test_timed_stream_logs_error_terminal_without_stream_content_or_error_text',
                                                         'test/scr/gpu_modal/gateway/test_app.py::test_timed_stream_logs_client_cancellation_and_releases_admission'),
 'scr/gpu_modal/gateway/telemetry.py:StreamMeter': 'test/scr/gpu_modal/gateway/test_telemetry.py::test_stream_meter_times_content_events_only_and_keeps_the_last_usage',
 'scr/gpu_modal/gateway/telemetry.py:StreamMeter.__init__': 'test/scr/gpu_modal/gateway/test_telemetry.py::test_stream_meter_times_content_events_only_and_keeps_the_last_usage',
 'scr/gpu_modal/gateway/telemetry.py:StreamMeter._event': ('test/scr/gpu_modal/gateway/test_telemetry.py::test_stream_meter_times_content_events_only_and_keeps_the_last_usage',
                                                           'test/scr/gpu_modal/gateway/test_telemetry.py::test_stream_meter_ignores_malformed_events_and_holds_a_split_event_until_its_boundary'),
 'scr/gpu_modal/gateway/telemetry.py:StreamMeter.feed': ('test/scr/gpu_modal/gateway/test_telemetry.py::test_stream_meter_bounds_an_unterminated_event_instead_of_buffering_it',
                                                         'test/scr/gpu_modal/gateway/test_telemetry.py::test_stream_meter_ignores_malformed_events_and_holds_a_split_event_until_its_boundary'),
 'scr/gpu_modal/gateway/telemetry.py:StreamMeter.finish': ('test/scr/gpu_modal/gateway/test_telemetry.py::test_finish_records_usage_once_and_reports_only_transport_failures',
                                                           'test/scr/gpu_modal/gateway/test_telemetry.py::test_finish_without_a_breaker_callback_does_not_raise_on_a_transport_failure'),
 'scr/gpu_modal/gateway/telemetry.py:TenantLabels': 'test/scr/gpu_modal/gateway/test_telemetry.py::test_tenant_labels_are_bounded_and_reject_unsafe_identifiers',
 'scr/gpu_modal/gateway/telemetry.py:TenantLabels.__init__': 'test/scr/gpu_modal/gateway/test_telemetry.py::test_tenant_labels_are_bounded_and_reject_unsafe_identifiers',
 'scr/gpu_modal/gateway/telemetry.py:TenantLabels.label': ('test/scr/gpu_modal/gateway/test_telemetry.py::test_tenant_labels_are_bounded_and_reject_unsafe_identifiers',
                                                           'test/scr/gpu_modal/gateway/test_telemetry.py::test_tenant_labels_reject_overlong_identifiers_without_spending_a_slot'),
 'scr/gpu_modal/gateway/telemetry.py:_has_content': 'test/scr/gpu_modal/gateway/test_telemetry.py::test_stream_meter_times_content_events_only_and_keeps_the_last_usage',
 'scr/gpu_modal/gateway/telemetry.py:record_usage': 'test/scr/gpu_modal/gateway/test_telemetry.py::test_record_usage_meters_both_kinds_or_counts_the_response_as_unmetered',
 'scr/gpu_modal/gateway/telemetry.py:usage_counts': 'test/scr/gpu_modal/gateway/test_telemetry.py::test_usage_counts_accept_only_non_negative_integers',
 'scr/gpu_modal/gateway/telemetry.py:usage_from_json_body': ('test/scr/gpu_modal/gateway/test_telemetry.py::test_usage_from_json_body_parses_only_json_bodies',
                                                             'test/scr/gpu_modal/gateway/test_telemetry.py::test_usage_from_json_body_does_not_parse_an_oversized_body'),
 'scr/integrations/model_gateway_readiness.py:ModelGatewayReadiness.state': ('test/scr/integrations/test_model_gateway_readiness.py::test_the_probe_is_a_bare_unauthenticated_get_with_no_body',
                                                                             'test/scr/integrations/test_model_gateway_readiness.py::test_an_unreachable_gateway_is_unknown_never_an_exception'),
 'scr/integrations/model_gateway_readiness.py:ModelGatewayWarmer.wake': ('test/scr/integrations/test_model_gateway_readiness.py::test_the_warmer_dedupes_per_conversation_singleflights_and_rate_limits',
                                                                         'test/scr/integrations/test_model_gateway_readiness.py::test_a_wake_in_flight_absorbs_every_other_wake_and_close_cancels_it',
                                                                         'test/scr/integrations/test_model_gateway_readiness.py::test_a_disabled_warmer_or_one_outside_a_loop_does_nothing'),
 'scr/integrations/model_gateway_readiness.py:WakeOnOpenSettings.from_environment': 'test/scr/integrations/test_model_gateway_readiness.py::test_wake_on_open_settings_are_strict',
 'scr/integrations/model_gateway_readiness.py:classify_readiness_response': 'test/scr/integrations/test_model_gateway_readiness.py::test_only_a_reachable_booting_upstream_counts_as_a_cold_start',
 'scr/integrations/model_gateway_readiness.py:cold_start_budget_seconds_from_environment': 'test/scr/integrations/test_model_gateway_readiness.py::test_cold_start_settings_have_defaults_bounds_and_an_off_switch',
 'scr/integrations/model_gateway_readiness.py:readiness_url': ('test/scr/integrations/test_model_gateway_readiness.py::test_the_readiness_url_refuses_a_credentialed_or_malformed_base',
                                                               'test/scr/integrations/test_model_gateway_readiness.py::test_the_readiness_url_is_the_base_plus_readyz'),
 'scr/integrations/model_telemetry.py:TraceModelRunRecorder.finish': ('test/scr/integrations/test_model_telemetry.py::test_a_finished_call_is_filed_under_its_job_with_every_traced_field',
                                                                      'test/scr/integrations/test_model_telemetry.py::test_a_run_reaches_the_job_trace_through_the_bounded_sink'),
 'scr/integrations/model_telemetry.py:TraceModelRunRecorder.start': ('test/scr/integrations/test_model_telemetry.py::test_capture_never_blocks_a_call_and_never_raises',),
 'scr/integrations/model_telemetry.py:model_run_fact': ('test/scr/integrations/test_model_telemetry.py::test_unknown_usage_stays_null_and_a_failure_keeps_its_kind',),
 'scr/integrations/raven_native_history.py:NativeRavenReadFacade.get_header': 'test/scr/integrations/test_raven_native_history.py::test_native_facade_preserves_root_parent_reference_and_newest_page_cursor',
 'scr/integrations/raven_native_history.py:NativeRavenReadFacade.history_through_source': 'test/scr/integrations/test_raven_native_history.py::test_history_through_source_requires_current_verified_final_role_and_chronology',
 'scr/integrations/raven_native_history.py:NativeRavenReadFacade.list_messages': ('test/scr/integrations/test_raven_native_history.py::test_native_facade_preserves_root_parent_reference_and_newest_page_cursor',
                                                                                  'test/scr/integrations/test_raven_native_history.py::test_native_facade_rejects_cross_owner_bot_mismatch_and_bad_cursor_order'),
 'scr/integrations/raven_native_source.py:RavenNativeJobLifecycle.revalidate_delivery_source': 'test/scr/integrations/test_raven_native_source.py::test_native_lifecycle_revalidation_rejects_a_true_edit_but_not_same_revision',
 'scr/integrations/raven_native_source.py:RavenNativeSourceAdapter.verify_candidate': ('test/scr/integrations/test_raven_native_source.py::test_source_adapter_preserves_verified_parent_root_and_nullable_thread_title',
                                                                                       'test/scr/integrations/test_raven_native_source.py::test_source_adapter_rejects_wrong_owner_role_or_non_plain_transcript'),
 'scr/integrations/raven_native_source.py:deterministic_native_conversation_state_id': 'test/scr/integrations/test_raven_native_source.py::test_conversation_state_identity_is_stable_and_site_scoped',
 'scr/integrations/raven_persistence.py:RavenPersistenceAdapter.chat_id_for_channel': 'test/scr/integrations/test_raven_persistence.py::test_chat_id_derivation_is_unchanged_and_site_bound',
 'scr/integrations/raven_persistence.py:RavenPersistenceSettings': 'test/scr/integrations/test_raven_persistence.py::test_raven_persistence_settings_rejects_untrusted_site_or_namespace',
 'scr/integrations/raven_persistence.py:SQLAlchemyRavenChatCrud.verify_schema': ('test/scr/integrations/test_raven_persistence.py::test_native_readiness_uses_one_mariadb_metadata_query_and_current_head',
                                                                                 'test/scr/integrations/test_raven_persistence.py::test_native_readiness_fails_closed_for_missing_owned_column_or_stale_head',
                                                                                 'test/scr/integrations/test_raven_persistence.py::test_readiness_checks_the_native_contract_whatever_the_flag_says',
                                                                                 'test/scr/integrations/test_raven_persistence.py::test_native_readiness_rejects_every_head_without_the_cited_column',
                                                                                 'test/scr/integrations/test_raven_persistence.py::test_native_readiness_requires_the_cited_column_at_the_current_head'),
 'scr/library_errors.py:LibraryAccessDenied': ('test/scr/test_library_errors.py::test_every_leaf_is_a_library_error_and_a_runtime_error_but_not_another_leaf',
                                               'test/scr/test_library_errors.py::test_access_denied_is_not_swallowed_by_a_not_found_or_conflict_handler'),
 'scr/library_errors.py:LibraryConflict': 'test/scr/test_library_errors.py::test_every_leaf_is_a_library_error_and_a_runtime_error_but_not_another_leaf',
 'scr/library_errors.py:LibraryError': 'test/scr/test_library_errors.py::test_every_leaf_is_a_library_error_and_a_runtime_error_but_not_another_leaf',
 'scr/library_errors.py:LibraryNotFound': 'test/scr/test_library_errors.py::test_every_leaf_is_a_library_error_and_a_runtime_error_but_not_another_leaf',
 'scr/observability.py:ObservabilitySpan.end': 'test/scr/test_observability.py::test_a_real_finished_span_reaches_a_span_processor_with_its_error_status',
 'scr/observability.py:ObservabilitySpan.mark_error': 'test/scr/test_observability.py::test_otel_parent_is_reconstructed_without_recording_exception_text',
 'scr/observability.py:SafeStageTimer.__exit__': ('test/scr/test_observability.py::test_stage_timer_context_manager_emits_success_terminal',
                                                  'test/scr/test_observability.py::test_stage_timer_context_manager_emits_cancelled_terminal',
                                                  'test/scr/test_observability.py::test_stage_timer_context_manager_records_failure_class_without_suppressing'),
 'scr/observability.py:SafeStageTimer.begin': 'test/scr/test_observability.py::test_safe_stage_timer_emits_utc_begin_and_monotonic_terminal',
 'scr/observability.py:SafeStageTimer.end': ('test/scr/test_observability.py::test_safe_stage_timer_emits_utc_begin_and_monotonic_terminal',
                                             'test/scr/test_observability.py::test_stage_timer_context_manager_emits_success_terminal',
                                             'test/scr/test_observability.py::test_stage_timer_context_manager_emits_cancelled_terminal'),
 'scr/observability.py:SafeStageTimer.fail': 'test/scr/test_observability.py::test_stage_timer_context_manager_records_failure_class_without_suppressing',
 'scr/observability.py:_JsonMetricFormatter.format': ('test/scr/test_observability.py::test_json_formatter_resanitizes_a_forged_metric_sentinel',
                                                      'test/scr/test_observability.py::test_json_formatter_preserves_only_safe_deferred_sql_fields'),
 'scr/observability.py:bind_correlation_context': 'test/scr/test_observability.py::test_context_isolated_across_parallel_tasks_and_to_thread',
 'scr/observability.py:configure_observability_identity': 'test/scr/test_observability.py::test_safe_namespace_logging_is_idempotent_without_root_configuration',
 'scr/observability.py:correlation_context': 'test/scr/test_observability.py::test_context_isolated_across_parallel_tasks_and_to_thread',
 'scr/observability.py:current_correlation_context': 'test/scr/test_observability.py::test_context_isolated_across_parallel_tasks_and_to_thread',
 'scr/observability.py:log_metric': ('test/scr/test_observability.py::test_log_metric_keeps_only_allowlisted_scalar_metadata',
                                     'test/scr/test_observability.py::test_log_metric_redacts_untrusted_newlines_and_nested_exception',
                                     'test/scr/test_observability.py::test_log_metric_returns_false_when_handler_raises',
                                     'test/scr/test_observability.py::test_unattributed_sql_polling_is_debug_but_active_or_failed_sql_remains_visible'),
 'scr/observability.py:reset_correlation_context': 'test/scr/test_observability.py::test_context_isolated_across_parallel_tasks_and_to_thread',
 'scr/observability.py:start_observability_span': ('test/scr/test_observability.py::test_otel_parent_is_reconstructed_without_recording_exception_text',
                                                   'test/scr/test_observability.py::test_a_real_finished_span_reaches_a_span_processor_with_its_error_status'),
 'scr/routes/schemes/common.py:HealthResponse': 'test/scr/routes/schemes/test_common.py::test_the_shared_envelopes_require_their_fields',
 'scr/routes/schemes/common.py:JobAcceptedResponse': 'test/scr/routes/schemes/test_common.py::test_acceptance_and_deletion_defaults_are_the_documented_states',
 'scr/routes/schemes/common.py:LibraryDeletionResponse': 'test/scr/routes/schemes/test_common.py::test_acceptance_and_deletion_defaults_are_the_documented_states',
 'scr/routes/schemes/data.py:PrivateFileListResponse': 'test/scr/routes/schemes/test_data.py::test_private_file_list_reads_attributes_and_defaults_to_an_empty_unknown_page',
 'scr/routes/schemes/data.py:PrivateFileResponse': 'test/scr/routes/schemes/test_data.py::test_private_file_list_reads_attributes_and_defaults_to_an_empty_unknown_page',
 'scr/routes/schemes/library.py:LibraryChapterCreateRequest': ('test/scr/routes/schemes/test_library.py::test_the_three_command_models_are_closed_and_the_responses_are_not',
                                                               'test/scr/routes/schemes/test_library.py::test_chapter_create_bounds_every_field',
                                                               'test/scr/routes/schemes/test_library.py::test_chapter_create_and_display_title_accept_their_upper_bounds'),
 'scr/routes/schemes/library.py:LibraryDisplayTitleRequest': ('test/scr/routes/schemes/test_library.py::test_the_three_command_models_are_closed_and_the_responses_are_not',
                                                              'test/scr/routes/schemes/test_library.py::test_chapter_create_and_display_title_accept_their_upper_bounds'),
 'scr/routes/schemes/library.py:LibraryNodeResponse': 'test/scr/routes/schemes/test_library.py::test_node_resource_and_version_responses_parse_ids_and_leave_optionals_unset',
 'scr/routes/schemes/library.py:LibraryResourceListResponse': 'test/scr/routes/schemes/test_library.py::test_list_and_tree_responses_default_to_independent_empty_lists',
 'scr/routes/schemes/library.py:LibraryResourceResponse': 'test/scr/routes/schemes/test_library.py::test_node_resource_and_version_responses_parse_ids_and_leave_optionals_unset',
 'scr/routes/schemes/library.py:LibraryTreeResponse': 'test/scr/routes/schemes/test_library.py::test_list_and_tree_responses_default_to_independent_empty_lists',
 'scr/routes/schemes/library.py:LibraryVersionListResponse': 'test/scr/routes/schemes/test_library.py::test_list_and_tree_responses_default_to_independent_empty_lists',
 'scr/routes/schemes/library.py:LibraryVersionPreviewChunkResponse': 'test/scr/routes/schemes/test_library.py::test_version_preview_nests_chunks_and_source_spans_and_defaults_to_untruncated',
 'scr/routes/schemes/library.py:LibraryVersionPreviewResponse': 'test/scr/routes/schemes/test_library.py::test_version_preview_nests_chunks_and_source_spans_and_defaults_to_untruncated',
 'scr/routes/schemes/library.py:LibraryVersionPreviewSourceSpanResponse': 'test/scr/routes/schemes/test_library.py::test_version_preview_nests_chunks_and_source_spans_and_defaults_to_untruncated',
 'scr/routes/schemes/library.py:LibraryVersionResponse': 'test/scr/routes/schemes/test_library.py::test_node_resource_and_version_responses_parse_ids_and_leave_optionals_unset',
 'scr/routes/schemes/library.py:LibraryWebStageRequest': ('test/scr/routes/schemes/test_library.py::test_the_three_command_models_are_closed_and_the_responses_are_not',
                                                          'test/scr/routes/schemes/test_library.py::test_web_stage_requires_an_http_url_and_a_bounded_idempotency_key'),
 'scr/routes/schemes/process.py:ProcessStatusResponse': 'test/scr/routes/schemes/test_process.py::test_process_status_requires_its_subject_and_leaves_error_code_unset_by_default',
 'scr/routes/schemes/project.py:AcademicResourceResponse': 'test/scr/routes/schemes/test_project.py::test_academic_resource_response_leaves_exam_id_unset_by_default',
 'scr/routes/schemes/project.py:PublicationRequest': 'test/scr/routes/schemes/test_project.py::test_publication_request_is_closed_and_types_the_optional_version',
 'scr/runner/dispatcher.py:Dispatcher.run_once': 'test/end_to_end/test_a0_offline_flow.py::test_a0_offline_flow',
 'scr/shared/service_auth.py:RedisReplayStore.verify_durable_configuration': 'test/scr/shared/test_service_auth.py::test_replay_durability_rejects_a_non_always_or_evicting_configuration',
 'scr/shared/service_auth.py:ServiceAuthSettings.from_environment': ('test/scr/shared/test_service_auth.py::test_environment_configuration_fails_closed_except_for_explicit_development_mode',
                                                                     'test/scr/shared/test_service_auth.py::test_all_signed_settings_entrypoints_apply_the_same_transport_and_replay_guards'),
 'scr/shared/service_auth.py:ServiceAuthSettings.from_keyring_file': 'test/scr/shared/test_service_auth.py::test_all_signed_settings_entrypoints_apply_the_same_transport_and_replay_guards',
 'scr/shared/service_auth.py:ServiceAuthSettings.key': 'test/scr/shared/test_service_auth.py::test_incoming_active_signature_survives_retirement_until_deadline_but_never_consumes_denied_nonces',
 'scr/shared/service_auth.py:ServiceAuthSettings.validate': 'test/scr/shared/test_service_auth.py::test_all_signed_settings_entrypoints_apply_the_same_transport_and_replay_guards',
 'scr/shared/service_auth.py:sign_http_request': ('test/scr/shared/test_service_auth.py::test_signed_round_trip_binds_exact_raw_path_query_body_and_claims',
                                                  'test/scr/shared/test_service_auth.py::test_outbound_host_override_binds_effective_receiving_authority_in_isolated_mode'),
 'scr/shared/service_auth.py:sign_service_request': 'test/scr/shared/test_service_auth.py::test_outbound_host_override_binds_effective_receiving_authority_in_isolated_mode',
 'scr/shared/service_auth.py:verify_http_request': ('test/scr/shared/test_service_auth.py::test_signed_request_rejects_authority_query_claim_or_body_tampering',
                                                    'test/scr/shared/test_service_auth.py::test_nonce_replay_and_replay_outage_are_distinct_fail_closed_outcomes',
                                                    'test/scr/shared/test_service_auth.py::test_signed_request_rejects_method_path_scope_digest_or_algorithm_tampering',
                                                    'test/scr/shared/test_service_auth.py::test_incoming_active_signature_survives_retirement_until_deadline_but_never_consumes_denied_nonces'),
 'scr/stores/Orchestration/memory_store.py:SQLChatMemoryOrchestrator.assemble_with_metadata': 'test/scr/stores/Orchestration/test_memory_store.py::test_native_memory_load_owner_expiry_order_and_prompt_assembly',
 'scr/stores/access/backend_client.py:StudentAccessContext': 'test/scr/stores/access/test_backend_client.py::test_student_access_context_keeps_its_role_verbatim_and_identity_is_immutable',
 'scr/stores/access/identity_retirement.py:AdminBearerSettings.from_environment': ('test/scr/stores/access/test_identity_retirement.py::test_the_admin_bearer_is_read_only_outside_signed_mode_and_never_echoed',),
 'scr/stores/access/identity_retirement.py:install_admin_bearer_settings': ('test/scr/stores/access/test_identity_retirement.py::test_the_admin_bearer_is_read_only_outside_signed_mode_and_never_echoed',),
 'scr/stores/documents/extraction.py:DocumentExtractionRejected': 'test/scr/stores/documents/test_extraction.py::test_rejection_codes_are_a_closed_vocabulary_and_never_carry_a_caller_string',
 'scr/stores/documents/extraction.py:DocumentExtractionRejected.__init__': 'test/scr/stores/documents/test_extraction.py::test_rejection_codes_are_a_closed_vocabulary_and_never_carry_a_caller_string',
 'scr/stores/documents/extraction.py:_bounded_pdf_comparison': ('test/scr/stores/documents/test_extraction.py::test_real_child_output_timeout_and_failure_are_bounded',
                                                                'test/scr/stores/documents/test_extraction.py::test_bounded_child_returns_exact_bytes',
                                                                'test/scr/stores/documents/test_extraction.py::test_timeout_reaps_actual_child'),
 'scr/stores/documents/extraction.py:_check_arabic_pdf_quality': ('test/scr/stores/documents/test_extraction.py::test_sensitive_text_compares_ordered_exact_tokens',
                                                                  'test/scr/stores/documents/test_extraction.py::test_nonsensitive_text_does_not_require_poppler',
                                                                  'test/scr/stores/documents/test_extraction.py::test_sensitive_page_missing_comparator_fails_explicitly',
                                                                  'test/scr/stores/documents/test_extraction.py::test_document_deadline_and_output_budget_are_shared'),
 'scr/stores/documents/extraction.py:_pdf_bidi_class': 'test/scr/stores/documents/test_pdf_logical_order.py::test_bidi_classes_come_from_unicode_not_a_hand_table',
 'scr/stores/documents/extraction.py:_pdf_page_glyphs': 'test/scr/stores/documents/test_pdf_logical_order.py::test_glyph_count_is_bounded',
 'scr/stores/documents/extraction.py:_pdf_rtl_page_text': 'test/scr/stores/documents/test_pdf_logical_order.py::test_unverifiable_order_without_numbers_keeps_the_existing_text',
 'scr/stores/documents/extraction.py:_pdf_visual_line_to_logical': ('test/scr/stores/documents/test_pdf_logical_order.py::test_inverse_reordering_round_trips_clinical_strings',
                                                                    'test/scr/stores/documents/test_pdf_logical_order.py::test_reordering_never_alters_a_number_on_random_lines',
                                                                    'test/scr/stores/documents/test_pdf_logical_order.py::test_a_reordering_that_would_change_a_number_is_refused'),
 'scr/stores/documents/extraction.py:_require_regular_bounded_file': ('test/scr/stores/documents/test_extraction.py::test_docx_archive_fence_rejects_absent_empty_and_malformed_sources_before_any_parser',
                                                                      'test/scr/stores/documents/test_extraction.py::test_source_size_bound_is_checked_from_metadata'),
 'scr/stores/documents/extraction.py:_validate_office_archive': 'test/scr/stores/documents/test_extraction.py::test_docx_archive_fence_rejects_absent_empty_and_malformed_sources_before_any_parser',
 'scr/stores/documents/extraction.py:load_docx_documents': ('test/scr/stores/documents/test_docx_review.py::test_direct_number_id_preserves_inherited_nested_level_or_rejects',
                                                            'test/scr/stores/documents/test_docx_review.py::test_external_entity_is_rejected_without_expanding_local_file',
                                                            'test/scr/stores/documents/test_docx_review.py::test_alternate_content_cannot_concatenate_choice_and_fallback'),
 'scr/stores/documents/extraction.py:load_pdf_documents': ('test/scr/stores/documents/test_extraction.py::test_real_shaped_pdf_fixture_rejects_recorded_parser_disagreement',
                                                           'test/scr/stores/documents/test_pdf_logical_order.py::test_each_line_is_extracted_exactly_in_logical_order',
                                                           'test/scr/stores/documents/test_pdf_logical_order.py::test_unverifiable_order_on_a_numeric_rtl_page_fails_closed'),
 'scr/stores/documents/extraction.py:validate_docx_archive': ('test/scr/stores/documents/test_extraction.py::test_docx_archive_fence_rejects_absent_empty_and_malformed_sources_before_any_parser',
                                                              'test/scr/stores/documents/test_extraction.py::test_source_size_bound_is_checked_from_metadata'),
 'scr/stores/documents/pdf_quality_policy.py:_implementation_source_digest': ('test/scr/stores/documents/test_pdf_quality_policy.py::test_implementation_digest_binds_both_source_files_by_name_and_bytes',
                                                                              'test/scr/stores/documents/test_pdf_quality_policy.py::test_implementation_digest_fails_closed_on_missing_empty_or_oversized_sources'),
 'scr/stores/documents/pdf_quality_policy.py:pdf_extraction_quality_policy_evidence': ('test/scr/stores/documents/test_pdf_quality_policy.py::test_policy_fingerprint_tracks_actual_lexeme_configuration',
                                                                                       'test/scr/stores/documents/test_pdf_quality_policy.py::test_evidence_is_deterministic_and_carries_only_digests_not_patterns'),
 'scr/stores/documents/token_count.py:count_tokens': 'test/scr/stores/documents/test_token_count.py::test_count_tokens_uses_the_deterministic_unicode_regex_contract',
 'scr/stores/library/audit_log.py:queue_library_audit': ('test/scr/stores/library/test_audit_log.py::test_an_audit_event_is_logged_once_and_only_after_commit',
                                                         'test/scr/stores/library/test_audit_log.py::test_a_rolled_back_mutation_leaves_no_audit_line',
                                                         'test/scr/stores/library/test_audit_log.py::test_the_actor_identity_never_reaches_the_event_and_bad_input_is_refused',
                                                         'test/scr/stores/library/test_audit_log.py::test_the_production_formatter_keeps_the_audit_fields'),
 'scr/stores/library/chunk_provenance.py:_validate_common': ('test/scr/stores/library/test_chunk_provenance.py::test_a_fingerprint_that_does_not_match_the_recorded_policy_is_refused',
                                                             'test/scr/stores/library/test_chunk_provenance.py::test_an_unknown_algorithm_or_an_extra_top_level_field_is_refused'),
 'scr/stores/library/chunk_provenance.py:_validate_langchain': ('test/scr/stores/library/test_chunk_provenance.py::test_langchain_policy_bounds_are_enforced',
                                                                'test/scr/stores/library/test_chunk_provenance.py::test_langchain_provenance_pins_the_hard_cap_and_package_version',
                                                                'test/scr/stores/library/test_chunk_provenance.py::test_a_chunk_larger_than_its_recorded_max_tokens_is_refused'),
 'scr/stores/library/chunk_provenance.py:_validate_legacy': ('test/scr/stores/library/test_chunk_provenance.py::test_legacy_policy_bounds_are_enforced',
                                                             'test/scr/stores/library/test_chunk_provenance.py::test_the_retired_chunkers_widest_recorded_batch_still_reads_back',
                                                             'test/scr/stores/library/test_chunk_provenance.py::test_each_algorithm_accepts_only_its_own_boundary_reasons'),
 'scr/stores/library/chunk_provenance.py:read_chunk_semantic_metadata': ('test/scr/stores/library/test_chunk_provenance.py::test_a_manifest_without_semantic_provenance_reads_back_its_plain_fields',
                                                                         'test/scr/stores/library/test_chunk_provenance.py::test_plain_fields_and_half_present_provenance_are_refused',
                                                                         'test/scr/stores/library/test_chunk_provenance.py::test_both_recorded_algorithms_are_accepted_and_returned_normalized'),
 'scr/stores/library/contracts.py:LibraryActor.is_moderator': 'test/scr/stores/library/test_contracts.py::test_only_the_moderator_role_carries_publication_authority',
 'scr/stores/library/contracts.py:LibraryActor.permits_course': 'test/scr/stores/library/test_contracts.py::test_course_permission_is_exact_membership_in_the_verified_grants',
 'scr/stores/library/contracts.py:canonical_course_ref': ('test/scr/stores/library/test_contracts.py::test_course_ref_is_a_stable_opaque_digest_of_encoded_components',
                                                          'test/scr/stores/library/test_contracts.py::test_course_ref_rejects_an_out_of_range_or_non_integer_study_level',
                                                          'test/scr/stores/library/test_contracts.py::test_course_ref_rejects_blank_control_oversized_or_non_string_components'),
 'scr/stores/library/contracts.py:validate_relative_original_path': ('test/scr/stores/library/test_contracts.py::test_relative_original_path_is_normalized',
                                                                     'test/scr/stores/library/test_contracts.py::test_relative_original_path_refuses_host_paths_and_traversal'),
 'scr/stores/library/encrypted_text.py:EncryptedTextStore.read': 'test/end_to_end/test_a0_offline_flow.py::test_a0_offline_flow',
 'scr/stores/library/retrieval_context.py:AuthorizedLibraryRetrievalService.retrieve': ('test/scr/stores/library/test_retrieval_context.py::test_retrieve_refuses_an_invalid_rerank_query_before_any_lease',
                                                                                        'test/scr/stores/library/test_retrieval_context.py::test_retrieve_without_a_rerank_query_reranks_the_search_query',
                                                                                        'test/scr/stores/library/test_retrieval_context.py::test_capture_binds_the_search_query_and_the_reranker_query_separately'),
 'scr/stores/library/retrieval_context.py:NativeLibraryContextAssembler.prepare': ('test/scr/stores/library/test_retrieval_context.py::test_prepare_builds_a_general_prompt_only_for_no_context',
                                                                                   'test/scr/stores/library/test_retrieval_context.py::test_reranker_receives_the_bare_question_while_search_keeps_the_labelled_query',
                                                                                   'test/scr/stores/library/test_retrieval_context.py::test_reranker_receives_the_unlabelled_anchor_for_an_explicit_follow_up',
                                                                                   'test/scr/stores/library/test_retrieval_context.py::test_reranker_receives_the_rewrite_only_when_the_rewrite_is_used',
                                                                                   'test/scr/stores/library/test_retrieval_context.py::test_a_clarification_reaches_neither_search_nor_the_reranker'),
 'scr/stores/library/retrieval_context.py:apply_outside_sources_declaration': ('test/scr/stores/library/test_retrieval_context.py::test_apply_outside_sources_declaration_prefixes_once',),
 'scr/stores/library/retrieval_context.py:build_native_rerank_query': ('test/scr/stores/library/test_retrieval_context.py::test_build_native_rerank_query_bounds_and_validation',
                                                                       'test/scr/stores/library/test_retrieval_context.py::test_build_native_rerank_query_keeps_the_question_once_at_the_bound',
                                                                       'test/scr/stores/library/test_retrieval_context.py::test_build_native_rerank_query_refuses_invalid_input',
                                                                       'test/scr/stores/library/test_native_topic_switch.py::test_standalone_new_intent_is_not_outvoted_by_prior_who_question',
                                                                       'test/scr/stores/library/test_native_topic_switch.py::test_real_referential_followup_retains_nearest_user_topic_without_assistant_claims'),
 'scr/stores/library/retrieval_context.py:build_outside_sources_prompt': ('test/scr/stores/library/test_retrieval_context.py::test_outside_sources_prompt_carries_no_source_and_keeps_the_question_last',
                                                                          'test/scr/stores/library/test_retrieval_context.py::test_outside_sources_prompt_trims_the_oldest_history_and_refuses_what_cannot_fit'),
 'scr/stores/library/retrieval_context.py:outside_sources_declaration': ('test/scr/stores/library/test_retrieval_context.py::test_outside_sources_declarations_are_fixed_and_carry_no_citation_marker',),
 'scr/stores/library/retrieval_context.py:source_grounded_prompt_contract_evidence': ('test/scr/stores/library/test_retrieval_context.py::test_prompt_contract_digest_covers_the_declarations_and_the_general_instructions',
                                                                                      'test/scr/stores/library/test_retrieval_context.py::test_clarification_grammar_changes_policy_fingerprint'),
 'scr/stores/library/retrieval_v2.py:RunnerRetrieval.rerank': 'test/end_to_end/test_a0_offline_flow.py::test_a0_offline_flow',
 'scr/stores/library/retrieval_v2.py:RunnerRetrieval.search': 'test/end_to_end/test_a0_offline_flow.py::test_a0_offline_flow',
 'scr/stores/library/search_pipeline.py:HybridLibrarySearchPipeline.search': ('test/scr/stores/library/test_search_pipeline.py::test_hybrid_search_rejects_mixed_profiles_before_provider_or_qdrant_io',
                                                                              'test/scr/stores/library/test_search_pipeline.py::test_student_facing_search_never_requests_the_recall_sweep'),
 'scr/stores/library/search_pipeline.py:LibrarySearchPipeline.close': ('test/scr/stores/library/test_search_pipeline.py::test_search_pipeline_closes_its_owned_provider_and_qdrant_transports',),
 'scr/stores/library/search_pipeline.py:_safe_qdrant_read': ('test/scr/stores/library/test_search_pipeline.py::test_safe_qdrant_read_retries_only_transport_failures_inside_the_shared_deadline',
                                                             'test/scr/stores/library/test_search_pipeline.py::test_safe_qdrant_read_does_not_retry_library_contract_errors'),
 'scr/stores/library/search_pipeline.py:_validated_search_profile': ('test/scr/stores/library/test_search_pipeline.py::test_search_refuses_an_unknown_or_non_query_profile_before_embedding_or_qdrant_io',),
 'scr/stores/library/search_pipeline.py:build_library_search_embedding_http_client': ('test/scr/stores/library/test_search_pipeline.py::test_search_embedding_transport_reserves_time_for_bounded_qdrant_work',),
 'scr/stores/library/worker.py:main': 'test/scr/stores/library/test_worker.py::test_worker_entry_runs_only_provisioning_for_the_one_shot_argument',
 'scr/stores/library/worker.py:provision_library_qdrant_from_environment': 'test/scr/stores/library/test_worker.py::test_qdrant_provisioning_step_provisions_only_and_closes',
 'scr/trace_export.py:BoundedIngestionTraceSink': ('test/scr/test_trace_export.py::test_the_ingestion_sink_drops_when_full_and_never_raises',
                                                   'test/scr/test_trace_export.py::test_the_ingestion_drain_thread_exports_and_stops'),
 'scr/trace_export.py:JobTraceFactBuffer': ('test/scr/test_trace_export.py::test_the_fact_buffer_maps_safe_metric_events_to_stage_spans',
                                            'test/scr/test_trace_export.py::test_the_fact_buffer_is_bounded_and_evicts_the_oldest_job'),
 'scr/trace_export.py:JobTraceFactBuffer.record_model_run': ('test/scr/test_trace_export.py::test_model_runs_reach_the_record_through_the_fact_buffer_bounded_per_job',),
 'scr/trace_export.py:build_ingestion_trace': ('test/scr/test_trace_export.py::test_an_ingestion_attempt_builds_one_tree_with_its_chunks',
                                               'test/scr/test_trace_export.py::test_chunk_spans_are_capped_but_the_count_is_not'),
 'scr/trace_redaction.py:_cloud_full_text_approval': ('test/scr/test_trace_redaction.py::test_any_value_other_than_the_exact_literal_refuses_startup',
                                                      'test/scr/test_trace_redaction.py::test_full_mode_on_a_cloud_endpoint_starts_only_with_the_exact_approval_literal',
                                                      'test/scr/test_trace_redaction.py::test_accepting_any_value_as_approval_makes_the_refusal_test_fail'),
 'scr/trace_redaction.py:_resolve_endpoint': ('test/scr/test_trace_redaction.py::test_enabled_without_an_endpoint_uses_the_hosted_langsmith_default',
                                              'test/scr/test_trace_redaction.py::test_langsmith_endpoint_is_the_fallback_and_must_agree_with_ours'),
 'tools/evaluate_chunk_reranking.py:_bounded_input': 'test/tools/test_evaluate_chunk_reranking.py::test_bounded_input_reads_up_to_four_mebibytes_and_refuses_more',
 'tools/evaluate_chunk_reranking.py:_cached_rerank': ('test/tools/test_evaluate_chunk_reranking.py::test_rerank_cache_is_fail_closed_and_marks_non_end_to_end_evidence',
                                                      'test/tools/test_evaluate_chunk_reranking.py::test_a_cached_rerank_response_must_cover_every_document_with_a_finite_score',
                                                      'test/tools/test_evaluate_chunk_reranking.py::test_a_valid_cached_rerank_response_is_returned_in_document_order'),
 'tools/evaluate_chunk_reranking.py:_held_out_comparison': ('test/tools/test_evaluate_chunk_reranking.py::test_rerank_cache_is_fail_closed_and_marks_non_end_to_end_evidence',
                                                            'test/tools/test_evaluate_chunk_reranking.py::test_a_held_out_comparison_without_regression_still_never_activates_a_policy'),
 'tools/evaluate_chunk_reranking.py:_metrics': 'test/tools/test_evaluate_chunk_reranking.py::test_metrics_score_reciprocal_rank_and_recall_and_report_an_empty_split_as_unmeasured',
 'tools/evaluate_chunk_reranking.py:_rows_by_split': 'test/tools/test_evaluate_chunk_reranking.py::test_rows_are_split_into_development_and_held_out_and_never_mixed',
 'tools/evaluate_chunk_reranking.py:_write_calibration_proposal': ('test/tools/test_evaluate_chunk_reranking.py::test_calibration_proposal_separates_only_bound_development_and_never_overwrites',
                                                                   'test/tools/test_evaluate_chunk_reranking.py::test_calibration_overlap_reports_no_cutoff_or_artifact'),
 'tools/evaluate_chunk_reranking.py:main': ('test/tools/test_evaluate_chunk_reranking.py::test_existing_rerank_cli_validates_capture_without_replay_or_dispatch',
                                            'test/tools/test_evaluate_chunk_reranking.py::test_calibration_cli_early_return_has_no_cache_or_dispatch',
                                            'test/tools/test_evaluate_chunk_reranking.py::test_calibration_mode_refuses_partial_or_combined_arguments_before_reading_anything',
                                            'test/tools/test_evaluate_chunk_reranking.py::test_calibration_capture_bindings_must_be_unique_case_id_path_pairs',
                                            'test/tools/test_evaluate_chunk_reranking.py::test_runtime_parity_replay_reranks_on_the_bare_question_construction'),
 'tools/evaluate_chunk_reranking.py:propose_calibration': ('test/tools/test_evaluate_chunk_reranking.py::test_calibration_proposal_refuses_unreviewed_or_validation_inputs',
                                                           'test/tools/test_evaluate_chunk_reranking.py::test_calibration_proposal_separates_only_bound_development_and_never_overwrites',
                                                           'test/tools/test_evaluate_chunk_reranking.py::test_calibration_proposal_rejects_unbound_capture',
                                                           'test/tools/test_evaluate_chunk_reranking.py::test_calibration_overlap_reports_no_cutoff_or_artifact'),
 'tools/evaluate_semantic_chunking.py:evaluation_rerank_query': ('test/tools/test_evaluate_semantic_chunking.py::test_rerank_query_modes_keep_historical_keys_and_drop_runtime_labels',),
 'tools/evaluate_semantic_chunking.py:load_signed_retrieval_rerank_capture': ('test/tools/test_evaluate_semantic_chunking.py::test_signed_capture_binds_runtime_query_revisions_and_candidate_identity',
                                                                              'test/tools/test_evaluate_semantic_chunking.py::test_signed_capture_v1_is_refused_as_predating_bare_question_reranking',
                                                                              'test/tools/test_evaluate_semantic_chunking.py::test_signed_capture_v2_without_a_rerank_query_hash_is_refused',
                                                                              'test/tools/test_evaluate_semantic_chunking.py::test_signed_capture_refuses_a_rerank_query_hash_that_does_not_match_the_runtime'),
 'tools/production/provision_owned_replay_tls.py:main': ('test/tools/production/test_provision_owned_replay_tls.py::test_real_certificate_chain_san_and_wrong_ca_ip_refused',
                                                         'test/tools/production/test_provision_owned_replay_tls.py::test_private_material_not_mounted_and_modes_acl_tls_settings',
                                                         'test/tools/production/test_provision_owned_replay_tls.py::test_provisioning_refuses_overwrite_existing_secret_root'),
 'tools/production/provision_owned_replay_tls.py:write_private': ('test/tools/production/test_provision_owned_replay_tls.py::test_private_material_not_mounted_and_modes_acl_tls_settings',),
 'tools/setup_langgraph_memory.py:main': ('test/tools/test_setup_langgraph_memory.py::test_default_mode_only_verifies_and_never_installs',
                                          'test/tools/test_setup_langgraph_memory.py::test_apply_installs_the_checkpointer_tables_before_verifying_them',
                                          'test/tools/test_setup_langgraph_memory.py::test_a_failed_readiness_check_reports_nothing_and_still_disposes_the_engine',
                                          'test/tools/test_setup_langgraph_memory.py::test_unknown_arguments_are_refused_before_any_database_work'),
 'tools/verify_chat_schema_postflight.py:_matches_owner_trigger': 'test/tools/test_verify_chat_schema_postflight.py::test_owner_trigger_matcher_requires_every_ownership_guard',
 'tools/verify_chat_schema_postflight.py:main': ('test/tools/test_verify_chat_schema_postflight.py::test_native_postflight_accepts_only_the_retained_metadata_contract',
                                                 'test/tools/test_verify_chat_schema_postflight.py::test_postflight_fails_closed_for_stale_revision_and_missing_owned_column',
                                                 'test/tools/test_verify_chat_schema_postflight.py::test_postflight_fails_closed_when_a_provenance_trigger_differs',
                                                 'test/tools/test_verify_chat_schema_postflight.py::test_native_postflight_reads_only_the_guarded_disposable_native_head')}
AUTHORED_MODULE_TESTS = {'infrastructure/frappe_raven_chat_bridge/setup.py': ('test/infrastructure/frappe_raven_chat_bridge/test_setup.py::test_bridge_package_metadata_declares_only_runtime_dependencies',),
 'tools/production/build_owned_ops.py': ('test/tools/production/test_owned_lifecycle.py::test_ops_artifact_renders_versioned_unit_paths',
                                         'test/tools/production/test_owned_lifecycle.py::test_tar_metadata_root_owned_and_no_mac_identity'),
 'tools/production/owned_port_guard.py': ('test/tools/production/test_owned_lifecycle.py::test_guard_valid_and_only_owned_atomic_transaction',
                                          'test/tools/production/test_owned_lifecycle.py::test_guard_rejects_semantic_drift',
                                          'test/tools/production/test_owned_lifecycle.py::test_failed_atomic_precheck_does_not_apply'),
 'tools/production/owned_replay_health.py': ('test/tools/production/test_owned_lifecycle.py::test_replay_health_resp_fail_closed',
                                             'test/tools/production/test_owned_lifecycle.py::test_resp_deep_nesting_rejected'),
 'tools/production/owned_stack.py': ('test/tools/production/test_owned_lifecycle.py::test_compose_fails_closed',
                                     'test/tools/production/test_owned_lifecycle.py::test_guard_failure_prevents_any_compose',
                                     'test/tools/production/test_owned_lifecycle.py::test_runtime_refuses_replaced_approved_container',
                                     'test/tools/production/test_owned_lifecycle.py::test_stop_writers_first_replay_last_and_verify_each_group'),
 'tools/production/render_owned_replay.py': ('test/tools/production/test_owned_lifecycle.py::test_replay_tls_acl_storage_resources',
                                             'test/tools/production/test_owned_lifecycle.py::test_replay_rejects_unapproved_inputs'),
 'tools/production/render_owned_stack_plan.py': ('test/tools/production/test_owned_lifecycle.py::test_plan_output_private_even_umask022',)}
# Audited DB mappings added only where the named test makes an explicit
# behavior assertion through the public constructor, validator, or repository
# flow.  Private helpers remain pending unless their behavior is independently
# asserted rather than merely traversed as implementation detail.



# Monitoring mappings name only concrete assertion-backed behavior. They do
# not claim exporter deployment, external collector delivery, or SQL tracing.

# Auth and stream mappings below name only assertions that exercise the
# concrete boundary behaviour.  Redis store recovery remains explicitly
# opt-in; the publisher tests here cover only disabled and failure isolation.

# Replace former file-presence shorthand with the exact asserted callable
# where a narrow test exists.  Broader classes deliberately remain pending.




# The identity boundary: one whitelisted bridge method replaces every direct
# read of the university's schema, plus the owner-only signature variant it
# needs and the hook that produces a retirement confirmation.

# The live library HTTP surface, classified on 2026-10-06 (see the
# ``RAG_ONLY_PATH_PARTS`` note): the mount and the scheme contracts have
# mirror tests authored for them; the route handlers' own tests are at their
# mirror paths but not yet mapped symbol by symbol.

# The eleven ``missing_required_mirror`` files, resolved on 2026-10-06 (last-fixes
# pass).  Where an existing feature test already covered the module it was moved
# to the 1:1 mirror path (``test_pdf_quality_gate.py`` -> ``test_extraction.py``;
# the telemetry unit tests out of ``test_resilience.py``; the reranking-tool tests
# out of ``test_evaluate_semantic_chunking.py``); otherwise a behaviour test was
# written at the mirror path.  Only symbols a named test actually asserts are
# mapped; the rest of ``extraction.py`` stays pending.

# The Raven chat composition root (2026-10-06).  The standalone-app tests moved
# with ``create_raven_chat_app`` to the new module's 1:1 mirror
# (``test_raven_chat_app.py``); the mode-check tests stay in
# ``test_environment_bool_parity.py``, which pins every process entry point.
# Only symbols a named test actually asserts are mapped: the lifecycle
# installer, the training-pair provider and the conversation-state adapter are
# exercised end to end (``test/api_flow``, ``test/end_to_end``) but no unit
# test names them, so they stay pending rather than being claimed.

# Query-time library search, split out of ``pipeline.py`` into
# ``search_pipeline.py`` (the ``retrieval`` slice) by the library/retrieval pass
# (ق-ك, 2026-10-06/11). Only symbols a named test calls are mapped (checked by
# an AST pass over each test body); the ranked results themselves are pinned
# against the pre-split code by
# ``test_search_returns_the_pre_split_rankings_for_fixed_queries``.
# First-question fixes (2026-10-11): readiness/wake, failure notice, summary
# threshold, auxiliary pricing and the one-shot Qdrant provisioning step.



# M3.4 (plan item 1.3): the opt-in GPU student simulation harness. Every key is
# a symbol the mapped test calls; the harness's own live path is never run
# by the suite (subprocess and the real network transports are poisoned).

# M9.1 (MVP-2.4): the answer evaluation set, its export to simulation shards and the pure evaluator.

# M5.3 (decision ق-ت): answers that are not from the selected sources.

# M8.1 (2026-10-12): LangSmith full-text tracing, the owner's opt-in.

# M3.4: the local dev signing console (tools/dev_console), development only.
_DEV_CONSOLE_APP = "test/tools/dev_console/test_app.py::"
_DEV_CONSOLE_CONFIG = "test/tools/dev_console/test_config.py::"
_DEV_CONSOLE_SIGNING = "test/tools/dev_console/test_signing.py::"
_DEV_CONSOLE_CHUNKS = "test/tools/dev_console/test_chunks.py::"
_DEV_CONSOLE_INGRESS = "test/tools/dev_console/test_ingress.py::"
_DEV_CONSOLE_MAIN = "test/tools/dev_console/test___main__.py::"

# A packaging/config module can have observable module-level behavior without
# declaring an AST class/function. Keep that evidence separate from symbol
# mappings instead of inventing a fake callable name.

# P1's one-to-one mirror tests directly call the scoped TLS helper. The
# packaging checks in that file are separate evidence, not a second behavior
# claim for this symbol.
AUTHORED_BEHAVIOR_TESTS["infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/transport_tls.py:bridge_tls_verify"] = (
    "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_transport_tls.py::test_default_and_none_verify",
    "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_transport_tls.py::test_invalid_config_is_safe_and_closed",
    "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_transport_tls.py::test_spaces_apostrophe_valid_bundle",
)

# The synthetic provisioning fixture runs the real main path with only root
# identity/chown mocked. These tests inspect its actual certificate, ACL and
# file-mode outputs; they do not claim a server deployment or error-path proof
# for the OpenSSL wrapper.
AUTHORED_BEHAVIOR_TESTS["tools/production/provision_owned_replay_tls.py:main"] = (
    "test/tools/production/test_provision_owned_replay_tls.py::test_real_certificate_chain_san_and_wrong_ca_ip_refused",
    "test/tools/production/test_provision_owned_replay_tls.py::test_private_material_not_mounted_and_modes_acl_tls_settings",
    "test/tools/production/test_provision_owned_replay_tls.py::test_provisioning_refuses_overwrite_existing_secret_root",
)
AUTHORED_BEHAVIOR_TESTS["tools/production/provision_owned_replay_tls.py:write_private"] = (
    "test/tools/production/test_provision_owned_replay_tls.py::test_private_material_not_mounted_and_modes_acl_tls_settings",
)

# Static constructor-call discovery intentionally cannot see ORM defaults,
# row transitions, or assignment-based writers.  These narrow notes prevent a
# blank scanner result from being misreported as an unwired column.
COLUMN_LIFECYCLE_NOTES = {
    "message_feedback": {"created_at": "server_default_utc_timestamp"},
    "user_memory_facts": {"last_used_at": "later_prompt_use_touch"},
    "rag_chat_jobs": {
        "accepted_at": "server_default_utc_timestamp",
        "attempts": "claim_transition",
        "channel_id": "native_acceptance_binding",
        "job_key": "native_acceptance_binding",
        "lease_fence": "claim_transition",
        "owner_user_id": "native_acceptance_binding",
        "question": "native_acceptance_binding",
        "question_digest": "native_acceptance_binding",
        "reply_message_id": "legacy_projection_compatibility_null_for_native",
        "site": "native_acceptance_binding",
        "source_revision": "native_acceptance_binding",
        "summary_coalesce_version": "summary_coalesce_transition",
    },
}


@dataclass(frozen=True)
class Symbol:
    path: str
    mirrored_test_path: str
    line: int
    end_line: int
    qualname: str
    kind: str
    classification: str
    test_disposition: str
    execution_evidence: str
    route: str | None = None
    methods: tuple[str, ...] = ()


def _relative(path: Path) -> str:
    return path.relative_to(PROJECT_ROOT).as_posix()


def mirrored_test_path(source_path: str) -> str:
    """Return the one-to-one test-tree destination for a source file."""
    path = Path(source_path)
    return (Path("test") / path.parent / f"test_{path.stem}.py").as_posix()


def _is_rag_path(path: str) -> bool:
    return any(part in path for part in RAG_ONLY_PATH_PARTS)


def _is_deferred_load_path(path: str) -> bool:
    return any(part in path for part in DEFERRED_LOAD_PATH_PARTS)


def _is_generated_path(path: str) -> bool:
    normalized = f"/{path.lstrip('/')}"
    return any(part in normalized for part in GENERATED_PATH_PARTS)


def classification(path: str) -> str:
    if _is_rag_path(path):
        return "excluded_rag_runtime"
    if _is_deferred_load_path(path):
        return "deferred_load_test"
    for prefix, value in sorted(CLASSIFICATION_BY_PREFIX.items(), key=lambda item: len(item[0]), reverse=True):
        if path.startswith(prefix):
            return value
    return "unclassified"


def _literal_string(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _decorated_route(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str | None, tuple[str, ...]]:
    for decorator in node.decorator_list:
        if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
            continue
        method = decorator.func.attr.lower()
        if method not in {"get", "post", "patch", "put", "delete", "websocket"} or not decorator.args:
            continue
        route = _literal_string(decorator.args[0])
        if route is not None:
            return route, (method.upper(),)
    return None, ()


def _is_declaration_port(node: ast.ClassDef) -> bool:
    """A type-only port: a ``Protocol``, or an ``ABC`` whose every method is abstract.

    The ABC arm exists for ``EmbeddingInterface`` and ``RerankerInterface``
    (the only two ABCs in the inventoried tree, 2026-10-06), which are the same
    kind of declaration as a Protocol port; an ABC with any concrete method is
    an implementation and stays a planned behavior test.
    """

    names = {base.id for base in node.bases if isinstance(base, ast.Name)}
    if "Protocol" in names:
        return True
    if "ABC" not in names:
        return False
    methods = [item for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return bool(methods) and all(
        any(
            (isinstance(decorator, ast.Name) and decorator.id == "abstractmethod")
            or (isinstance(decorator, ast.Attribute) and decorator.attr == "abstractmethod")
            for decorator in method.decorator_list
        )
        for method in methods
    )


def _disposition(
    path: str,
    qualname: str,
    kind: str,
    node: ast.AST,
    *,
    protocol_prefixes: frozenset[str] = frozenset(),
) -> str:
    if _is_rag_path(path):
        return "excluded_rag_runtime"
    exact = f"{path}:{qualname}"
    if any(exact.startswith(prefix) for prefix in RAG_ONLY_SYMBOL_PREFIXES):
        return "excluded_rag_runtime"
    if exact in AUTHORED_BEHAVIOR_TESTS:
        return "authored_behavior_test"
    if any(exact.startswith(prefix) for prefix in RETIRED_NATIVE_HEAD_SYMBOL_PREFIXES):
        return "retired_legacy_projection"
    if kind == "class" and (qualname.rsplit(".", 1)[-1].endswith(("Error", "Conflict", "NotFound"))):
        return "not_applicable_exception_type"
    if kind == "class" and isinstance(node, ast.ClassDef) and _is_declaration_port(node):
        return "not_applicable_protocol"
    if kind == "class" and isinstance(node, ast.ClassDef) and any(
        isinstance(base, ast.Name) and base.id == "Enum" for base in node.bases
    ):
        return "not_applicable_data_contract"
    # A Protocol method is a type-only host port, not an implementation to
    # exercise here.  The real parent/bridge implementation has its own
    # integration contract; counting these declarations as missing behavior
    # would inflate the non-RAG gap inventory.
    if kind == "function" and any(
        qualname.startswith(prefix + ".") for prefix in protocol_prefixes
    ):
        return "not_applicable_protocol_member"
    if kind == "class" and isinstance(node, ast.ClassDef) and any(
        (isinstance(decorator, ast.Name) and decorator.id == "dataclass")
        or (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Name)
            and decorator.func.id == "dataclass"
        )
        for decorator in node.decorator_list
    ):
        return "not_applicable_data_contract"
    return "planned_behavior_test"


def _iter_symbols(path: Path) -> Iterable[Symbol]:
    """Return symbols with lexical qualified names without importing source.

    A single lexical stack is essential: an inner class in a function is
    ``outer.Inner``, while a method is ``Outer.method``. Separate class and
    function stacks invert the former and produce ambiguous manifest entries.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    relative = _relative(path)
    lexical: list[str] = []
    found: list[Symbol] = []

    protocol_prefixes: set[str] = set()

    class ProtocolFinder(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            lexical.append(node.name)
            if _is_declaration_port(node):
                protocol_prefixes.add(".".join(lexical))
            self.generic_visit(node)
            lexical.pop()

    ProtocolFinder().visit(tree)

    class Visitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            lexical.append(node.name)
            qualname = ".".join(lexical)
            found.append(Symbol(relative, mirrored_test_path(relative), node.lineno, node.end_lineno or node.lineno, qualname, "class", classification(relative), _disposition(relative, qualname, "class", node, protocol_prefixes=frozenset(protocol_prefixes)), "not_measured"))
            self.generic_visit(node)
            lexical.pop()

        def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            lexical.append(node.name)
            qualname = ".".join(lexical)
            route, methods = _decorated_route(node)
            found.append(Symbol(relative, mirrored_test_path(relative), node.lineno, node.end_lineno or node.lineno, qualname, "function", classification(relative), _disposition(relative, qualname, "function", node, protocol_prefixes=frozenset(protocol_prefixes)), "not_measured", route, methods))
            self.generic_visit(node)
            lexical.pop()

        visit_FunctionDef = _function
        visit_AsyncFunctionDef = _function

    Visitor().visit(tree)
    return found


def _model_columns(path: Path) -> list[tuple[str, list[str]]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found, inherited = [], {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        table, columns = None, []
        for base in node.bases:
            columns.extend(inherited.get(ast.unparse(base), []))
        for statement in node.body:
            if isinstance(statement, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "__tablename__" for target in statement.targets):
                table = _literal_string(statement.value)
            elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and "Mapped[" in ast.unparse(statement.annotation):
                columns.append(statement.target.id)
        inherited[node.name] = list(dict.fromkeys(columns))
        if table:
            found.append((table, inherited[node.name]))
    return found


def _write_candidates() -> dict[str, list[str]]:
    candidates: dict[str, set[str]] = defaultdict(set)
    for path in sorted((DB_ROOT / "crud").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = _relative(path)
        scopes: list[str] = []

        class Visitor(ast.NodeVisitor):
            def __init__(self, relative=relative, scopes=scopes):
                self.relative, self.scopes = relative, scopes
            def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                self.scopes.append(node.name)
                self.generic_visit(node)
                self.scopes.pop()
            visit_FunctionDef = _function
            visit_AsyncFunctionDef = _function
            def visit_Assign(self, node: ast.Assign) -> None:
                for target in node.targets:
                    if isinstance(target, ast.Attribute):
                        candidates[target.attr].add(f"{self.relative}:{'.'.join(self.scopes) or '<module>'}")
                self.generic_visit(node)
            def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
                if isinstance(node.target, ast.Attribute):
                    candidates[node.target.attr].add(f"{self.relative}:{'.'.join(self.scopes) or '<module>'}")
                self.generic_visit(node)
            def visit_Call(self, node: ast.Call) -> None:
                if isinstance(node.func, ast.Name) and node.func.id in {"Chat", "Message", "RagChatJob", "UserMemoryFact", "MessageFeedback", "RetrievalResult"}:
                    for keyword in node.keywords:
                        if keyword.arg:
                            candidates[keyword.arg].add(f"{self.relative}:{'.'.join(self.scopes) or '<module>'}")
                self.generic_visit(node)
        Visitor().visit(tree)
    return {column: sorted(values) for column, values in sorted(candidates.items())}


def _migration_chain() -> list[dict[str, str | None]]:
    entries: list[dict[str, str | None]] = []
    for path in sorted(MIGRATIONS_ROOT.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        values: dict[str, str | None] = {"revision": None, "down_revision": None}
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name) and target.id in values:
                        values[target.id] = _literal_string(statement.value)
        entries.append({"path": _relative(path), **values})
    return entries


def _source_paths() -> list[Path]:
    paths = list((PROJECT_ROOT / "scr").rglob("*.py"))
    paths += list(BRIDGE_ROOT.rglob("*.py"))
    paths += list((PROJECT_ROOT / "tools").rglob("*.py")) if (PROJECT_ROOT / "tools").exists() else []
    return sorted(
        path for path in paths
        if not _is_generated_path(_relative(path))
    )


def _artifact_paths() -> list[Path]:
    """Inventory executable non-Python artifacts without reading private runtime files."""
    suffixes = {".yml", ".yaml", ".json", ".sh", ".patch"}
    paths: list[Path] = []
    if not ARTIFACT_ROOT.exists():
        return paths
    for path in ARTIFACT_ROOT.rglob("*"):
        relative = _relative(path)
        parts = path.parts
        if not path.is_file() or any(part in {".cache", "node_modules", "__pycache__", ".service-auth"} for part in parts):
            continue
        if path.name.startswith(".") or path.name.endswith(".runtime.env") or path.name.endswith(".env"):
            continue
        if path.suffix.lower() not in suffixes and path.name not in {"Dockerfile", "api.Dockerfile", "api.Dockerfile.dockerignore"}:
            continue
        # Only source/configuration artifacts are planned. Package metadata and
        # generated bridge distributions are covered by their source package.
        if ".egg-info/" in relative:
            continue
        paths.append(path)
    return sorted(paths)


def _artifact_classification(path: str) -> str:
    if "/patches/" in path:
        return "frontend_patch"
    if path.endswith(("compose.yml", "compose.yaml", ".compose.yml", ".compose.yaml")):
        return "container_composition"
    if path.endswith(("Dockerfile", ".Dockerfile", ".Dockerfile.dockerignore")):
        return "container_build"
    if path.endswith(".sh"):
        return "operational_shell"
    if path.endswith(".json"):
        return "nonsecret_json_configuration"
    return "operational_configuration"


def _artifact_scope(path: str) -> str:
    return (
        "excluded_rag_runtime"
        if any(part in path for part in RAG_ONLY_ARTIFACT_PATH_PARTS)
        else "non_rag"
    )


def _artifact_contract(kind: str) -> str:
    return {
        "frontend_patch": "browser_native_stream_flow",
        "container_composition": "compose_parse_and_isolated_network_contract",
        "container_build": "build_context_and_secret_exclusion_contract",
        "operational_shell": "shell_syntax_and_safe_argument_contract",
        "nonsecret_json_configuration": "configuration_schema_contract",
        "operational_configuration": "configuration_parse_and_effective_contract",
    }[kind]


def _mapped_tests(value: object) -> tuple[str, ...]:
    """Normalize one-or-many explicit test IDs for JSON evidence output."""
    if isinstance(value, str):
        return (value,)
    if isinstance(value, tuple) and all(isinstance(item, str) for item in value):
        return value
    raise TypeError("authored behavior mappings must contain test ID strings")


def _source_file_mirror_status(
    *,
    path: str,
    scope: str,
    symbols: list[dict[str, Any]],
    mirror_exists: bool,
) -> tuple[str, str]:
    """Classify the mirror requirement without treating file presence as coverage."""
    if scope == "excluded_rag_runtime":
        return "excluded_rag_runtime", "not_required"
    if scope == "deferred_load":
        return "deferred_load_test", "planned_later"

    dispositions = {symbol["test_disposition"] for symbol in symbols}
    behavior_needed = {
        "authored_behavior_test",
        "planned_behavior_test",
    } & dispositions
    if behavior_needed:
        return (
            "required_behavior_mirror",
            "present_with_explicit_behavior_evidence" if mirror_exists and "authored_behavior_test" in dispositions
            else "present_but_behavior_pending" if mirror_exists
            else "missing_required_mirror",
        )
    if dispositions and dispositions <= {"retired_legacy_projection"}:
        return "retired_legacy_projection", "not_required"
    if dispositions and all(item.startswith("not_applicable_") for item in dispositions):
        return "not_required_declaration_only", "not_required"
    if Path(path).name == "__init__.py" and not symbols:
        return "not_required_package_marker", "not_required"
    # A module-level configuration or entrypoint can be functional even when
    # AST finds no class/function. It still needs a behavior contract.
    return (
        "required_module_contract",
        "present_but_behavior_pending" if mirror_exists else "missing_required_mirror",
    )


def build_inventory() -> dict[str, Any]:
    source_paths = _source_paths()
    symbols = [asdict(symbol) for path in source_paths for symbol in _iter_symbols(path)]
    symbols_by_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for symbol in symbols:
        symbols_by_path[symbol["path"]].append(symbol)

    source_files: list[dict[str, Any]] = []
    for path in source_paths:
        relative = _relative(path)
        scope = (
            "excluded_rag_runtime" if _is_rag_path(relative)
            else "deferred_load" if _is_deferred_load_path(relative)
            else "non_rag"
        )
        mirror = mirrored_test_path(relative)
        mirror_exists = (PROJECT_ROOT / mirror).exists()
        file_symbols = symbols_by_path[relative]
        if file_symbols and all(
            symbol["test_disposition"] == "excluded_rag_runtime"
            for symbol in file_symbols
        ):
            scope = "excluded_rag_runtime"
        requirement, status = _source_file_mirror_status(
            path=relative,
            scope=scope,
            symbols=file_symbols,
            mirror_exists=mirror_exists,
        )
        module_tests = AUTHORED_MODULE_TESTS.get(relative, ())
        if module_tests:
            requirement = "required_module_contract"
            status = "present_with_explicit_behavior_evidence"
        authored = []
        pending = []
        for symbol in file_symbols:
            exact = f"{relative}:{symbol['qualname']}"
            if symbol["test_disposition"] == "authored_behavior_test":
                authored.append({
                    "qualname": symbol["qualname"],
                    "tests": list(_mapped_tests(AUTHORED_BEHAVIOR_TESTS[exact])),
                })
            elif symbol["test_disposition"] == "planned_behavior_test":
                pending.append(symbol["qualname"])
        if module_tests:
            authored.append({"qualname": "<module>", "tests": list(module_tests)})
        source_files.append({
            "path": relative,
            "classification": classification(relative),
            "scope": scope,
            "mirrored_test_path": mirror,
            "mirror_requirement": requirement,
            "mirror_status": status,
            "test_file_exists": mirror_exists,
            "test_file_evidence": "file_presence_only_not_behavior_coverage",
            "authored_behavior_symbols": authored,
            "pending_behavior_symbols": sorted(pending),
        })
    artifacts = [
        {
            "path": _relative(path),
            "classification": _artifact_classification(_relative(path)),
            "scope": _artifact_scope(_relative(path)),
            "planned_contract": _artifact_contract(_artifact_classification(_relative(path))),
            "execution_evidence": "not_measured",
        }
        for path in _artifact_paths()
    ]
    models: dict[str, dict[str, Any]] = {}
    writers = _write_candidates()
    for path in sorted((DB_ROOT / "models").glob("*.py")):
        for table, columns in _model_columns(path):
            active = table not in {"chats", "messages"}
            models[table] = {
                "path": _relative(path),
                "runtime_scope": "excluded_rag_runtime" if table == "retrieval_results" else ("active_native" if active else "legacy_migration_only"),
                "columns": {
                    column: {
                        "writer_candidates": writers.get(column, []),
                        "writer_lifecycle": (
                            COLUMN_LIFECYCLE_NOTES.get(table, {}).get(column)
                            or (
                                "explicit_constructor_or_assignment_candidate"
                                if writers.get(column)
                                else "manual_writer_classification_needed"
                            )
                        ),
                        # This is a plan, never a claim that a direct ORM seed
                        # exercised a runtime writer or a real provider.
                        "planned_evidence": (
                            "schema_only_excluded_rag"
                            if table == "retrieval_results"
                            else (
                                "repository_commit_readback"
                                if writers.get(column)
                                else "synthetic_storage_contract_or_expected_null"
                            )
                            if active
                            else "migration_guard_only"
                        ),
                    }
                    for column in columns
                },
            }
    disposition_totals: dict[str, int] = defaultdict(int)
    for symbol in symbols:
        disposition_totals[symbol["test_disposition"]] += 1
    output = {
        "format": 2,
        "scope": "non-rag-planning-inventory",
        "execution_claim": "none; AST inventory and authored-test mapping only",
        "excluded_runtime_path_parts": list(RAG_ONLY_PATH_PARTS),
        "symbols": symbols,
        "source_files": source_files,
        "artifacts": artifacts,
        "models": models,
        "migration_chain": _migration_chain(),
        "authored_behavior_tests": AUTHORED_BEHAVIOR_TESTS,
        "authored_module_tests": AUTHORED_MODULE_TESTS,
        "symbol_disposition_totals": dict(sorted(disposition_totals.items())),
        # --- P1 boundary measurement -----------------------------------
        "module_map": {
            "target_modules": sorted(ALL_MODULES),
            "business_modules": sorted(BUSINESS_MODULES),
            "independence_exempt_modules": sorted({PLATFORM_MODULE, COMPOSITION_ROOT_MODULE}),
            "allowed_edges": {
                source: sorted(targets)
                for source, targets in sorted(ALLOWED_MODULE_EDGES.items())
            },
            "by_path": {item["path"]: module_for_path(item["path"]) for item in source_files},
        },
        "unclassified_paths": sorted(
            item["path"] for item in source_files if item["classification"] == "unclassified"
        ),
        "unmapped_module_paths": sorted(
            item["path"] for item in source_files if module_for_path(item["path"]) == "unmapped"
        ),
        "import_measurements": import_measurements(),
        "boundary_violation_ledger": violation_ledger(),
    }
    canonical = json.dumps(output, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    output["inventory_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return output


# ===========================================================================
# P1 modular-monolith boundary measurement.
#
# MEASUREMENT ONLY. Nothing in this section rewrites application code. It
# records what the import graph is today so P4 (break cycles) and P6 (enforce)
# can be shown to have changed something.
#
# ``MODULE_BY_PREFIX`` maps CURRENT repository paths to the TARGET vertical
# business slice from the P1 module map. The files do not live in those
# directories yet -- the physical move is P5. When P5 moves them, only the
# KEYS of this map change (a path rename); the values, ``ALLOWED_MODULE_EDGES``
# and every rule below stay exactly as they are.
# ===========================================================================

# The vertical business slices. Siblings must not import each other: that is
# the independence check.  P1 declared six; ``analytics`` was retired in M8.2
# (2026-10-12, the owner's decision): its report and training routes, service,
# repositories and tables were removed and tracing moved to LangSmith, so no
# path maps to it any more.  A declared slice that no path maps to would only
# lower every count measured against it, so it is not kept as a placeholder.
BUSINESS_MODULES = frozenset({
    "library",
    "retrieval",
    "conversation",
    "answering",
    "raven",
})
# Unordered sibling pairs: the denominator of the slice-cycle headline.
BUSINESS_SLICE_PAIR_COUNT = len(BUSINESS_MODULES) * (len(BUSINESS_MODULES) - 1) // 2
# Technical infrastructure. Explicitly exempt from the independence check:
# every slice may depend on it, and it may depend on nothing but itself.
PLATFORM_MODULE = "platform"
# The composition root wires the slices together and therefore sits above all
# of them. ``scr/main.py`` plus the run-mode entry points.
COMPOSITION_ROOT_MODULE = "composition_root"
# ``scr/gpu_modal/**`` is separately deployed and is NOT part of the monolith.
# The gateway is the only boundary.
GPU_SERVICE_MODULE = "gpu_service"
# The excluded-RAG legacy tree, quarantined. Reuses the repository's already
# reviewed ``RAG_ONLY_PATH_PARTS`` exclusion list wherever the two overlap.
LEGACY_MODULE = "legacy_rag"

# Exact technical-infrastructure modules the separately deployed GPU services
# are permitted to import, under the documented exemption. Anything else that
# ``scr/gpu_modal/**`` reaches into the monolith for is a violation.
GPU_PLATFORM_EXEMPTION = frozenset({
    "scr/observability.py",
    "scr/model_cost_ledger.py",
})

MODULE_BY_PREFIX: dict[str, str] = {
    "scr/integrations/library_writer.py": COMPOSITION_ROOT_MODULE,
    "scr/stores/library/push_v2.py": "library",
    "scr/stores/library/sandbox.py": "library",
    "scr/stores/library/writer_runtime.py": COMPOSITION_ROOT_MODULE,
    "scr/DB/clock.py": PLATFORM_MODULE,
    "scr/DB/models/library_v2.py": "library",
    "scr/stores/library/sql_v2.py": "library",
    "scr/stores/library/v2_runtime.py": COMPOSITION_ROOT_MODULE,
    "scr/stores/library/retrieval_v2.py": "retrieval",
    "scr/stores/library/tuple_schema.py": "library",
    "scr/stores/library/reindex_v2.py": "library",
    "scr/stores/library/qdrant_boundary.py": "library",
    "scr/stores/library/mediated_writer.py": "library",
    "scr/stores/library/indexing_v2.py": "library",
    "scr/stores/library/encrypted_text.py": "library",
    "scr/runner/": "answering",
    "scr/exchange/": "answering",
    "scr/permits/": "answering",
    "scr/DB/models/assistant_v2.py": "answering",
    "scr/DB/models/permit_window.py": "answering",

    # --- composition root: wiring and run-mode entry points -------------
    # ``scr/main.py`` is the API composition root; the other three are the
    # supervisor/worker/evaluation run-mode entry points, which exist only to
    # construct and wire collaborators.
    "scr/main.py": COMPOSITION_ROOT_MODULE,
    "scr/integrations/browser_auth/composition.py": COMPOSITION_ROOT_MODULE,
    "scr/routes/__init__.py": COMPOSITION_ROOT_MODULE,
    "scr/routes/base.py": COMPOSITION_ROOT_MODULE,
    "scr/integrations/api_documentation.py": COMPOSITION_ROOT_MODULE,
    "scr/integrations/raven_job_dispatcher.py": COMPOSITION_ROOT_MODULE,
    # The Raven chat wiring (2026-10-06, the user's decision on the four
    # ``raven`` cycles): ``initialize_raven_chat_service`` and
    # ``install_raven_chat_routes``, which ``scr/main.py`` calls, and
    # ``create_raven_chat_app``, the standalone chat run mode.  They left
    # ``raven_chat_service.py`` together with ``install_native_raven_job_lifecycle``
    # (``frappe_native_reader.py``) and the conversation-state adapter
    # (``raven_native_history.py``), so the ``raven`` slice keeps identity and
    # the Frappe/Raven anti-corruption layer only and imports no business
    # slice.  This is wiring by construction -- it builds collaborators from
    # every slice and owns no behaviour of its own -- which is the test the
    # ``evaluation_entrypoint.py`` note below sets for this module.
    "scr/integrations/raven_chat_app.py": COMPOSITION_ROOT_MODULE,
    # M8.1 (2026-10-12, the owner's LangSmith decision): one delivered answer's
    # trace joins rows that four slices own -- the job and its model runs
    # (``answering``), its retrieval results (``retrieval``), the chunk texts
    # and titles (``library``) and the rating (``conversation``).  The reader
    # is a read-only adapter handed to the dispatcher by
    # ``raven_job_dispatcher.py`` above, the same shape as the conversation-
    # state adapter in ``raven_chat_app.py``: it builds one record from every
    # slice and owns no behaviour.  Placed in any business slice it would add
    # a sibling edge to three others.  Flagged for review: it is a reader, not
    # an entry point, so the note below applies if it ever grows behaviour.
    "scr/integrations/raven_job_trace_loader.py": COMPOSITION_ROOT_MODULE,
    # M13 T12: the LMS sync wiring.  ``lms_sync.py`` (``library``) may not
    # import the bridge reader (``raven``) without a sibling edge, so this
    # module binds ``FrappeLmsReader`` to ``LmsSyncService`` for the worker,
    # runs the LMS-enabled worker mode, and installs the notice requester on
    # ``app.state`` for the API.  Wiring only: it owns no behaviour.
    "scr/integrations/lms_sync_app.py": COMPOSITION_ROOT_MODULE,
    # `composition_root` is reserved strictly for `scr/main.py` and the
    # run-mode entry points above. `scr/stores/library/evaluation_entrypoint.py`
    # reads like wiring -- its docstring is "Explicit, isolated construction
    # for the frozen public evaluation runner" -- and was classified here in
    # the first draft. It was moved to `answering` on review, because placing
    # it here EXEMPTED it from the independence check and so made its real
    # `stores/library -> integrations` imports invisible. A classification
    # that hides a violation defeats the purpose of a measurement phase, even
    # when the docstring argues for it.

    # --- technical infrastructure (exempt from independence) ------------
    "scr/observability.py": PLATFORM_MODULE,
    # Explicitly exempt, not exempt by inheritance. The original
    # technical-infrastructure list named `observability.py`, `helper/`,
    # `prompt_budget.py`, `model_cost_ledger.py` and `shared/` but omitted
    # this sixth top-level module. Confirmed on review: a private,
    # opt-in Prometheus exporter is technical infrastructure, and it is
    # one half of the `scr.observability <-> scr.operational_metrics`
    # cycle that `package_cycles()` excludes from the monolith count for
    # exactly that reason.
    "scr/operational_metrics.py": PLATFORM_MODULE,
    "scr/prompt_budget.py": PLATFORM_MODULE,
    # The library failure taxonomy (`LibraryError` and its three subclasses).
    # Physically a top-level leaf with ZERO first-party imports, and that is
    # the whole point: `scr/prompt_budget.py` -- already infrastructure --
    # raises `LibraryConflict` and publishes `PromptBudgetExceeded` as a
    # subclass of it, so the type is produced by infrastructure and cannot be
    # owned by the `library` slice without inverting the dependency rule. The
    # old `prompt_budget -> scr.stores.library.contracts` import closed the
    # `scr.prompt_budget <-> scr.stores` package cycle. Like `token_count.py`
    # and `batching.py`, this classification EXEMPTS nothing and hides no
    # edge: the module has zero imports at all, so there is nothing to hide.
    # `scr/stores/library/contracts.py` re-exports the same class objects, so
    # the exception hierarchy every caller catches is byte-for-byte unchanged.
    "scr/library_errors.py": PLATFORM_MODULE,
    # P11 (2026-10-06).  Both import only platform modules
    # (``scr.observability``, ``scr.DB.validation``, ``scr.shared.env_flags``
    # and each other), so ``platform_purity`` holds as written and would report
    # any slice import either one ever gained.
    "scr/trace_redaction.py": PLATFORM_MODULE,
    "scr/trace_export.py": PLATFORM_MODULE,
    # M8.1: imports only ``scr.trace_redaction`` (and the third-party SDK,
    # lazily), so it stays platform; ``platform_purity`` would report a slice
    # import.
    "scr/trace_langsmith.py": PLATFORM_MODULE,
    "scr/model_cost_ledger.py": PLATFORM_MODULE,
    "scr/helper/": PLATFORM_MODULE,
    "scr/shared/": PLATFORM_MODULE,
    "scr/integrations/__init__.py": PLATFORM_MODULE,
    "scr/integrations/api_contracts.py": PLATFORM_MODULE,
    # Database session/settings/migration ownership is persistence
    # infrastructure, not a business slice. The per-slice tables below are.
    "scr/DB/__init__.py": PLATFORM_MODULE,
    "scr/DB/config.py": PLATFORM_MODULE,
    "scr/DB/database.py": PLATFORM_MODULE,
    "scr/DB/external_user.py": PLATFORM_MODULE,
    "scr/DB/alembic_ownership.py": PLATFORM_MODULE,
    "scr/DB/migration.py": PLATFORM_MODULE,
    "scr/DB/diagnose.py": PLATFORM_MODULE,
    "scr/DB/validation.py": PLATFORM_MODULE,
    "scr/DB/crud/__init__.py": PLATFORM_MODULE,
    # Owner-scope primitives relocated on 2026-10-06 from the retired
    # ``crud/chat.py`` (``ChatNotFound``) and ``crud/dev_session.py``
    # (``DevSessionOwner``).  The memory (conversation), job (answering) and
    # analytics repositories all raise or catch the same ``ChatNotFound``
    # object, so no one slice can own it without the others importing a
    # sibling.  Like ``library_errors.py`` this classification EXEMPTS
    # nothing and hides no edge: the module's only first-party import is
    # ``scr.DB.validation``, itself platform, so ``platform_purity`` holds as
    # written and would report any slice import it ever gained.
    "scr/DB/crud/ownership.py": PLATFORM_MODULE,
    "scr/DB/models/__init__.py": PLATFORM_MODULE,
    "scr/DB/models/base.py": PLATFORM_MODULE,
    "scr/DB/schemas/__init__.py": PLATFORM_MODULE,
    # Already classified ``shared_token_budget``: the chat-memory prompt
    # builder and the ingestion chunker both count with it.
    "scr/stores/documents/token_count.py": PLATFORM_MODULE,
    # The system's only SSRF guard (URL shape, DNS resolution, ``is_global``
    # check, bounded fetch).  Technical infrastructure, not legacy RAG logic,
    # and live on two paths: the library worker (via ``loader_router``) and
    # the front-line ``library_api.stage_web`` check.  It qualifies because the
    # walker shows its only first-party import is ``scr.helper`` (platform);
    # everything else is stdlib or third-party.  If it ever imports a slice or
    # ``legacy_rag`` module, ``platform_purity`` reports it -- this entry
    # cannot hide a violation.
    "scr/stores/documents/safe_web.py": PLATFORM_MODULE,
    # The one declared embedding batch ceiling. Same shape as
    # ``token_count.py`` above: a file that physically sits inside a
    # quarantined package but is, by construction, technical infrastructure.
    # It imports nothing but ``scr/helper``, ``scr/prompt_budget`` and
    # ``scr/shared`` -- all three already infrastructure -- so it satisfies
    # ``platform_purity`` as written, and its whole purpose is that every
    # provider and every ingestion pipeline derives its batch width from it
    # rather than declaring one of its own. That is the definition of the
    # platform edge: every slice may depend on it, it may depend on nothing
    # but itself. This classification EXEMPTS nothing and hides no edge: the
    # module has zero cross-slice imports to hide, which is the test the
    # composition-root note above sets for a reclassification.
    "scr/stores/embeddings/batching.py": PLATFORM_MODULE,
    # The gateway admission contract (priority header, not-dispatched refusal):
    # pure, imports nothing first-party, shared by the providers and the worker.
    "scr/stores/embeddings/gateway_admission.py": PLATFORM_MODULE,

    # --- raven: identity + Frappe/Raven anti-corruption layer -----------
    # Every slice may depend on these; since 2026-10-06 they depend on no
    # business slice (``raven_chat_service.py`` and
    # ``raven_metadata_service.py`` moved to ``answering``, the wiring to
    # ``scr/integrations/raven_chat_app.py``).
    "scr/integrations/service_auth.py": "raven",
    "scr/integrations/frappe_native_reader.py": "raven",
    # M13: pure DTOs of the bridge's LMS reads; imports nothing first-party.
    "scr/integrations/lms_contract.py": "raven",
    # M13: the signed LMS bridge client; imports only raven and platform.
    "scr/integrations/lms_reader.py": "raven",
    # M13 T13: the bridge-signed LMS change notice route; imports only raven
    # and platform, and duck-types the library's requester port.
    "scr/integrations/lms_sync_api.py": "raven",
    "scr/integrations/raven_multimodal.py": "raven",
    "scr/integrations/raven_native_history.py": "raven",
    "scr/integrations/raven_native_source.py": "raven",
    "scr/integrations/raven_persistence.py": "raven",
    "scr/integrations/vision_context_policy.py": "raven",
    "scr/stores/access/": "raven",
    "scr/DB/crud/raven_provenance.py": "raven",
    "scr/DB/models/raven_provenance.py": "raven",
    "scr/DB/schemas/raven_provenance.py": "raven",

    # --- library: ingestion, extraction, chunking, indexing, catalogue --
    "scr/integrations/library_access.py": "library",
    "scr/integrations/library_api.py": "library",
    "scr/integrations/library_browser.py": "library",
    "scr/routes/schemes/library.py": "library",
    "scr/routes/uploads.py": "library",
    "scr/DB/models/rag_library.py": "library",
    "scr/DB/schemas/native_library.py": "library",
    "scr/stores/documents/extraction.py": "library",
    # M13 T9: LMS lesson body (markdown/HTML/EditorJS) -> notes.txt text.
    # Lesson-content logic for the library's LMS sync and ``library_api``,
    # beside ``extraction.py``; it imports only stdlib and ``bs4``.
    "scr/stores/documents/html_text.py": "library",
    "scr/stores/documents/pdf_quality_policy.py": "library",
    "scr/stores/documents/semantic_chunker.py": "library",
    "scr/stores/library/__init__.py": "library",
    "scr/stores/library/academic_import.py": "library",
    "scr/stores/library/academic_snapshot.py": "library",
    "scr/stores/library/chunk_provenance.py": "library",
    "scr/stores/library/contracts.py": "library",
    "scr/stores/library/core.py": "library",
    "scr/stores/library/audit_log.py": "library",
    # The writer owns the index (the user's decision ق-ك, 2026-10-06): the two
    # Qdrant stores provision, upsert and delete for the worker and publish
    # read ports (``LibraryDenseIndexReader``, ``LibraryHybridIndexReader``)
    # that ``retrieval`` reads through. Relabelled from ``retrieval``; not moved.
    "scr/stores/library/hybrid_qdrant.py": "library",
    # The LMS catalogue importer (M13, T11): writes library nodes only.
    "scr/stores/library/lms_import.py": "library",
    # The LMS sync job and its notice requester (M13, T12).
    "scr/stores/library/lms_sync.py": "library",
    "scr/stores/library/management.py": "library",
    "scr/stores/library/pipeline.py": "library",
    "scr/stores/library/qdrant.py": "library",
    "scr/stores/library/semantic_ingestion.py": "library",
    "scr/stores/library/ingestion_construction.py": "library",
    "scr/stores/library/source_spans.py": "library",
    "scr/stores/library/lms_ports.py": "library",
    "scr/stores/library/lms_sync_ports.py": "library",
    "scr/stores/library/storage.py": "library",
    "scr/stores/library/worker.py": "library",

    # --- retrieval: authorized search, RRF, rerank, evidence assembly ---
    "scr/stores/library/evaluation_calibration.py": "retrieval",
    "scr/stores/library/neighbors.py": "retrieval",
    "scr/stores/library/query_rewriter.py": "retrieval",
    "scr/stores/library/reranker_calibration.py": "retrieval",
    "scr/stores/library/retrieval_context.py": "retrieval",
    # Query-time search, split out of ``pipeline.py`` (ق-ك). It imports the
    # library's read ports and point-format facts; the library never imports it.
    "scr/stores/library/search_pipeline.py": "retrieval",
    "scr/DB/models/retrieval_result.py": "retrieval",

    # --- conversation: chats, messages, memory, feedback, activity ------
    "scr/integrations/chat_access.py": "conversation",
    "scr/integrations/chat_api.py": "conversation",
    "scr/integrations/chat_memory_api.py": "conversation",
    "scr/integrations/chat_metadata_api.py": "conversation",
    "scr/integrations/chat_resources.py": "conversation",
    "scr/stores/Orchestration/langgraph_fact_store.py": "conversation",
    "scr/stores/Orchestration/memory_store.py": "conversation",
    "scr/stores/Orchestration/native_checkpoint.py": "conversation",
    "scr/stores/Orchestration/native_langgraph_memory.py": "conversation",
    "scr/DB/crud/memory.py": "conversation",
    "scr/DB/models/chat.py": "conversation",
    "scr/DB/models/message_feedback.py": "conversation",
    "scr/DB/models/messages.py": "conversation",
    "scr/DB/models/user_memory_fact.py": "conversation",
    # Native UI events and assistant feedback, the writes of conversation-owned
    # ``chat_events`` (dropped in M8.2, 2026-10-12) and ``message_feedback``
    # (the user's decision ق-ل, 2026-10-11).  Split out of ``crud/native_analytics.py`` and
    # ``schemas/native_analytics.py``.  The feedback writer reaches
    # ``answering`` only through its own ``DeliveredAnswerVerifier`` port.
    "scr/DB/crud/conversation_activity.py": "conversation",
    "scr/DB/crud/student_feedback_events.py": "conversation",
    "scr/DB/models/student_feedback_event.py": "conversation",
    "scr/integrations/student_feedback_delivery.py": "conversation",
    "scr/DB/schemas/conversation_activity.py": "conversation",
    # M13 T15: the courses a conversation chose by chat command, stored on its
    # ``conversation_state`` row (``rag_library_course_selection``).
    "scr/DB/schemas/course_selection.py": "conversation",

    # --- answering: acceptance, dispatch, generation, contract, stream --
    "scr/integrations/chat_graph.py": "answering",
    "scr/integrations/raven_job_contract.py": "answering",
    "scr/integrations/raven_job_service.py": "answering",
    # First-question fixes (2026-10-11): the ledger-free gateway readiness
    # probe the dispatcher waits a cold start out with, and the wake-on-open
    # warmer the composition root installs.  It imports no first-party module.
    "scr/integrations/model_gateway_readiness.py": "answering",
    # M13 T15: course commands the dispatcher answers before retrieval; it
    # reads the conversation's stored choice type (``conversation``) only.
    "scr/integrations/assistant_commands.py": "answering",
    # Re-bucketed from ``raven`` on 2026-10-06 (the user's decision):
    # ``raven_chat_service.py`` is the gateway client ``MedMoHttpChatClient``,
    # the generation telemetry helpers and the signed ``/v1/raven/jobs*``
    # routes (acceptance resolves the library selection);
    # ``raven_metadata_service.py`` is the owner-scoped job status, citation
    # and terminal read side those routes serve.  Their app wiring moved to
    # the composition root.  The physical move into an ``answering`` package
    # is P5's, like the rest of this map.
    "scr/integrations/browser_auth/": "raven",
    "scr/stores/browser_sessions/": "raven",
    "scr/DB/models/browser_session.py": "raven",
    "scr/integrations/raven_chat_service.py": "answering",
    "scr/integrations/raven_metadata_service.py": "answering",
    "scr/integrations/streaming/": "answering",
    "scr/stores/library/answer_contract.py": "answering",
    "scr/stores/library/literal_grounding.py": "answering",
    "scr/stores/library/evaluation.py": "answering",
    # Reclassified from `composition_root` on review: see the note in the
    # composition-root block above. Its cross-slice imports are measured.
    "scr/stores/library/evaluation_entrypoint.py": "answering",
    "scr/stores/library/evaluation_budget.py": "answering",
    "scr/stores/library/evaluation_runtime.py": "answering",
    "scr/stores/library/medmo_prompt_tokenizer.py": "answering",
    "scr/stores/llm/": "answering",
    "scr/DB/crud/jobs.py": "answering",
    "scr/DB/models/rag_chat_job.py": "answering",
    # The user's decision ق-ل (2026-10-11) gave ``answering`` the model-run
    # telemetry; M8.2 (2026-10-12) dropped ``model_runs`` with its writer and
    # schema, so ``model_telemetry`` now captures calls in process for the
    # trace.  ``crud/native_answer_evidence.py`` (retrieval provenance and
    # citations) and ``crud/answer_read_model.py`` (the delivered-answer
    # check ``conversation`` reaches through its port) remain.
    "scr/integrations/model_telemetry.py": "answering",
    "scr/DB/crud/native_answer_evidence.py": "answering",
    "scr/DB/crud/answer_read_model.py": "answering",

    # --- analytics: retired in M8.2 (2026-10-12) -----------------------
    # The report and training routes, their service and repositories were
    # removed with their tables, so the slice left ``BUSINESS_MODULES``.

    # --- separately deployed GPU services (not the monolith) ------------
    "scr/gpu_modal/": GPU_SERVICE_MODULE,

    # --- legacy quarantine (excluded RAG runtime) -----------------------
    "scr/controllers/": LEGACY_MODULE,
    "scr/routes/": LEGACY_MODULE,
    "scr/stores/Orchestration/": LEGACY_MODULE,
    "scr/stores/documents/": LEGACY_MODULE,
    "scr/stores/embeddings/": LEGACY_MODULE,
    "scr/stores/rerankers/": LEGACY_MODULE,

    # --- outside the monolith -------------------------------------------
    "infrastructure/frappe_raven_chat_bridge/": "bridge",
    "tools/": "tooling",
}

_MONOLITH_MODULES = frozenset(
    BUSINESS_MODULES | {PLATFORM_MODULE, COMPOSITION_ROOT_MODULE, LEGACY_MODULE}
)
ALL_MODULES = frozenset(
    _MONOLITH_MODULES | {GPU_SERVICE_MODULE, "bridge", "tooling", "unmapped"}
)

# The allowed-edges matrix. ``source -> the only modules it may import``.
ALLOWED_MODULE_EDGES: dict[str, frozenset[str]] = {
    # Sibling independence: a business slice sees itself and technical
    # infrastructure, nothing else.
    **{name: frozenset({name, PLATFORM_MODULE}) for name in sorted(BUSINESS_MODULES)},
    # Technical infrastructure may depend on nothing but itself.
    PLATFORM_MODULE: frozenset({PLATFORM_MODULE}),
    # The composition root sits above everything it wires.
    COMPOSITION_ROOT_MODULE: frozenset(_MONOLITH_MODULES),
    # Separately deployed. ``GPU_PLATFORM_EXEMPTION`` narrows the platform
    # edge to the two documented technical-infrastructure modules.
    GPU_SERVICE_MODULE: frozenset({GPU_SERVICE_MODULE, PLATFORM_MODULE}),
    # Quarantined: it may rot, it may not spread.
    LEGACY_MODULE: frozenset({LEGACY_MODULE, PLATFORM_MODULE}),
    # Operational scripts are allowed to reach anywhere; they are not shipped.
    "tooling": frozenset(ALL_MODULES - {"unmapped"}),
    # The Frappe bridge runs inside the Frappe bench, not in this process.
    "bridge": frozenset({"bridge"}),
    # An unmapped path may import nothing: that is how a missing map entry
    # becomes a visible failure instead of a silent exemption.
    "unmapped": frozenset(),
}

# Rule identifiers recorded in the baseline ledger. One ledger contract per
# rule, so later phases can burn each down independently.
RULE_MODULE_INDEPENDENCE = "module_independence"
RULE_PLATFORM_PURITY = "platform_purity"
RULE_GPU_SERVICE_BOUNDARY = "gpu_service_boundary"
RULE_LEGACY_QUARANTINE = "legacy_quarantine"
RULE_UNMAPPED_PATH = "unmapped_path"
RULE_PRIVATE_NAME_IMPORT = "private_name_import"
RULE_DEEP_RELATIVE_IMPORT = "deep_relative_import"
RULE_IN_FUNCTION_IMPORT = "in_function_first_party_import"
# Cycles are recorded as contracts, not merely as a printed statistic, so the
# ordinary per-contract ratchet applies to them: the number of mutually
# circular pairs may never increase. The slice-level figure is the one every
# later phase is judged against. When P1 measured it, 9 of the 15 possible
# business-slice pairs were mutually circular against 5 package-level cycles,
# so the package count understated the problem.  It has since fallen (8, 7,
# 3 on 2026-10-06 after the raven pass, 2 after the library/retrieval pass and
# 0 on 2026-10-11 after the analytics pass); ``make lint-report`` prints the
# live figure, so re-measure rather than trust this comment.
RULE_MONOLITH_PACKAGE_CYCLE = "monolith_package_cycle"
RULE_BUSINESS_SLICE_CYCLE = "business_slice_cycle"

BOUNDARY_RULES = (
    RULE_MODULE_INDEPENDENCE,
    RULE_PLATFORM_PURITY,
    RULE_GPU_SERVICE_BOUNDARY,
    RULE_LEGACY_QUARANTINE,
    RULE_UNMAPPED_PATH,
    RULE_PRIVATE_NAME_IMPORT,
    RULE_DEEP_RELATIVE_IMPORT,
    RULE_IN_FUNCTION_IMPORT,
    RULE_MONOLITH_PACKAGE_CYCLE,
    RULE_BUSINESS_SLICE_CYCLE,
)

# A component named like this is module-private: nothing outside the owning
# slice may import through it. ``forbidden`` on ``_internal``, expressed on
# current paths so the rule is already live when P5 creates the directories.
PRIVATE_MODULE_COMPONENTS = ("_internal", "_private", "internal")


@dataclass(frozen=True)
class ImportEdge:
    """One import statement, resolved to a first-party module where possible."""

    path: str
    line: int
    source_dotted: str
    target_dotted: str
    source_module: str
    target_module: str
    in_function: bool
    in_type_checking: bool
    relative_level: int


def module_for_path(path: str) -> str:
    """Return the target business slice for a current repository path."""
    for prefix, value in sorted(MODULE_BY_PREFIX.items(), key=lambda item: len(item[0]), reverse=True):
        if path.startswith(prefix):
            return value
    return "unmapped"


def dotted_module_for_path(path: str) -> str:
    """Return the importable dotted name for a repository-relative path."""
    parts = list(Path(path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _import_statements(tree: ast.AST) -> list[tuple[ast.Import | ast.ImportFrom, bool, bool]]:
    """Return every import with whether it is inside a function or TYPE_CHECKING.

    An explicit descent is required rather than ``ast.walk``: ``ast.walk``
    cannot tell a module-level import from one buried in a nested function,
    and the 258 function-body imports under ``scr/`` are precisely the
    hand-broken cycles this phase exists to count.
    """
    found: list[tuple[ast.Import | ast.ImportFrom, bool, bool]] = []

    def _is_type_checking(node: ast.AST) -> bool:
        if not isinstance(node, ast.If):
            return False
        test = node.test
        if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
            return True
        return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"

    def descend(node: ast.AST, in_function: bool, in_type_checking: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                found.append((child, in_function, in_type_checking))
            descend(
                child,
                in_function or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)),
                in_type_checking or _is_type_checking(child),
            )

    descend(tree, False, False)
    return found


def _resolve_first_party(candidate: str, known: frozenset[str]) -> str | None:
    """Trim a dotted name to the longest first-party module that exists."""
    name = candidate
    while name:
        if name in known:
            return name
        if "." not in name:
            return None
        name = name.rsplit(".", 1)[0]
    return None


def iter_import_edges(
    paths: Iterable[Path],
    *,
    root: Path,
    module_map: dict[str, str] | None = None,
) -> list[ImportEdge]:
    """Resolve every import in ``paths`` against the modules ``paths`` defines.

    ``root``/``module_map`` are parameters so the detector can be pointed at a
    synthetic tree in a test. Resolution is first-party-by-construction: a
    dotted target counts only when it names a module inside the walked set, so
    third-party and standard-library imports are ignored without an allowlist.
    """
    resolved = [(path, path.relative_to(root).as_posix()) for path in paths]
    by_dotted = {dotted_module_for_path(relative): relative for _, relative in resolved}
    known = frozenset(by_dotted)

    def slice_of(relative: str) -> str:
        return module_map[relative] if module_map is not None else module_for_path(relative)

    edges: list[ImportEdge] = []
    for path, relative in resolved:
        source_dotted = dotted_module_for_path(relative)
        source_module = slice_of(relative)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node, in_function, in_type_checking in _import_statements(tree):
            if isinstance(node, ast.Import):
                candidates = [alias.name for alias in node.names]
                level = 0
            else:
                level = node.level
                if level:
                    base = source_dotted.split(".")
                    # ``from . import x`` inside a package __init__ resolves
                    # against the package itself; inside a module it resolves
                    # against the containing package.
                    anchor = base if relative.endswith("__init__.py") else base[:-1]
                    trimmed = anchor[: len(anchor) - (level - 1)] if level > 1 else anchor
                    prefix = ".".join([*trimmed, node.module] if node.module else trimmed)
                else:
                    prefix = node.module or ""
                candidates = [prefix] + [f"{prefix}.{alias.name}" for alias in node.names if prefix]
            hits = {
                found
                for candidate in candidates
                if candidate and (found := _resolve_first_party(candidate, known)) is not None
            }
            # Keep only the most specific resolution per statement. ``from a
            # import b, c`` resolves to ``a``, ``a.b`` and ``a.c``; counting
            # ``a`` as well would charge the statement three violations for
            # two imported modules.
            hits = {
                hit for hit in hits
                if not any(other != hit and other.startswith(f"{hit}.") for other in hits)
            }
            for target_dotted in sorted(hits):
                if target_dotted == source_dotted:
                    continue
                edges.append(ImportEdge(
                    path=relative,
                    line=node.lineno,
                    source_dotted=source_dotted,
                    target_dotted=target_dotted,
                    source_module=source_module,
                    target_module=slice_of(by_dotted[target_dotted]),
                    in_function=in_function,
                    in_type_checking=in_type_checking,
                    relative_level=level,
                ))
    return sorted(
        edges,
        key=lambda edge: (edge.path, edge.line, edge.target_dotted),
    )


_EDGE_CACHE: dict[str, list[ImportEdge]] = {}


def collect_import_edges() -> list[ImportEdge]:
    """Resolve every first-party import across the inventoried source tree."""
    if "default" not in _EDGE_CACHE:
        _EDGE_CACHE["default"] = iter_import_edges(_source_paths(), root=PROJECT_ROOT)
    return _EDGE_CACHE["default"]


@dataclass(frozen=True)
class ExternalImport:
    """One import of a module *outside* the walked set (third-party or stdlib).

    ``iter_import_edges`` is first-party by construction and so cannot see a
    ``torch`` import at all (CLAUDE.md §3.4).  This is the complementary view
    over the very same statements, found by the very same descent
    (``_import_statements``), so an import buried in a function body or a
    nested class method is seen exactly as the boundary ratchet sees one.

    ``symbol`` is the imported name for ``from module import symbol`` and
    ``None`` for a bare ``import module``.  ``dynamic`` marks a
    ``importlib.import_module("x")`` / ``__import__("x")`` call whose first
    argument is a string literal -- the only dynamic form a static walker can
    resolve honestly.
    """

    path: str
    line: int
    package: str
    module: str
    symbol: str | None
    in_function: bool
    in_type_checking: bool
    dynamic: bool = False


_DYNAMIC_IMPORT_CALLEES = frozenset({"import_module", "__import__"})


def _dynamic_import_calls(tree: ast.AST) -> list[tuple[ast.Call, str, bool]]:
    """Return literal-string dynamic imports with whether each is in a function."""

    found: list[tuple[ast.Call, str, bool]] = []

    def descend(node: ast.AST, in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call) and child.args:
                func = child.func
                name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
                target = _literal_string(child.args[0])
                if name in _DYNAMIC_IMPORT_CALLEES and target:
                    found.append((child, target, in_function))
            descend(child, in_function or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)))

    descend(tree, False)
    return found


def iter_external_imports(paths: Iterable[Path], *, root: Path) -> list[ExternalImport]:
    """Every absolute import in ``paths`` whose target is not one of ``paths``.

    Relative imports are first-party by definition and are skipped.  A dotted
    target that resolves into the walked set is first-party and is left to
    ``iter_import_edges``; everything else is reported, one record per
    imported name, so ``from transformers import A, B`` yields two records a
    per-symbol allowlist can judge independently.
    """

    resolved = [(path, path.relative_to(root).as_posix()) for path in paths]
    known = frozenset(dotted_module_for_path(relative) for _, relative in resolved)
    found: list[ExternalImport] = []
    for path, relative in resolved:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node, in_function, in_type_checking in _import_statements(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _resolve_first_party(alias.name, known) is None:
                        found.append(ExternalImport(
                            path=relative, line=node.lineno, package=alias.name.split(".")[0],
                            module=alias.name, symbol=None,
                            in_function=in_function, in_type_checking=in_type_checking,
                        ))
            elif node.level == 0 and node.module and _resolve_first_party(node.module, known) is None:
                for alias in node.names:
                    found.append(ExternalImport(
                        path=relative, line=node.lineno, package=node.module.split(".")[0],
                        module=node.module, symbol=alias.name,
                        in_function=in_function, in_type_checking=in_type_checking,
                    ))
        for call, target, in_function in _dynamic_import_calls(tree):
            if _resolve_first_party(target, known) is None:
                found.append(ExternalImport(
                    path=relative, line=call.lineno, package=target.split(".")[0],
                    module=target, symbol=None,
                    in_function=in_function, in_type_checking=False, dynamic=True,
                ))
    return sorted(found, key=lambda item: (item.path, item.line, item.module, item.symbol or ""))


def _edge_rule(edge: ImportEdge, *, allowed: dict[str, frozenset[str]]) -> str | None:
    """Return the rule an edge breaks, or ``None`` when the edge is allowed."""
    if edge.source_module == "unmapped" or edge.target_module == "unmapped":
        return RULE_UNMAPPED_PATH
    permitted = allowed.get(edge.source_module, frozenset())
    if edge.target_module in permitted:
        # The GPU exemption is narrower than "all technical infrastructure":
        # only the two documented modules are permitted.
        if (
            edge.source_module == GPU_SERVICE_MODULE
            and edge.target_module == PLATFORM_MODULE
            and _gpu_target_path(edge) not in GPU_PLATFORM_EXEMPTION
        ):
            return RULE_GPU_SERVICE_BOUNDARY
        return None
    if edge.source_module == GPU_SERVICE_MODULE or edge.target_module == GPU_SERVICE_MODULE:
        return RULE_GPU_SERVICE_BOUNDARY
    if edge.source_module == PLATFORM_MODULE:
        return RULE_PLATFORM_PURITY
    if edge.target_module == LEGACY_MODULE or edge.source_module == LEGACY_MODULE:
        return RULE_LEGACY_QUARANTINE
    return RULE_MODULE_INDEPENDENCE


def _gpu_target_path(edge: ImportEdge) -> str:
    return f"{edge.target_dotted.replace('.', '/')}.py"


def _extra_rules(edge: ImportEdge) -> list[str]:
    """Rules that apply on top of the allowed-edges matrix."""
    broken: list[str] = []
    cross_module = edge.source_module != edge.target_module
    components = edge.target_dotted.split(".")
    if cross_module and any(part in PRIVATE_MODULE_COMPONENTS or part.startswith("_") for part in components[1:]):
        broken.append(RULE_PRIVATE_NAME_IMPORT)
    if edge.relative_level >= 2:
        broken.append(RULE_DEEP_RELATIVE_IMPORT)
    if edge.in_function:
        broken.append(RULE_IN_FUNCTION_IMPORT)
    return broken


def boundary_violations(
    edges: Iterable[ImportEdge] | None = None,
    *,
    allowed: dict[str, frozenset[str]] | None = None,
) -> list[dict[str, Any]]:
    """Return one record per (edge, broken rule), sorted and diffable."""
    matrix = ALLOWED_MODULE_EDGES if allowed is None else allowed
    records: list[dict[str, Any]] = []
    for edge in collect_import_edges() if edges is None else edges:
        rules = []
        primary = _edge_rule(edge, allowed=matrix)
        if primary is not None:
            rules.append(primary)
        rules.extend(_extra_rules(edge))
        for rule in rules:
            records.append({
                "rule": rule,
                "module_pair": f"{edge.source_module} -> {edge.target_module}",
                "source_module": edge.source_module,
                "target_module": edge.target_module,
                "location": f"{edge.path}:{edge.line}",
                "imports": edge.target_dotted,
                "in_function": edge.in_function,
            })
    return sorted(
        records,
        key=lambda item: (item["rule"], item["module_pair"], item["location"], item["imports"]),
    )


def violation_ledger(
    records: Iterable[dict[str, Any]] | None = None,
    *,
    cycles: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Group violations by rule and module pair, for a diffable ratchet file."""
    rows = boundary_violations() if records is None else list(records)
    by_rule: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        by_rule[row["rule"]][row["module_pair"]].append(
            f"{row['location']} imports {row['imports']}"
            + (" [in function body]" if row["in_function"] else "")
        )
    contracts = {
        rule: {
            "count": sum(len(items) for items in pairs.values()),
            "module_pairs": {pair: sorted(items) for pair, items in sorted(pairs.items())},
        }
        for rule, pairs in sorted(by_rule.items())
    }

    # Cycles become contracts so the per-contract ratchet covers them too. One
    # "violation" is one mutually circular pair, keyed by that pair.
    measured = package_cycles() if cycles is None else cycles
    for rule, key in (
        (RULE_MONOLITH_PACKAGE_CYCLE, "monolith"),
        (RULE_BUSINESS_SLICE_CYCLE, "business_slice_pairs"),
    ):
        contracts[rule] = {
            "count": len(measured[key]),
            "module_pairs": {
                f"{left} <-> {right}": [f"{left} and {right} import each other"]
                for left, right in sorted(tuple(pair) for pair in measured[key])
            },
        }

    for rule in BOUNDARY_RULES:
        contracts.setdefault(rule, {"count": 0, "module_pairs": {}})
    return {
        "format": 2,
        "policy": (
            "Packwerk deprecated-references ratchet. Exactly one rule is enforced: "
            "a contract's count may never increase. An existing violation does not "
            "fail; a new one does. Fixing happens in P4 and P6, never here."
        ),
        "enforced_rule": "per_contract_count_may_never_increase",
        "headline_measurement": (
            f"{len(measured['business_slice_pairs'])} of the {BUSINESS_SLICE_PAIR_COUNT} possible business-slice "
            f"pairs are mutually circular, against {len(measured['monolith'])} "
            "package-level cycles. "
            + (
                "The package count understates the problem: at slice granularity there "
                "is no acyclic core. "
                if len(measured["business_slice_pairs"]) > len(measured["monolith"])
                # True until 2026-10-06, when the raven pass broke the four cycles
                # through ``raven`` and the slice figure fell to the package figure.
                else "The slice figure no longer exceeds the package figure. "
            )
            + "Every later phase is judged against the business_slice_cycle contract, "
            "not the package one."
        ),
        "cycles": measured,
        "contracts": {rule: contracts[rule] for rule in sorted(contracts)},
        "total": sum(contracts[rule]["count"] for rule in contracts),
    }


def _mutual_pairs(edges: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    present = {(a, b) for a, b in edges if a != b}
    return sorted({tuple(sorted((a, b))) for a, b in present if (b, a) in present})  # type: ignore[misc]


def package_cycles(edges: Iterable[ImportEdge] | None = None) -> dict[str, Any]:
    """Measure cycles between physical top-level packages and target slices.

    Reported three ways on purpose. ``physical_all`` is every mutual pair
    between ``scr.<package>`` nodes. ``monolith`` removes the two pairs that
    are not monolith boundary defects -- the separately deployed
    ``scr/gpu_modal`` tree, and the pair whose BOTH ends are technical
    infrastructure -- and is the number the audit's "5 package-level cycles"
    refers to.
    """
    rows = collect_import_edges() if edges is None else list(edges)

    def top(dotted: str) -> str:
        parts = dotted.split(".")
        return ".".join(parts[:2]) if len(parts) > 1 else parts[0]

    physical = _mutual_pairs((top(edge.source_dotted), top(edge.target_dotted)) for edge in rows)
    gpu = "scr.gpu_modal"
    # Only a TOP-LEVEL ``scr/<name>.py`` technical-infrastructure module counts
    # as infrastructure for this filter. ``scr.DB``, ``scr.integrations`` and
    # ``scr.stores`` each contain one or two platform files, but the packages
    # themselves are not infrastructure and their cycles are real defects.
    infrastructure = {
        dotted_module_for_path(path)
        for path, value in MODULE_BY_PREFIX.items()
        if value == PLATFORM_MODULE and path.endswith(".py") and path.count("/") == 1
    }
    monolith = [
        pair for pair in physical
        if gpu not in pair and not set(pair) <= infrastructure
    ]
    slices = _mutual_pairs(
        (edge.source_module, edge.target_module)
        for edge in rows
        if edge.source_module in BUSINESS_MODULES and edge.target_module in BUSINESS_MODULES
    )
    return {
        "physical_all": [list(pair) for pair in physical],
        "physical_all_count": len(physical),
        "monolith": [list(pair) for pair in monolith],
        "monolith_count": len(monolith),
        "business_slice_pairs": [list(pair) for pair in slices],
        "business_slice_pair_count": len(slices),
    }


def import_measurements(edges: Iterable[ImportEdge] | None = None) -> dict[str, Any]:
    """Headline numbers this phase exists to establish."""
    rows = collect_import_edges() if edges is None else list(edges)
    in_function = [edge for edge in rows if edge.in_function]
    return {
        "first_party_import_edges": len(rows),
        "in_function_first_party_imports": len(in_function),
        "in_function_first_party_imports_scr_only": len(
            [edge for edge in in_function if edge.path.startswith("scr/")]
        ),
        "type_checking_only_imports": len([edge for edge in rows if edge.in_type_checking]),
        "modules": sorted(ALL_MODULES),
        "cycles": package_cycles(rows),
    }


def main() -> None:
    print(json.dumps(build_inventory(), ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
