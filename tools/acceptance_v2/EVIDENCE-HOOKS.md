# EVIDENCE-HOOKS integration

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
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" tools/acceptance_v2/run.py \
  --plan /secure/acceptance/motc-plan.json \
  --manifest /secure/acceptance/approved-modal-manifest.toml \
  --timeout 300 --output /secure/acceptance/runs/motc-evidence-01
```
