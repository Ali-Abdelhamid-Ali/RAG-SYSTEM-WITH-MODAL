# WP4 retired test behavior and replacements

Legacy successes were removed only when their runtime path was retired. Each affected
file has an explicit refusal replacement. Existing pure extraction, malformed metadata,
owner-binding, span/digest, batching, grounding and RRF tests remain where applicable.
New functional/security equivalents: test_tuple_boundary.py (full tuple isolation and
payload/readback), test_encrypted_text.py (SQL/AES/permits), test_mediated_writer.py
(SQL fences/drain/late writes), test_retrieval_v2.py (pipeline/context/materialization),
test_reindex_v2.py and test_local_retrieval.py (HTTP pins/order/batching/cache).

| Retired assertion | Refusal replacement in same file |
|---|---|
| `test/scr/stores/embeddings/providers/test_ModalBGEEmbeddingProvider.py::test_embed_texts_signs_exact_utf8_body_for_gateway_without_bearer` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEEmbeddingProvider.py::test_signed_embedding_does_not_require_legacy_bearer_key` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEEmbeddingProvider.py::test_embedding_forwards_active_traceparent_after_signing` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEEmbeddingProvider.py::test_validate_configuration_signs_locally_without_sending_a_gateway_request` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEEmbeddingProvider.py::test_embed_texts_rejects_duplicate_indexes` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEEmbeddingProvider.py::test_a_marked_refusal_raises_the_requeueable_subtype` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEHybridEmbeddingProvider.py::test_hybrid_provider_preserves_dense_and_sparse_vectors` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEHybridEmbeddingProvider.py::test_hybrid_provider_rejects_invalid_sparse_contract` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEHybridEmbeddingProvider.py::test_hybrid_provider_rejects_boolean_response_indexes` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEHybridEmbeddingProvider.py::test_hybrid_provider_rejects_wrong_response_model_provenance` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEHybridEmbeddingProvider.py::test_hybrid_provider_allows_bounded_ingest_cold_start_timeout` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEHybridEmbeddingProvider.py::test_hybrid_provider_transport_failure_never_retries_or_fabricates_vectors` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEHybridEmbeddingProvider.py::test_hybrid_request_local_provenance_uses_one_response_and_is_immutable` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEHybridEmbeddingProvider.py::test_hybrid_provenance_method_keeps_existing_pinned_revision_guard` | `test_retired_*` |
| `test/scr/stores/embeddings/providers/test_ModalBGEHybridEmbeddingProvider.py::test_hybrid_marked_refusal_is_requeueable_and_unmarked_is_not` | `test_retired_*` |
| `test/scr/stores/library/test_gateway_primary_selection.py::test_signed_retrieval_clients_choose_configured_primary_with_dual_gateway_keys` | `test_retired_*` |
| `test/scr/stores/library/test_gateway_primary_selection.py::test_dual_gateway_keys_without_configured_primary_fail_closed_before_http` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_provision_creates_separate_named_vector_collections_and_indexes` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_upsert_and_search_keep_profile_owner_and_vector_kind_filters` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_upsert_rejects_invalid_sparse_and_profile_payloads` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_upsert_rejects_scope_owner_and_chunk_provenance_incompatible_with_collection` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_real_qdrant_memory_client_accepts_named_vectors_with_using_selector` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_batched_authorized_version_search_uses_one_matchany_query_and_revalidates_resource` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_hybrid_store_client_timeout_is_bounded_and_shares_the_dense_source` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_both_stores_resolve_url_and_api_key_through_the_one_shared_builder` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_missing_url_fails_identically_for_both_stores` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_verify_ready_stays_non_provisioning_for_both_stores` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_hybrid_dense_tuning_lands_on_the_named_vector_not_the_collection` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_hybrid_dense_vector_params_are_the_same_object_shape_as_the_dense_store` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_hybrid_sparse_index_residency_is_explicit_and_single_sourced` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_hybrid_dense_queries_set_hnsw_ef_and_sparse_queries_do_not` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_hybrid_batched_search_refuses_an_unknown_representation_before_io` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_hybrid_api_readiness_path_performs_zero_provisioning_calls` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_adjacent_chunks_are_one_filtered_scroll_on_a_real_memory_client` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_adjacent_scroll_filters_every_authorization_field_and_never_reads_vectors` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_adjacent_scroll_refuses_an_unbounded_or_unauthorized_request_before_io` | `test_retired_*` |
| `test/scr/stores/library/test_hybrid_qdrant.py::test_adjacent_scroll_revalidates_every_returned_point` | `test_retired_*` |
| `test/scr/stores/library/test_lms_payload.py::test_an_lms_point_carries_its_placement_and_display_titles` | `test_retired_*` |
| `test/scr/stores/library/test_lms_payload.py::test_an_upload_point_carries_the_keys_with_no_lms_placement` | `test_retired_*` |
| `test/scr/stores/library/test_lms_payload.py::test_provision_adds_only_the_two_new_indexes_to_existing_dense_collections_and_verify_requires_them` | `test_retired_*` |
| `test/scr/stores/library/test_lms_payload.py::test_provision_adds_only_the_two_new_indexes_to_existing_hybrid_collections` | `test_retired_*` |
| `test/scr/stores/library/test_lms_payload.py::test_version_one_and_two_points_round_trip_and_are_searchable` | `test_retired_*` |
| `test/scr/stores/library/test_lms_payload.py::test_a_malformed_lms_field_is_refused_on_write_by_both_stores_and_on_read_by_the_hybrid_store` | `test_retired_*` |
| `test/scr/stores/library/test_lms_payload.py::test_a_private_point_carrying_an_lms_placement_or_title_is_refused_by_both_stores` | `test_retired_*` |
| `test/scr/stores/library/test_pipeline.py::test_pipeline_binds_private_payload_and_batches_before_qdrant` | `test_retired_*` |
| `test/scr/stores/library/test_pipeline.py::test_vector_points_reject_missing_private_owner_and_mismatched_outputs` | `test_retired_*` |
| `test/scr/stores/library/test_pipeline.py::test_profile_aware_pipeline_routes_hybrid_only_to_new_store_with_pinned_payload` | `test_retired_*` |
| `test/scr/stores/library/test_pipeline.py::test_index_matches_each_vector_to_its_own_chunk_by_identifier_not_position` | `test_retired_*` |
| `test/scr/stores/library/test_pipeline.py::test_index_retries_only_the_failed_portion_of_a_batch` | `test_retired_*` |
| `test/scr/stores/library/test_pipeline.py::test_every_new_dense_point_is_stamped_with_model_and_revision` | `test_retired_*` |
| `test/scr/stores/library/test_pipeline.py::test_unstamped_points_are_counted_per_dense_collection_read_only` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_provision_creates_only_new_versioned_collections_and_required_indexes` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_verify_ready_is_non_mutating_and_rejects_absent_collections` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_upsert_verified_requires_finite_1024_vectors_and_readback_identity` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_upsert_verified_rejects_unknown_collection_and_delete_is_version_scoped` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_upsert_verified_reads_back_full_provenance_in_bounded_batches` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_provision_rejects_existing_wrong_payload_index_type` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_search_requires_authorized_version_course_and_private_owner_filter` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_adjacent_search_keeps_exact_selected_manifest_owner_and_real_query_score` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_shared_client_builder_binds_the_helper_qdrant_timeout` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_provision_pins_the_hnsw_graph_shape_on_both_dense_collections` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_hnsw_and_optimizer_values_have_exactly_one_source` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_scalar_quantization_is_off_by_default_and_opt_in_through_one_flag` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_live_search_sets_an_explicit_hnsw_ef_per_path` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_unknown_search_profile_is_refused_before_any_qdrant_io` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_every_payload_field_used_to_fence_a_query_is_indexed` | `test_retired_*` |
| `test/scr/stores/library/test_qdrant.py::test_api_readiness_path_performs_zero_provisioning_calls` | `test_retired_*` |
| `test/scr/stores/library/test_search_pipeline.py::test_a_query_over_what_the_library_wrote_returns_exactly_what_the_read_port_returns` | `test_retired_*` |
| `test/scr/stores/library/test_search_pipeline.py::test_search_returns_the_pre_split_rankings_for_fixed_queries` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_only_a_worker_with_the_lms_sync_claims_lms_sync_jobs` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_fences_private_index_without_deleting_retained_original` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_public_index_proves_then_deletes_original_under_same_fence` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_reindex_persists_new_chunk_manifest_even_when_retained_text_exists` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_passes_fenced_heartbeat_to_long_index_work` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_cleanup_is_version_scoped_then_completed` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_keeps_completed_cleanup_when_a_sibling_version_blocks_finalization` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_idle_worker_reconciles_only_durable_tombstones` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_retries_transient_cleanup_dependency_failure` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_retries_cleanup_completion_database_outage` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_marks_retryable_vector_failure_without_completion` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_tolerates_failure_recording_outage_for_later_lease_reclaim` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_converts_qdrant_transport_failure_to_a_fenced_retry` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_marks_missing_extraction_capability_retryable_without_provider_label` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_rejects_unsafe_extraction_without_retry` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_does_not_label_unexpected_runtime_error_as_embedding_failure` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_marks_explicit_bge_unavailability_retryable` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_marks_a_paid_budget_refusal_retryable_without_spending` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_persists_context_profile_in_fenced_index_proof_and_completion` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_worker_refuses_hybrid_cleanup_without_the_matching_store` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_scoped_worker_passes_exact_allowlist_and_skips_global_idle_reconciliation` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_real_signed_provider_missing_replay_fails_before_worker_claim` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_ingestion_transport_declares_exactly_one_batch_priority` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_a_student_search_request_sends_no_priority_header` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_exhausted_backpressure_requeues_the_job_as_retryable` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_ingestion_resends_a_gateway_not_dispatched_refusal_end_to_end` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_ingestion_does_not_resend_an_unmarked_503_end_to_end` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_qdrant_provision_creates_only_absent_indexes_and_never_deletes` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_periodic_runs_before_busy_claims_and_preserves_cadence` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_periodic_restricted_workers_never_queue_global_work` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_periodic_disabled_or_no_interval_never_schedules` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_periodic_failure_rolls_back_before_any_claim_and_throttles` | `test_retired_*` |
| `test/scr/stores/library/test_worker.py::test_idle_poll_checks_periodic_once_and_keeps_deletion_reconciliation` | `test_retired_*` |
| `test/scr/stores/library/test_worker_ingestion_trace.py::test_a_completed_index_job_submits_one_trace_with_its_chunks` | `test_retired_*` |
| `test/scr/stores/library/test_worker_ingestion_trace.py::test_a_failed_index_job_submits_a_failed_trace_with_its_code` | `test_retired_*` |
| `test/scr/stores/library/test_worker_ingestion_trace.py::test_a_broken_trace_sink_never_changes_the_job_outcome` | `test_retired_*` |
| `test/scr/stores/library/test_worker_ingestion_trace.py::test_tracing_off_collects_nothing_and_passes_no_observer` | `test_retired_*` |
| `test/scr/stores/library/test_worker_ingestion_trace.py::test_a_cleanup_job_is_not_traced` | `test_retired_*` |
| `test/scr/stores/library/test_worker_ingestion_trace.py::test_the_worker_trace_reaches_a_fake_langsmith_client_with_every_chunk` | `test_retired_*` |
| `test/scr/stores/library/test_worker_ingestion_trace.py::test_the_real_pipeline_reports_embeddings_and_upsert_to_the_observer` | `test_retired_*` |
| `test/scr/stores/library/test_worker_ingestion_trace.py::test_a_raising_observer_never_fails_indexing` | `test_retired_*` |
| `test/scr/stores/library/test_worker_ingestion_trace.py::test_the_trace_built_from_a_worker_record_is_rooted_at_the_ingestion_job` | `test_retired_*` |
| `test/scr/stores/rerankers/providers/test_modal_bge_reranker.py::test_score_signs_exact_utf8_body_for_gateway_without_bearer` | `test_retired_*` |
| `test/scr/stores/rerankers/providers/test_modal_bge_reranker.py::test_signed_reranker_does_not_require_legacy_bearer_key` | `test_retired_*` |
| `test/scr/stores/rerankers/providers/test_modal_bge_reranker.py::test_reranker_revision_is_request_local_and_optional_for_legacy_score` | `test_retired_*` |
| `test/scr/stores/rerankers/providers/test_modal_bge_reranker.py::test_reranker_forwards_active_traceparent_after_signing` | `test_retired_*` |
| `test/scr/stores/rerankers/providers/test_modal_bge_reranker.py::test_reranker_rejects_duplicate_indexes` | `test_retired_*` |
| `test/scr/stores/rerankers/providers/test_modal_bge_reranker.py::test_reranker_rejects_scalar_gateway_payload_as_safe_provider_failure` | `test_retired_*` |
| `test/scr/stores/rerankers/providers/test_modal_bge_reranker.py::test_reranker_configuration_validation_never_contacts_the_gateway` | `test_retired_*` |
| `test/scr/stores/rerankers/providers/test_modal_bge_reranker.py::test_reranker_transport_failure_never_retries_or_returns_fallback` | `test_retired_*` |
| `test/scr/stores/library/test_neighbors.py::test_neighbors_reuse_the_dense_query_vector_and_keep_actual_qdrant_scores` | `test_retired_course_only_neighbors_refuse_before_touching_dense_or_hybrid_clients` |
| `test/scr/stores/library/test_neighbors.py::test_neighbors_reject_unselected_seed_before_any_qdrant_query` | `test_retired_course_only_neighbors_refuse_before_touching_dense_or_hybrid_clients` |
| `test/scr/stores/library/test_neighbors.py::test_neighbors_fail_closed_after_their_bounded_deadline` | `test_retired_course_only_neighbors_refuse_before_touching_dense_or_hybrid_clients` |
| `test/scr/stores/library/test_neighbors.py::test_hybrid_neighbors_read_the_hybrid_collection_without_a_query_vector` | `test_retired_course_only_neighbors_refuse_before_touching_dense_or_hybrid_clients` |
| `test/scr/stores/library/test_neighbors.py::test_public_hybrid_neighbors_carry_no_owner_filter` | `test_retired_course_only_neighbors_refuse_before_touching_dense_or_hybrid_clients` |
| `test/scr/stores/library/test_neighbors.py::test_hybrid_neighbors_refuse_without_the_hybrid_port_and_dense_ones_without_a_vector` | `test_retired_course_only_neighbors_refuse_before_touching_dense_or_hybrid_clients` |
| `test/scr/stores/library/test_neighbors.py::test_hybrid_neighbor_responses_that_are_not_adjacent_chunks_are_refused` | `test_retired_course_only_neighbors_refuse_before_touching_dense_or_hybrid_clients` |
| `test/scr/stores/library/test_neighbors.py::test_every_seed_is_proven_before_the_first_read` | `test_retired_course_only_neighbors_refuse_before_touching_dense_or_hybrid_clients` |
| `test/scr/stores/library/test_core.py::test_a_private_replacement_cleans_up_the_superseded_version_vectors_and_original` | `test_a_private_replacement_cleans_up_the_superseded_version_vectors_and_original_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_a_public_activation_cleans_up_the_version_it_supersedes` | `test_a_public_activation_cleans_up_the_version_it_supersedes_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_a_live_search_lease_defers_the_superseded_version_cleanup` | `test_a_live_search_lease_defers_the_superseded_version_cleanup_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_a_reindex_cleans_up_the_old_vectors_but_keeps_the_shared_original` | `test_a_reindex_cleans_up_the_old_vectors_but_keeps_the_shared_original_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_resource_deletion_after_a_replacement_reuses_the_queued_cleanup` | `test_resource_deletion_after_a_replacement_reuses_the_queued_cleanup_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_resource_deletion_requeues_a_dead_automatic_cleanup_and_finishes` | `test_resource_deletion_requeues_a_dead_automatic_cleanup_and_finishes_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_resource_deletion_keeps_a_live_cleanup_job_as_it_is` | `test_resource_deletion_keeps_a_live_cleanup_job_as_it_is_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_a_revived_cleanup_still_waits_for_a_live_search_lease` | `test_a_revived_cleanup_still_waits_for_a_live_search_lease_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_an_older_reindex_finishing_late_never_replaces_or_cleans_a_newer_upload` | `test_an_older_reindex_finishing_late_never_replaces_or_cleans_a_newer_upload_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_a_hybrid_replacement_cleans_the_superseded_hybrid_points` | `test_a_hybrid_replacement_cleans_the_superseded_hybrid_points_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_core.py::test_a_hybrid_cleanup_on_a_dense_only_worker_fails_and_resource_deletion_recovers_it` | `test_a_hybrid_cleanup_on_a_dense_only_worker_fails_and_resource_deletion_recovers_it_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_first_sync_creates_indexes_and_publishes_every_lesson_resource` | `test_a_first_sync_creates_indexes_and_publishes_every_lesson_resource_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_second_sync_without_changes_does_no_work` | `test_a_second_sync_without_changes_does_no_work_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_an_edited_body_stages_a_new_version_and_the_old_one_is_cleaned_up` | `test_an_edited_body_stages_a_new_version_and_the_old_one_is_cleaned_up_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_removed_attachment_withdraws_its_resource` | `test_a_removed_attachment_withdraws_its_resource_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_an_unpublished_course_withdraws_everything_under_it` | `test_an_unpublished_course_withdraws_everything_under_it_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_pdf_with_a_bad_page_indexes_the_readable_pages_only` | `test_a_pdf_with_a_bad_page_indexes_the_readable_pages_only_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_pdf_with_no_readable_text_needs_review_and_is_not_retried_until_it_changes` | `test_a_pdf_with_no_readable_text_needs_review_and_is_not_retried_until_it_changes_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_notices_inside_the_debounce_window_become_one_job` | `test_notices_inside_the_debounce_window_become_one_job_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_transient_bridge_outage_retries_the_sync` | `test_a_transient_bridge_outage_retries_the_sync_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_an_idle_worker_queues_the_periodic_full_reconciliation_once` | `test_an_idle_worker_queues_the_periodic_full_reconciliation_once_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_renamed_lesson_reindexes_its_live_resources_with_the_new_title` | `test_a_renamed_lesson_reindexes_its_live_resources_with_the_new_title_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_manual_upload_stays_strict` | `test_a_manual_upload_stays_strict_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_resource_left_without_a_version_by_a_failed_run_is_staged_by_the_next_one` | `test_a_resource_left_without_a_version_by_a_failed_run_is_staged_by_the_next_one_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_renamed_attachment_with_a_byte_digest_is_restaged_with_its_new_title` | `test_a_renamed_attachment_with_a_byte_digest_is_restaged_with_its_new_title_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_frappe_deduped_attachment_is_titled_without_the_suffix` | `test_a_frappe_deduped_attachment_is_titled_without_the_suffix_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_an_attachment_synced_before_f5_gets_its_readable_title_once` | `test_an_attachment_synced_before_f5_gets_its_readable_title_once_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_title_the_rule_can_give_is_left_alone_without_reading_the_bytes` | `test_a_title_the_rule_can_give_is_left_alone_without_reading_the_bytes_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_lesson_named_attachment_follows_a_renamed_lesson_when_the_lesson_is_synced` | `test_a_lesson_named_attachment_follows_a_renamed_lesson_when_the_lesson_is_synced_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_renamed_lesson_and_its_lesson_named_attachment_are_reindexed_once_in_one_run` | `test_a_renamed_lesson_and_its_lesson_named_attachment_are_reindexed_once_in_one_run_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_moderator_cannot_upload_a_replacement_for_an_lms_resource` | `test_a_moderator_cannot_upload_a_replacement_for_an_lms_resource_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_version_the_sync_did_not_create_is_extracted_strictly_and_not_published_by_itself` | `test_a_version_the_sync_did_not_create_is_extracted_strictly_and_not_published_by_itself_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_resource_a_moderator_unpublished_is_not_republished_by_an_lms_edit` | `test_a_resource_a_moderator_unpublished_is_not_republished_by_an_lms_edit_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_an_empty_catalogue_withdraws_nothing_and_fails_the_sync_job` | `test_an_empty_catalogue_withdraws_nothing_and_fails_the_sync_job_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_file_refused_by_an_older_policy_is_retried_by_the_next_sync_and_indexed` | `test_a_file_refused_by_an_older_policy_is_retried_by_the_next_sync_and_indexed_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_refusal_under_the_current_policy_is_not_retried` | `test_a_refusal_under_the_current_policy_is_not_retried_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_refusal_recorded_before_the_policy_version_is_retried_once` | `test_a_refusal_recorded_before_the_policy_version_is_retried_once_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_an_operator_retry_restages_a_refusal_once_under_the_same_policy` | `test_an_operator_retry_restages_a_refusal_once_under_the_same_policy_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_only_the_sync_s_own_versions_get_a_refusal_record_and_a_retry_request` | `test_only_the_sync_s_own_versions_get_a_refusal_record_and_a_retry_request_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_the_preview_of_a_refused_lms_version_has_no_chunk_and_is_not_a_conflict` | `test_the_preview_of_a_refused_lms_version_has_no_chunk_and_is_not_a_conflict_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_an_extraction_history_does_not_use_up_the_transient_restage_bound` | `test_an_extraction_history_does_not_use_up_the_transient_restage_bound_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_due_retry_whose_fetch_fails_is_spent_and_not_fetched_again` | `test_a_due_retry_whose_fetch_fails_is_spent_and_not_fetched_again_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_policy_retry_whose_fetch_fails_is_spent_until_the_policy_changes` | `test_a_policy_retry_whose_fetch_fails_is_spent_until_the_policy_changes_retired_refused` (runs without MariaDB) |
| `test/scr/stores/library/test_lms_sync.py::test_a_refusal_whose_record_was_not_kept_is_not_restaged_on_every_sync` | `test_a_refusal_whose_record_was_not_kept_is_not_restaged_on_every_sync_retired_refused` (runs without MariaDB) |
