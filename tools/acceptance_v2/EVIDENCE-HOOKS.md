# EVIDENCE-HOOKS integration

## Required versus optional: executable harness audit

All 12 entries in `harness.REQUIRED_HOOKS` are mandatory for a live
`production_accepted=true`: **chain, index, modal_execution, negative,
revocation_barrier, failure, hygiene, purge, general, status, lifecycle,
error_log**. Removing any one fails preflight before canary writes. There is
no reduced live profile or skip flag. A complete declaration is necessary but
every corresponding observed record must also satisfy the later validators.

| Required hook | Consumer / minimum evidence | Implementation boundary |
|---|---|---|
| chain | `positive()` in both modes: exact native/backend binding, outbox, checkpoints, full manifest, gateway provenance, result, native receipt/sealed metadata | `scr/exchange/evidence.py` + `bridge/raven_chat_bridge/commissioning.py` |
| general | `general_retrieval()` + `manifest_evidence()`: result mode/reason/policy/citations; observed zero text/rerank and completed empty search, or complete authorized empty-course catalog | Backend dispatcher observations + evidence projection; existing native sealed general metadata must be preserved |
| index | `canary()`: approved PDF digest, exact tuple/version/index job and writer-verified readback, not catalog active | Library/index writer + operator collector |
| modal_execution | `positive()` twice: independent run/request/HTTP/execution/account/network/deployment/pin/time correlation | University Modal operator audit, not a gateway self-report |
| negative | `negatives()`: B's terminal authorization refusal, no retrieved/cited resources, zero general fallback, exact binding | Backend evidence projection + native status observations |
| status | `status_sequence()`: actual published payloads/commit times/stage causes, ready after Vault commit, native authorized reconnect; both successes, B refusal and fault | `bridge/raven_chat_bridge/ui_actions.py`, `control.py`, `vault.py` + operator observer |
| revocation_barrier | `revocations()`: nine distinct source jobs held at exact mode/stage/checkpoint before release; native revocation and later refusal, zero bytes/fallback, hold restored | Commissioned controller + native `commissioning.acceptance_revocation_state`; GET only observes |
| failure | `negatives()`: authorized canary-job Modal-unreachable upstream attempt; failed/deferred/uncertain, native refused/deferred, zero fallback/plaintext, restoration | Gateway/Modal controller + native status observer |
| lifecycle | `lifecycle()`: duplicate event submissions/one dispatch/card/receipt; actual owner edit/new revision/new job/old view denial; process change, durable sequence/cursor/reconnect | Commissioned native/backend process controller + signed operator collector |
| hygiene | `hygiene()`: complete nonempty samples for all nine components, both nonce/identity canaries absent, zero backend-initiated native connections | Operator-local native log reader and independent network/log collectors |
| error_log | `hygiene()`: same-run time window enclosing start through collection, complete before/after count and classified groups | Operator-local native Error Log reader; existing in-memory classifier |
| purge | `cleanup()` in finally: exact run/resource tombstone, fences, drained producers, verified zero vectors/text/Vault and writer receipt | Mediated writer + native Vault cleanup + signed operator collector |

**Optional hooks deferred:** the alternative job-ID audit selector
`GET /v2/bridge/evidence/jobs/{job_id}` and standalone library audit projection
`GET /v2/bridge/evidence/library/{resource_id}` are not called by the harness.
Their underlying index/purge facts remain mandatory. The separate Error Log CLI
is optional because the same classifier runs inside mandatory `hygiene()`.
Supporting both empty-search and empty-course paths is optional; one observed
valid path suffices. A `seal_verified` boolean is unused: actual authorized native
decryption is mandatory. DR/performance/host-isolation/rollout drills are outside
this engine report; they remain release requirements, not optional release gates.

**Scope and deployment:** runtime paths above belong to WP2/3/4/5 under §7;
WP-ACCEPT cannot edit them under the work-package ownership rule. These are
required owner requests, not implemented endpoints or optional deferrals.
The current backend capabilities omit v2/general/status/lifecycle/error_log;
the native revocation endpoint has no stage/mode/run selector or observed hold.
Do not enable capabilities to bypass these missing records. **Needs Press
redeploy: yes**, when WP2 adds the native revocation/status/commissioning hooks.
Backend/collector changes additionally require their own Host3 rollout.

Signed collector responses must use the existing separate `result-write` key
and virtual-request signing format; each signed target in the reviewed plan
must configure `response_keyring_file`. The CLI verifies signatures and keeps
response nonces for the entire run without contacting Redis. This rejects
repeated observed responses; it does not add request-nonce/status binding to
the existing response protocol or provide a cross-process replay ledger.

This checkout exposes these **read-only** hooks. It does not claim production
acceptance. The complete acceptance preflight still refuses missing independent
Modal/network/log collection, a commissioned revocation hold, canary ownership
approval and writer completion evidence.

| Hook | Authorization | Evidence |
|---|---|---|
| Native `commissioning.acceptance_chain(source_id, source_revision)` | Current **System Manager** only, GET | Exact native binding; outbox/event/job IDs; receipt/Vault/card IDs and counts; exact reference-card format; current native gate; native checkpoint/delivery/view permit IDs and timestamps |
| Native `commissioning.acceptance_revocation_state(source_id, source_revision)` | Same | Current gate and checkpoint snapshot; `barrier.supported=false`, `held=false` until an actual hold is commissioned |
| GET `/v2/bridge/evidence/capabilities` | RFC 9421 **evidence** purpose, site/owner/channel claims | Content-free schema, configured release commit, implemented hooks and explicitly outstanding operator requirements |
| GET `/v2/bridge/evidence?source_id=…&source_revision=…` | Same, claims must match stored job | Accepted/started/completed/current timestamps, attempt fence and derived attempt ID, accepted event, checkpoints, actual permit IDs/consumption, retrieval tuples/dependencies, result and receipt metadata |
| GET `/v2/bridge/evidence/jobs/{job_id}` | Same | Same projection; missing/cross-owner/channel jobs share a generic refusal |
| GET `/v2/bridge/evidence/negative?source_id=…&source_revision=…` | Same | Terminal status and observed resource IDs; unknown retrieval/citation evidence is null, never an invented empty set |
| GET `/v2/bridge/evidence/library/{resource_id}` | Same, audit key is site-scoped | Catalog tuple/version IDs; indexing job/upload IDs and PDF digest; tombstone generation/digest; fences; in-flight/unknown producer and encrypted-text/chunk counts |
| Retrieval GET `/readyz` and `/health/ready` | Existing private readiness boundary | SHA256 of the configuration bytes actually loaded and checked, retained across on-disk replacement |
| Gateway GET `/readyz?probe=upstream` | Existing private readiness boundary | Approved manifest deployment/model/region pins alongside actual pool verification |
| `SQLWriterLedger.evidence(scope=…)` / `MediatedWriter.evidence(scope=…)` | Trusted writer/operator composition, no public mutation endpoint | The latter counts all registered vector schemas/profiles and resource versions; verifies the SQL snapshot is unchanged and producers are fenced/drained |

All responses exclude question/answer/chunk text, ciphertext, nonces, encryption
key IDs and credentials. Native projections do not decrypt, insert permits,
enqueue jobs or contact Host3. Host3 never contacts Frappe. Evidence responses
are signed with the existing separate response-purpose key and are no-store.
Replay, ambiguous/duplicate selectors, encoded path aliases and GET bodies are
refused. The evidence credential cannot submit control/files requests, and
writer/control credentials cannot read these audit routes.

Provision a distinct `purpose=evidence` key in the private Host3 inbound keyring
and the operator's private keyring using the existing keyring format. Never reuse
a jobs/control/library/result/inference secret. Set `ASSISTANT_RELEASE_COMMIT`
to the 40-character reviewed commit. No source default fabricates a commit.
The plan supplies `context.owner_a` / `owner_b` (native pseudonyms obtained by
the operator); its source-specific `claims` sign the real owner/channel rather
than a generic audit owner. Native snapshots independently check this binding.

Successful generation now returns `GenerationProvenance`: gateway HTTP request
ID, consumed permit ID, manifest model ID/digest, complete approved deployment
and region fields, upstream status, and an optional observed `x-modal-call-id`.
An absent platform ID stays null. Independent account/execution/network audit
remains mandatory; a header alone is not proof of those facts.

The provenance is included in AES-GCM AAD, persisted in the existing result and
native Vault manifest JSON storage frame under `_generation_provenance`, and
removed before validating `PromptManifest`. This needs no SQL/DocType migration
and does not change the generation dependency hash. The optional wire field is
omitted for old results, preserving old AAD and replay digests. New contract,
Bridge and independently packaged gateway models are updated together. Deploy
those artifacts together; rebuild the shared auth wheel from this source.

The API validates result digests but holds no Vault decryption key, so it reports
`seal_verified=false`, `digests_verified=true`, and whether provenance is in AAD.
The harness then requires the actual authorized native Vault view to succeed;
that decryption verifies the AEAD tag. Tests prove changing a provenance ID
breaks real AES-GCM decryption. No self-reported MAC verification is fabricated.

For a local no-fallback fault drill, the gateway operator may set
`ASSISTANT_CANARY_REFUSE_REQUEST_ID` to **one exact, preapproved canary inference
request ID** (not the gateway HTTP ID). After authentication, manifest checks,
admission and durable permit consumption, that request is refused before the
upstream POST and the flag is cleared in that worker. Ordinary IDs are unaffected;
the durable single-use permit prevents another replica/replay dispatching it.
Remove the deployment flag after the drill (a restart would rearm it). This is
**gateway dispatch refusal**, not an actual Modal outage: do not report
`upstream_attempted=true` or call it the harness's Modal-unreachable proof.

SQL catalog `active` or staging `pending` is not index-ready. The API reports
`vector_count=null` and `readback_verified=false`; only the writer's read-only
Qdrant counts can prove zero vectors. Wire those into the reviewed operator
collector, with native Vault cleanup evidence, before claiming purge. Unknown
producer slots never count as drained. These hooks do not implement the missing
catalog-to-index worker or a revocation hold; the capability response lists the
remaining operator requirements and fails acceptance before canary writes.

The updated synthetic plan uses the implemented chain/capability paths and native
source revision. It uses the installed Vault **POST** viewer. Its other proposed
collector routes remain synthetic and require operator composition. The live
command remains (after commissioning and deployment approval):

```sh
PY=python3.12
"$PY" tools/acceptance_v2/run.py \
  --plan /secure/acceptance/motc-plan.json \
  --manifest /secure/acceptance/approved-modal-manifest.toml \
  --timeout 300 --output /secure/acceptance/runs/motc-evidence-01
```

## WP-ACCEPT v2 collector requirements (not runtime endpoints added by this WP)

The inventory above describes source availability. The v2 harness deliberately
requires more than today's projections; it cannot pass production from that
inventory alone. Report/plan/capability `schema_version=2` is mandatory. Never
advertise hooks until their commissioned records can satisfy the validators.

| Owner / file | Exact requested integration |
|---|---|
| Backend / `scr/exchange/evidence.py` | Return a content-free full `PromptManifest` as `manifest` on chain; project result `answer_mode/no_evidence_reason/decision_policy_version/citations`. Handle course/question-only scope dependencies without dereferencing a null resource. Project general `text_reads=0/rerank_requests=0/search_completed` (or explicit complete empty-course catalog + course authorization); empty retrieval dependencies alone cannot prove no text access. Add version 2 capabilities only when all collectors are commissioned. |
| Bridge / `bridge/raven_chat_bridge/commissioning.py` | Preserve general sealed metadata, add observed run/binding/stage/checkpoint revocation evidence: `enrolled=false`, `revoked_at_ms`, subsequent `decided_at_ms`, `next_release=refused`, `released_bytes_after_revoke=0`, `general_fallback_requests=0`, `hold_released=true`. Existing native canary ownership approval projection remains required; do not mint permits from read-only evidence hooks. Stage/mode query parameters in the reviewed plan need a supported projection or a separate operator-local collector. |
| STATUS + operator collector | Collect actual published metadata events, commit timestamps and stage causes, native authorized reconnect snapshot, and `vault_committed_at_ms`. Exact payload keys: `job_id/channel_id/source_id/source_revision/sequence/status/card_id/answer_id/answer_mode`. No content or warning text in realtime. Successful paths are received/searching/generating/ready; denied paths a prefix followed by refused. Correlate stage causes with actual retrieval/dispatch/Vault records, not timers. |
| Modal/operator audit | Preserve independent request/HTTP request/execution/deployment/account/network binding for **both** flows. Commission only canary-job Modal-off faults, with `general_fallback_requests=0`, refused/deferred native status metadata (`native_status`) and fault restoration. No global outage or alternate provider. |
| Operator controller / reviewed `/v2/acceptance/revocation_barrier` collector | Hold nine distinct jobs in sequence, before grounded scope/text-rerank/generation/delivery/view and general scope/generation/delivery/view. Observe exact `binding/source_id/stage/answer_mode`, `decision=pending`, `held_before_release=true`, `held_before_view=true`, checkpoint and issued timestamp. GET is observational; the already-commissioned controller owns hold/resume and guaranteed restoration. |
| Operator controller / reviewed `/v2/acceptance/lifecycle` collector | Observe duplicate original event IDs with at least two submissions but one job/dispatch/card/receipt and the same Vault/card. Observe the harness's owner PUT revision: old binding release refused, newer revision/new job and no stale event applied. Restart evidence: old/new process identity, nonregressing persisted sequence/cursor, one dispatch/card/receipt and native reconnect identical to durable metadata for the edited binding. No raw message/prompt fields. |
| Operator hygiene collector | Add run-bound `error_log` with `started_at_ms/finished_at_ms/error_count_before/error_count_after/error_groups[{method,n}]`, covering run start through collection. Classifier runs in memory; counts only are saved. Both nonce/identity canaries and complete source coverage remain mandatory. Use operator/local collection for native logs; no RAG credentials or inbound S2S to Frappe. |

The harness reads actual owner cards through native Raven resource GET, edits
only its own general source through native Raven PUT, and invokes the existing
POST Vault viewer. It introduces no Frappe endpoint and cannot bypass native
edit permission. Owners must review the exact live REST plan against deployed
Raven/LMS versions. Missing collector support is a failure, never a fabricated
field. `fixtures/happy.json` is the complete synthetic shape reference;
`assertions.py` and `harness.py` implement all relationships.
