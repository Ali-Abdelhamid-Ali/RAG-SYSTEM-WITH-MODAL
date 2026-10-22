# Acceptance evidence hooks

All twelve hooks are required: `chain`, `general`, `index`, `modal_execution`,
`negative`, `status`, `revocation_barrier`, `failure`, `lifecycle`, `hygiene`,
`error_log`, `purge`. Missing evidence is pending/refused, never an empty success.
A dry-run report always has `production_accepted=false`; deployment and an actual
approved canary run remain necessary.

## Runtime sources

| Hook | Implemented source |
|---|---|
| chain | `scr/exchange/evidence.py`: exact SQL binding/event/attempt/checkpoint/permit/receipt IDs, full content-free PromptManifest and authenticated result metadata |
| general | `scr/runner/dispatcher.py`: durable attempted text/rerank counts, actual completed search/catalog/course observations; evidence projects mode/reason/policy/citations. Null-resource question dependencies are supported. Unknown old observations stay null. |
| index | `observations.index` / `OperatorRun.index`: completed catalog plus real `MediatedWriter.evidence()` counts across registered schemas and exact resource/version readback; SQL active alone is insufficient |
| modal_execution | Dedicated execution receipt in `query_path_inference/execution_evidence.py`; `platform_audit.collect_modal` reads authenticated Server info/logs, checks server/image/region/container context and exact execution/request/pins, then joins separately signed network evidence |
| negative | Backend terminal authorization refusal, or native pre-submit refusal from `commissioning.acceptance_chain(kind='negative')`; exact binding, zero retrieval/citations/fallback and published refused status |
| status | Native `ui_actions` delegates to commissioning's observer: scheduled metadata is committed first; actual broker publication happens after commit; successful publication is recorded separately. Native reconnect reads durable metadata, not a timer. |
| revocation_barrier | Native commissioned canary holds before scope/text-rerank/generation/delivery/view; exact run/source/binding/mode/stage/checkpoint; committed enrollment deletion and subsequent native refusal are independently recorded |
| failure | `OperatorRun.modal_fault` arms only an approved binding, restores in finally and inspects restoration. `observations.failure` requires a real failed upstream attempt, exact binding, native refused/deferred status and no fallback; dispatch refusal cannot pass. |
| lifecycle | Native `redeliver` reuses the exact event; backend counts actual duplicate inbox submissions; native lifecycle snapshot counts receipts/cards and stale applications. `OperatorRun.restart` invokes the commissioned process controller and compares worker identity, durable sequence/cursor and reconnect. |
| hygiene | `observations.hygiene` scans all nine component samples against both nonces and both identities in operator memory. Only hashes/counts and scanned-canary hashes leave the collector. Raw log samples are refused in live reports. |
| error_log | Native `begin_run` captures the real Error Log baseline before the harness; read-only `kind='error_log'` collects the bounded complete window and classifies arbitrary method names as `other` before returning counts |
| purge | Real writer fence/drain/all-schema vector counts plus SQL text/chunk counts and native canary Vault counts. Explicit operator `purge_vaults` requires the native tombstone, erases only approved derivatives and keeps original Raven messages. GET only observes. |

`observations.py`, `platform_audit.py` and `collector_store.py` live under
`scr/exchange/`. `OperatorRun` lives in `tools/acceptance_v2/operator_collectors.py`;
operator controllers execute on the operator host, not in
RAG request handlers. The deployable adapters in [deploy/README.md](deploy/README.md) bind these
sources to private configuration and signed, four-hour operator actions.
`deploy/runtime.py` composes the SDK/network, fault, process, hygiene and purge
controllers; `infrastructure/production/acceptance.compose.yml` and
`acceptance-controller@.service` provide opt-in authority-host launchers.
They do not guess production service names or change live serving flags.

The join keys are our body `request_id` and observed `execution_id`.
The platform collector now requires both IDs in the separately signed network
record; legacy request-only network records are refused. Modal may
rewrite `X-Request-ID`: the collector retains its value as `modal_http_request_id`,
while `http_request_id` remains the gateway's own ID. Different platform HTTP
IDs are valid; foreign body request/execution IDs are refused. The signed
collector record still binds account/server/image/regions/deployment and the
independent network observation. The harness checks execution identity against
both gateway provenance and the sealed result.

The execution ID is a unique **server execution receipt**, not an invented
Modal FunctionCall ID. The parent relays a closed, size-bounded metadata record
from a dedicated descriptor; engine stdout/stderr stay suppressed. The gateway
binds that observed ID into provenance/AAD. A response header alone never proves
execution/account ownership: the operator collector requires the corresponding
platform log record and independent network observation. Modal's current
[Server log API](https://modal.com/docs/sdk/py/latest/Server) provides object and
container context; the approved platform image ID is pinned independently of
its optional human-readable name. No Modal SDK or credentials are loaded by
the RAG API.

## Boundaries and transport

Existing native endpoints remain current-System-Manager only, no-store GETs:

- `commissioning.acceptance_chain(source_id, source_revision)` returns chain and,
  for an approved run, published status evidence.
- The same endpoint accepts `kind=canary|error_log|purge` with `run_id`; it also
  supports `kind=process|lifecycle` with approved source selectors. These are
  fixed projections, not arbitrary method dispatch.
- `commissioning.acceptance_revocation_state(source_id, source_revision,
  answer_mode, stage, run_id)` returns observed hold/refusal evidence. A GET
  never arms, resumes, revokes, purges or mints a permit.

Host3 read-only routes use the existing RFC 9421 **evidence** purpose and the
separate **result-write** response key. Other-purpose credentials, GET bodies,
replays, encoded aliases and duplicate selectors are refused. Source-bound
observations require exact site/owner/channel claims.

- `/v2/bridge/evidence`, `/negative`, `/jobs/{job_id}`, `/library/{resource_id}`
  remain available, with `/capabilities` advertising schema version 2.
- `/v2/acceptance/{kind}` serves only `index`, `modal_execution`,
  `revocation_barrier`, `failure`, `lifecycle`, `hygiene`, `error_log`, `purge`,
  `cleanup_intent`, `native_delete`, with the exact selector sets in `scr/exchange/http.py`.
- Unknown/uncollected records return signed 202; malformed selectors fail.
- The CLI requires `response_keyring_file` for every signed target and verifies
  response bytes/target/site/owner/channel/freshness and per-run response nonce.

Independent observers publish **local Ed25519-signed metadata files**. There is
no HTTP upload or mutation endpoint. Roles are `native`, `writer`, `modal`,
`network`, `fault`, `lifecycle`, `hygiene`, with distinct keys. The API mounts only
public verification keys; it cannot publish observations. An operator writer is
constructed explicitly with `CollectorStore.for_operator(...)` and private
signing keys kept on its authority host. Records bind release commit, authority,
site/owner/channel, exact selectors and an expiry no later than 30 days.
Tampering, wrong authority/binding, unsafe permissions, symlinks, unknown fields,
raw content, PII-shaped strings and invalid counter types are refused. API and
native retention sweeps remove expired evidence; native expiry uses creation
rather than heartbeat time. No keys, credentials, ciphertext or raw log methods
are returned.

## Commissioning and live plan

1. Deploy reviewed backend/gateway/server images together. Re-export and deploy
   the bridge through Press. Its changed runtime files are `commissioning.py`,
   `control.py`, `policy.py`, `ui_actions.py`, `vault.py`, `v2_models.py`; registered metadata is
   in `bridge/endpoint_contracts.json` and `bridge/module_boundaries.json`.
   The frozen model copy matches main's tightened deferred-input checks;
   phase-2 serving remains default-off.
2. Choose a fresh 32-hex run ID and put it in private plan `context.run_id`.
   The harness preserves an approved ID; absent one it generates a random ID.
3. Configure private native `assistant_acceptance_runs[run_id]` with `site`,
   `started_at_ms`, `expires_at_ms` (at most 30 days), owner approval SHA256,
   `student_a/student_b`, `channel_a/channel_b`, `course/chapter/lesson`.
   These native names stay in operator configuration, not Host3 credentials or
   audit logs. Use the approved dedicated canary users/channels only.
4. As a native System Manager, invoke the local/bench-only
   `commissioning.begin_run(run_id)` **before** starting the harness. Its Error
   Log baseline cannot be reset. It is not a whitelisted mutation route.
5. The source sequence is fixed: A grounded success, A general success, B denial,
   then A's nine distinct held jobs (grounded scope/text-rerank/generation/
   delivery/view, general scope/generation/delivery/view), then the fault job.
   Existing source bindings are reused on duplicate submission; they never
   consume another hold slot. Ordinary users and expired approvals are not held.
6. After the verified catalog is known, attach its exact `resource` tuple to
   the private native run configuration. Commission the writer and independent
   platform/network/log collectors. Use actual Modal Server object/image IDs,
   approved URL/workspace/regions/pins, complete bounded flow/log windows and
   the exact canary process controller. No global outage or alternate provider.
7. Configure private `ASSISTANT_ACCEPTANCE_COLLECTORS_FILE` on the evidence API:

```json
{
  "directory": "/secure/acceptance/observations",
  "observer_public_key_file": "/run/secrets/acceptance-observer-public.json",
  "release_commit": "<reviewed-40-hex-release-commit>",
  "commissioned_hooks": ["chain", "index", "modal_execution", "negative",
    "revocation_barrier", "failure", "hygiene", "purge", "general", "status",
    "lifecycle", "error_log"]
}
```

Use mode 0700 for the directory and 0600 for configuration/keys/records. The
public-key file maps each authority role to its base64 32-byte Ed25519 public
key. Private keys are never mounted in the API. Enable only collectors that
are actually commissioned; declaration alone cannot pass any outcome check.
An unset configuration advertises the partial SQL hooks and fails preflight.

8. An operator-owned native reader supplies the fixed GET projections through
   `OperatorRun.native/error_log`; it runs outside Host3. The writer adapter
   supplies `MediatedWriter.evidence`; `modal_server` reads the actual platform
   record and an independently signed `network` observation. `modal_fault` and
   `restart` call the commissioned host controllers, always with exact approved
   bindings. Native `redeliver` and `purge_vaults` are explicit local System
   Manager operations, never GET side effects. Publish resulting projections
   with the matching authority key and exact request selectors while the run
   advances. Missing inputs remain pending; do not fill them with flags.
9. Live plans use the fixture's implemented canary selector
   `acceptance_chain?run_id=…&kind=canary`; source-bound barrier/failure/lifecycle
   requests sign A's owner/channel claims. Keep native tokens on the operator
   host and use distinct evidence/response-purpose keyrings.

```sh
PY=python3.12
"$PY" tools/acceptance_v2/run.py \
  --plan /secure/acceptance/motc-plan-v2.json \
  --manifest /secure/acceptance/approved-modal-manifest.toml \
  --timeout 300 --output /secure/acceptance/runs/approved-run
```

No live canary or production acceptance was run by this implementation. The
operators still commission/deploy adapters and execute approved faults/restart,
then reconcile verified cleanup. Optional additions are the alternate job-ID/
standalone-library selectors and a separate Error Log CLI invocation. The
underlying index/purge/error facts and all twelve hooks remain mandatory.
Release DR/performance/isolation/rollout drills remain separate release gates.

## Deployment-adapter handoff

Follow [the exact adapter installation and per-hook commands](deploy/README.md)
before advertising the five newly supplied sources. Bridge now provides
bench-only `bind_resource` (fresh native File/catalog binding), `release_fault`
and `release_recording` (distinct pre-permit handshakes). Configure the actual `release_source_ordinals` and
`fault_source_ordinal` for custom-prompt plans. Re-export Bridge through Press;
rebuild gateway, app/API and operator images. Existing source projections and
GETs remain read-only. The gateway fault enters a synthetic unreachable
transport after permit consumption, with `socket_attempted=false`; no claim of
a real provider outage is made. It cannot change a shared breaker or affect
another binding, and signed expiry/one-shot persistence bound its lifetime.
No live deployment, fault or production acceptance was performed here.

The supplied nine-source supervisor (`deploy/window.py`) captures real logs,
metrics, native reads and authenticated Socket.IO frames in bounded memory.
It refuses any failed source, disconnect, partial window or overflow; raw samples
travel only through a private Unix socket/pipe to the sampler. `deploy/flow.py`
independently signs the actual network-namespace conntrack window. The executable
`python -m tools.acceptance_v2.deploy.commission --dry-run` exercises all five
adapters using synthetic sources and verifies 12/12 against the real capability
projection. It cannot commission or accept a production release.

## Per-resource DELETE completion (`delete-completion-v1`)

The additive `delete` commissioning hook enables signed GETs at
`/v2/acceptance/cleanup_intent` and `/v2/acceptance/native_delete`. Both require
exact, single selectors `run_id`, `doctype`, `name`; `doctype` is only `File` or
`LMS Enrollment` (URL-encode the space). Existing purge GETs keep their exact
academic tuple contract. The capability index exposes `delete_completion` only
when both `delete` and `purge` are explicitly commissioned for its release.
The original twelve mandatory hooks and `operator_required` remain unchanged;
commissioning all twelve plus `delete` leaves `operator_required=[]`.

Native resource identities are **not** academic tuples:

```json
{"site":"university.invalid","run_id":"<32 hex>","doctype":"File","name":"<native File ID>"}
```

An enrollment has the same four fields with `doctype="LMS Enrollment"`, plus
`owner_pseudonym` and `course_id` from native identity derivation. An enrollment
proof must use that student's signed owner/channel claims, including student B.
File proofs use the approved run's A owner/channel. No member email, File path,
PDF bytes, prompt or chunk belongs in these observations.

Before the run, mount a **dedicated** native HMAC keyring at
`assistant_cleanup_intent_keyring_file` (`active_key_id`, `keys` of base64
32-byte keys), and the existing collector public key map at
`assistant_acceptance_observer_public_key_file` (including `writer`). Keep
historical intent keys through their run window; do not reuse transport,
identity, Vault or card keys. Set native run approval `release_commit` to the
actual collector/API release. After the immutable `begin_run`, invoke bench-only
`commissioning.commission_delete(run_id)` and commit its two initial enrollment
bindings before any DELETE. It is idempotent; it never resets the baseline.

`File` and `LMS Enrollment` after-insert hooks bind new cleanup intents in the
creation transaction. Files must be private, attached to the approved lesson,
created inside the run and named `acceptance-<run_id>.pdf`; set approved native
run `cleanup_file_name` for another exact harness filename. Enrollment bindings
accept only the approved course and A/B members. Multiple matching runs refuse.
A missing key/signature blocks a matching creation; missing/changed intent blocks
a matching deletion. Other native resources are outside this acceptance scope.
The intent binds the exact run approval/window and expires at its exclusive end;
changing the configuration cannot extend it. Consumed identities cannot be
re-created. Document hooks only write bounded metadata, with no enqueue, HTTP,
file hashing, commit or background cleanup in the native transaction.

Native reader mapping preserves the frozen public endpoint signature:
`commissioning.acceptance_chain(kind="cleanup_intent"|"native_delete",
run_id=…, source_id=<native name>, source_revision=<closed doctype>)`.
The operator relay signs the returned intent as CollectorStore `cleanup_intent`.
GET never creates/consumes an intent. Deletion consumes it in the native DELETE
transaction, but an observer requires both committed consumption and fresh
primary absence before returning a tombstone observation.

A retired native catalog can have **no host3 binding** when indexing never
started. It remains in `resources`. The writer treats that case as verified
absence only after read-only checks find zero catalog rows, library jobs of
every kind, resource text across versions, encrypted chunks, in-flight/unknown
writers, and vectors in **every** registered academic/private dense/hybrid
collection. Vector counts cover all versions/placements of the resource. Chunk
metadata has only a tuple hash; any unattributable orphan chunk for the tenant
also prevents absence proof. SQL is observed before and after vector readback;
a changing snapshot, a missing/unreachable store or any nonzero count refuses.
No synthetic catalog binding, purge, or content-reader exception is involved.

This branch adds `absence_verified: true` and `absence_evidence` to the writer
receipt and final `delete-completion-v1` response. Each evidence entry contains
the exact `resource` tuple and `counts`: `catalog_count`, `job_count`,
`text_count`, `encrypted_chunk_count`, `in_flight_writers`, `unknown_writers`,
and `vector_counts` (collection name to zero count). Both the receipt digest
and writer signature cover this block; the final response signature covers it
as well. Bound resources continue to require their existing purged/drained proof.

After a roll, resume the existing native/writer DELETE watchers with the same
approved, unexpired run and intent keys. `cleanup_inventory` discovers consumed
intents even when the File is already absent. Operator-only
`commissioning.bind_cleanup(run_id, "File", name)` also returns that original
intent after verifying its signature, committed consumption and current native
absence. It does not load/re-create the File, rewrite audit rows, extend expiry,
or remove retired catalogs to manufacture an empty resource inventory. Keep the
run's original window/approval; an expired intent still refuses and requires a
separately reviewed recovery procedure. Pin collectors/native configuration to
the rolled release as usual. Do not POST a replacement File or repeat DELETE.

The operator's fixed authority-host cleanup adapter performs these steps:

1. Read the native tombstone snapshot after DELETE commits. Its `resource`,
   `run_id`, `intent_id`, `intent_sha256`, `tombstone_id`, `deleted_at_ms` and
   `expires_at_ms` are immutable join keys. Its `resources` contains **every**
   catalog tuple for that File, including retired/failed versions; early setup
   without a catalog has an empty list. An enrollment has no shared academic
   purge scope: never delete a shared course index for an enrollment removal.
   Its exact `job_ids` inventory binds the run's explicitly held canary jobs to cleanup;
   the writer must echo and independently fence/drain that whole set. Baseline
   grounded/general answers used by later lifecycle checks retain their separate
   identities and remain subject to fresh native authorization and final purge.
2. The writer authority performs the applicable cleanup and drain/readback,
   then publishes a `delete_writer` record with those join keys and the exact
   `resources` and `job_ids` lists, `writer_receipt_id`, `writer_cleanup_at_ms`,
   `writer_fenced=true`, `producers_drained=true`, `readback_verified=true` and
   integer zero `vector_count`/`text_count`. These must be actual observations;
   empty scope alone, a SQL state, lease expiry or an HTTP202 cannot supply them.
   Enrollment cleanup must fence/drain its scoped jobs/derivatives without
   purging other students' shared resources. An uncertain producer stays pending.
3. Pass that **complete signed CollectorStore frame** to bench-only
   `commissioning.purge_delete_vaults(run_id, doctype, name, writer_evidence)`.
   Native verifies the existing writer Ed25519 key, release, principal/channel,
   exact identity/intent/tombstone/scopes, expiry and cleanup ordering before
   erasing Vault derivatives. File catalog tombstones must exist. It records
   the accepted writer receipt and job inventory once; repeated cleanup preserves
   the first time and excludes new jobs created after enrollment restoration.
   Original Raven messages remain. Publish the fresh returned projection as
   `delete_native` using the existing native observer authority.
4. The API independently verifies **both** authority records on every
   `native_delete` GET and joins them with
   `observations.read_delete_completion`. It signs the response with its existing
   result-write response key. A native-signed self-declaration of completion is
   insufficient. Wrong/missing/expired evidence returns signed202/pending;
   malformed selectors refuse. Neither API nor GET executes a cleanup callback.

Completion has `state="purged"`, the exact native `resource`, immutable intent
and tombstone keys, writer receipt, ordered writer/native cleanup timestamps,
and verified zero vector/text/Vault counts. The existing harness DELETE verifier
already accepts this shape. Publisher TTLs must not exceed the signed intent's
run end; native refuses a writer receipt from another release/run/resource or
from after expiry. Native intent/consumption/cleanup rows join the existing
30-day metadata retention sweep. The native/writer producer watchers and live preflight guards are implemented in
`deploy/runtime.py`, `operator_collectors.py`, `harness.py` and `transport.py`.
Follow the deployment README for exact plan keys, mounts and pins. No production
key mounts, new hook, watcher or live outcome is claimed commissioned.
