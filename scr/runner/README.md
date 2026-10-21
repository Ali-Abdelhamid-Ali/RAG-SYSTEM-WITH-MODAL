# WP3 backend integration handoff

Only `POST /v2/bridge/control`, `PUT /v2/bridge/files/{upload_id}/parts/{part_no}`,
and the four retained operational health routes are mounted. No v1 admin/data,
browser, chat/history/memory, stream, callback, identity-reader or LMS-reader
route survives. `test/api_flow/test_retired_routes.py` checks the WP1 census.
`test/scr/fixtures/v2_test_retirement_map.json` records replaced legacy tests;
pure validators, models, HMAC and historical migration regressions remain.

## Runtime composition

`ExchangeService(session_factory, cursor_key=..., library=LibraryPush(...))`
serves typed requests, durable per-event acks, native checkpoints and sealed
results. `PermitService(session_factory)` implements WP1's PermitConsumer with
one current-time SQL CAS, immutable binding, current lease fence and single use.
`Dispatcher(session_factory, retrieval=..., text_store=..., gateway=..., pins=...,
deployment=...)` executes a bounded claim. No DB connection spans inference or
retrieval. Started/ambiguous generations become uncertain, with no auto-retry.
`python -m scr.integrations.raven_job_dispatcher` composes the worker from
`ASSISTANT_PIN_MANIFEST_FILE`, `ASSISTANT_GATEWAY_URL` and the separate
`ASSISTANT_GATEWAY_KEYRING_FILE`. WP4 supplies
`scr.stores.library.v2_runtime.build_ports(session_factory,permit_consumer,pins)`
returning `retrieval` and `text_store`. Missing adapters/configuration exit with
code 2; there is no successful empty process or legacy fallback.
`raven_job_dispatcher.run(dispatcher, stop=...)` also supports explicit composition.

The runner validates the configured base template pair, then selects the exact
grounded or general pair per answer before freezing the manifest and permit.
Production keeps `prompt.TEMPLATE_VERSION/TEMPLATE_DIGEST` in the base pin file;
negotiated `general-v1` uses the independent frozen `GENERAL_TEMPLATE_*` pair.
Model/tokenizer/image/embedding/reranker/policy-digest and approved deployment
pins remain explicit operator inputs. Per-job `policy_version` comes from the
bridge's `scope.policy_version` for stage hashes, checkpoint rows and prompt
manifest pins; generation mode must never replace native policy identity.
Fresh native gates still refuse changed policy versions. Strict gateway
deployment approvals remain independently enforced. There are no production region, account,
model-digest or secret defaults. Gateway owns tokenizer/context/budget admission
and consumes the generation permit at actual start. The optional
`HttpGenerationGateway` signs only HTTPS `/v1/chat/completions`, bounds raw
responses, validates sealed result metadata and never follows redirects.

API startup settings, in addition to the existing signed auth/Host3 SQL inputs:

- `ASSISTANT_RESPONSE_KEYRING_FILE`: response-only `result-write` keys. No such
  principal may be installed in the inbound keyring; key material is separate.
- `ASSISTANT_CURSOR_KEY_FILE`: private file, at least 32 random bytes.
- `ASSISTANT_FILES_KEY_FILE`: private JSON array of `{site,key_id,key_b64,status}`;
  32-byte AES keys, one active key/site; retiring keys decrypt old parts only.
- Metrics remain private and opt-in through `RAG_METRICS_*`; logs contain timings
  and counts, no prompts, chunks or token values. Trace/ambient LangSmith flags
  refuse startup. No browser docs or unauthenticated inference endpoint exists.

Replay storage requires AOF-always/noeviction plus INFO(server), TIME and EVAL
ACLs. The same atomic Lua operation verifies boot identity/continuity and reserves
its nonce. Fresh, restarted or flushed stores quarantine for **421 seconds**
(contract minimum 360s, conservatively covering TTL/future-skew boundaries).
This applies to every API process sharing the replay namespace. It is not a
claim that HA/AOF alone proves continuity. Auth wheel source version is 0.2.0;
WP7 must build/pin that artifact before bridge/gateway use the new allowances.

## SQL and file boundary

Head `20261022_assistant_v2` adds the four frozen outbox/permit/dependency tables,
plus `rag_derivative_texts` and `rag_library_tombstones`. Composite binding FKs,
binary ASCII comparisons, nonce uniqueness and explicit permit/result ceilings
are compiled and both migration directions are unit-executed with MariaDB DDL.
Live MariaDB upgrade/downgrade is still unverified in this offline sandbox.

Jobs/inbox acks/cursor sequence allocation reuse `rag_chat_jobs`. Catalog/part
staging reuses `rag_library_jobs`: `kind=v2-catalog,state=pending` is an ingestion
intent after complete digest verification; it is **not** index-ready. Raw parts
are AES-GCM encrypted in `v2_bytes`, with `v2_key_id/v2_nonce`; `LibraryPush.plaintext`
is a trusted decrypt capability. Part keys use the exact WP1 canonical hash.
Catalog tuples, digest, size, pages, upload and generation cannot change on retry.
Tombstones immediately fence staging/text; only WP4 may drain/purge/readback.

The text metadata table is keyed by `(site,dependency_id,version)`, with exact
resource tuple JSON, digest, generation, key/nonce/ciphertext, state and original
creation/expiry. The runner checks this SQL metadata before freezing dependencies;
copying text/results cannot extend the earliest retained input expiry.
`maintenance.sweep(session_factory)` purges expired questions/ciphertext/parts and
old derivative archives in batches of at most 1000 rows per table. The dispatcher
runs it every 60 seconds, meters errors and retries without stopping job dispatch.
V2 expiry commits before retired-table housekeeping. Retired retrieval results use
`recorded_at`; feedback/events use their real `created_at`. Retired memory has no
creation clock: set `ASSISTANT_V2_MIGRATED_AT` to the actual timezone-qualified
migration instant. Its entire frozen archive becomes purgeable after 30 days;
missing/invalid evidence skips it with a bounded metric/log reason. Never use the
Alembic revision's date as the production migration time. WP4
owns text/vector expiry, producer drain and purge readback. Tombstones never TTL.
Legacy feedback/memory/browser/retrieval tables are reversibly renamed
`retired_v1_*`; legacy work is cancelled/fenced, and its original accepted time
sets its retention deadline. Downgrade refuses while live v2 work remains.

## Requests outside this work package

1. **WP4**: implement `CandidateRetriever.search(question,scope) -> list[PromptDependency]`
   (metadata only, all candidates/neighbors, exact tuple filter) and local
   `rerank(question,texts) -> list[dependency_id]`; implement frozen
   `AuthorizedTextStore.read(permit,manifest,scope)`. Consume through injected
   PermitService before any decryption, using `stage_hash(...,'text-rerank',...)`.
   Populate the SQL metadata above, ingest pending v2 catalogs, enforce monotonic
   tombstones, and remove old imports in `stores/llm/medmo_chat_model.py`,
   `stores/library/evaluation_{runtime,entrypoint}.py` and legacy native/LMS paths.
2. **WP5**: inject authoritative PermitService and SqlResultSealer in gateway;
   accept frozen InferenceRequest at the private completion route; consume after
   admission at actual start; return only EncryptedResult. No prompt/token logs.
3. **WP2/WP7**: package/import the frozen contracts and auth wheel 0.2.0, pin the
   rebuilt wheel in root/bridge distribution manifests, and use the virtual
   response profile. API poll_nonce must equal its signature nonce.
4. **WP6**: compose the above adapters/worker, restricted SQL/replay/AES key mounts,
   approved pins/Modal deployment, maintenance cadence, independent tombstone
   restore journal and replay continuity quarantine. Generate all production keys.
5. **Orchestrator**: root inventory/boundary mappings must recognize
   `scr/{runner,exchange,permits}/**`, `scr/shared/assistant_v2.py` and the new ORM
   model. Do not refresh the baseline without reviewing those mappings and the
   inherited bridge pair regression. Root `test/conftest.py` currently insists on
   retired tables during MariaDB cleanup: change to active v2 tables in FK-safe
   order and delete preserved inbox/stream/permit/outbox rows between cases.
6. **WP1**: clarify retriable event refusals: frozen saved-ack semantics permanently
   preserve `upload_incomplete`/admission refusals for the same business key. This
   implementation preserves that rule; callers must not treat that ack as a new
   attempt after parts/capacity change without a versioned contract decision.

Scoped pytest is the executable acceptance boundary. Provider/native/live DB
endorsement, region approval and production deployment are not claimed here.
