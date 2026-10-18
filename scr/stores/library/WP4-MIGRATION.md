# WP4 integration and migration specification (no DDL execution)

The executable v2 path is `indexing_v2.TupleIndexPipeline` ->
`MediatedWriter` -> `QdrantBoundary`. Retrieval uses
`RetrievalContextBuilder`, then `EncryptedTextStore.read` (the WP1 port), then
`materialize_and_rerank`. Legacy version/course-only Qdrant operations and legacy
gateway retrieval dispatch are refused. Pure extraction/batching helpers remain.

## Physical schema and tuple projection

Collection names bind kind (academic/private), dense/hybrid, schema v2 and the
FULL SHA256 fingerprint of model digest, tokenizer digest, normalization and
dimension. A collection name/dimension match without artifact pins is not
compatibility. Provision only with the writer identity; readers never provision.
Use read-only Qdrant API credentials for the runner, write credentials only in
the mediated writer process. No ambient `RAVEN_LIBRARY_QDRANT_API_KEY` fallback.

Payload has exactly: tenant, resource_id, version_id (integer contract resource
revision), lesson_id, placement, semester, visibility, chunk_index, chunk_digest.
`tenant = tuple.site`; `visibility = tuple.kind`. Academic lesson/semester are
opaque contract IDs. Private lesson/semester are the sentinel `private`.
`placement = SHA256(canonical_json(complete contract ResourceTuple))`: this is
an opaque tuple tag, **not the native placement ID**. It binds omitted course_id
and private owner_pseudonym without adding fields to the requested allowlist.
All tuple fields (including placement_id) enter the tag. WP1/WP3 should confirm
this storage projection; the wire TupleFilter remains unchanged. No raw text,
titles, source names, native owner identities, page spans or emails enter Qdrant.
Native citations resolve from candidate.resource, never from model output.

## WP3 SQL adapters/tables required

WP3 owns all migrations/models; this file is a table specification only.

* `rag_encrypted_chunks`: tenant VARCHAR(255), chunk_id VARCHAR(128),
  tuple_tag CHAR(64), chunk_index nonnegative INT, chunk_digest CHAR(64),
  key_id VARCHAR(128), nonce BINARY(12), ciphertext LONGBLOB (GCM tag included),
  created_at_ms BIGINT, expires_at_ms BIGINT. Primary key (tenant,chunk_id),
  UNIQUE (key_id,nonce), index (tenant,tuple_tag), index (expires_at_ms), CHECK
  0 < expires_at_ms-created_at_ms <= 2592000000. Immutable inserts; duplicate
  retries compare original metadata/digest under SQL uniqueness, never overwrite.
  Cipher keys are separate mounted secrets; SQL/backup never holds the keys.
  SQLChunkRepository uses a committing Engine.begin context, executemany insert
  and one SELECT IN per authorized batch. Keep SQL echo/parameter logging OFF.
* Resource/placement catalog maps tuple tag -> full immutable ResourceTuple,
  resource generation and catalog revision; retain current native authorization
  as authority. Existing resource/version rows can supply this metadata.
* Writer ledger: durable monotonic tombstones for tenant/resource/version and
  placement, generation, state deleting/purged, fence, pause/drain/purge times.
  Unique in-flight operation token with generation, tuple set, fence and
  in-flight/unknown/completed state. Implement `WriterLedger` in
  `mediated_writer.py` with SHORT SQL transactions. begin_write checks
  tombstones and registers in-flight atomically against pause; check_write
  rechecks current state before EVERY batch. Pause tombstones first, drain
  counts old operations, delete all physical schema collections, count=0,
  purge encrypted chunks/cache dependencies, mark purged, resume other work.
  Deleted generations remain denied after resume and restart. Unknown writes
  from timeouts/crashes block drain; lease expiry is not proof of completion.
  Reconcile remote completion before clearing them. No SQL transaction spans
  Qdrant HTTP. Do not assert SQL fences transact with Qdrant.
* Implement `DerivativePurger.purge(scope)` for chunks/dependent retrieval
  caches and a TTL job (<=30 days). Logical authorization denial is immediate;
  physical cleanup is idempotent. Tombstone journal survives restore/rollback.
* Inject WP1 `PermitConsumer` into text store and context builder. It must
  compare complete binding/stage/hash/policy/consumer and atomically consume
  persisted grants using authoritative DB time, rejecting missing/used/expired
  state. Never use the object's shape or a process-local consumed set as grant.
  Scope dependency hash is SHA256(canonical_json(TupleFilter.model_dump(json))).
  Text/rerank hash is WP1 dependency_hash(PromptManifest); all candidates and
  neighbors must be in that manifest. Read/decrypt consumes before any SQL read.
  Text permit policy_version must equal manifest pins. Final prompt still needs
  a NEW generation permit after assembly; text permission grants no generation.

WP3 integration: replace old LibraryWorker/runtime construction and old
AuthorizedLibraryRetrievalService with v2 entrypoints; do not call retained
pure legacy prompt formatting as a source of unpermitted text. Disable legacy
runtime routes as assigned by WP1 RETIRED_ROUTES. WP7: runtime cryptography is
required (already available in the supplied venv), no ML runtime is needed.

## WP6 local retrieval HTTP contract

`scr/stores/embeddings/local_retrieval.py` specifies `/v1/embeddings`,
`/v1/hybrid/embeddings`, `/v1/rerank`. Separate local bearer credential,
approved origin, verified TLS by default, no redirects/fallback. Explicit
`allow_private_http` only on operator-approved isolated local network.
Bodies carry model/model_digest/tokenizer_digest and priority=interactive|batch;
embedding requests/responses also normalization=l2|none. Header
X-Raven-Priority repeats priority; body must control admission, not a spoofed
header. Response data has exact unique zero-based indexes. Echo artifact pins
on EVERY response; reject mismatch even at identical dimension. Hybrid rows
contain embedding and sparse_embedding={indices,values}; rerank rows contain
relevance_score. Embeddings <=16 texts, <=8192 tokens/text, <=16384 tokens/batch,
<=98304 bytes/request. Token planner uses exact pinned tokenizer when supplied,
otherwise conservative UTF-8 bytes+2. Client never downloads tokenizers/weights.

## Migration sequence and rollback

1. Kill-switch old readers/writers. Keep a trusted encrypted university snapshot;
   never export old raw-text Qdrant data to third parties or log payloads.
2. WP3 installs tables/ledger adapters, deploy distinct read/write credentials,
   restore/replay durable tombstones before opening ANY readers/writers.
3. Build authoritative old resource/version -> new contract tuple bindings in
   SQL. Missing lesson, placement, semester, tenant or private pseudonym denies
   migration; never infer these from legacy Qdrant labels. Unknown model OR
   tokenizer digest forces fresh local embeddings, regardless of dimension.
4. Provision ALL four v2 collections per schema. Use project_export only for
   fully proven compatible vectors; verify old text_digest then encrypt chunks
   through text store. Otherwise re-extract/re-embed locally with batch priority.
5. Publish through mediated writer, retaining SQL fences; full payload readback
   precedes SQL version-ready. verify_equivalence compares IDs/tuple metadata,
   chunk digests and vector values. Reconcile counts per exact tuple, tombstones
   and denied cross-tenant/semester probes. Exercise pause/delete/resume with a
   delayed write. Lost/unknown writes leave deleting, not purged.
6. Enable v2 read path after live native scope and text gates pass. Purge legacy
   collections/exports under retention policy after the rollback window. No
   alias may point v2 readers at raw legacy collections. A rollback disables
   the assistant; it never re-enables an unfiltered/raw-text legacy path.

Offline tests use real Qdrant local mode + SQLite table fixtures where useful;
real MariaDB/remote Qdrant/drain across processes and CPU throughput remain
integration/acceptance gates for WP3/WP6/WP10, not claims from unit tests.

## Exact remaining integration requests

* WP3: `scr/DB/models/rag_library.py` and a new migration under
  `alembic/versions/`: implement the chunk table, immutable tuple/catalog binding,
  durable writer slots/tombstones and expiry indexes specified above. Implement
  WriterLedger/DerivativePurger against those rows. The producer slot must cover
  ciphertext preparation AND embedding, not just the final Qdrant HTTP request.
  Pass `purge_boundaries` for ALL registered embedding schemas, including older
  schemas and both dense/hybrid profiles; missing schemas block purge completion.
  Final SQL index-ready publication MUST recheck current tombstone + job fence
  atomically; a successful vector readback alone is never an activation grant.
* WP3: `scr/integrations/raven_job_service.py`: wire `library.TupleIndexPipeline`,
  library.EncryptedTextStore/MediatedWriter and the metadata API exported by
  `library.retrieval_context`; inject a durable WP1 PermitConsumer and committed
  SQL connections. Remove old worker/neighbor/runtime construction. Derivative
  purge must invalidate local numeric caches (clear() is available); no cached
  vector/score grants access. Optional numeric caches default OFF at composition.
* WP6: `infrastructure/retrieval/app.py` (new) and
  `infrastructure/production/compose.yml`: implement the local HTTP contract
  above, pin artifacts at startup, mount a dedicated retrieval credential;
  mount Qdrant-write credentials ONLY in the mediated writer process. Runner
  receives read-only Qdrant credentials. No generation-key fallback.
* WP1: `contracts/assistant_v2/{models.py,rules.py,ports.py}`: confirm the
  storage projection of `placement` as the full-tuple tag, freeze scope_digest,
  and define pre-text manifest semantics. The current port requires a
  PromptManifest before plaintext is available: callers can supply a frozen
  stage manifest with a declared placeholder assembled_prompt_digest, then
  MUST obtain a NEW generation permit over the final assembled manifest. A
  dedicated TextManifest/dependency-set hash would make that distinction
  explicit. Also specify embedding-tokenizer/normalization and reranker-tokenizer
  pins in VersionPins (currently tokenizer_digest names the generation tokenizer).
  Local clients already enforce these retrieval pins independently.
* Orchestrator/unassigned inventory owner: `test/inventory/non_rag_inventory.py`:
  register MODULE_BY_PREFIX entries for encrypted_text, indexing_v2,
  mediated_writer, qdrant_boundary, reindex_v2, tuple_schema as `library`, and
  retrieval_v2 as `retrieval`. Add corresponding CLASSIFICATION_BY_PREFIX and
  authored-test references. The existing neighbor adapter retirement removes
  its old cross-slice imports, so these labels introduce no new module-pair
  regression in a read-only, in-memory ratchet simulation. Do not baseline
  away missing mappings. The pre-existing Bridge pair regression remains WP2's.

No source was changed outside scr/stores and test/scr/stores. No commit,
network request, installed dependency, production DDL or live inference was made.

* WP7: `requirements-api.txt`: declare `cryptography` directly for the AES-GCM
  runtime (tested here with installed version 50.0.2); include its Python 3.12
  production wheel in the offline build. No dependency was installed here.
* Skipped-test audit: callback-era MariaDB worker/index integration assertions
  now have explicit no-I/O refusal replacements in test_core/test_lms_sync.
  Remaining SQL-only tests still request the real MariaDB harness. No test was
  silently allowed to use SQLite as evidence for MariaDB fencing/constraints;
  SQLite only tests the new portable encrypted-chunk SQL adapter.
