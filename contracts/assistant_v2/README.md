# Assistant v2 — frozen A₀ contract

Status: frozen wire baseline for WP2–WP5 at architecture revision `repo-round4`
and `round5-addendum-modal`, source baseline `06b2753c`. This package is a
specification and reference validation library, not an authorized runtime.
Changes to wire fields, hash rules or purpose ownership return to WP1 for a
versioned compatibility decision. No runtime imports from `scr/` or `bridge/`.
Python ≥3.12, Pydantic v2; standalone JSON Schemas use draft 2020-12 and local
`$defs` only. Unknown fields and unknown contract versions are refused.

Read [OWNERSHIP.md](OWNERSHIP.md), [AUTH.md](AUTH.md), [DDL.md](DDL.md),
[DDL.sql](DDL.sql), [RETIRED_ROUTES.md](RETIRED_ROUTES.md). `models.py` defines
wire types, `rules.py` pure hash/binding/limit reference checks, `ports.py`
service boundaries. `schemas/*.schema.json` are generated and checked for drift.
Schema validation is structural; relational checks in the typed module and the
state/security checks below are mandatory as well. Schema-valid is not a grant.

Phase-2 metadata revision **`assistant-v2-phase2-v1`** is specified in
[PHASE2.md](PHASE2.md): private resources, sanitized images, bounded history,
memory/revocation, immutable selections and per-feature closed refusals. Its
ten additive schemas and separate registry do not change A₀ wire bytes/hashes.
Every capability defaults off, including under `profile="extended"`; the legacy
extended label refuses deferred inputs. Runtime transport/Vault adapters and
Phase-2 acceptance are downstream work; this revision opens no feature/route.

## Deployment capacity revision: assistant-v2-deployment-v1

The `Deployment.revision` discriminator versions the capacity projection. Defaults
remain warm-floor min1/max4, buffer0 and concurrency1. `max_containers` accepts
1, 2 or 4 and `min_containers` accepts 0 or 1 only under the manifest's explicit
`min0-snapshot-wake` policy and nonempty `cold_start_approval_version`.
Warm-floor requires min1/max4 and an empty cold-start approval. The independent
`approval_version` remains mandatory. Gateway compares the values and both
approvals against the locally approved manifest; a wire assertion grants nothing.
Unknown revisions, policies, noninteger capacities and unapproved combinations
are refused. The opted-in projection includes revision/policy/approval in the complete
dependency hash and therefore result AAD. Legacy warm-floor serialization stays
byte-identical (omitting these three default fields); its min1/max4 values remain
hashed. Capacity changes require new permits/results. Rebuild app/gateway plus
the Press Bridge mirror together. The outer `assistant-v2` transport is unchanged.
Reproduce Phase-2 vectors with
`python -m contracts.assistant_v2.vectors.build_phase2_vectors` after base vectors.

## Control exchange

1. Session-authenticated native entry creates/reuses the student's private DM
   with one service bot. Client accepts only `ClientSubmission`; identity, site,
   channel/source binding and revision derive from the session/native source.
   Any client owner field is refused, even when equal to the session identity.
2. The message transaction writes an IDs/revision/digest-only outbox row ≤2KiB;
   no HTTP, Redis enqueue or provisioning in document/after-request hooks.
3. `ai_chat` worker takes a bounded lease, reads current native source and
   `lms-access-v1` tuples, builds a `SubmitEvent` and signs its exact bytes with
   the `jobs` key. Initial scope is provenance, not reusable authorization.
4. `POST /v2/bridge/control` returns HTTP 200 with `ControlResponse` only after
   durable per-event acceptance. Each ack says accepted/duplicate/refused;
   accepted submit is the durable-202 equivalent, not HTTP 202 for the batch.
   Invalid signature/schema/purpose/size refuses the entire request before
   mutations. A valid batch records each event+ack transactionally in order;
   one event refusal does not erase other durable acks. No async callback.
5. After claim the runner publishes a scope checkpoint. The worker pulls it
   via control, confirms the job was locally created and every binding matches,
   then takes fresh primary native shared locks/current reads. It returns a
   `DecisionEvent` with an allow permit or a stable refusal code. A deny never
   carries a permit. No arbitrary method, SQL, URL or native command is accepted.
6. Query embedding/search uses a consumed scope permit and exact tuple filter.
   Candidate/neighbor IDs produce a new text/rerank checkpoint before text
   decryption or reranking. The assembler includes every input, all history or
   summary ancestors, and image/source digests when an extended profile is
   explicitly approved. Citations chosen by the model are never dependencies.
7. Assembler freezes `PromptManifest` including question/chunk versions, all
   model/tokenizer/image/template/policy/embed/reranker pins, approved Modal
   workspace/deployment/compute+routing regions/class, and assembled prompt
   digest. Generation gets another native checkpoint over that full hash.
8. Admission occurs before permit consumption. Gateway atomically consumes the
   generation permit at actual start, after checking the full binding/hash,
   prompt bytes, pins, cloud approval, budget and deadline. If waiting expires
   its window, request another checkpoint; never extend or reuse an allow.
9. Gateway calls only the university Modal Server (MedMo 8B FP8, L4,
   min1/max4/buffer0, concurrency1), no tools or fallback provider. BGE/rerank
   stay local on Host3. Result sealing encrypts before the durable outbox.

`StagePermit` binds site/owner/channel/source/job/revision, checkpoint, stage,
policy version, dependency hash, consumer and `[issued_at_ms,start_before_ms)`;
window is >0 and ≤`RUNNER_PERMIT_TTL_MS` (30,000ms) for scope/text-rerank;
generation/delivery/view retain `OPERATION_PERMIT_TTL_MS` (1,000ms). All readers
validate these stage-specific ceilings. The bridge clamps grants to the signed
job and checkpoint deadlines. A 12s pump work budget plus 1s successor delay
allows a busy 13s interval; 30s covers two intervals plus 4s margin. c26 native
issuance took 2.625s, but no decision reached the backend in its 1s validity
window (c25 consumption followed issuance by 442ms). This bounds the in-flight native
authorization decision; every following stage, delivery and view still gates live.

The backend keeps one checkpoint pending for `CHECKPOINT_WAIT_MS` (65,000ms:
a minute watchdog plus 5s margin), bounded by the original job deadline/retention.
The current fenced waiter renews its 30s SQL lease before expiry; no dead lease
is revived. The pump normally chains with a 1s idle delay and 12s work budget on
ai_chat; minute scheduler ticks recover it. A received expired permit triggers
at most one new checkpoint/native authorization, never a local extension. Denial
retains its native refusal code. Bounded future native issuance (≤1,000ms) can
enter the ledger, but the runner waits for issued_at: **no clock-skew grace at
consumption** and no extension after expiry. Check+consume is one SQL
CAS under current job fence; unavailable/stale state denies. Pre-start revoke
forces later gates to deny; an operation already started under a valid permit
may finish. This is not an exactly-once GPU or instantaneous cancellation claim.
A permit crosses only an authenticated control response/request and authoritative
SQL; gateway must never trust an arbitrary permit object from a browser. Delivery
and view permits are locally created/consumed by WP2; view makes no backend call.

For scope/text stages, `dependency_hash` is SHA256(canonical JSON of
`{"binding":Binding,"stage":Stage,"policy_version":str,"dependencies":[...]}`),
with dependencies sorted by dependency ID and complete tuple version metadata.
Scope represents its allowed tuples as dependencies of kind `chunk` with digest
of the canonical tuple and resource ID as dependency ID (one entry per tuple;
if multiple tuples share a resource ID, use SHA256(canonical tuple) as the ID).
For generation/delivery/view it is `dependency_hash(PromptManifest)`. No stage
may substitute the latest version after a permit was issued.

## Result pull, Vault and read

1. API signs each poll response using the separate response key/profile in
   AUTH.md. Worker bounds the raw body and checks signature, site, original
   poll nonce, exact request digest, ack/event IDs and all owner/channel bindings.
   Results for an unknown local job or stale revision are refused.
2. Worker validates full manifest/hash, ciphertext digest, AAD, key ID, expiry
   and supported algorithm. It rechecks **all** dependencies via a local fresh
   delivery gate under source revision/policy locks. Result is not yet visible.
3. One native transaction persists encrypted Vault + deterministic Raven card
   (`ID/status` only, no answer/source titles) + inbox/receipt. Only then persist
   cursor and queue a `ReceiptEvent`; realtime sends IDs/status only after commit.
4. Lost HTTP responses repeat the same event identities. Lost receipts redeliver
   the same ciphertext/result; inbox uniqueness returns the original Vault/card.
   Duplicate receipts acknowledge the same commit and never create a new card.
   Refused results record code without Vault/card IDs. Outbox retains ciphertext
   until receipt or expiry; a cursor alone never deletes an unreceipted result.
5. Every session viewer read checks owner/channel/source/current dependencies,
   expiry and kill switch locally, consumes a fresh local view permit, then
   decrypts. No signed URL/direct RAG/browser answer route or generic Vault REST.

Cursor is an opaque server token scoped to site + owner + channel + purpose,
with a server generation. It tracks durable event handling, never permission.
Retries with the old cursor replay unacknowledged checkpoint/result events;
status may coalesce. New requests use new signature/poll nonces and stable event
keys. Cursor reset after retention returns `cursor_invalid`; explicit bounded
reconciliation replays only known local job bindings, never silently skips.
Polls on `jobs` or `chat-metadata` may return pending events for their signed
owner/channel; `library-admin` returns acks only in A₀. Per stream, inbox/cursor
updates use leadership fencing. No native DB connection remains held over HTTP.

## File/catalog push and deletion

1. `assistant_files` pushes an administrative `CatalogEvent` with exact source
   tuple, monotonic catalog/resource versions, generation, digest, size/page
   count, upload ID and expected part count. File names/URLs are not accepted.
2. `PUT /v2/bridge/files/{upload_id}/parts/{part_no}?catalog_version=N&generation=N`
   sends raw PDF part bytes (`application/octet-stream`) under `library-admin`.
   Part number is zero-based; all non-final parts are exactly 1MiB. Final part
   equals catalog remainder; total ≤25MiB/200 pages. Method/path/query and body
   digest are signed. `FilePart` describes facts derived from path/query,
   authenticated site, exact byte count and SHA256 bytes, not a second body.
   No unsigned headers may select a source, generation or owner. Only these two
   query keys, once each, canonical positive decimal; part_no canonical decimal
   0..24. Unknown/repeated keys, signs, leading zeros and ambiguous encodings deny.
3. Part staging is durable before 200 `FilePartReceipt`. Same binding/digest/size
   returns duplicate + recorded received-parts bitmap; changed bytes conflict.
   To resume, resend missing parts; after lost ack safely resend a part. A part
   key is SHA256(canonical `["assistant-v2",site,"library-admin","part",upload_id,
   part_no,catalog_version,generation]`). No new status route is required.
4. `upload-complete` verifies every part + total source digest/catalog/generation
   before extraction. Sandbox has no network/secrets; mediated writer alone has
   vector-write capability and checks SQL version/tombstone at execution. Index
   ready follows readable vector upserts then SQL activation, never vice versa.
5. `TombstoneEvent` is monotonic and beats stale catalog/upload/writer generations.
   Immediately fence visibility, drain older producers, purge and verify before
   marking purged. Reconcile catalog/source versions periodically; restores
   apply the independent tombstone journal before readers/writers are enabled.

## Limits and validation order

| Boundary | Hard ceiling / rule |
|---|---|
| Control request and response | each raw UTF-8 body ≤1MiB; ≤25 events (response also ≤25 acks); no compression |
| Files | each raw part ≤1MiB; 1 active upload/site, ≤2MiB/s; PDF ≤25MiB/200 pages |
| Inference | entire serialized request ≤256KiB at gateway **and** Modal; input context ≤4k tokens, output ≤512 in pilot |
| Worker | control ≤30s, timeout45s; files timeout120s; no extraction/GPU in native worker |
| Poll | ≤4 exchanges/s/site; wait≤250ms active, ≤1000ms idle |
| Retention | AI derivatives/Vault ≤30 days; no TTL reset by retry/copy; tombstones survive oldest restorable state |
| Features | A₀: text single question/course; history/summary/images/private uploads/facade/stream/cache/traces OFF |

Bound transport bytes/read deadline before allocation/parsing; reject duplicate
JSON object keys, non-UTF8, NaN/floats where integers required, duplicate signed
headers, ambiguous targets, extra/unknown fields and decompression. Authenticate
exact raw bytes and purpose before semantic/storage work; body digest is never
computed from reserialized JSON. Then validate schema + Python relational rules,
header/body binding, locally known revision/dependencies, durable idempotency,
live native gates, budget, permits, deployment pins and expiry. Do not log raw
Pydantic errors/input, HTTP bodies, prompts, chunks, SQL parameters or PII.
Return only stable `Refusal` codes + opaque request ID; code mapping in AUTH.md.

Qdrant is a derived index, not authority: payload allowlist is opaque tuple
fields + chunk/dependency IDs + digests, no text/names/titles/URLs. Every search,
scroll and neighbor lookup requires a nonempty `TupleFilter` OR of complete
AND-tuples. No independent resource/semester IN lists, empty-scope fallback or
unfiltered retry. Text reads follow the live permit, not a vector payload claim.

Idempotency key is SHA256(canonical `["assistant-v2",site,purpose,event_type,
identity,revision]`). Identity: source ID for submit; checkpoint ID for decision;
result ID for receipt; catalog ID for catalog; resource ID for tombstone; upload
ID for upload-complete. Revision: source revision for submit/decision/receipt,
catalog version for catalog/upload-complete, generation for tombstone. In one
site/purpose ledger, equal key requires identical canonical full event bytes,
including stable event ID. Different bytes →409; retries preserve expiry and
permit timestamps. New permit requires a new checkpoint/decision identity.
Nonce replay is a separate auth refusal, never an idempotent business replay.

## Reproduce

`python -m contracts.assistant_v2.generate_schemas` rebuilds schemas.
`python -m contracts.assistant_v2.vectors.build_vectors` rebuilds TEST-only
fixtures (requires cryptography solely for the synthetic AES-GCM vector).
`python -m pytest test/contracts/assistant_v2 test/scr/shared/test_service_auth.py -q`
validates golden schemas, signing compatibility, expiry/replays/tuples/owner
refusals and existing security regressions. Tests require `jsonschema>=4.18`
(draft2020-12) in addition to project dependencies. Never use fixture keys or
TEST region/account placeholders in a deployment.

Open deployment values: approved compute/routing regions, university workspace,
actual pinned model/tokenizer/container digests and data class approval remain
operator inputs, with no invented production defaults. Integration endorsement
by WP2–WP5 and live permission/mutation/Raven/Modal tests remain their gates.


SQL permit window: `RUNNER_PERMIT_TTL_MS` and `OPERATION_PERMIT_TTL_MS` in
`models.py` are authoritative for the stage start ceilings. Alembic revision
`20261023_permit_window` and the ORM CHECK derive their per-stage SQL from these
constants. An import-time version guard requires a reviewed migration when they
change. Serving inspects the actual CHECK and refuses an old or unknown schema;
a revision stamp alone is insufficient. See the [RAG rollout order](../../infrastructure/production/RUNBOOK.md#rag-permit-window-release-migrate-before-serving-redeploy19).
