# Current surface → v2 disposition

Frozen static census at `06b2753c`; includes routers mounted under `/v1`, browser
facade routes, gateway/Modal routes, and every decorated bridge whitelist.
`kept` means a path survives with the v2 authorization contract, never legacy
bypass semantics. All replaced paths must be absent/refused after migration.
Session entry/view are new WP2 names; this contract does not reserve a Python
RPC name. Health is operational metadata only. No backend S2S method remains
whitelisted in Frappe. Conditional/disabled legacy routes are included; the five Raven RPC aliases
from override_whitelisted_methods are separately recorded. Removal of an alias
means removal of the bridge override, not deletion of the core Raven method.

The machine-readable source is [retired_routes.json](retired_routes.json).
WP1 census tests classify the current baseline; they do not claim that runtime
removal has already happened. Each owning WP must replace old success assertions
with 404/410/absent-method tests and keep cross-owner/revoke/no-plaintext denial
assertions. The test column in JSON assigns that obligation explicitly.


| Source | Method/path or RPC | Disposition | Replacement | Owner |
|---|---|---|---|---|
| `bridge/raven_chat_bridge/api.py` | `RPC raven_chat_bridge.api.acknowledge_browser_acceptance` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/api.py` | `RPC raven_chat_bridge.api.native_browser_context` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/api.py` | `RPC raven_chat_bridge.api.native_browser_library_preference` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/api.py` | `RPC raven_chat_bridge.api.native_browser_pdf_attachments` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/api.py` | `RPC raven_chat_bridge.api.native_browser_pending_handoffs` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/api.py` | `RPC raven_chat_bridge.api.native_browser_submit_envelope` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/api.py` | `RPC raven_chat_bridge.api.read_browser_private_pdf` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/api.py` | `RPC raven_chat_bridge.api.save_browser_library_selection` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.answer_completion_for_reply` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.approve_memory_fact` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.cancel_uncertain_handoff` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.deliver_job_result` | replaced-by | native worker local gate/build + outbound /v2/bridge/control; no whitelisted S2S replacement | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.forget_memory_fact` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.get_assistant_panel` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.get_chat_history` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.handoff_status` | replaced-by | native ID/status viewer from durable inbox, no synchronous backend wait | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.library_citation_capability` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.library_citations` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.library_citations_for_reply` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.library_relevance_for_reply` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.record_chat_event` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.rename_chat` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/events.py` | `RPC raven_chat_bridge.events.set_message_feedback` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/library_actions.py` | `RPC raven_chat_bridge.library_actions.delete_private_library_file` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/library_actions.py` | `RPC raven_chat_bridge.library_actions.library_job_status` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/library_actions.py` | `RPC raven_chat_bridge.library_actions.library_private_files` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/library_actions.py` | `RPC raven_chat_bridge.library_actions.library_tree` | kept | session-only fresh native selection tree | WP2 |
| `bridge/raven_chat_bridge/library_actions.py` | `RPC raven_chat_bridge.library_actions.stage_private_library_file` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/library_selection.py` | `RPC raven_chat_bridge.library_selection.prepare_library_selection` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/library_selection.py` | `RPC raven_chat_bridge.library_selection.save_library_selection` | removed | raven_chat_bridge.library_actions.save_library_selection (session-only) | WP2 |
| `bridge/raven_chat_bridge/lms_access.py` | `RPC raven_chat_bridge.lms_access.authorize_lms_lessons` | replaced-by | native worker local gate/build + outbound /v2/bridge/control; no whitelisted S2S replacement | WP2 |
| `bridge/raven_chat_bridge/lms_entry.py` | `RPC raven_chat_bridge.lms_entry.open_assistant` | kept | session-only native DM entry | WP2 |
| `bridge/raven_chat_bridge/lms_read.py` | `RPC raven_chat_bridge.lms_read.lms_catalog` | replaced-by | native worker local gate/build + outbound /v2/bridge/control; no whitelisted S2S replacement | WP2 |
| `bridge/raven_chat_bridge/lms_read.py` | `RPC raven_chat_bridge.lms_read.lms_file` | replaced-by | native local worker reads under current policy gate; outbound catalog/files or submit; no inbound whitelisted reader | WP2 |
| `bridge/raven_chat_bridge/lms_read.py` | `RPC raven_chat_bridge.lms_read.lms_lesson_content` | replaced-by | native local worker reads under current policy gate; outbound catalog/files or submit; no inbound whitelisted reader | WP2 |
| `bridge/raven_chat_bridge/managed_visibility.py` | `RPC raven_chat_bridge.managed_visibility.create_direct_message_channel` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/managed_visibility.py` | `RPC raven_chat_bridge.managed_visibility.get_all_channels` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/managed_visibility.py` | `RPC raven_chat_bridge.managed_visibility.get_channels` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/managed_visibility.py` | `RPC raven_chat_bridge.managed_visibility.get_user_list` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/native_reader.py` | `RPC raven_chat_bridge.native_reader.library_identity` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/native_reader.py` | `RPC raven_chat_bridge.native_reader.native_conversation` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/native_reader.py` | `RPC raven_chat_bridge.native_reader.native_history_page` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/native_reader.py` | `RPC raven_chat_bridge.native_reader.native_history_window` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/native_reader.py` | `RPC raven_chat_bridge.native_reader.read_native_image` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/native_reader.py` | `RPC raven_chat_bridge.native_reader.resolve_native_image_reference` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/native_reader.py` | `RPC raven_chat_bridge.native_reader.resolve_native_source` | replaced-by | native local worker reads under current policy gate; outbound catalog/files or submit; no inbound whitelisted reader | WP2 |
| `bridge/raven_chat_bridge/provisioning.py` | `RPC raven_chat_bridge.provisioning.ensure_assistant` | replaced-by | session-authenticated native assistant entry; no S2S inbound | WP2 |
| `bridge/raven_chat_bridge/raven_message_guard.py` | `RPC raven_chat_bridge.raven_message_guard.send_message_with_attachments` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/stream_adapter.py` | `RPC raven_chat_bridge.stream_adapter.subscribe_active_streams` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/ui_actions.py` | `RPC raven_chat_bridge.ui_actions.approve_memory_fact_from_action` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/ui_actions.py` | `RPC raven_chat_bridge.ui_actions.handoff_status_from_action` | removed | none (A0 disabled) | WP2 |
| `bridge/raven_chat_bridge/ui_actions.py` | `RPC raven_chat_bridge.ui_actions.set_message_feedback_from_action` | removed | none (A0 disabled) | WP2 |
| `scr/gpu_modal/gateway/app.py` | `POST /v1/chat/completions` | kept | same internal path; v2 manifest + live generation permit; no browser/Bearer bypass | WP5 |
| `scr/gpu_modal/gateway/app.py` | `POST /v1/embeddings` | replaced-by | local BGE/rerank service on Host3 (WP4/WP6) | WP5 |
| `scr/gpu_modal/gateway/app.py` | `POST /v1/hybrid/embeddings` | replaced-by | local BGE/rerank service on Host3 (WP4/WP6) | WP5 |
| `scr/gpu_modal/gateway/app.py` | `GET /v1/models` | kept | same route, metadata only, private/ops access | WP5 |
| `scr/gpu_modal/gateway/app.py` | `POST /v1/rerank` | replaced-by | local BGE/rerank service on Host3 (WP4/WP6) | WP5 |
| `scr/gpu_modal/query_path_inference/http_server.py` | `POST /v1/chat/completions` | kept | same internal path; v2 manifest + live generation permit; no browser/Bearer bypass | WP5 |
| `scr/gpu_modal/query_path_inference/http_server.py` | `POST /v1/embeddings` | removed | local BGE/rerank service (WP6); Modal generation server must refuse this path | WP5 |
| `scr/gpu_modal/query_path_inference/http_server.py` | `POST /v1/hybrid/embeddings` | removed | local BGE/rerank service (WP6); Modal generation server must refuse this path | WP5 |
| `scr/gpu_modal/query_path_inference/http_server.py` | `POST /v1/rerank` | removed | local BGE/rerank service (WP6); Modal generation server must refuse this path | WP5 |
| `scr/gpu_modal/retrieval_server/http_server.py` | `POST /v1/rerank` | kept | independent university Modal reranker; approved signed gateway-only retrieval contract (ADR V2-05) | WP5 |
| `scr/integrations/browser_auth/http.py` | `GET /v1/context` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/browser_auth/http.py` | `POST /v1/jobs` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/browser_auth/http.py` | `POST /v1/jobs/pending` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/browser_auth/http.py` | `POST /v1/jobs/status` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/browser_auth/http.py` | `POST /v1/library/attachments` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/browser_auth/http.py` | `POST /v1/library/pdf` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/browser_auth/http.py` | `POST /v1/library/private-files` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/browser_auth/http.py` | `POST /v1/library/selection` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/browser_auth/http.py` | `POST /v1/library/status` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/browser_auth/http.py` | `POST /v1/library/tree` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/chat_api.py` | `GET /v1/chats/{chat_id}` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/chat_api.py` | `PATCH /v1/chats/{chat_id}` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/chat_api.py` | `GET /v1/chats/{chat_id}/messages` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/chat_memory_api.py` | `GET /v1/chats/{chat_id}/memory/facts` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/chat_memory_api.py` | `POST /v1/chats/{chat_id}/memory/facts` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/chat_memory_api.py` | `DELETE /v1/chats/{chat_id}/memory/facts/{fact_id}` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/chat_metadata_api.py` | `POST /v1/chats/{chat_id}/events` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/chat_metadata_api.py` | `PATCH /v1/chats/{chat_id}/messages/{message_id}/feedback` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/lms_sync_api.py` | `POST /v1/admin/lms-sync/notify` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/integrations/raven_chat_service.py` | `DELETE /v1/chats/{chat_id}/library-selection` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/raven_chat_service.py` | `PUT /v1/chats/{chat_id}/library-selection` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/raven_chat_service.py` | `GET /v1/health/chat/live` | kept | same route, metadata only, private/ops access | WP3 |
| `scr/integrations/raven_chat_service.py` | `GET /v1/health/chat/ready` | kept | same route, metadata only, private/ops access | WP3 |
| `scr/integrations/raven_chat_service.py` | `POST /v1/raven/jobs` | replaced-by | POST /v2/bridge/control submit/status/receipt (Frappe-initiated only) | WP3 |
| `scr/integrations/raven_chat_service.py` | `POST /v1/raven/jobs/cancel-uncertain` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/raven_chat_service.py` | `POST /v1/raven/jobs/citations` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/raven_chat_service.py` | `POST /v1/raven/jobs/citations/reply` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/raven_chat_service.py` | `POST /v1/raven/jobs/relevance/reply` | removed | none (A0 disabled) | WP3 |
| `scr/integrations/raven_chat_service.py` | `POST /v1/raven/jobs/status` | replaced-by | POST /v2/bridge/control submit/status/receipt (Frappe-initiated only) | WP3 |
| `scr/integrations/raven_chat_service.py` | `POST /v1/raven/jobs/terminal/reply` | replaced-by | POST /v2/bridge/control submit/status/receipt (Frappe-initiated only) | WP3 |
| `scr/integrations/streaming/websocket_api.py` | `WEBSOCKET /v1/raven/stream` | removed | none (A0 disabled) | WP3 |
| `scr/routes/base.py` | `GET /v1/health/live` | kept | same route, metadata only, private/ops access | WP3 |
| `scr/routes/base.py` | `GET /v1/health/ready` | kept | same route, metadata only, private/ops access | WP3 |
| `scr/routes/data.py` | `POST /v1/data/documents` | removed | none (A0 disabled) | WP3 |
| `scr/routes/data.py` | `GET /v1/data/library/tree` | removed | none (A0 disabled) | WP3 |
| `scr/routes/data.py` | `GET /v1/data/my-files` | removed | none (A0 disabled) | WP3 |
| `scr/routes/data.py` | `DELETE /v1/data/my-files/{file_id}` | removed | none (A0 disabled) | WP3 |
| `scr/routes/process.py` | `GET /v1/processes/{job_id}` | removed | none (A0 disabled) | WP3 |
| `scr/routes/project.py` | `GET /v1/admin/academic-resources` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `POST /v1/admin/academic-resources` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `POST /v1/admin/academic-resources/chapters` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `DELETE /v1/admin/academic-resources/nodes/{node_id}` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `PATCH /v1/admin/academic-resources/nodes/{node_id}` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `GET /v1/admin/academic-resources/tree` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `POST /v1/admin/academic-resources/web` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `DELETE /v1/admin/academic-resources/{resource_id}` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `PATCH /v1/admin/academic-resources/{resource_id}/publication` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `POST /v1/admin/academic-resources/{resource_id}/reindex` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `GET /v1/admin/academic-resources/{resource_id}/versions` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/routes/project.py` | `GET /v1/admin/academic-resources/{resource_id}/versions/{version_id}/preview` | replaced-by | POST /v2/bridge/control catalog/tombstone/upload-complete + PUT /v2/bridge/files/{upload_id}/parts/{part_no} | WP3 |
| `scr/stores/access/identity_retirement.py` | `POST /v1/admin/identity-retirements` | removed | none (A0 disabled) | WP4 |
| `bridge/raven_chat_bridge/hooks.py` | `RPC-ALIAS raven.api.raven_channel.create_direct_message_channel` | removed | remove bridge override after native isolation/double-dispatch/data migration proven; core Raven route remains native | WP2 |
| `bridge/raven_chat_bridge/hooks.py` | `RPC-ALIAS raven.api.raven_channel.get_all_channels` | removed | remove bridge override after native isolation/double-dispatch/data migration proven; core Raven route remains native | WP2 |
| `bridge/raven_chat_bridge/hooks.py` | `RPC-ALIAS raven.api.raven_channel.get_channels` | removed | remove bridge override after native isolation/double-dispatch/data migration proven; core Raven route remains native | WP2 |
| `bridge/raven_chat_bridge/hooks.py` | `RPC-ALIAS raven.api.raven_message.send_message_with_attachments` | removed | remove bridge override after native isolation/double-dispatch/data migration proven; core Raven route remains native | WP2 |
| `bridge/raven_chat_bridge/hooks.py` | `RPC-ALIAS raven.api.raven_users.get_list` | removed | remove bridge override after native isolation/double-dispatch/data migration proven; core Raven route remains native | WP2 |
| `bridge/raven_chat_bridge/vault.py` | `RPC raven_chat_bridge.vault.view_answer` | kept | session-only native current authorization; no S2S | WP2 |
| `bridge/raven_chat_bridge/commissioning.py` | `RPC raven_chat_bridge.commissioning.linkage_status` | kept | session-only native current authorization; no S2S | WP2 |
| `bridge/raven_chat_bridge/library_actions.py` | `RPC raven_chat_bridge.library_actions.save_library_selection` | kept | session-only fresh native selection | WP2 |
| `scr/gpu_modal/query_path_inference/generation_http.py` | `POST /v1/chat/completions` | kept | university Modal generation-only internal authenticated route | WP5 |
| `scr/main.py` | `GET /v1/health/live` | kept | private health metadata only; live schema/replay readiness | WP3 |
| `scr/main.py` | `GET /v1/health/ready` | kept | private health metadata only; live schema/replay readiness | WP3 |
| `scr/main.py` | `GET /v1/health/chat/live` | kept | private health metadata only; live schema/replay readiness | WP3 |
| `scr/main.py` | `GET /v1/health/chat/ready` | kept | private health metadata only; live schema/replay readiness | WP3 |

## Integrated A0 runtime

`retired_routes.json` now records the five native **session-only** WP2 entry,
selection, commissioning and Vault-view RPCs, plus the relocated health and
Modal generation routes. None is an inbound S2S reader/callback. The old
`library_selection.save_library_selection` remains absent; the live RPC is
`library_actions.save_library_selection`.

INTEGRATION-1's exhaustive test/module retirement ledger is
`test/end_to_end/a0_retirements.json`. Callback-era student simulation,
chat-jobs operator tooling, LMS pull sync, browser console/OpenAPI, LangSmith
verification, streaming probes and production evaluation entrypoints are
absent. Their replacements are explicit absence/refusal tests, v2 authorization
and permit tests, the signed offline A0 flow, release tamper tests and Press
rollout tests. Pure extraction, tuple authorization, batching, provenance,
calibration, HMAC and historical migration checks remain independently tested.
Legacy shared-host release activation was retired in favor of the physical
app/OCI release and Press rollout workflows; it cannot reactivate v1 routes.

## Phase-2 revision disposition

`assistant-v2-phase2-v1` adds metadata schemas only. Every exposure disposition
above remains unchanged; no legacy private upload/history/memory/image/picker,
browser facade, streaming, feedback export or inbound S2S route is revived.
The machine-readable `phase2_contract` map in `retired_routes.json` assigns
consumers and the refusal-test handoff. [PHASE2.md](PHASE2.md) maps schema deltas.

| Retired behavior | Phase-2 replacement | Consumer / replacement test |
|---|---|---|
| Legacy `extended` label unlocks prompt features | exact new revision + independent default-off flags | CONTRACT: `test_phase2.py::test_legacy_extended_label_never_authorizes_deferred_inputs` and `test_extended_defaults_do_not_enable_any_feature` |
| Browser-selected owners/File tuples or direct backend uploads | native session IDs-only choices, Frappe-initiated bounded file push | PRIVATE/IMAGE/UX: retain 404/410 or absent-method tests; add native owner/File/revision denial tests |
| Unbounded/untracked history and memory provider | scoped bounded history/summary and approved fact graph with revoke/TTL | MEMORY/DELETE: retained route absence plus ancestor revoke/forget/restore tests; CONTRACT golden refusal vectors |
| Mutable global course/private selection | immutable native thread selection revision + expected-revision CAS | UX: stale/deleted selection denies, no native chat override |
| Citations as full prompt provenance | complete phase2 manifest/hash and fresh delivery/view gates | SOURCES/STREAM: all-ancestor revoke tests; streaming remains absent until its separate contract |

No existing tests were deleted or edited. CONTRACT adds schema/refusal tests
and preserves the frozen route census; runtime owners retain responsibility
for absent/refused route tests when they implement Phase-2 adapters.
