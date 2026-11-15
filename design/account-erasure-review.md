# Account erasure candidate — review only

This branch ports the locally reviewed account-erasure candidate to its authoritative repository. It is not ready to merge or deploy and does not establish complete account erasure.

## Account-specific image evidence and retained shared provenance

The earlier unconditional `legacy_storage_evidence_pending=true` was not an account-specific finding. Status now reports historical storage as `unassessed` separately from inspected current data; absence of unbound SQL rows does not claim that no historical bytes exist.

Before reservation cleanup, and again before deleting SQL jobs, the worker checks key collisions across jobs/reservations. Only jobs rederived as `mobile_verified` from their durable turn are eligible for known-job image erasure. It reuses the existing key function and MAX_QUESTION_IMAGES, removes those exact keys and verifies their directory entries are absent with `lstat`, including expired files. A reserved image with no accepted job also verifies both its final key and reserved temporary file before storing `cleaned`. A silent/no-op unlink cannot produce successful evidence.

The existing SQL receipt records inspected jobs/keys, the actual root fingerprint when applicable, and unclassified-job count. Existing Raven manifests retain source tuples after SQL deletion. Unknown/orphan/NULL-epoch data are not silently attributed or erased; `account_deletion_complete` remains false. Filesystem changes precede SQL commit, so a failed transaction keeps the source rows for an idempotent retry rather than pretending to roll back removed bytes.

Creator/approver references on shared resources and another student's resources are retained and no longer block an unrelated private-data pass. The pass rejects crossed resource/version child bindings before CASCADE can remove another resource's job or search lease. Legacy jobs are scoped to the operation's site; memory rows with a known different site are excluded, while unscoped rows remain unresolved.

Supervisor validation after these changes: 495 selected offline tests and 47 subtests passed; two Frappe cases skipped in that run had passed separately earlier. The synthetic FK-enabled tests cover crossed children, preserved shared/foreign data and retries after physical unlink but failed SQL. No real student data, production process, Build or Deploy was changed.

## Packaged worker wiring (not activated)

The production Compose candidate includes an opt-in `retirement` service using the existing application image and originals/image volumes. It has no build, published port or egress-network attachment. Its explicit profile leaves it outside ordinary startup; naming the service explicitly also activates it, as documented by [Docker profiles](https://docs.docker.com/compose/how-tos/profiles/). No Compose command was run.

The dispatcher now mounts the same originals root required by its retirement/feedback barrier. The existing originals initialization adds the exact semantic-checkpoint directory with the same UID/GID and 0700 mode. Initialization and schema migrations must already be completed before the opt-in service is started. No replacement root is created by the retirement worker.

Supervisor validation for this wiring: 164 production-configuration/process tests passed using YAML anchor resolution and local tests. Docker CLI is unavailable, so this is not a `docker compose config` check, container start, live mount-identity test or production acceptance. The existing large Compose file was edited at its service/volume responsibilities to preserve release packaging rather than introduce a disconnected overlay.

## Provenance and validation

- Base: main `f02f2afb797fc9b8edcbb8793899d5c952e06b98`.
- All 294 Python files in the previously captured deployed-source manifest match this base byte for byte. This is not a fresh production-state check.
- The 39 captured Alembic Python files also match. Add the 11 new revisions as an overlay; do not replace historical migrations. The resulting revision graph has one head and no missing parent.
- Initial port: 35 existing source files modified, 50 new source modules, no source deletion. Tests are portable under `test/account_erasure`.
- Local validation in separate runs: 437 selected offline tests passed (47 subtests), two optional Frappe-worker tests were skipped in that general run and then both passed in a Frappe-enabled test environment, and all 47 library-core tests passed on a fresh native MariaDB 10.11.19 synthetic schema. The native database used a private Unix socket with networking disabled; it is not the digest-pinned production image. General tests blocked network sockets and disabled dotenv/LangSmith tracing. This total includes the earlier candidate and regression test counts; do not add those counts together.
- New source, migrations and tests remain at or below 150 lines. Some existing modified files exceed that limit; existing responsibilities were preserved rather than split during a provenance-only port.

Reproduce in an environment with the repository's test dependencies:

```sh
PYTHON_DOTENV_DISABLED=1 LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false \
EYE_COLLEGE_SOURCE=/absolute/path/to/eye_college \
python -m pytest test/account_erasure \
  test/scr/stores/access/test_identity_retirement.py \
  test/scr/integrations/assistant_mobile/test_files.py \
  test/scr/stores/library/test_storage.py \
  test/scr/test_main.py test/scr/integrations/test_raven_chat_app.py \
  test/scr/stores/library/test_worker.py test/scr/stores/library/test_core.py -q
```

`EYE_COLLEGE_SOURCE` is the local reviewed college app checkout for two cross-service contract tests. Without it those tests are explicitly skipped. The root pytest configuration blocks network sockets. SQLite, temporary bytes, ASGI test clients, subprocesses, synthetic signatures and fake external stores do not prove live MariaDB/Redis/Qdrant/Frappe concurrency or production behavior.

## What the candidate supplies

Identity-epoch binding for new work, scoped checkpoint ownership, durable upload/image reservations, a retirement operation/subject ledger, signed OAuth-revocation acknowledgement logic, cleanup progress and receipts, known Raven-message manifests, and recovery helpers for interrupted cleanup. The college-side companion remains Draft eye_college PR 156.

## Confirmed merge/deployment blockers

1. The signed `/v1/admin/oauth-revocations` route is now installed in both real application factories, independently of the shared app legacy-bridge flag. It atomically records an operation, subject fence and revocation receipt, then returns `revocation_acknowledged` with the exact body hash. Blocking SQL runs in the thread pool. The historical `/v1/admin/identity-retirements` endpoint authenticates then returns 410 without SQL; callers must explicitly migrate to the new contract. The old lower-level SQL helper remains internal compatibility code, not a route to complete erasure.
2. The explicit local process now connects dispatch, scoped library cleanup, known Raven acknowledgements and the SQL finalizer. It does not establish a complete production workflow. Independently attributable SQL can advance while unrelated unbound rows remain; mixed evidence still rolls back atomically. The resulting SQL receipt is partial and never releases the subject or proves full account erasure.
3. Ordinary request behavior changes before cleanup is invoked. The HTTP barrier is configured from the existing originals-root setting; new epoch/schema requirements affect private requests, uploads and jobs. The native job dispatcher now requires a real shared originals root. Validate both application factories, normal clients and all participating processes before activation.
4. New tables/columns require reviewed migrations before any affected runtime runs. There is no automatic migration or schema creation in this branch. No migration has been run on production.
5. Scoped legacy jobs/memory and their checkpoint prefixes now follow the existing nominal account-retirement policy described below. Jobless Raven inventory is being integrated in the companion candidate. Historical storage coverage, final identity/operation PII scrubbing and external trace retention remain incomplete; no partial receipt means whole-account completion.
6. Production volume identity, configuration, database concurrency, authenticated worker wiring and real account acceptance are not proven by the local tests.

## Source decisions

The repository's existing SQL purge, library storage cleanup and signed service-auth implementation are the primary compatibility sources. The candidate preserves historical data that lacks attribution rather than claiming its deletion. New identity scoping uses explicit evidence.

- SQLAlchemy transaction/savepoint ownership: https://docs.sqlalchemy.org/en/21/orm/session_transaction.html#using-savepoint
- LangGraph thread-scoped checkpoint persistence: https://docs.langchain.com/oss/python/langgraph/persistence

No production change, application Build or Deploy was performed for this port. Only disposable local test schemas were migrated during validation. Do not treat this document or a green test run as authorization to activate it.

## CI boundary for this review

The existing pull-request workflow builds an API image. The initial Draft commit uses `[skip ci]` so this review does not start that Build; no workflow settings or permissions are changed. All repository workflows are push/pull_request or manual, with release limited to version tags; no pull_request_target workflow was present in the reviewed base. Required checks may remain pending and this Draft is not mergeable on the strength of the local tests. A future authorized validation must run the required checks before merge.

GitHub's documented skip behavior: https://docs.github.com/en/actions/how-tos/manage-workflow-runs/skip-workflow-runs

## Mounted receipt acceptance

The real shared and standalone factories accept signed ADMIN receipts and preserve one operation/subject/receipt across independently signed retries. Tests prove exact body digest, wrong purpose and tampered body rejection, nonce replay rejection, conflicting identity rejection, clean failures for missing runtime/schema, and authenticated legacy refusal without calling SQL purge. The receipt confirms the sender assertion; it cannot independently prove that the sender revoked OAuth. The college sender must commit revocation and its outbox first. No cleanup worker or final completion is started by this endpoint.

## Explicit local cleanup-worker connection

`run_retirement_cleanup_batch` composes the existing retirement cycle and LibraryWorker under one live exclusive token. It requires a committed revocation receipt and exact active subject before cleanup. A separate `allowed_cleanup_job_ids` contract limits library claims to cleanup jobs only; the existing index/reindex allowlist semantics remain unchanged. No scheduler or cleanup HTTP endpoint was added.

Eligibility filters the matching private owner/epoch/resource/version and due pending or expired-lease jobs before applying the limit. Tests cover a lower-ID deferred/actively leased job followed by ready work, so it cannot hide ready work behind the limit. Shared, legacy and other-owner originals remain; unrelated index/LMS jobs are not claimed. Failed SQL completion after unlink retries idempotently while the subject remains fenced. Closed or forged barrier tokens are refused before cycle effects.

The limit bounds library job claims only. Existing upload, image and semantic/checkpoint scans are not globally bounded by it, and no overall time or transaction-size guarantee is made. Live MariaDB concurrency and full-store completion remain unproven. The explicit function is not activated on production; legacy and historical storage coverage remain pending after the scoped SQL pass.

A cross-service test now uses the actual college RevocationDelivery, SignedAdminHTTP and AdminRevocationSigner against the real standalone assistant app, with temporary SQLite and synthetic keys. It checks durable receipt/idempotency and that a wrong response reference/hash is refused even with HTTP 200. It does not prove OAuth revocation or a real Frappe commit.

## Mounted known-Raven-reference exchange

Both actual application factories now install signed ADMIN POST routes `/v1/admin/raven-manifest` and `/v1/admin/raven-removal-receipts`, independently of the legacy bridge flag. They reuse the existing configured retirement barrier and refuse missing runtime/barrier/schema with fixed unavailable errors. Export and receipt SQL execute away from the ASGI event loop. This does not enable any cleanup scheduler or replace the old 410 refusal.

The actual college RavenManifestClient and RavenRemovalDelivery exchange paged job-reference manifests and signed receipts with both actual ASGI factories in local tests. The page limit bounds response items, not the total underlying manifest scan. A receipt covers only known physical/unclassified references, never all Raven content or whole-account erasure. Historical/jobless content remains unresolved; the installed Raven User lifecycle code preserves messages/channels after Raven User removal and reuses a DM by participant names. Therefore current membership/name/timestamp alone does not establish a historical account epoch; this source behavior does not prove that account-name reuse actually occurred.

After a real local SQL-finalizer pass, an independently signed retry of the identical prior acknowledgement is accepted from the stored receipt without reconstructing deleted job rows. This requires the same operation binding, active subject, manifest digest and exact original body hash; it creates or changes no receipt. A newly valid same-site ADMIN key may authenticate the retry without overwriting the original receipt metadata. Changed bytes/owner/epoch/digest, reused nonce, missing receipt or a released subject are refused. This is not final account completion and does not release the fence.

## Historical migration correction and real MariaDB verification

A fresh MariaDB upgrade initially failed in the applied 20261014 identity boundary: new retirement tables had been added to its historical IDENTITY_COLUMNS input, so it reflected a future checkpoint table before that table existed. Restored the exact original nine historical bindings and kept the five new retention bindings only in ACTIVE_IDENTITY_COLUMNS. No applied migration file changed, and current purge/clear/retain rules remain the same. Golden tests import the actual historical revision and verify that it reflects no future table; structural ownership tests still compare the active registry against ORM metadata.

After the fix, the 47 library-core tests ran successfully from a new synthetic schema through Alembic head on the already available native MariaDB 10.11.19. The guarded schema name, synthetic-only sentinel, schema-limited user and private Unix socket were used. The owned temporary process was shut down and its data and credentials removed. This proves the tested migration/SQL paths on that local patch version, not production-image equivalence or live Frappe/Redis concurrency.

The optional `test/account_erasure/test_frappe_worker_pipeline.py` test requires both EYE_COLLEGE_SOURCE and FRAPPE_TEST_SOURCE plus an interpreter with both projects' test dependencies. Its helpers contain no private paths. In a separate process the two cases passed through actual Frappe worker functions and after-commit queue callbacks, real signed mounted RAG endpoints, SQLite and temporary bytes. No revocation ACK or Raven Completion is forged by the fixture. It covers the callback sequence and retry after a remote commit but failed local receipt save; Frappe transactions/metadata are stand-ins, not a running site. The RAG library-cleanup function remains an explicit separate step; no automatic whole-account scheduler was activated.

## Scoped progress and recovery review

The explicit `scr.stores.access.retirement_process` composes existing stores and a retry loop using existing absolute storage roots. It refuses unavailable roots rather than creating replacement storage. Production process wiring and historical root coverage remain unproven. The signed ADMIN status endpoint reports partial receipts and pending legacy/storage coverage, with `account_deletion_complete=false`.

Resource reconciliation is limited to the fenced operation's private owner/epoch, with no active version or live search lease and no undeleted version. It reuses the existing resource finalizer, allowing a resource with no jobs or an interrupted tombstone transition to progress without running a global reconciliation. Other owners, sites, epochs, shared resources and unrelated indexing work remain outside this cleanup.

The companion college worker now prepares the current User/Raven profiles and a fixed photo-manifest set after the known Raven acknowledgement. Its photo completion proves only receipt-backed removal of those File rows; shared bytes are retained. Local recovery scanners exist but no production scheduler is installed. Full account completion, unresolved legacy ownership, historical/jobless files and final identity retention remain separate unresolved acceptance requirements.

Student-feedback delivery now uses the same shared worker barrier from candidate binding through claim, owner lookup, export and settlement. It rejects a changed owner before export; the dispatcher passes its existing barrier to the maintenance context. Local interleaving tests prove that the exclusive cleanup cannot run during an in-flight synthetic export, and a fenced subject cannot export afterward. A separate SQLite test with foreign keys enabled proves that deleting the attributed job cascades only its feedback events, preserving a legacy job and its feedback. No external exporter was contacted.

Latest supervisor validation for this delta: 483 selected offline tests and 45 subtests passed; two Frappe-dependent tests skipped in that run and both passed separately with the college/Frappe sources configured. College validation separately passed 204 pure tests and 21 File/Raven-photo cases. These counts describe different runs and must not be added to the earlier totals. The new Python files stay within 150 lines; existing application factories, the dispatcher service and their large test files were changed only at existing integration seams, rather than being restructured during the erasure fix.


## Installed Raven coverage audit — 2026-11-15

Read-only source capture was matched to the college container before and after the capture (13 allowlisted AI/DocType source files, 139,535 bytes). Aggregate-only SQL used a read-only transaction, a two-second per-statement bound, rollback and the same pinned container check. No message bodies, account names, file bytes, tokens or credentials were returned; no student data or server configuration changed.

The observed site has 3 native AI bots, 56 native AI threads and 196 messages inside those threads. Of those threads, 32 have roots in a private non-self DM and 24 have roots outside that scope; every counted thread has an existing root and parent. These site totals are not per-account ownership evidence and cannot be added to RAG-job totals. There are 19 direct-message channels, 5 direct-message messages with file/thumbnail fields and 5 File rows attached to Raven Message (the latter two counts do not establish a one-to-one match).

No file/thumbnail field was present in the counted native AI-thread messages, no private File row matched their primary file fields, and no nonempty openai_thread_id was found. These are narrow current-database observations, not proof that all historical/provider storage is empty. In particular, URL-only content, removed references and external-provider objects were not exhaustively inventoried.

The installed sources at raven/ai/ai.py create AI threads with channel_name equal to the root-message ID, is_ai_thread/is_dm_thread set and a thread_bot reference. The current candidate groups only authenticated RAG job references and rejects AI threads; consequently, its known-reference receipt does not cover the separate native private-AI thread path. Native Raven DM reuse and Raven User removal semantics also prevent assigning all historical rows to an incarnation solely by name. No automatic historical reassignment or native-thread deletion was introduced by this audit.

The installed raven/ai/handler.py can create a private File without an attachment and then send its URL. However, the existing college _candidates implementation already discovers unattached Files when both the inventory entry author and File owner equal the student, every attachment field is empty, and file_url exactly matches the known message primary URL. Do not add a duplicate cleaner or describe every unattached file as an implementation gap. Bot-owned outputs, unknown/jobless messages and private AI-thread coverage remain separate scope questions. The observed native-AI file-field count is zero, so a new provider-output deletion subsystem is not justified by these observations.

Next implementation must establish the account-bound private-message inventory outside RAG jobs and integrate only its proven subset into the existing receipt-backed cleanup. Do not classify the 24 threads outside non-self DMs as all public or all private; leave them unchanged until their actual scope is established, and preserve all unrelated/shared records; do not turn their existence into a global blocker or silently broaden the configured assistant identity. Full-account completion remains false, both candidate PRs remain Draft, and no issue is closed from this source/aggregate audit.

Focused supervisor recheck for these source findings: 11 existing file-candidate, private-scope and thread-plan unit tests passed. They confirm the tested current resolver/scope behavior with synthetic query results; they do not validate native-thread erasure or live locking. No new cleaner was added for a condition already covered by the existing resolver.

## Actual configured assistant and legacy private-library correction

A further read-only cross-host identity match used only FRAPPE_REST_ASSISTANT_USER from the pinned assistant container, then parameterized aggregate queries on the pinned college container. The identity value was retained privately, not printed or committed. The configured assistant has **zero native AI bot records, zero native AI threads, two non-self DM channels and five file-bearing DM messages**. None of the site's 32 native AI roots in non-self DMs belonged to this configured assistant. Their existence does not establish a blocker for this application's configured assistant, nor authorize deleting the other bots' content.

The library already defines a different rule for legacy private rows: LibraryActor.owns_private_epoch accepts a NULL epoch for the current holder of owner_user_id; the same rule is used by lists, private access and deletion requests. The existing tools/library_backfill_identity_epoch.py binds those rows to current Frappe User.creation. Treating every such private row as unassignable in retirement contradicted that product policy. The correction reuses that policy, not a new claim of cryptographic historical attribution.

The old tool and retirement now share bind_unbound_private_resources. Retirement invokes it only for its own private owner under its live exclusive barrier, active subject and committed signed revocation receipt. It changes only NULL epochs, preserving public rows, other owners and already-bound different epochs. Binding and cleanup-job staging share one transaction; staging failure rolls the binding back. The existing version/worker/original-sharing/semantic/finalizer paths then use their ordinary exact-epoch checks. No all-owner backfill command was run. Jobs and memory use their independently established nominal retirement contract below.

Advanced nonterminal phases can return to cleaning when newly bound resources require work. A corrected retry condition prevents the normal process's retry_failed=True from incorrectly re-running staging on library_jobs_completed/semantic_swept/known_checkpoints_swept with no new binding. An operation already at sql_pass_completed still replays its stored partial result; this delta does not reopen an old SQL-completed operation to process subsequently discovered NULL resources. This matters when upgrading an already activated older candidate; no such candidate was activated in this work.

Supervisor verification after the retry correction: **503 selected offline tests and 50 subtests passed**; the two Frappe-dependent cases skipped there both passed separately with the actual companion sources configured. The existing backfill suite separately passed **3 tests**, including its **2 guarded native MariaDB 10.11.19 cases** after Alembic head on a fresh synthetic schema. Temporary-file tests exercise the existing cleanup worker, actual original unlink, scoped semantic checkpoint removal, rollback/retry and shared-original retention. Qdrant is a test double; these checks do not prove live production services or full account completion. No production rows, server schema/configuration, application Build or Deploy changed.

## Nominal legacy jobs, memory and checkpoint coverage

The pre-existing identity-retirement helper and active ownership registry explicitly purge account-owned jobs and memory by the API-confirmed nominal identity. The candidate previously treated every NULL incarnation as globally unknowable, contradicting that existing product contract. This correction applies only to the exact current owner and site under the live exclusive worker barrier, active retirement subject and committed revocation receipt. It does not establish cryptographic historical-incarnation proof or authorize deleting known different epochs.

Legacy job binding occurs before the first Raven manifest, image cleanup or destructive SQL. It refuses late binding once a prior manifest/receipt exists, rejects inactive operation states, and rolls back with manifest staging. SQL collation aliases are filtered by exact persisted identity before updating or deleting selected primary keys. A SQL-completed operation replays its stored receipt without attempting to recreate its manifest.

Legacy conversation state is not assigned a fabricated epoch. Only exact owner/site NULL rows with the canonical historical channel provenance key are eligible. Their derived v1 checkpoint prefixes are swept with the v2 prefixes, and SQL removal requires each prefix receipt. The checkpoint adapter checks schema presence without setup or DDL: all three tables absent records absence for the scoped prefix, all three present uses the existing thread deletion and absence check, and a partial schema refuses progress.

Read-only execution of the candidate schema-presence method against the pinned assistant engine found all three checkpoint tables absent on MariaDB **11.8.9**. This proves that current engine's metadata result only, not historical roots or deletion of a populated native checkpoint store. No setup, schema creation or checkpoint deletion was run there.

Supervisor validation: **517 selected offline tests and 52 subtests passed**, with two Frappe-dependent cases skipped. The companion's newer inbox contract initially exposed a fixture-scope failure; after correcting that fixture without weakening product checks, the two original callback cases and three canonical inbox recovery/drift cases **all passed separately**. They use real signed ASGI endpoints, temporary bytes and fake Frappe/SQLite transactions, not a live Frappe/MariaDB site. The independent code review found no new blocker in this job/memory/checkpoint delta. These are local checks, not production activation or full account-erasure acceptance. All newly added Python modules stay within 150 lines.

## Private trace writer and unresolved transport outcomes

Read-only provider verification resolved the configured LangSmith project and found current root traces matching the approved test student's derived student/conversation pseudonyms. The comparison covered that student's 112 answer jobs and matched 66 roots; it did not use a truncated recent-root sample. Account identifiers, run IDs, project names, keys and content remain private. This proves an external data path that must be reconciled before account completion; it does not prove complete historical/project coverage or authorize deleting the real test student's records in a probe.

The existing asynchronous answer and private-ingestion exporters previously ran after their dispatcher's subject barrier was released. Private delivery now takes the existing subject barrier, reloads current job identity, and keeps the lock until synchronous delivery returns. Private ingestion derives site/epoch only from the matching private upload reservation/resource and revalidates after taking the lock; missing or conflicting attribution drops optional telemetry without changing the library content or user journey. Public/LMS telemetry retains its previous path.

The private LangSmith client is independently configured without SDK batching and rejects hidden Python/Rust/compressed/OTel/buffered delivery modes before writing. A per-attempt marker on the existing shared barrier volume is fsynced before the first external request, scoped by site/owner/epoch and a fingerprint of endpoint/project/credential. Partial delivery, timeout or crash leaves `unknown`; only successful synchronous creation of every run writes `accepted` atomically. Accepted records are retained for reconciliation, not treated as deletion receipts. Credential/project changes require explicit reconciliation of the previous scope. The local attempt ledger is not yet consulted by the retirement coordinator, so this candidate does not currently prove that unknown attempts block SQL cleanup or completion.

The standalone trace-removal primitive checks an independently supplied project/root/job/student-pseudonym binding, enumerates a bounded trace tree and its feedback, uses the provider's documented nonempty exact-project trace deletion, then re-reads for absence. Its `absent` result covers the queried root/tree now, not unknown historical feedback or whole-account erasure. It does not authorize its own target, persist an inventory, reconcile attempt markers or integrate with the coordinator/SQL finalizer. Those are required next integration steps, including retaining run identifiers before library/job SQL is removed. No existing student trace was deleted.

Primary contracts: installed LangSmith SDK synchronous `_create_run_non_batch` and transport behavior; the canonical [delete-runs API](https://docs.langchain.com/langsmith/smith-api/run/delete-runs) for `POST /api/v1/runs/delete` with `session_id` and `trace_ids`; [purging guidance](https://docs.langchain.com/langsmith/data-purging-compliance) for asynchronous deletion/readback limits. Read-only OpenAPI from the configured provider confirms that route and a separate `/api/v1/runs/delete/traces` ABAC operation. The candidate selects the documented canonical route, with no fallback to the other authorization path. No unsupported SDK `delete_run` method or empty deletion list is used.

The supervisor's live, synthetic-only provider probe saved its random root/child/feedback references privately before any IO. Creating the root was refused with `LangSmithRateLimitError`; no child or feedback creation was reached. A read-only inspection found no records for those exact synthetic IDs. A subsequent nonempty exact-project deletion request for that absent synthetic root returned **HTTP 202**; readback remained empty. The pinned container stayed unchanged. This demonstrates acceptance of that specific absent-ID request, **not removal of an existing trace, feedback cascade, completeness of historical inventory, or a physical-deletion guarantee**. The failed creation test remains open; no real student's data was used as a substitute.

Supervisor verification of trace/ledger/fence/library/regression tests: **379 passed and 25 subtests passed**, with **4 native loader database cases explicitly skipped** because that suite had no configured disposable schema. Those cases were not replaced by the separate college locking tests. Independent source review found no additional blocker in this limited candidate; provider behavior and end-to-end account completion remain untested. New Python modules and tests remain within 150 lines; existing large exporter/dispatcher files were changed only at their existing integration seams. No server runtime/schema change, Build or Deploy occurred.

After committing the trace candidate, the selected retirement/regression suite passed **531 tests and 52 subtests**, with its **5 Frappe-dependent cases skipped** (all five had separately passed with companion sources configured). These are separate runs and their totals are not added. The canonical endpoint adjustment then passed the four focused removal tests; it was not exercised against the provider.


## Terminal protocol candidate — 2026-11-15 (not deployed)

The later candidate supersedes the earlier statement that terminal integration is absent. The signed ADMIN status endpoint now issues a readiness digest only after current SQL, Raven acknowledgement, trace inventory/removal receipts, cache-drain evidence and owned-content absence agree under the exclusive subject barrier. Even an empty job manifest requires the College acknowledgement; it cannot bypass jobless conversations/files.

College commits its disabled opaque alias and local erasure receipt before sending `/v1/admin/retirement-completions`. RAG revalidates readiness, remaps retained library/fact provenance, prunes only that operation's raw ledgers and subject, and commits a minimal `finalizing` tombstone. Accepted trace-attempt artifacts are then removed by their persisted opaque scope. Only a subsequent committed `complete` receipt returns `account_deletion_complete:true`. Interrupted unlink/SQL completion is retryable without reconstructing the raw owner. Unknown delivery attempts still refuse completion. Replayed commands must match the exact signed body digest, including the retained alias.

Epoch-aware admission also fences image reservations, job claims, HTTP work, trace exports, feedback and cache writes after operational-ledger pruning. Existing NULL-epoch jobs are not guessed or rebound. Aggregate read-only inspection found no currently eligible generation/delivery backlog or failure notice (both the default one-hour and conservative 24-hour windows); this is a point-in-time observation, so activation must recheck it before changing workers.

Deletion selection for resources/reservations/checkpoint ownership and library cleanup/reconciliation now verifies byte-exact owner/site/epoch after locking candidate rows; SQL collation alone does not authorize deletion. Shared content and known other incarnations/sites remain protected.

Supervisor validation on the working candidate: **460 selected offline tests and 66 subtests passed**, with 10 source-dependent cases skipped in that invocation. A separate connected College-client/RAG-factory and worker run passed **7 tests and 4 subtests**; these overlapping totals are not added. Synthetic MariaDB 10.11.19 tests exercised the two new migrations, stale-RR/current-locking-read denial, terminal interruption/retry, transaction rollback and byte-exact deletion protection. These are not a full migration-chain replay or a production test.

The companion Frappe test found a real wrapper-signature defect: the public `frappe.rename_doc` wrapper does not accept `ignore_permissions`; the College helper now calls the supported installed `frappe.model.rename_doc.rename_doc` implementation. Its actual-framework acceptance is recorded with the College candidate, rather than inferred from mocks.

No schema/runtime activation, real-student erasure, mobile Build or Deploy is proved by these results. Provider readback remains API-observed absence under the documented asynchronous deletion contract; the failed synthetic creation probe is not evidence of an existing trace/feedback deletion. New Python modules remain within 150 lines; existing large factories/dispatcher/test files were changed at their existing seams without unrelated restructuring.


### Retirement process configuration correction

Read-only activation review found that the opt-in Compose worker disabled export and lacked the provider env file, pseudonym-key/CA volume and outbound route, while completion requires provider cleanup. The candidate now composes a synchronous cleanup-only client independently of export state, reusing the endpoint/project/key validators and the writer's project fingerprint. It creates no exporter or sink and sends no spans. The three export/ambient flags remain false. The profile reuses existing app/LangSmith env files, read-only app secrets and the same egress network as the API/library; it exposes no port and creates no new network. These are candidate changes, not production configuration writes.

For the configured deployment with historical provider traces, cleanup credentials are mandatory when explicitly starting retirement. Missing API or pseudonym credentials refuse startup before cleanup, instead of allowing a partial erasure that can never obtain its trace receipt. The source env is not mutated; missing-credential refusal and client/engine cleanup on failure are tested. This is not a claim that provider credentials are optional for this worker.

The installed RAG release remains f02f2afb with Alembic 20261109_owner_epoch; the reviewed deployment mechanism ships immutable release images, so the new worker cannot run from that existing image. The College site also lacks the candidate's 16 deletion DocTypes, administrative endpoint configuration and several required supporting indexes. Runtime activation therefore needs a separately authorized backend image/release and scoped schema/configuration procedure; the current no-Build constraint remains in force. No live account-deletion Issue existed in the aggregate inspection; due confirmations cannot be counted from a table that is not installed.

MariaDB 10.11.19 synthetic downgrade testing also exposed error 1118 when the instant-DDL metadata budget was deliberately exhausted before dropping `rag_chat_jobs.owner_identity_epoch`. The failed DROP did not remove the column. Automated Alembic downgrade is not the approved rollback procedure; this stress case does not prove the newer revisions can downgrade under metadata exhaustion. No corrective operation was attempted on production.

### Post-write authorization regression

The expanded local suite exposed a missing authorization recheck between writing an original and accepting its version/index job. The retirement subject fence prevents a concurrent identity retirement, but does not establish that a course grant remains valid throughout file I/O. Staging now calls the existing fresh-actor callback again after the write and before repository mutations, using the returned actor for both mutations in the same transaction. The existing replay check remains unchanged.

The synthetic grant-revocation test passes before the write, refuses after bytes exist, and verifies no original, resource, version or index job remains. The only remaining filesystem artifact must be the known per-version `.locks/<UUID>.lock` inode; deleting that persistent lock would undermine concurrent locking. The three focused library/browser files passed 91 tests, with one native MariaDB case skipped in that invocation. Independent source review found no confirmed cleanup/replay regression; external-network concurrency and production activation were not tested. The existing large API module was changed at its staging seam rather than split incidentally for this fix. Architecture acceptance and the backend release remain outstanding.

### Transaction ports and current schema readiness

Absence proofs, shared creator/approver remapping and SQL finalization now receive explicit transaction-scoped slice ports. The answering adapter proves job provenance from immutable evidence keys; retrieval and conversation retain their own evidence models. The coordinator still owns transaction/receipt state, and the adapters neither commit nor open replacement sessions. Independent review compared ordering, exact scope, mixed/NULL epochs, unlink retry and terminal replay against the preceding implementation. The combined erasure/API-flow/main group passed 550 tests and 66 subtests, with 102 source-dependent/native cases skipped; these overlapping results are not added to earlier totals. Native MariaDB has not been rerun after the ports refactor.

Runtime/evaluation/preflight now require the actual candidate head `20261115_retire_completion`; readiness also checks the three mandatory identity-retirement tables and mapped columns plus the jobs/memory epoch columns. A correct revision string alone cannot satisfy those checks. Metadata checks do not prove data correctness or constraint equivalence. Separately, before the transaction-port refactor, the full Alembic group passed 172 tests, including 60 real isolated MariaDB cases with no skips; no historical migration file was modified.

The broad CPU diagnostic still has unresolved regressions, and the architectural ratchet still exceeds the original baseline. No baseline budget was raised. This draft is not ready to merge or activate; skipped CI/image work is not a green CI claim. Existing large route/factory/test modules were updated at their current seams, while new modules stay within 150 lines.

Coordinator cleanup stages now use explicit library, image and checkpoint cycle adapters, validated before acquiring the exclusive barrier. The coordinator retains transaction/state order; the unused answer-evidence facade was removed after its mixed-epoch, pagination and rollback tests were moved to the actual slice adapters. Independent source comparison found no confirmed behavioral regression. The selected combined group passed 551 tests and 66 subtests with 102 skipped; four extra business-slice cycles still remain against the unchanged zero-cycle baseline, so this is not architectural acceptance. Native MariaDB has not yet been rerun after this refactor.

A subsequent private native probe passed 13 selected cases on actual MariaDB 10.11.19 with no skips: finalizer/shared/NULL scope, rollback/replay, mixed epochs, unlink failure/retry, terminal interruption/retry, real case-insensitive collation and post-snapshot tombstone denial under `REPEATABLE-READ`. It reused actual production functions/ports with an Alembic-migrated synthetic fixture and the original empty synthetic trace provider; it did not test a live trace service or every SQLite case. The owned schema, user, credentials and local server were removed after sentinel and connection checks. The broad CPU run separately reported 9,118 passes, 64 failures and three setup errors; dependency/environment and baseline attribution remain under review, so it is not a passing full-suite result.

HTTP admission and current-account evidence now have separate injected contracts. The configured-protection marker survives a missing adapter, and the shared inbox/native-HTTP message check refuses missing current evidence rather than accepting an unbound message. The previous inbox path is a compatibility re-export of the same check. Independent source review covered freshness, no-effect retry and response-lifetime release. The coherent local erasure/API-flow/main/provenance/inbox group passed 586 tests and 66 subtests with 102 skips; the native probe above predates this injection change. Pure provenance hashing was moved without altering persisted UTF-8/length-prefixed bytes, epoch keys or error compatibility; golden vectors were captured from the preceding implementation before extraction.

The broad diagnostic's TLS groups subsequently passed all 92 tests using the already installed OpenSSL 3 executable through a per-process PATH, with no source/trust/global-setting changes. Installing the declared CPU test dependencies in the private venv resolved the separate 103-test image/tokenizer/observability group. A documented source archive of deployed-base commit f02f2afb reproduced the selected tooling/recursion failures under the same local Python 3.14 environment; this does not attribute every broad-suite failure to that base. Production images target Python 3.12, and whole-suite/architecture acceptance remains unproven.

Feedback delivery now receives an immutable job-binding projection. Independent review verified that candidate selection and the locked recheck retain the same joined SQL, predicates, ordering and transaction; claim/export/settle and barrier lifetime remain in the worker. The coherent erasure/API-flow/main/library/provenance group passed 686 tests and 66 subtests with 149 skips. Existing lightweight imports were consolidated without loading torch/transformers/sentence-transformers/onnxruntime in fresh pre/post import probes. These results do not replace the skipped native cases.

The model facade no longer re-exports the new slice-owned receipt types; Alembic and metadata contract tests register them explicitly. Cold-process metadata snapshots before/after match all 36 tables and every column. Independent review caught an import-order dependency in the ownership test; explicit registration fixed it, and its standalone seven-test file passed. No model definition, schema or migration changed in this registration cleanup.
