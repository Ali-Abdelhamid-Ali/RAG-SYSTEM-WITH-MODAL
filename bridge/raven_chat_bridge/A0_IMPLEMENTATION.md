# Inbox identifier migration (INBOX-STATUS-RESULT-ID)

`Assistant Inbox Receipt.result_id` is reserved for delivery and cleanup
receipts; `UNIQUE(site, result_id)` remains enforced. Commissioning source
bindings, holds and status publications now store the Raven Message ID in
`native_source_id`. Resource bindings use `catalog_outbox_id` for the catalog
Outbox row name. These rows leave `result_id` SQL NULL.

Jobs already derive their identity from site/source/revision. Status events keep
their deterministic job/sequence identity; edits create a different job and a
separate sequence. Backend `accepted`/`claimed` (queued) states project to
`received` without duplicate publications.

**Press redeploy required: yes. Site bench migrate required: yes.** Model sync
adds the two nullable hidden fields, then the new `post_model_sync` patch
`provisioning.migrate_inbox_identifiers` moves existing commissioning identifiers
and clears their former `result_id` values atomically per update. Use the normal
Press site migration with assistant workers quiesced for deployment/migration;
deploying Python files alone is insufficient. No backend deployment or index
replacement is needed.

The patch can run again safely, independently of commissioning configuration.
It preserves delivery/delete/cleaned receipts and unrelated record kinds and
refuses conflicting populated destination fields with a metadata-only error.
It performs no network calls, commits, deletion, logging, or native message
changes. Keep the added fields on rollback; old commissioning code would
reintroduce the collision and must remain off.

`bridge/tests/test_inbox_identifiers.py` first reproduced the original
`control.submit()` → `received` uniqueness failure. Using SQLite with actual
DocType fields and production provisioning indexes, it now covers queued
states, ready delivery, holds, edits, signed native cleanup, migration retries
and duplicate-receipt rejection. This is offline regression evidence;
production Frappe/MariaDB migration and a live student question remain rollout
acceptance checks.

# WP2 A0 implementation and handoff

No commit, deployment, dependency installation, external HTTP or production mutation was performed.
All edits are in the WP2-owned paths. `bridge/tests/test_distribution_manifest.py` and root fixtures are untouched.

## Implemented by file

- `raven_chat_bridge/doctype/*` supplies the five worker-only DocTypes, controllers, no generic role permissions, 64-bit revisions, and ciphertext-only Vault. The legal native DocType name `Assistant Inbox Receipt` implements WP1's display name `Assistant Inbox/Receipt`.
- `storage.py`, `doctype_guard.py`: trusted writes, conservative full hook-row size, SQL current reads, fresh READ COMMITTED operation boundaries, SQL nonce/inbox persistence and generic access refusal.
- `events.py`, `hooks.py`: transactional IDs/revision/digest outbox; no hook HTTP/RQ/provisioning; minute watchdog, no after_request, native message-class or RPC overrides. `raven_message_guard.py` preserves DM membership/private-channel isolation, blocks native AI dispatch before its controller, and locks native retry batches before bodies can be loaded.
- `control.py`, `service_auth.py`, `transport.py`: fenced stream leadership, two bounded alternating RQ successor slots on ai_chat, stable retries, independent purpose keys, verified nonce/request/owner/channel responses, fresh checkpoint decisions, atomic results/cursors, durable receipt export, ID/status realtime and no fallback. No native inbound verifier or replay Redis remains. The legacy auth settings require an unused Redis URI even with an injected SQL ReplayStore; it is never opened.
- `policy.py`, `lms_access.py`, `lms_read.py`: fresh native enrollment/lesson/placement authorization, exact opaque source tuples and stable site-wide policy lock plus per-course publication revisions. Unpublish/republish creates a new opaque resource identity and cannot revive a tombstoned ID. Local readers retained; inbound native read methods removed. The default fresh_reads mode does not require coverage attestation; policy_locks remains available only with audited coverage.
- `vault.py`: AES-256-GCM ciphertext storage only, full dependency/manifest/ciphertext/AAD verification, deterministic Raven ID/status cards and receipt in one native transaction; session-only view gate immediately before decryption; independent view kill switch; bounded expiry cleanup runs even with dispatch off.
- `lms_sync_notify.py`, `files.py`: tiny native content notices; assistant_files catalog/version/PDF-part/complete/tombstone push; resumable durable offsets; fresh per-part source checks; durable fsync deletion journal outside rollback. PDF page metadata probing has CPU/wall-time/FD limits and a Linux address-space limit; no extraction/OCR or prompt logging.
- `provisioning.py`, `lms_entry.py`: explicit open_assistant entry reuses the configured one non-AI university bot and native private DMs, retains current role/Student/Website User checks and the Raven-role Desk guard. Bot creation/configuration is commissioning-owned; no student bot is created.
- `commissioning.py`: operator-only linkage_status bot/DM/flags/queues metadata; documents is_ai_bot=0 and no native agent functions/provider fallback.
- `public/js/assistant.js`: static route-gated session entry, current native course selection and local textContent viewer; no bearer storage/facade/stream. A harmless library_panel.css remains because WP7 owns the existing distribution manifest test.
- `v2_models.py`, `v2_rules.py`: frozen standalone WP1 copies (AST parity test), so Press does not install/import the backend or repository contracts package.
- `endpoint_contracts.json`, `module_boundaries.json`: five session RPCs, declared native/worker boundaries and all DocType modules.

## Verification

Set `PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'`.

- `"$PY" -m pytest bridge/tests test/infrastructure/frappe_raven_chat_bridge -q`: **289 passed, 0 failed**.
- `"$PY" -m ruff check bridge/raven_chat_bridge`: 0 errors.
- `make lint-ratchet PY="'$PY'"`: PASS, total violations 273 versus baseline 300; no new module-pair regressions.
- `"$PY" -m pytest test/contracts/assistant_v2 -q`: 95 passed, 1 failed: WP1 inventory has no disposition for new commissioning RPC (and must include the new viewer/selection RPCs).
- `/opt/homebrew/bin/python3.14 -c 'from pathlib import Path; paths=list(Path("bridge/raven_chat_bridge").rglob("*.py")); [compile(p.read_text(),str(p),"exec") for p in paths]; print(len(paths))'`: 58 modules compiled. Python 3.14 pytest/Frappe/runtime dependencies are absent; this is not a bench installation proof.
- `node --check bridge/raven_chat_bridge/public/js/assistant.js`: PASS. `git diff --check`: PASS.

New tests exercise a complete signed WP3-compatible scope/text/generation/result/receipt/view fixture, a signed full 1MiB raw file part/receipt, SQL response replay and storage loss, row bounds, no hook enqueue/network/provisioning, transaction crashes, lost receipt, source edits/string timestamps, revocation between stages and views, membership/semester/placement/tombstone/expiry/pin gates, no plaintext card/realtime/generic API, native batch isolation, non-AI guard, and no backend fallback. The sandbox has no Frappe/Werkzeug; native HTTP response behavior uses an explicit dependency double and the pinned Frappe handler source, not a running bench. Native lesson-policy and internal reader/pilot checks remain; success cases for removed surfaces are replaced with absence/refusal assertions. `retired_test_cases.json` records the original scenario census and `retired_methods.json` the full method mapping below.

## Requests to other work packages (no edits made)

- **WP1** `contracts/assistant_v2/retired_routes.json` / `test/contracts/assistant_v2/test_inventory.py`: classify `raven_chat_bridge.commissioning.linkage_status`, `raven_chat_bridge.vault.view_answer`, and `raven_chat_bridge.library_actions.save_library_selection` as native session A0 surfaces. Preserve the 52 baseline route dispositions. This is the remaining contract-suite failure.
- **WP1** `contracts/assistant_v2/models.py` CheckpointRequest / generation schema: consider carrying the full PromptManifest at generation checkpoints, so the native side can recompute its complete hash and validate deployment/pins before granting. The current frozen request only includes dependencies plus the claimed hash. This implementation binds and records the exact approved dependency set/hash, checks pins/full hash at delivery/view, and relies on WP5's gateway to validate full manifest/pins before generation; it does not invent an incompatible field.
- **WP3** `scr/shared/service_auth.py`: implement the frozen v2 path/purpose 1MiB control/response caps while preserving legacy cap tests. The currently installed standalone signer still caps jobs/chat-metadata at 98,304 bytes (library-admin already admits the full 1MiB part). `control.py` enforces the v2 wire cap independently and never falls back.
- **WP3/WP5** result sealer: share the Vault keyring convention below; use the exact frozen result_aad, pinned manifest, generation dependency set and durable unique key/nonce. Exercise the existing signed fixture against the actual API/worker in the merged branch.
- **WP7** `bridge/pyproject.toml`, root packaging/lockfiles and standalone auth wheel: add pydantic, cryptography and pypdf runtime dependencies, regenerate/pin the updated auth wheel and include all new DocType JSON/controllers/modules/static JS. Locally tested installed versions: pydantic 2.14.1, cryptography 50.0.2, pypdf 6.19.0. Validate the resulting app installation under Python 3.14. Update compatibility root links for new modules if still shipping that layout.
- **WP8/WP9** `bridge/deploy/**`, `bridge/RAVEN_LINKAGE.md`, `tools/raven_linkage/**`: configure and validate the flags/keyrings/queues below, one is_ai_bot=0 Raven Bot with no bot_functions, native private DMs, no legacy app/OpenAI/SDK-tracing/facade/stream/cache dispatch, and native batch before_request hook order. Prove queue persistence and native locking/mutation coverage before setting the coverage flag.
- **WP6** restore procedures: retain and replay the native fsync tombstone journal outside rollback before any restored reader/writer/coverage flag is enabled. Backend purge/drain acknowledgement remains backend-owned; local tombstones remain deleting, never falsely marked purged.
- **WP10** acceptance: real MariaDB concurrent mutation/DocShare/export/socket isolation, Press queue/restart proof, hook/native latency budgets, parser worker resource containment and actual generation/Vault/revoke evidence remain live commissioning gates.

## Mobile assistant bootstrap (assistant-bootstrap-v1)

`POST /api/method/raven_chat_bridge.api_bootstrap.get_assistant_bootstrap`
accepts the authenticated student via a session cookie or Frappe user API
key/secret (`Authorization: token key:secret`). Frappe enforces POST CSRF for
cookie sessions. Authorization relies on `frappe.session.user` and current
student eligibility; Guest, staff and system accounts receive a generic 403.
This endpoint does not use the bridge's signed service authentication facade.
It is read-only and returns an actual JSON `message` with `Cache-Control: no-store`:
`service_bot` is the configured Raven bot name (null when unset); `enabled`
contains boolean `generation`, `general_answer`, `view`, `wake` from the shared
closed-by-default configuration helper; `pilot.in_scope` requires the caller in
`assistant_pilot_principals` and enrollment in an `assistant_pilot_courses` course.
Out-of-scope students receive false. No principal/course lists or other config
are returned. Fixed fields are `status_protocol: "question-card-v1"`,
`reference_card_fields: ["text", "content"]`,
`viewer_method: "raven_chat_bridge.vault.view_answer"`, and
`contract_version: "assistant-bootstrap-v1"`. Mobile clients discover the bot
from this response. The viewer remains a separate student-session POST with its
own current authorization; bootstrap metadata grants no answer access.

## Configuration and assumptions

Existing site flags from repo-round4 are read directly: assistant_profile=a0, raven_chat_bridge_enabled, raven_chat_bridge_queue=ai_chat, assistant_files_queue=assistant_files, raven_chat_service_url, signed/production auth mode+authority, outbound/library/response keyring paths, assistant_generation_enabled, assistant_library_push_enabled, assistant_view_enabled, configured student roles/Student requirement and the existing indexing principal.

Additional explicit configuration required by this implementation:

- `assistant_identity_keyring_file`: read-only private JSON file `{"key_b64":"<base64 of 32 random bytes>"}`. Stable native pseudonym binding key; never send this key to RAG/Modal or rotate it without a binding migration.
- `assistant_vault_keyring_file`: read-only private JSON file `{"keys":{"<key_id>":"<base64 of 32 random bytes>"}}`. Keep prior decryption keys through their derivative expiry; no key is persisted in native SQL.
- `assistant_course_semesters`: native course ID -> approved semester ID. Missing/empty mapping denies.
- `assistant_manifest_pins`: exact `{"pins": VersionPins JSON, "deployment": Deployment JSON}` including frozen defaults, approved university workspace/deployment/regions/class and digests. Missing/unknown pins deny result/view.
- `assistant_authorization_mode`: **fresh_reads** by default; only other accepted value is **policy_locks**. Unknown values fail closed. Every scope, text/rerank, generation, delivery and view gate repeats native enrollment/publication/lesson/placement reads; no authorization cache. READ COMMITTED boundaries are reset after reconnects. Enrollment uses `get_value(for_update=True, cache=False)`; course and source use current `SELECT … FOR UPDATE`; bounded lesson/reference/File metadata uses `db.get_values(for_update=True, cache=False)` (Frappe `get_all` does not support that argument). Each native gate and its atomic ledger/card writes finish before the next gate or outbound HTTP; no inference/network under these locks.
- `assistant_policy_lock_coverage`: **false** by default; required only in **policy_locks**. That mode retains the coarse stable site shared/exclusive lock protocol and refuses missing locks/attestation. The flag alone is not evidence of coverage of raw SQL/db.set_value mutations.
- `raven_chat_bridge_enabled`: **false** by default; with `assistant_profile=a0` controls submission/outbox/control. `assistant_generation_enabled` defaults false and denies only the generation checkpoint permit (`unavailable` in frozen v2), independent of bridge acceptance/polling/delivery/view; it must not suppress outbox or terminal status delivery. The backend/gateway operator must keep its generation configuration OFF separately: the bridge does not transmit a new flag in the frozen JobEnvelope.
- `assistant_library_push_enabled`, `assistant_view_enabled`: **false** by default; independent library and viewer switches. Library also requires the bridge/profile flags.
- `assistant_tombstone_journal_file`: private persistent local journal path outside native DB rollback/restore; preserved by WP6.

A0 native catalog currently carries academic PDFs; courses without approved PDFs deny rather than fall back to exporting lesson bodies. A0 frozen JobEnvelope excludes history, images and private uploads; these are intentionally not added despite the broader architecture's future extended profile. Retention of original Raven messages remains native policy. All protected answer release is local and fail-closed. Real Frappe/Raven/Press performance and lock behavior are unverified in this sandbox.

Offline modern-web-guidance lookup was attempted using npx --offline and failed ENOTCACHED. No package was downloaded. The client uses native dialogs and textContent; browser behavior still needs commissioning.

## Commissioning fixes and remaining native risk

`fresh_reads` is deliberately a weaker concurrency guarantee than attested policy locks. Enrollment row locks serialize a concurrent native enrollment update/delete where available, and current publication/placement reads reduce the race. They do **not** prove coverage of every raw LMS/Raven/eye_college mutation, lock absent rows under READ COMMITTED, or make all policy tables and the network atomic. A raw mutation of another policy row can race reads within the single short native gate transaction; a change after that transaction may overlap an already permitted operation (permit start TTL <=1s). The next gate rereads and refuses revoked access. No claim of instantaneous distributed revocation, repeatable history, or serializable policy snapshots is made. If this residual window is unacceptable for a data class, use audited policy_locks or keep that class disabled. Real MariaDB concurrent tests remain a commissioning requirement.

`status.publish` maintains one metadata reference card per question/job/revision. Failed jobs set its fixed refused state; received/searching/generating/deferred/ready are rendered locally, with durable sequence and current native source/channel checks. Duplicate or stale statuses do not create or regress cards. Ready follows the atomic Vault write and publishes after commit. No answer, prompt, excerpt, source title or peer error text is stored in a status/card. The compatible general/status revision is documented in `contracts/assistant_v2/GENERAL_STATUS.md`; general is off unless `assistant_general_answer_enabled` is explicitly enabled with matching template pins. The frozen contract currently returns `unavailable` for a disabled gateway; `transport._control_response` also accepts the single known `failed/generation_disabled` status extension and normalizes it to that frozen code, after signature verification and before full structural/binding validation. Other unknown codes still fail closed. WP1/WP3/WP5 must unify the reason end to end; no frozen model/schema was edited here.

Before enabling a new artifact, run `bench --site <site> execute raven_chat_bridge.commissioning.selfcheck`. The same offline check is included in `commissioning.linkage_status.signer_selfcheck` and required by the strict linkage verifier. It imports the installed signer, matches the frozen library canonical vector from `contracts/assistant_v2/vectors/hmac.json` (bundled as `signing_vector.json`), signs the same synthetic request with current timestamps, verifies it through the installed SDK, and proves tampered bytes are refused. Historical timestamps are used only for signature comparison, never by weakening live freshness checks. It reports installed raven-service-auth/http-message-signatures/http-sfv versions, without reading site keyrings or making HTTP/Redis/DB calls. Expected reviewed versions: SDK **0.2.1**, signatures **2.0.1** (already explicitly pinned in bridge/pyproject.toml). Failure is metadata (`ok=false`), with no import traceback or credentials returned. This is an artifact commissioning probe, not a new web-worker startup hook.

The WP9 verifier keeps the configuration operator as System Manager. Native message positive/negative controls and bot cards are read using each authenticated student owner, since the operator is intentionally not a private DM participant. Cross-student reads/lists must still be refused/empty and missing positive controls still fail. No ACL or role escalation was added.

Operational work remains: publish/install the reviewed Press artifact and run the selfcheck on Python 3.14; persist container DNS through Press; rerun real canary indexing/job/checkpoints/refusal plus browser composer and log hygiene; investigate the prior maintenance-mode Session Stopped events; finish the third-host/resource/backup gates and approved university Modal deployment/pins. Local fixtures are not production evidence.

## Definition of done

- [x] Five native DocTypes and guarded ciphertext-only Vault.
- [x] Transactional small hooks, no after_request/network/RQ/provisioning in producers.
- [x] Dedicated control/files pumps, durable retry/fencing/receipts and signed wire fixture.
- [x] Five allowed session RPCs only; exhaustive baseline removal/replacement census.
- [x] Session live-authorized view, native DM/batch/non-AI isolation, no plaintext card/log/realtime.
- [x] WP2 portable/native tests and runtime lint/ratchet pass; Python 3.14 syntax compiles.
- [ ] WP1 inventory update / full cross-WP contract suite green.
- [ ] Updated shared auth wheel / packaged Python 3.14 bench installation / actual WP3 integration.
- [ ] Native SQL mutation coverage and real lock/privacy/performance/Press/Modal acceptance evidence.

## Every baseline whitelisted method and its replacement

| Baseline method | Replacement / disposition |
|---|---|
| `raven_chat_bridge.lms_access.authorize_lms_lessons` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.managed_visibility.get_user_list` | Removed per-student bot visibility/aliases; shared service bot + native private DM validator and member guard. |
| `raven_chat_bridge.managed_visibility.get_all_channels` | Removed per-student bot visibility/aliases; shared service bot + native private DM validator and member guard. |
| `raven_chat_bridge.managed_visibility.get_channels` | Removed per-student bot visibility/aliases; shared service bot + native private DM validator and member guard. |
| `raven_chat_bridge.managed_visibility.create_direct_message_channel` | Removed per-student bot visibility/aliases; shared service bot + native private DM validator and member guard. |
| `raven_chat_bridge.events.deliver_job_result` | Removed inbound callback; signed control response -> local Vault/card/receipt transaction. |
| `raven_chat_bridge.events.get_chat_history` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.rename_chat` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.set_message_feedback` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.record_chat_event` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.approve_memory_fact` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.forget_memory_fact` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.handoff_status` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.library_citations` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.library_citation_capability` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.library_citations_for_reply` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.library_relevance_for_reply` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.answer_completion_for_reply` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.get_assistant_panel` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.events.cancel_uncertain_handoff` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.lms_read.lms_catalog` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.lms_read.lms_lesson_content` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.lms_read.lms_file` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.api.native_browser_context` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.api.native_browser_submit_envelope` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.api.native_browser_pending_handoffs` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.api.acknowledge_browser_acceptance` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.api.save_browser_library_selection` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.api.native_browser_pdf_attachments` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.api.read_browser_private_pdf` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.api.native_browser_library_preference` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.raven_message_guard.send_message_with_attachments` | Removed RPC override; session before_request metadata/range-lock guard around native compose. |
| `raven_chat_bridge.ui_actions.approve_memory_fact_from_action` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.ui_actions.set_message_feedback_from_action` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.ui_actions.handoff_status_from_action` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.native_reader.resolve_native_source` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.native_reader.resolve_native_image_reference` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.native_reader.read_native_image` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.native_reader.native_history_window` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.native_reader.native_conversation` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.native_reader.native_history_page` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.native_reader.library_identity` | Removed inbound native read; local fresh policy gate / outbound control or files pump. |
| `raven_chat_bridge.stream_adapter.subscribe_active_streams` | Removed legacy browser/memory/feedback/stream/history path; A0 uses native DM, ID/status cards and vault.view_answer only. |
| `raven_chat_bridge.library_selection.prepare_library_selection` | Native current-user library_tree/save_library_selection; private uploads/status/deletion are disabled in A0. |
| `raven_chat_bridge.library_selection.save_library_selection` | Native current-user library_tree/save_library_selection; private uploads/status/deletion are disabled in A0. |
| `raven_chat_bridge.lms_entry.open_assistant` | Retained session RPC; fresh native authorization; A0 semantics. |
| `raven_chat_bridge.provisioning.ensure_assistant` | Unwhitelisted helper; lms_entry.open_assistant is the sole provisioning RPC. |
| `raven_chat_bridge.library_actions.library_tree` | Retained session RPC; fresh native authorization; A0 semantics. |
| `raven_chat_bridge.library_actions.library_private_files` | Native current-user library_tree/save_library_selection; private uploads/status/deletion are disabled in A0. |
| `raven_chat_bridge.library_actions.stage_private_library_file` | Native current-user library_tree/save_library_selection; private uploads/status/deletion are disabled in A0. |
| `raven_chat_bridge.library_actions.library_job_status` | Native current-user library_tree/save_library_selection; private uploads/status/deletion are disabled in A0. |
| `raven_chat_bridge.library_actions.delete_private_library_file` | Native current-user library_tree/save_library_selection; private uploads/status/deletion are disabled in A0. |
