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
    "scr/DB/config.py": "database_configuration",
    "scr/DB/__init__.py": "package_marker",
    "scr/DB/database.py": "database_session",
    "scr/DB/external_user.py": "external_erp_contract",
    "scr/DB/migration.py": "migration_ownership",
    "scr/DB/models/": "database_model",
    "scr/DB/schemas/": "database_validation",
    "scr/DB/crud/": "database_repository",
    "scr/DB/validation.py": "database_validation",
    "scr/DB/test.py": "database_test_support",
    "scr/gpu_modal/gateway/": "gateway_http",
    "scr/gpu_modal/medmo_8b_fp8_inference/": "model_serving",
    "scr/gpu_modal/shared/": "model_runtime_support",
    "scr/integrations/chat_": "canonical_chat_api",
    "scr/integrations/api_contracts.py": "api_contract",
    "scr/integrations/analytics_reporting.py": "analytics_api",
    "scr/integrations/model_telemetry.py": "model_telemetry",
    "scr/integrations/service_auth.py": "service_auth_adapter",
    "scr/integrations/local_": "local_chat",
    "scr/integrations/raven_": "raven_native_chat",
    "scr/integrations/frappe_native_reader.py": "raven_native_chat",
    "scr/integrations/streaming/": "stream_transport",
    "scr/observability.py": "observability",
    "scr/main.py": "application_lifecycle",
    "scr/controllers/": "legacy_controller",
    "scr/routes/schemes/": "legacy_api_contract",
    "scr/routes/": "legacy_api_route",
    "scr/gpu_modal/config.py": "model_runtime_config",
    "scr/gpu_modal/__init__.py": "model_runtime_support",
    "scr/helper/__init__.py": "environment_settings",
    "scr/integrations/__init__.py": "package_marker",
    "scr/shared/__init__.py": "package_marker",
    "scr/gpu_modal/GPU.py": "model_runtime_support",
    "scr/stores/Orchestration/memory_store.py": "chat_memory_runtime",
    "scr/stores/Orchestration/graph.py": "excluded_rag_runtime",
    "scr/stores/Orchestration/graph_state.py": "excluded_rag_runtime",
    "scr/stores/Orchestration/retriever.py": "excluded_rag_runtime",
    "scr/stores/Orchestration/retrieval_telemetry.py": "excluded_rag_runtime",
    "scr/stores/access/": "access_context",
    # ``token_count`` is also used by the active chat-memory prompt builder.
    # The rest of this package is document ingestion/chunking and is excluded.
    "scr/stores/documents/token_count.py": "shared_token_budget",
    "scr/stores/documents/": "document_processing",
    "scr/stores/llm/": "model_runtime_support",
    "scr/shared/service_auth.py": "service_auth_core",
    "scr/shared/build/lib/raven_service_auth/": "generated_distribution",
    "infrastructure/frappe_raven_chat_bridge/": "raven_bridge",
    "tools/": "operational_tooling",
}
# These are path-level runtime exclusions. Shared files remain inventoried;
# a future test can mark an individual shared symbol as excluded in policy.
RAG_ONLY_PATH_PARTS = (
    "scr/routes/nlp.py",
    "scr/controllers/nlpcontroller.py",
    "scr/controllers/datacontroller.py",
    "scr/controllers/processcontroller.py",
    "scr/controllers/projectcontroller.py",
    "scr/routes/data.py",
    "scr/routes/process.py",
    "scr/routes/project.py",
    "scr/routes/schemes/data.py",
    "scr/routes/schemes/process.py",
    "scr/routes/schemes/project.py",
    "scr/routes/schemes/nlp.py",
    "scr/stores/vectordb/",
    "scr/stores/embeddings/",
    "scr/stores/rerankers/",
    "scr/stores/llm/rag_telemetry.py",
    "scr/gpu_modal/bge_m3_embedding_inference/",
    "scr/gpu_modal/bge_reranker_v2_m3_inference/",
    "scr/stores/Orchestration/graph.py",
    "scr/stores/Orchestration/graph_state.py",
    "scr/stores/Orchestration/retriever.py",
    "scr/stores/Orchestration/retrieval_telemetry.py",
    "scr/stores/documents/__init__.py",
    "scr/stores/documents/chunker.py",
    "scr/stores/documents/ingestion_graph.py",
    "scr/stores/documents/loader_router.py",
    "scr/stores/documents/safe_web.py",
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
# Shared route and access modules contain a few RAG-only symbols even though
# their paths are not safely excludable wholesale. Keep the native/shared
# symbols visible, but do not turn RAG endpoints into pending non-RAG work.
RAG_ONLY_SYMBOL_PREFIXES = (
    "scr/routes/__init__.py:register_rag_routes",
    "scr/routes/dependencies.py:",
    "scr/routes/uploads.py:",
    "scr/routes/schemes/common.py:",
    "scr/stores/access/request_context.py:",
)
# These symbols require the dropped ``chats``/``messages`` projection tables.
# They stay visible in the inventory as retirement candidates, but current
# native-head tests must not recreate the retired schema merely to exercise
# them. ``DevSessionOwner`` itself is excluded from this list because it is a
# still-active digest validation boundary used by access/reporting code.
RETIRED_NATIVE_HEAD_SYMBOL_PREFIXES = (
    "scr/DB/models/chat.py:",
    "scr/DB/models/messages.py:",
    "scr/DB/crud/chat.py:",
    "scr/DB/crud/messages.py:",
    "scr/DB/crud/chat_resources.py:",
    "scr/DB/crud/memory.py:ChatMemoryRepository.get_context",
    "scr/DB/crud/memory.py:ChatMemoryRepository.list_active_facts",
    "scr/DB/crud/memory.py:ChatMemoryRepository.summary_work",
    "scr/DB/crud/memory.py:ChatMemoryRepository.compare_and_set_summary",
    "scr/DB/crud/memory.py:ChatMemoryRepository.add_approved_fact",
    "scr/DB/crud/memory.py:ChatMemoryRepository.source_user_message_content",
    "scr/DB/crud/memory.py:ChatMemoryRepository.add_approved_fact_from_source",
    "scr/DB/crud/memory.py:ChatMemoryRepository.set_fact_expiry",
    "scr/DB/crud/memory.py:ChatMemoryRepository.delete_fact",
    "scr/DB/crud/memory.py:ChatMemoryRepository.touch_facts_used_in_prompt",
    "scr/DB/crud/memory.py:ChatMemoryRepository.touch_facts",
    "scr/DB/crud/memory.py:ChatMemoryRepository._owned_chat",
    "scr/DB/crud/dev_session.py:_DevSessionChatSession",
    "scr/DB/crud/dev_session.py:DevSessionChatRepository",
    "scr/DB/crud/dev_session.py:DevSessionChatMetadataRepository",
    "scr/integrations/raven_persistence.py:SQLAlchemyRavenChatCrud",
    "scr/integrations/raven_persistence.py:RavenPersistenceAdapter",
    "tools/live_local_chat_flow.py:",
)
# Explicitly mapped authored tests. Everything else remains planned or
# structurally inapplicable; this is not a coverage approximation.
AUTHORED_BEHAVIOR_TESTS = {
    "scr/DB/config.py:DatabaseSettings.from_environment": "test/scr/DB/test_config.py::test_from_environment_reads_only_database_keys",
    "scr/DB/database.py:create_database_engine": "test/scr/DB/test_database.py::test_engine_factory_builds_a_hidden_parameter_mariadb_engine_without_connecting",
    "scr/DB/database.py:create_session_factory": "test/scr/DB/test_database.py::test_session_factory_uses_read_committed_without_opening_a_connection",
    "scr/DB/database.py:get_db": "test/scr/DB/test_database.py::test_session_factory_is_lazy_and_get_db_closes_the_callers_session",
    "scr/DB/test.py:main": "test/scr/DB/test_test.py::test_diagnostic_checks_only_select_one_then_disposes",
    "scr/DB/migration.py:owned_table_name": "test/scr/DB/test_migration.py::test_owned_table_name_rejects_erp_tables",
    "scr/DB/external_user.py:ensure_standard_user_name_contract": "test/scr/DB/test_external_user.py::test_standard_external_user_contract_accepts_only_frappe_name_shape",
    "scr/DB/external_user.py:validate_external_user_name": "test/scr/DB/test_external_user.py::test_validate_external_user_name_reads_schema_metadata_only",
    "scr/DB/validation.py:validate_text_content": "test/scr/DB/test_validation.py::test_text_validation_is_utf8_byte_bounded",
    "scr/DB/validation.py:validate_dev_session_digest": "test/scr/DB/test_validation.py::test_dev_session_digest_is_normalized_but_never_accepts_a_raw_token",
    "scr/DB/validation.py:validate_non_negative_int": "test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices",
    "scr/DB/validation.py:validate_chat_title": "test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices",
    "scr/DB/validation.py:validate_memory_fact_kind": "test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices",
    "scr/DB/validation.py:validate_job_source_identifier": "test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices",
    "scr/DB/validation.py:validate_analytics_choice": "test/scr/DB/test_validation.py::test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices",
    "scr/DB/schemas/analytics.py:ModelRunStart": "test/scr/DB/schemas/test_analytics.py::test_model_run_start_requires_one_complete_identity_and_coherent_snapshot",
    "scr/DB/schemas/analytics.py:ModelRunFinish": "test/scr/DB/schemas/test_analytics.py::test_model_run_finish_never_invents_usage_and_rejects_impossible_usage_source",
    "scr/DB/schemas/analytics.py:AnalyticsWindow": "test/scr/DB/schemas/test_analytics.py::test_analytics_window_normalizes_utc_and_rejects_reversed_or_unbounded_windows",
    "scr/DB/schemas/chat.py:ChatCreate": "test/scr/DB/schemas/test_chat.py::test_chat_create_requires_a_real_uuid_and_forbids_browser_extra_fields",
    "scr/DB/schemas/chat.py:ChatRead": "test/scr/DB/schemas/test_chat.py::test_chat_read_normalizes_timestamps_and_requires_the_full_persisted_snapshot",
    "scr/DB/schemas/messages.py:MessageCreate": "test/scr/DB/schemas/test_messages.py::test_message_create_preserves_unknown_usage_as_null_and_rejects_invalid_role_or_counts",
    "scr/DB/crud/raven_provenance.py:canonical_raven_provenance_key": "test/scr/DB/crud/test_raven_provenance.py::test_provenance_key_is_order_sensitive_and_rejects_empty_identity",
    "scr/DB/crud/jobs.py:RagChatJobRepository.accept_native_answer_in_transaction": "test/scr/DB/crud/test_jobs.py::test_native_acceptance_replay_is_idempotent_but_same_job_id_cannot_change_source",
    "scr/DB/crud/jobs.py:RagChatJobRepository.claim_next_generation": (
        "test/scr/DB/crud/test_jobs.py::test_native_generation_and_delivery_fences_preserve_one_durable_answer",
        "test/scr/DB/crud/test_jobs.py::test_native_channel_waits_for_confirmed_receipt_but_not_other_channels_or_terminal_failure",
        "test/scr/DB/crud/test_jobs.py::test_native_stale_delivery_terminal_releases_a_newer_revision_of_the_same_source",
    ),
    "scr/DB/crud/jobs.py:RagChatJobRepository.mark_generation_started": "test/scr/DB/crud/test_jobs.py::test_native_generation_and_delivery_fences_preserve_one_durable_answer",
    "scr/DB/crud/jobs.py:RagChatJobRepository.persist_native_answer_if_fenced": "test/scr/DB/crud/test_jobs.py::test_native_generation_and_delivery_fences_preserve_one_durable_answer",
    "scr/DB/crud/jobs.py:RagChatJobRepository.claim_next_delivery": "test/scr/DB/crud/test_jobs.py::test_native_generation_and_delivery_fences_preserve_one_durable_answer",
    "scr/DB/crud/jobs.py:RagChatJobRepository.record_native_delivery_receipt": "test/scr/DB/crud/test_jobs.py::test_native_generation_and_delivery_fences_preserve_one_durable_answer",
    "scr/DB/crud/jobs.py:RagChatJobRepository.record_native_delivery_receipt_and_enqueue_followups": "test/scr/DB/crud/test_jobs.py::test_native_receipt_enqueues_one_title_and_coalesces_summary_for_the_matching_revision",
    "scr/DB/crud/jobs.py:RagChatJobRepository.accept_or_coalesce_native_summary": "test/scr/DB/crud/test_jobs.py::test_native_receipt_enqueues_one_title_and_coalesces_summary_for_the_matching_revision",
    "scr/DB/crud/jobs.py:RagChatJobRepository.mark_ambiguous_failure": "test/scr/DB/crud/test_jobs.py::test_native_uncertain_and_pre_dispatch_transitions_are_fenced_and_owner_scoped",
    "scr/DB/crud/jobs.py:RagChatJobRepository.cancel_uncertain_answer": "test/scr/DB/crud/test_jobs.py::test_native_uncertain_and_pre_dispatch_transitions_are_fenced_and_owner_scoped",
    "scr/DB/crud/jobs.py:RagChatJobRepository.reschedule_pre_dispatch": "test/scr/DB/crud/test_jobs.py::test_native_uncertain_and_pre_dispatch_transitions_are_fenced_and_owner_scoped",
    "scr/DB/crud/jobs.py:RagChatJobRepository.reschedule_known_rejection": "test/scr/DB/crud/test_jobs.py::test_native_uncertain_and_pre_dispatch_transitions_are_fenced_and_owner_scoped",
    "scr/DB/crud/jobs.py:RagChatJobRepository.fail_pre_dispatch_if_budget_exhausted": "test/scr/DB/crud/test_jobs.py::test_native_pre_dispatch_retry_budget_is_fenced_and_does_not_use_delivery_attempts",
    "scr/DB/crud/jobs.py:PreDispatchRescheduleResult": "test/scr/DB/crud/test_jobs.py::test_native_pre_dispatch_retry_budget_is_fenced_and_does_not_use_delivery_attempts",
    "scr/DB/crud/analytics.py:AnalyticsRepository.start_model_run": "test/scr/DB/crud/test_analytics.py::test_native_model_run_start_and_finish_commit_all_supplied_provider_metadata",
    "scr/DB/crud/analytics.py:AnalyticsRepository.finish_model_run": "test/scr/DB/crud/test_analytics.py::test_native_model_run_start_and_finish_commit_all_supplied_provider_metadata",
    "scr/DB/crud/memory.py:ChatMemoryRepository.ensure_native_conversation_state": "test/scr/DB/crud/test_memory.py::test_ensure_native_state_commits_default_title_without_approval",
    "scr/DB/crud/memory.py:ChatMemoryRepository.add_native_approved_fact": "test/scr/DB/crud/test_memory.py::test_native_approved_fact_replays_exactly_and_cross_owner_expiry_is_denied",
    "scr/DB/crud/memory.py:ChatMemoryRepository.set_native_fact_expiry": "test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced",
    "scr/DB/crud/memory.py:ChatMemoryRepository.delete_native_fact": "test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced",
    "scr/DB/crud/memory.py:ChatMemoryRepository.touch_native_facts_used_in_prompt": "test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced",
    "scr/DB/crud/memory.py:ChatMemoryRepository.load_native_conversation_memory": "test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced",
    "scr/DB/crud/memory.py:ChatMemoryRepository.set_native_title_if_not_manual": "test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced",
    "scr/DB/crud/memory.py:ChatMemoryRepository.compare_and_set_native_summary": "test/scr/DB/crud/test_memory.py::test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced",
    "scr/DB/crud/memory.py:ChatMemoryRepository.invalidate_native_summary_if_fenced": "test/scr/DB/crud/test_memory.py::test_native_summary_invalidation_is_owner_channel_watermark_cas_and_preserves_other_state",
    "scr/DB/crud/memory.py:ChatMemoryRepository.ensure_native_conversation_state_locked": "test/scr/DB/crud/test_memory.py::test_native_state_lock_promotes_only_neutral_state_and_rejects_conflicting_upsert",
    "scr/DB/crud/memory.py:ChatMemoryRepository.upsert_native_conversation_state": "test/scr/DB/crud/test_memory.py::test_native_state_lock_promotes_only_neutral_state_and_rejects_conflicting_upsert",
    "scr/DB/crud/memory.py:ChatMemoryRepository.list_active_native_facts": "test/scr/DB/crud/test_memory.py::test_native_fact_cap_and_expiry_validation_preserve_existing_facts",
    "scr/DB/crud/dev_session.py:DevSessionOwner.__post_init__": "test/scr/DB/crud/test_dev_session.py::test_dev_session_owner_normalizes_only_a_sha256_digest",
    "scr/DB/crud/native_analytics.py:NativeAnalyticsRepository.record_event": "test/scr/DB/crud/test_native_analytics.py::test_native_event_replay_is_deduplicated_without_creating_a_second_row",
    "scr/DB/crud/native_analytics.py:NativeAnalyticsRepository.set_feedback": "test/scr/DB/crud/test_native_analytics.py::test_native_feedback_writer_commits_only_a_verified_delivered_assistant_reply",
    "scr/DB/crud/native_analytics.py:NativeAnalyticsRepository.create_training_draft": "test/scr/DB/crud/test_native_analytics.py::test_native_training_writer_and_review_commit_verified_pair_without_projection_ids",
    "scr/DB/crud/analytics.py:AnalyticsRepository.review_training_example": "test/scr/DB/crud/test_native_analytics.py::test_native_training_writer_and_review_commit_verified_pair_without_projection_ids",
    "scr/DB/crud/analytics.py:AnalyticsRepository.edit_training_draft": "test/scr/DB/crud/test_native_analytics.py::test_native_training_writer_and_review_commit_verified_pair_without_projection_ids",
    "scr/DB/schemas/native_analytics.py:NativeTrainingDraftCreate": "test/scr/DB/schemas/test_native_analytics.py::test_native_training_draft_requires_a_uuid_run_identifier_and_nonempty_dataset_version",
    "scr/stores/Orchestration/memory_store.py:SQLChatMemoryOrchestrator.assemble_with_metadata": "test/scr/stores/Orchestration/test_memory_store.py::test_native_memory_load_owner_expiry_order_and_prompt_assembly",
    "scr/stores/Orchestration/memory_store.py:preference_namespace": "test/scr/stores/Orchestration/test_memory_store.py::test_native_memory_load_owner_expiry_order_and_prompt_assembly",
    "scr/stores/llm/providors/medmo_8b_fp8.py:_detect_input_type": "test/scr/stores/llm/providors/test_medmo_8b_fp8.py::test_detect_input_type_and_message_shaping_keep_text_and_image_contracts",
    "scr/stores/llm/providors/medmo_8b_fp8.py:MedMo8BFP8.load": "test/scr/stores/llm/providors/test_medmo_8b_fp8.py::test_load_validates_artifacts_before_constructing_and_evaluating_model",
    "scr/stores/llm/providors/medmo_8b_fp8.py:MedMo8BFP8.predict": (
        "test/scr/stores/llm/providors/test_medmo_8b_fp8.py::test_predict_shapes_generation_trims_prompt_and_removes_temporary_image",
        "test/scr/stores/llm/providors/test_medmo_8b_fp8.py::test_predict_rejects_invalid_budget_before_any_input_or_model_work",
    ),
    "tools/verify_medmo_stream.py:_settings": (
        "test/tools/test_verify_medmo_stream.py::test_settings_requires_explicit_gateway_credentials",
        "test/tools/test_verify_medmo_stream.py::test_settings_uses_only_probe_values_and_bounded_client_configuration",
    ),
    "tools/verify_medmo_stream.py:_probe": "test/tools/test_verify_medmo_stream.py::test_probe_collects_only_graph_deltas_and_closes_the_fake_client",
    "tools/verify_medmo_stream.py:main": (
        "test/tools/test_verify_medmo_stream.py::test_main_requires_live_acknowledgement_and_bounds_arguments",
        "test/tools/test_verify_medmo_stream.py::test_main_reports_only_error_classification_when_probe_fails",
    ),
    "scr/integrations/raven_job_contract.py:deterministic_job_id": "test/scr/integrations/test_raven_job_contract.py::test_revision_zero_preserves_legacy_identity_and_positive_revision_is_distinct",
    "scr/integrations/model_telemetry.py:SQLAlchemyModelRunRecorder.start": "test/scr/integrations/test_model_telemetry.py::test_recorder_start_finish_and_native_answer_bind_commit_in_separate_transactions",
    "scr/integrations/model_telemetry.py:SQLAlchemyModelRunRecorder.finish": "test/scr/integrations/test_model_telemetry.py::test_recorder_start_finish_and_native_answer_bind_commit_in_separate_transactions",
    "scr/integrations/model_telemetry.py:SQLAlchemyModelRunRecorder.bind_native_answer": "test/scr/integrations/test_model_telemetry.py::test_recorder_start_finish_and_native_answer_bind_commit_in_separate_transactions",
    "scr/integrations/model_telemetry.py:SQLAlchemyModelRunRecorder.reconcile_native_answer": "test/scr/integrations/test_model_telemetry.py::test_confirmed_native_receipt_reconciles_the_succeeded_run_without_a_second_model_call",
    "scr/integrations/model_telemetry.py:SQLAlchemyModelRunRecorder.reconcile_raven_answer_binds": "test/scr/integrations/test_model_telemetry.py::test_reconcile_scan_skips_bound_native_run_and_repairs_following_delivered_rows",
    "scr/integrations/raven_job_service.py:RavenJobDispatcher.run_forever": "test/scr/integrations/test_raven_job_service.py::test_native_receipt_reconcile_loop_runs_at_startup_retries_and_stops",
    "scr/integrations/raven_job_service.py:RavenJobDispatcher._reconcile_native_receipt_binds_once": "test/scr/integrations/test_raven_job_service.py::test_native_receipt_reconcile_loop_runs_at_startup_retries_and_stops",
    "scr/integrations/raven_persistence.py:_native_persistence_enabled": "test/scr/integrations/test_raven_persistence.py::test_native_persistence_switch_accepts_only_explicit_truthy_values",
    "scr/integrations/raven_persistence.py:RavenPersistenceSettings": "test/scr/integrations/test_raven_persistence.py::test_raven_persistence_settings_rejects_untrusted_site_or_namespace",
    "scr/integrations/raven_persistence.py:SQLAlchemyRavenChatCrud.verify_schema": (
        "test/scr/integrations/test_raven_persistence.py::test_native_readiness_uses_one_mariadb_metadata_query_and_current_head",
        "test/scr/integrations/test_raven_persistence.py::test_native_readiness_fails_closed_for_missing_owned_column_or_stale_head",
    ),
    "scr/controllers/basecontroller.py:DomainError": "test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code",
    "scr/controllers/basecontroller.py:BadRequest": "test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code",
    "scr/controllers/basecontroller.py:Forbidden": "test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code",
    "scr/controllers/basecontroller.py:NotFound": "test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code",
    "scr/controllers/basecontroller.py:Conflict": "test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code",
    "scr/controllers/basecontroller.py:DependencyUnavailable": "test/scr/controllers/test_basecontroller.py::test_domain_errors_expose_only_safe_status_and_default_code",
    "scr/controllers/basecontroller.py:BaseController.require_admin": "test/scr/controllers/test_basecontroller.py::test_controller_guards_reject_non_admin_and_blank_values_without_http_parsing",
    "scr/controllers/basecontroller.py:BaseController.require_nonempty": "test/scr/controllers/test_basecontroller.py::test_controller_guards_reject_non_admin_and_blank_values_without_http_parsing",
    "scr/stores/access/backend_client.py:StudentAccessContext": "test/scr/stores/access/test_backend_client.py::test_student_access_context_admin_boundary_is_exact_and_identity_is_immutable",
    "infrastructure/frappe_raven_chat_bridge/setup.py": "test/infrastructure/frappe_raven_chat_bridge/test_setup.py::test_bridge_package_metadata_declares_only_runtime_dependencies",
    "scr/integrations/raven_native_source.py:RavenNativeSourceAdapter": "test/scr/integrations/test_raven_native_source.py",
    "scr/integrations/raven_native_history.py:NativeRavenReadFacade": "test/scr/integrations/test_raven_native_history.py",
    "scr/integrations/chat_resources.py:NativeChatResourceService": "test/scr/integrations/test_chat_resources.py",
    "scr/integrations/chat_api.py:install_chat_api_routes": "test/scr/integrations/test_chat_api.py",
    "scr/integrations/chat_memory_api.py:approve_fact": "test/scr/integrations/test_chat_memory_api.py::test_signed_native_memory_routes_commit_list_expire_and_delete_against_disposable_mariadb",
    "scr/integrations/chat_memory_api.py:set_fact_expiry": "test/scr/integrations/test_chat_memory_api.py::test_signed_native_memory_routes_commit_list_expire_and_delete_against_disposable_mariadb",
    "scr/integrations/chat_memory_api.py:delete_fact": "test/scr/integrations/test_chat_memory_api.py::test_signed_native_memory_routes_commit_list_expire_and_delete_against_disposable_mariadb",
    "scr/integrations/chat_metadata_api.py:record_chat_event": "test/scr/integrations/test_chat_metadata_api.py::test_signed_native_metadata_routes_commit_deduplicate_feedback_clear_and_owner_deny",
    "scr/integrations/chat_metadata_api.py:set_chat_message_feedback": "test/scr/integrations/test_chat_metadata_api.py::test_signed_native_metadata_routes_commit_deduplicate_feedback_clear_and_owner_deny",
    "scr/integrations/service_auth.py:require_service_request": "test/scr/integrations/test_service_auth.py",
    "scr/shared/service_auth.py:verify_http_request": "test/scr/shared/test_service_auth.py",
    "scr/main.py:RequestObservabilityMiddleware": "test/scr/test_main.py::test_request_observability_uses_safe_route_labels_and_a_validated_trace_id",
    "scr/main.py:_close_lifespan_resources": "test/scr/test_main.py::test_lifespan_cleanup_attempts_every_resource_after_one_close_failure",
    "scr/integrations/local_chat_orchestration.py:LocalChatOrchestrator": "test/scr/integrations/test_local_chat_orchestration.py",
    "scr/integrations/local_analytics_service.py:local_analytics_summary": "test/scr/integrations/test_local_analytics_service.py",
    "scr/integrations/local_analytics_service.py:install_local_analytics_routes": "test/scr/integrations/test_local_analytics_service.py",
    "scr/integrations/analytics_reporting.py:AnalyticsReportService.summary": "test/scr/integrations/test_analytics_reporting.py::test_summary_scopes_native_owner_across_sites_and_keeps_unknown_usage_null_without_content",
    "scr/stores/documents/token_count.py:count_tokens": "test/scr/stores/documents/test_token_count.py::test_count_tokens_uses_the_deterministic_unicode_regex_contract",
    "scr/integrations/streaming/websocket_api.py:raven_stream": "test/scr/integrations/streaming/test_websocket_api.py",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:deliver_job_result": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/overrides.py:BridgeRavenMessage.handle_ai_message": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_overrides.py",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/native_reader.py": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_native_reader.py",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/stream_relay.py:RavenStreamRelay": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_stream_relay.py",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/stream_adapter.py:NativeBinding": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_stream_adapter.py",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/service_auth.py:signed_headers": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_service_auth.py",
    "tools/verify_chat_schema_postflight.py:_matches_owner_trigger": "test/tools/test_verify_chat_schema_postflight.py::test_owner_trigger_matcher_requires_every_ownership_guard",
    "tools/verify_chat_schema_postflight.py:main": (
        "test/tools/test_verify_chat_schema_postflight.py::test_current_legacy_postflight_rejects_the_native_head_and_disposes_engine",
        "test/tools/test_verify_chat_schema_postflight.py::test_postflight_fails_closed_for_stale_revision_and_missing_owned_column",
        "test/tools/test_verify_chat_schema_postflight.py::test_postflight_fails_closed_when_a_provenance_trigger_differs",
    ),
}
# Audited DB mappings added only where the named test makes an explicit
# behavior assertion through the public constructor, validator, or repository
# flow.  Private helpers remain pending unless their behavior is independently
# asserted rather than merely traversed as implementation detail.
AUTHORED_BEHAVIOR_TESTS.update({
    "scr/DB/config.py:DatabaseConfigurationError": "test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values",
    "scr/DB/config.py:DatabaseSettings": (
        "test/scr/DB/test_config.py::test_connection_modes_enforce_loopback_boundary",
        "test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values",
    ),
    "scr/DB/config.py:DatabaseSettings.__post_init__": "test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values",
    "scr/DB/config.py:DatabaseSettings.validate": "test/scr/DB/test_config.py::test_connection_modes_enforce_loopback_boundary",
    "scr/DB/config.py:_database_values_from_file": "test/scr/DB/test_config.py::test_from_environment_reads_only_database_keys",
    "scr/DB/config.py:_normalized_connection_mode": "test/scr/DB/test_config.py::test_environment_process_values_override_file_and_reject_invalid_pool_or_mode",
    "scr/DB/config.py:_validate_connection_mode": "test/scr/DB/test_config.py::test_connection_modes_enforce_loopback_boundary",
    "scr/DB/config.py:_is_loopback_host": "test/scr/DB/test_config.py::test_connection_modes_enforce_loopback_boundary",
    "scr/DB/config.py:_environment_int": "test/scr/DB/test_config.py::test_environment_process_values_override_file_and_reject_invalid_pool_or_mode",
    "scr/DB/config.py:_positive_int": "test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values",
    "scr/DB/config.py:_non_negative_int": "test/scr/DB/test_config.py::test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values",
    "scr/DB/external_user.py:ExternalUserNameContract": "test/scr/DB/test_external_user.py::test_standard_external_user_contract_accepts_only_frappe_name_shape",
    "scr/DB/validation.py:validate_memory_fact_content": "test/scr/DB/test_validation.py::test_memory_and_analytics_detail_limits_are_independent",
    "scr/DB/validation.py:validate_analytics_detail": "test/scr/DB/test_validation.py::test_memory_and_analytics_detail_limits_are_independent",
    "scr/DB/schemas/native_analytics.py:NativeChatEventCreate": "test/scr/DB/schemas/test_native_analytics.py::test_native_event_accepts_only_bounded_ui_event_kinds",
    "scr/DB/schemas/native_analytics.py:NativeMessageFeedbackUpsert": "test/scr/DB/schemas/test_native_analytics.py::test_native_feedback_rejects_an_unbounded_reason_code",
    "scr/DB/schemas/raven_provenance.py:RavenConversationRef": "test/scr/DB/schemas/test_raven_provenance.py::test_native_reference_rejects_whitespace_and_control_identifier_forms",
    "scr/DB/schemas/raven_provenance.py:RavenMessageRef": "test/scr/DB/schemas/test_raven_provenance.py::test_native_reference_rejects_whitespace_and_control_identifier_forms",
    "scr/DB/crud/jobs.py:RagChatJobRepository.job_key_for": "test/scr/DB/crud/test_jobs.py::test_native_thread_title_intent_keeps_actual_first_source_and_revision",
    "scr/DB/crud/jobs.py:RagChatJobRepository.accept_native_thread_title_intent": "test/scr/DB/crud/test_jobs.py::test_native_thread_title_intent_keeps_actual_first_source_and_revision",
    "scr/DB/crud/jobs.py:RagChatJobRepository.fail_pre_dispatch": "test/scr/DB/crud/test_jobs.py::test_native_channel_waits_for_confirmed_receipt_but_not_other_channels_or_terminal_failure",
    "scr/DB/crud/jobs.py:RagChatJobRepository.fail_delivery_terminal": "test/scr/DB/crud/test_jobs.py::test_native_stale_delivery_terminal_releases_a_newer_revision_of_the_same_source",
    "scr/DB/crud/analytics.py:AnalyticsRepository.aggregate_summary": "test/scr/DB/crud/test_analytics.py::test_native_head_aggregate_summary_does_not_query_retired_projection_tables",
    "scr/DB/crud/analytics.py:AnalyticsRepository.aggregate_owned_chat_metrics": "test/scr/DB/crud/test_analytics.py::test_native_per_conversation_aggregate_uses_site_and_channel_not_retired_chat_uuid",
})


AUTHORED_BEHAVIOR_TESTS.update({
    "scr/observability.py:log_metric": (
        "test/scr/test_observability.py::test_log_metric_keeps_only_allowlisted_scalar_metadata",
        "test/scr/test_observability.py::test_log_metric_redacts_untrusted_newlines_and_nested_exception",
        "test/scr/test_observability.py::test_log_metric_returns_false_when_handler_raises",
        "test/scr/test_observability.py::test_unattributed_sql_polling_is_debug_but_active_or_failed_sql_remains_visible",
    ),
    "scr/observability.py:SafeStageTimer.begin": "test/scr/test_observability.py::test_safe_stage_timer_emits_utc_begin_and_monotonic_terminal",
    "scr/observability.py:SafeStageTimer.end": (
        "test/scr/test_observability.py::test_safe_stage_timer_emits_utc_begin_and_monotonic_terminal",
        "test/scr/test_observability.py::test_stage_timer_context_manager_emits_success_terminal",
        "test/scr/test_observability.py::test_stage_timer_context_manager_emits_cancelled_terminal",
    ),
    "scr/observability.py:SafeStageTimer.__exit__": (
        "test/scr/test_observability.py::test_stage_timer_context_manager_emits_success_terminal",
        "test/scr/test_observability.py::test_stage_timer_context_manager_emits_cancelled_terminal",
        "test/scr/test_observability.py::test_stage_timer_context_manager_records_failure_class_without_suppressing",
    ),
    "scr/gpu_modal/gateway/app.py:_timed_upstream_stream": (
        "test/scr/gpu_modal/gateway/test_app.py::test_timed_stream_logs_first_byte_and_clean_terminal_totals",
        "test/scr/gpu_modal/gateway/test_app.py::test_timed_stream_logs_error_terminal_without_stream_content_or_error_text",
        "test/scr/gpu_modal/gateway/test_app.py::test_timed_stream_logs_client_cancellation_and_releases_admission",
    ),
})

# Monitoring mappings name only concrete assertion-backed behavior. They do
# not claim exporter deployment, external collector delivery, or SQL tracing.
AUTHORED_BEHAVIOR_TESTS.update({
    "scr/observability.py:bind_correlation_context": "test/scr/test_observability.py::test_context_isolated_across_parallel_tasks_and_to_thread",
    "scr/observability.py:reset_correlation_context": "test/scr/test_observability.py::test_context_isolated_across_parallel_tasks_and_to_thread",
    "scr/observability.py:current_correlation_context": "test/scr/test_observability.py::test_context_isolated_across_parallel_tasks_and_to_thread",
    "scr/observability.py:correlation_context": "test/scr/test_observability.py::test_context_isolated_across_parallel_tasks_and_to_thread",
    "scr/observability.py:ObservabilitySpan.mark_error": "test/scr/test_observability.py::test_otel_parent_is_reconstructed_without_recording_exception_text",
    "scr/observability.py:ObservabilitySpan.end": "test/scr/test_observability.py::test_optional_otel_batch_exporter_receives_real_finished_span",
    "scr/observability.py:start_observability_span": (
        "test/scr/test_observability.py::test_otel_parent_is_reconstructed_without_recording_exception_text",
        "test/scr/test_observability.py::test_batch_exporter_attaches_to_existing_provider_after_a_span_exists",
    ),
    "scr/observability.py:outbound_trace_headers": "test/scr/integrations/test_raven_chat_service.py::test_signed_gateway_request_adds_active_traceparent_only_after_service_headers",
    "scr/observability.py:_JsonMetricFormatter.format": (
        "test/scr/test_observability.py::test_json_formatter_resanitizes_a_forged_metric_sentinel",
        "test/scr/test_observability.py::test_json_formatter_preserves_only_safe_deferred_sql_fields",
    ),
    "scr/observability.py:configure_observability_identity": "test/scr/test_observability.py::test_safe_namespace_logging_is_idempotent_without_root_configuration",
    "scr/observability.py:configure_optional_otel_batch_exporter": "test/scr/test_observability.py::test_batch_exporter_attaches_to_existing_provider_after_a_span_exists",
    "scr/observability.py:SafeStageTimer.fail": "test/scr/test_observability.py::test_stage_timer_context_manager_records_failure_class_without_suppressing",
    "scr/integrations/raven_chat_service.py:MedMoHttpChatClient._gateway_request": (
        "test/scr/integrations/test_raven_chat_service.py::test_signed_gateway_request_uses_one_exact_utf8_json_body",
        "test/scr/integrations/test_raven_chat_service.py::test_signed_gateway_request_adds_active_traceparent_only_after_service_headers",
    ),
    "scr/main.py:_safe_request_id": "test/scr/test_main.py::test_request_observability_uses_safe_route_labels_and_a_validated_trace_id",
    "scr/main.py:RequestObservabilityMiddleware": (
        "test/scr/test_main.py::test_request_observability_uses_safe_route_labels_and_a_validated_trace_id",
        "test/scr/test_main.py::test_pure_asgi_middleware_finishes_streaming_response_without_cross_task_context_error",
        "test/scr/test_main.py::test_observability_span_failures_never_override_a_valid_response",
    ),
    "scr/main.py:RequestObservabilityMiddleware.__call__": (
        "test/scr/test_main.py::test_request_observability_uses_safe_route_labels_and_a_validated_trace_id",
        "test/scr/test_main.py::test_pure_asgi_middleware_records_send_failure_without_raw_exception",
        "test/scr/test_main.py::test_observability_span_failures_never_override_a_valid_response",
    ),
})

# Auth and stream mappings below name only assertions that exercise the
# concrete boundary behaviour.  Redis store recovery remains explicitly
# opt-in; the publisher tests here cover only disabled and failure isolation.
AUTHORED_BEHAVIOR_TESTS.update({
    "scr/shared/service_auth.py:ServiceAuthSettings.from_environment": (
        "test/scr/shared/test_service_auth.py::test_environment_configuration_fails_closed_except_for_explicit_development_mode",
        "test/scr/shared/test_service_auth.py::test_all_signed_settings_entrypoints_apply_the_same_transport_and_replay_guards",
    ),
    "scr/shared/service_auth.py:ServiceAuthSettings.from_keyring_file": "test/scr/shared/test_service_auth.py::test_all_signed_settings_entrypoints_apply_the_same_transport_and_replay_guards",
    "scr/shared/service_auth.py:ServiceAuthSettings.validate": "test/scr/shared/test_service_auth.py::test_all_signed_settings_entrypoints_apply_the_same_transport_and_replay_guards",
    "scr/shared/service_auth.py:ServiceAuthSettings.key": "test/scr/shared/test_service_auth.py::test_incoming_active_signature_survives_retirement_until_deadline_but_never_consumes_denied_nonces",
    "scr/shared/service_auth.py:RedisReplayStore.verify_durable_configuration": "test/scr/shared/test_service_auth.py::test_replay_durability_rejects_a_non_always_or_evicting_configuration",
    "scr/shared/service_auth.py:sign_http_request": (
        "test/scr/shared/test_service_auth.py::test_signed_round_trip_binds_exact_raw_path_query_body_and_claims",
        "test/scr/shared/test_service_auth.py::test_outbound_host_override_binds_effective_receiving_authority_in_isolated_mode",
    ),
    "scr/shared/service_auth.py:sign_service_request": "test/scr/shared/test_service_auth.py::test_outbound_host_override_binds_effective_receiving_authority_in_isolated_mode",
    "scr/shared/service_auth.py:verify_http_request": (
        "test/scr/shared/test_service_auth.py::test_signed_request_rejects_authority_query_claim_or_body_tampering",
        "test/scr/shared/test_service_auth.py::test_nonce_replay_and_replay_outage_are_distinct_fail_closed_outcomes",
        "test/scr/shared/test_service_auth.py::test_signed_request_rejects_method_path_scope_digest_or_algorithm_tampering",
        "test/scr/shared/test_service_auth.py::test_incoming_active_signature_survives_retirement_until_deadline_but_never_consumes_denied_nonces",
    ),
    "scr/integrations/streaming/event_store.py:RavenStreamPublisher.enabled": "test/scr/integrations/streaming/test_event_store.py::test_preview_publisher_is_an_explicit_noop_when_disabled_and_propagates_store_failure",
    "scr/integrations/streaming/event_store.py:RavenStreamPublisher.publish": "test/scr/integrations/streaming/test_event_store.py::test_preview_publisher_is_an_explicit_noop_when_disabled_and_propagates_store_failure",
    "scr/integrations/streaming/websocket_api.py:raven_stream": (
        "test/scr/integrations/streaming/test_websocket_api.py::test_stream_rejects_missing_wrong_purpose_and_replayed_signed_handshakes",
        "test/scr/integrations/streaming/test_websocket_api.py::test_pending_subscription_receives_a_later_snapshot_and_unsubscribe_stops_its_pump",
        "test/scr/integrations/streaming/test_websocket_api.py::test_unsubscribe_during_an_inflight_snapshot_never_restores_or_delivers_the_subscription",
        "test/scr/integrations/streaming/test_websocket_api.py::test_resubscribe_same_job_fences_an_inflight_old_cursor_poll",
        "test/scr/integrations/streaming/test_websocket_api.py::test_initial_resume_replay_finishes_before_the_pump_observes_its_cursor",
        "test/scr/integrations/streaming/test_websocket_api.py::test_stream_store_decode_failure_closes_the_relay_without_leaking_its_pump",
    ),
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:deliver_job_result": (
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_unsigned_callback_with_missing_form_fields_reaches_safe_validation",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_callback_stale_revision_or_digest_is_denied_before_any_reply_write",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_callback_wrong_thread_owner_or_bot_is_denied_before_any_reply_write",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_callback_rejects_an_unexpected_deterministic_reply_id_before_source_or_reply_work",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_callback_success_returns_the_confirmed_receipt_and_emits_only_safe_timing_metadata",
    ),
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:_require_callback_request": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_callback_authentication_uses_only_the_service_request_verifier",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:_locked_current_callback_source": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_locked_callback_source_requires_the_current_revision_and_exact_question_digest",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:_send_once_as_student_bot": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_deterministic_reply_duplicate_accepts_exact_normalized_text_and_rejects_changed_data",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:_assert_same_reply": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_deterministic_reply_duplicate_accepts_exact_normalized_text_and_rejects_changed_data",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:_enqueue_handoff": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_enqueue_handoff_defers_the_current_revision_until_after_the_raven_transaction",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:call_chat_service": (
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_handoff_acceptance_marks_only_the_matching_revision_after_a_deterministic_202_receipt",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_handoff_failures_are_retryable_without_accepting_or_delivering",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_stale_handoff_worker_cannot_overwrite_a_newer_source_revision",
    ),
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:_session_owner_for_thread": (
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_foreign_thread_metadata_actions_never_call_the_canonical_api",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_owner_derived_feedback_uses_canonical_locator_and_metadata_scope",
    ),
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:_canonical_chat_json": (
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_owner_derived_feedback_uses_canonical_locator_and_metadata_scope",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_history_uses_an_owner_derived_canonical_cursor_request_and_rejects_an_excessive_limit",
    ),
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:get_chat_history": (
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_foreign_thread_metadata_actions_never_call_the_canonical_api",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_history_uses_an_owner_derived_canonical_cursor_request_and_rejects_an_excessive_limit",
    ),
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:set_message_feedback": (
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_foreign_thread_metadata_actions_never_call_the_canonical_api",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_owner_derived_feedback_uses_canonical_locator_and_metadata_scope",
    ),
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:record_chat_event": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_foreign_thread_metadata_actions_never_call_the_canonical_api",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:approve_memory_fact": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_foreign_thread_metadata_actions_never_call_the_canonical_api",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py:handoff_status": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_events.py::test_foreign_thread_metadata_actions_never_call_the_canonical_api",
})

# Replace former file-presence shorthand with the exact asserted callable
# where a narrow test exists.  Broader classes deliberately remain pending.
for _file_only_mapping in (
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/native_reader.py",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/overrides.py:BridgeRavenMessage.handle_ai_message",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/service_auth.py:signed_headers",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/stream_adapter.py:NativeBinding",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/stream_relay.py:RavenStreamRelay",
    "scr/integrations/chat_api.py:install_chat_api_routes",
    "scr/integrations/chat_resources.py:NativeChatResourceService",
    "scr/integrations/local_analytics_service.py:install_local_analytics_routes",
    "scr/integrations/local_analytics_service.py:local_analytics_summary",
    "scr/integrations/local_chat_orchestration.py:LocalChatOrchestrator",
    "scr/integrations/raven_native_history.py:NativeRavenReadFacade",
    "scr/integrations/raven_native_source.py:RavenNativeSourceAdapter",
    "scr/integrations/service_auth.py:require_service_request",
    "scr/main.py:RequestObservabilityMiddleware",
):
    AUTHORED_BEHAVIOR_TESTS.pop(_file_only_mapping, None)

AUTHORED_BEHAVIOR_TESTS.update({
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/native_reader.py:_payload": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_native_reader.py::test_native_reader_payload_preserves_verified_source_revision",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/overrides.py:BridgeRavenMessage.handle_ai_message": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_overrides.py::test_initial_direct_message_handoff_uses_first_source_revision",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/service_auth.py:signed_headers": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_service_auth.py::test_signed_outbound_uses_exact_unicode_bytes_and_hides_replay_url",
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/stream_adapter.py:_session_student": (
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_stream_adapter.py::test_relay_registration_requires_a_current_enabled_student",
        "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_stream_adapter.py::test_relay_registration_rejects_logged_out_disabled_or_role_revoked_session",
    ),
    "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/stream_relay.py:RavenStreamRelay._connection_headers": "test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_stream_relay.py::test_relay_uses_fresh_header_provider_and_limits_authorization_ttl",
    "scr/integrations/chat_api.py:install_chat_api_routes": (
        "test/scr/integrations/test_chat_api.py::test_signed_canonical_header_route_uses_metadata_scope_and_never_uses_a_cookie",
        "test/scr/integrations/test_chat_api.py::test_signed_title_and_history_route_composition_preserves_page_cursor",
    ),
    "scr/integrations/chat_resources.py:NativeChatResourceService.get_header": "test/scr/integrations/test_chat_resources.py::test_native_resource_service_forwards_only_verified_access_and_bound_cursor",
    "scr/integrations/chat_resources.py:NativeChatResourceService.list_messages": (
        "test/scr/integrations/test_chat_resources.py::test_native_history_cursor_round_trip_is_bound_to_owner_site_and_channel",
        "test/scr/integrations/test_chat_resources.py::test_native_resource_service_rejects_local_or_wrong_site_before_reader_call",
        "test/scr/integrations/test_chat_resources.py::test_native_resource_service_forwards_only_verified_access_and_bound_cursor",
        "test/scr/integrations/test_chat_resources.py::test_native_resource_service_rejects_tampered_cursor_before_reader_call",
    ),
    "scr/integrations/chat_resources.py:NativeChatResourceService.rename": "test/scr/integrations/test_chat_resources.py::test_native_resource_service_forwards_only_verified_access_and_bound_cursor",
    "scr/integrations/local_analytics_service.py:local_analytics_summary": (
        "test/scr/integrations/test_local_analytics_service.py::test_local_summary_derives_digest_after_loopback_validation_without_owner_input",
        "test/scr/integrations/test_local_analytics_service.py::test_local_summary_maps_invalid_report_window_to_safe_validation_error",
    ),
    "scr/integrations/local_analytics_service.py:install_local_analytics_routes": "test/scr/integrations/test_local_analytics_service.py::test_install_local_analytics_routes_requires_explicit_local_profile",
    "scr/integrations/local_chat_orchestration.py:LocalChatOrchestrator.prompt_messages": "test/scr/integrations/test_local_chat_orchestration.py::test_prompt_messages_reads_context_and_marks_only_rendered_facts",
    "scr/integrations/local_chat_orchestration.py:LocalChatOrchestrator.after_reply": "test/scr/integrations/test_local_chat_orchestration.py::test_after_reply_isolates_title_and_summary_failures",
    "scr/integrations/local_chat_orchestration.py:LocalChatOrchestrator._generate_title_if_needed": "test/scr/integrations/test_local_chat_orchestration.py::test_title_generation_uses_cas_only_for_meaningful_default_title",
    "scr/integrations/local_chat_orchestration.py:LocalChatOrchestrator._generate_summary_if_needed": "test/scr/integrations/test_local_chat_orchestration.py::test_summary_persists_only_usable_result_with_compare_and_set",
    "scr/integrations/local_chat_orchestration.py:_render_context": "test/scr/integrations/test_local_chat_orchestration.py::test_render_context_keeps_current_question_and_uses_only_fitting_approved_facts",
    "scr/integrations/local_chat_orchestration.py:_is_meaningful_question": "test/scr/integrations/test_local_chat_orchestration.py::test_meaningful_question_policy",
    "scr/integrations/raven_native_history.py:NativeRavenReadFacade.get_header": "test/scr/integrations/test_raven_native_history.py::test_native_facade_preserves_root_parent_reference_and_newest_page_cursor",
    "scr/integrations/raven_native_history.py:NativeRavenReadFacade.list_messages": (
        "test/scr/integrations/test_raven_native_history.py::test_native_facade_preserves_root_parent_reference_and_newest_page_cursor",
        "test/scr/integrations/test_raven_native_history.py::test_native_facade_rejects_cross_owner_bot_mismatch_and_bad_cursor_order",
    ),
    "scr/integrations/raven_native_history.py:NativeRavenReadFacade.history_through_source": "test/scr/integrations/test_raven_native_history.py::test_history_through_source_requires_current_verified_final_role_and_chronology",
    "scr/integrations/raven_native_source.py:RavenNativeSourceAdapter.verify_candidate": (
        "test/scr/integrations/test_raven_native_source.py::test_source_adapter_preserves_verified_parent_root_and_nullable_thread_title",
        "test/scr/integrations/test_raven_native_source.py::test_source_adapter_rejects_wrong_owner_role_or_non_plain_transcript",
    ),
    "scr/integrations/raven_native_source.py:RavenNativeJobLifecycle.revalidate": "test/scr/integrations/test_raven_native_source.py::test_native_lifecycle_revalidation_rejects_a_true_edit_but_not_same_revision",
    "scr/integrations/raven_native_source.py:deterministic_native_conversation_state_id": "test/scr/integrations/test_raven_native_source.py::test_conversation_state_identity_is_stable_and_site_scoped",
    "scr/integrations/service_auth.py:require_service_request": (
        "test/scr/integrations/test_service_auth.py::test_adapter_verifies_exact_raw_target_before_framework_decodes_it",
        "test/scr/integrations/test_service_auth.py::test_adapter_rejects_duplicate_sensitive_headers_before_signature_work",
        "test/scr/integrations/test_service_auth.py::test_adapter_maps_replay_outage_to_safe_503",
    ),
    "scr/main.py:RequestObservabilityMiddleware.dispatch": "test/scr/test_main.py::test_request_observability_uses_safe_route_labels_and_a_validated_trace_id",
    "tools/verify_chat_schema_postflight.py:main": (
        "test/tools/test_verify_chat_schema_postflight.py::test_native_postflight_accepts_only_the_retained_metadata_contract",
        "test/tools/test_verify_chat_schema_postflight.py::test_postflight_fails_closed_for_stale_revision_and_missing_owned_column",
        "test/tools/test_verify_chat_schema_postflight.py::test_postflight_fails_closed_when_a_provenance_trigger_differs",
        "test/tools/test_verify_chat_schema_postflight.py::test_native_postflight_reads_only_the_guarded_disposable_native_head",
    ),
})

AUTHORED_BEHAVIOR_TESTS.update({
    "scr/DB/validation.py:validate_uuid": "test/scr/DB/test_validation.py::test_validate_uuid_requires_uuid_instance",
    "scr/DB/validation.py:validate_message_role": "test/scr/DB/test_validation.py::test_validate_message_role_accepts_only_declared_roles",
    "scr/DB/validation.py:validate_model_used": "test/scr/DB/test_validation.py::test_validate_model_used_enforces_string_length_without_inventing_default",
    "scr/DB/validation.py:validate_feedback": "test/scr/DB/test_validation.py::test_validate_feedback_accepts_null_and_bounds_explicit_feedback",
    "scr/DB/validation.py:validate_chat_title_source": "test/scr/DB/test_validation.py::test_validate_chat_title_source_allows_only_server_title_states",
    "scr/DB/validation.py:validate_job_site": "test/scr/DB/test_validation.py::test_validate_job_site_requires_nonempty_bounded_site",
    "scr/DB/validation.py:validate_job_failure_kind": "test/scr/DB/test_validation.py::test_validate_job_failure_kind_keeps_null_distinct_from_empty",
    "scr/DB/validation.py:validate_bool": "test/scr/DB/test_validation.py::test_validate_bool_rejects_integer_lookalikes",
    "scr/DB/validation.py:validate_access_user_id": "test/scr/DB/test_validation.py::test_validate_access_user_id_enforces_erp_key_limit",
    "scr/DB/validation.py:validate_analytics_identifier": "test/scr/DB/test_validation.py::test_validate_analytics_identifier_distinguishes_nullable_from_required",
    "scr/DB/validation.py:validate_bounded_identifier": "test/scr/DB/test_validation.py::test_validate_bounded_identifier_enforces_per_field_ceiling",
    "scr/DB/crud/analytics.py:AnalyticsRepository.aggregate_owned_activity_buckets": "test/scr/DB/crud/test_analytics.py::test_native_aggregates_are_owner_scoped_across_distinct_verified_channels",
    "scr/DB/crud/analytics.py:AnalyticsRepository.aggregate_summary": (
        "test/scr/DB/crud/test_analytics.py::test_native_head_aggregate_summary_does_not_query_retired_projection_tables",
        "test/scr/DB/crud/test_analytics.py::test_native_aggregates_are_owner_scoped_across_distinct_verified_channels",
    ),
    "scr/DB/crud/analytics.py:AnalyticsRepository.aggregate_owned_chat_metrics": (
        "test/scr/DB/crud/test_analytics.py::test_native_per_conversation_aggregate_uses_site_and_channel_not_retired_chat_uuid",
        "test/scr/DB/crud/test_analytics.py::test_native_aggregates_are_owner_scoped_across_distinct_verified_channels",
    ),
})

# A packaging/config module can have observable module-level behavior without
# declaring an AST class/function. Keep that evidence separate from symbol
# mappings instead of inventing a fake callable name.
AUTHORED_MODULE_TESTS = {
    "infrastructure/frappe_raven_chat_bridge/setup.py": (
        "test/infrastructure/frappe_raven_chat_bridge/test_setup.py::test_bridge_package_metadata_declares_only_runtime_dependencies",
    ),
}

# Static constructor-call discovery intentionally cannot see ORM defaults,
# row transitions, or assignment-based writers.  These narrow notes prevent a
# blank scanner result from being misreported as an unwired column.
COLUMN_LIFECYCLE_NOTES = {
    "training_examples": {
        "created_at": "server_default_utc_timestamp",
        "review_version": "server_default_then_review_or_edit_cas_transition",
    },
    "message_feedback": {"created_at": "server_default_utc_timestamp"},
    "model_runs": {
        "started_at": "runtime_start_transition",
        "completed_at": "terminal_finish_transition",
        "latency_ms": "gateway_roundtrip_observation_including_warmup_and_network_not_pure_gpu_compute",
        "input_tokens": "provider_or_gateway_reported_only_null_when_unknown",
        "output_tokens": "provider_or_gateway_reported_only_null_when_unknown",
        "total_tokens": "provider_or_gateway_reported_only_null_when_unknown",
        "cached_tokens": "provider_or_gateway_reported_only_null_when_unknown",
        "usage_source": "records_report_provenance_or_unavailable_never_inferred",
        "input_attachment": "optional_metadata_null_when_no_attachment_was_sent",
        "prompt_messages": "protected_rendered_request_snapshot_optional_for_pre_capture_rows",
        "request_parameters": "allowlisted_request_snapshot_optional_for_pre_capture_rows",
        "finish_reason": "provider_terminal_metadata_optional_when_not_reported",
        "raven_answer_message_id": "callback_confirmed_native_receipt_bind_or_null_until_reconciled",
    },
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
    if kind == "class" and isinstance(node, ast.ClassDef) and any(
        isinstance(base, ast.Name) and base.id == "Protocol" for base in node.bases
    ):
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
            if any(isinstance(base, ast.Name) and base.id == "Protocol" for base in node.bases):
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


def _model_columns(path: Path) -> tuple[str, list[str]] | None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        table: str | None = None
        columns: list[str] = []
        for statement in node.body:
            if isinstance(statement, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "__tablename__" for target in statement.targets):
                table = _literal_string(statement.value)
            elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and "Mapped[" in ast.unparse(statement.annotation):
                columns.append(statement.target.id)
        if table:
            return table, columns
    return None


def _write_candidates() -> dict[str, list[str]]:
    candidates: dict[str, set[str]] = defaultdict(set)
    for path in sorted((DB_ROOT / "crud").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = _relative(path)
        scopes: list[str] = []

        class Visitor(ast.NodeVisitor):
            def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                scopes.append(node.name)
                self.generic_visit(node)
                scopes.pop()
            visit_FunctionDef = _function
            visit_AsyncFunctionDef = _function
            def visit_Assign(self, node: ast.Assign) -> None:
                for target in node.targets:
                    if isinstance(target, ast.Attribute):
                        candidates[target.attr].add(f"{relative}:{'.'.join(scopes) or '<module>'}")
                self.generic_visit(node)
            def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
                if isinstance(node.target, ast.Attribute):
                    candidates[node.target.attr].add(f"{relative}:{'.'.join(scopes) or '<module>'}")
                self.generic_visit(node)
            def visit_Call(self, node: ast.Call) -> None:
                if isinstance(node.func, ast.Name) and node.func.id in {"Chat", "Message", "RagChatJob", "UserMemoryFact", "ModelRun", "ChatEvent", "MessageFeedback", "RetrievalResult", "TrainingExample"}:
                    for keyword in node.keywords:
                        if keyword.arg:
                            candidates[keyword.arg].add(f"{relative}:{'.'.join(scopes) or '<module>'}")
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
        parsed = _model_columns(path)
        if parsed:
            table, columns = parsed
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
    }
    canonical = json.dumps(output, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    output["inventory_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return output


def main() -> None:
    print(json.dumps(build_inventory(), ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
