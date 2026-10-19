# A0 acceptance: «محرك الجامعة أجاب»

This runner implements the acceptance sequence and its failure assertions. **The
integrated A0 tree does not yet expose all required evidence. Live acceptance is
blocked, and this runner fails before canary writes on that tree.** No production
message, Modal request, deployment or acceptance is claimed by the fixtures.

**Runtime hook update:** native chain/current-gate projections, dedicated signed
evidence GETs, authenticated sealed generation provenance, readiness pins and
writer evidence readers are now implemented. See [EVIDENCE-HOOKS.md](EVIDENCE-HOOKS.md)
for exact paths, key purpose, storage framing and remaining operator gates.
Independent Modal/network/log audit and a real revocation hold remain required;
capabilities never advertise them as implemented.

The runner is Python 3.12/3.14 compatible, using stdlib and repository clients.
It installs nothing. It never starts a backend server, runs remote shell commands,
enables Raven AI, changes gateway settings or contacts OpenAI. The config refusal
test invokes the actual `GatewaySettings.validate_egress` locally, with a valid
university URL as a positive control and an OpenAI URL as the negative control.

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" tools/acceptance_v2/run.py --dry-run --output /tmp/wp10-fixture-evidence
"$PY" -m pytest test/tools/acceptance_v2 test/end_to_end -q
```

The output directory must be new. Exit codes: `0` all assertions pass; `1` a
configuration/evidence/assertion failure with a report; `2` invalid input or an
unusable output directory before journaling could start. A fixture PASS always
has `mode=fixture` and `production_accepted=false`. Live mode rejects the bundled
synthetic plan. It also refuses unapproved/missing WP5 manifest values and
concurrency other than one. Existing gates/tests and retirements are unchanged.

## Artifacts and privacy

Each run generates a fresh random run ID and 192-bit nonce phrase. A small valid
one-page PDF contains that phrase and the approved ASCII canary course/chapter/
lesson citation labels, so a real model has the citation identifiers it must
return. The question, PDF and viewed answer remain in
memory. Each assertion and verified identifier group is flushed/fsynced to
`evidence-journal.jsonl`. Completion writes `acceptance-report.json` and
`summary-ar.txt` (Arabic PASS/FAIL, identifiers and digests). Directory mode is
0700; files are created exclusively with mode 0600. Existing evidence is never
overwritten. Reports include release commit, plan and manifest SHA256, timestamps,
every assertion, required engine identity and the IDs/digests actually observed.

UUIDs, hashes and recognizable opaque Modal execution IDs remain readable.
Native names (including site, users, course labels and arbitrary IDs) are SHA256
`ref:` aliases. The plan, protected separately by the operator, supplies their
mapping. Neither remote error messages/bodies nor token values are printed or
journaled. All missing/unused assertions become FAIL, never SKIP/PASS. The journal
contains content-free metadata even if a log sample or error response leaks the
nonce; the scan reports FAIL without saving the leaked sample.

Logs/metrics are scanned in memory for the nonce. The expected collected set is
API, Bridge, gateway, retrieval, Modal, metrics, Raven reference card, realtime,
and generic *answer* reads. Each source must report a nonempty collection and
coverage completion; an empty log directory is insufficient evidence. Original
student question messages legitimately contain the question under Raven's native
retention policy and are not answer/log samples. No source question is copied to
this report. Samples themselves are discarded; only their SHA256 is retained.
The collection also requires zero backend-initiated Frappe connections.

## Sequence and native data

With `assistant_generation_enabled=false`, the terminal unavailable refusal
occurs at the **Bridge permit decision**, before the gateway, by design. A
generation checkpoint may exist, but no generation permit or gateway request ID
is expected in that mode. Acceptance must verify the terminal refusal/status
card through its authenticated owner without requiring a gateway request ID;
this mode does not prove generation execution or the full Modal/Vault chain.

1. Read operator-only `linkage_status`, Raven Settings, gateway `/readyz` with
   `probe=upstream`, local retrieval `/readyz`, API `/v1/health/ready`, required
   evidence capabilities, and the two token identities. Health URL spellings come
   from the actual code, rather than the architectural `/health/ready` shorthand.
   Every preflight probe runs independently. Any failure prevents all writes.
2. Execute the reviewed native REST canary actions. The sample **reuses** two
   preprovisioned Website User/Student identities, course, chapter and lesson;
   it creates A's temporary enrollment and a fresh private PDF attached to the
   student-visible lesson `body` field. B has no enrollment. Reusing an approved
   course avoids changing `assistant_pilot_courses` or semester policy from a
   test client. Verify native ownership approval, enrollment and PDF SHA256, then
   wait for writer index-ready, resource tuple, index job and version readback.
   Native File hooks and the existing `assistant_files` pump trigger library
   push; no arbitrary worker RPC or RAG-initiated native read is used.
3. Send an ordinary native Raven Message as A. Bind its returned name/modified
   timestamp (microsecond revision) to native outbox and accepted job evidence.
   Compare the complete binding (site, owner pseudonym, channel, source ID,
   revision, job) on control, retrieval, checkpoints, gateway, result, receipt
   and native delivery gate. Check question digest and event/attempt linkage;
   exact tuple filter/dependencies; three distinct single-use stage permits with
   consumed times inside their <=1 second windows; policy version; gateway
   permit/manifest binding; independent university Modal account/execution/
   network evidence; sealed result metadata; exactly one receipt/reference card.
   The generation dependency hash is the canonical PromptManifest digest in
   `contracts/assistant_v2/rules.py`; result ID equals the inference request ID,
   as enforced by `gateway/permits.py`. The gateway HTTP request ID is a separate
   ID and must be correlated with the Modal call, not confused with that ID.
4. A's actual `vault.view_answer` must contain the nonce and course/chapter/lesson
   citation identifiers. B's actual question must reach a terminal refusal or
   no-citation result with no retrieved/cited resources. B reading A's real Vault
   ID must return 403/404; 401, rate limits or service failures are not evidence
   of authorization denial.
5. A second A message reaches a generation checkpoint barrier. Remove enrollment
   only after that checkpoint, verify the next release is refused, and verify
   A's previous card is now unreadable. Thus the drill checks both a mid-flow
   authorization change and re-reading an existing answer. Re-enrol A before a
   separate job-scoped Modal-unreachable drill, so a permission failure cannot
   masquerade as a no-fallback result. Require an actual upstream attempt,
   graceful failed/deferred/uncertain result, zero fallback requests, no plaintext
   card/logs and a restored fault scope. A global outage is not injected.
6. Scan collected logs/metrics; delete the temporary PDF and enrollments in
   `finally`; require the mediated writer's tombstone/fence/drain/purge/readback
   and zero vector/text/Vault counts. Reused students/course/lesson remain. The
   source question remains under native Raven policy. A failed/ambiguous cleanup
   remains FAIL; no rollback or direct Qdrant delete can declare it purged.

Native writes are explicit plan requests with captures for returned IDs. Runtime
templates are literal `${name}` substitutions; path segments are quoted and
there is no shell/eval. `if_bound`/`unless` let cleanup handle partially completed
setup without deleting unrelated documents. A timed-out write is never retried
automatically: it may already have committed. Reconcile that run before a new run;
automatic distributed reconciliation is not claimed. GET polling accepts only
202 as pending, is deadline-bound (default 120s, maximum 900s), and reports all
other non-success statuses as failure. There are no POST retries or redirects.

The fixture REST transcripts are explicitly **synthetic sanitized recordings**,
not captures from motc. They match full target/method/path/params/body and model
both pending and terminal responses. They contain synthetic audit responses, including proposed collector responses
that still require commissioning. `fixtures/manifest.toml` has fictitious workspace,
region, deployment and image pins; it is not a deployable approval artifact.

## Existing evidence: code inventory

| Component | Existing source / exposed evidence | Missing for live proof |
|---|---|---|
| Linkage | `bridge/raven_chat_bridge/commissioning.py:linkage_status`; operator GET/POST, one bot inventory, Raven version, resolved hooks, native guard, A0 flags/queues | OpenAI settings are read separately via native Raven Settings REST; password contents are never used |
| Source | `bridge/raven_chat_bridge/events.py:revision/_hook`; native Raven Message REST returns name/modified; Assistant Outbox stores source/job/event/revision/payload digest | Implemented `commissioning.acceptance_chain`; protected System Manager GET, exact source/revision |
| Native checkpoints | `bridge/raven_chat_bridge/control.py:decision/checkpoint_event`, `storage.INBOX` | Native permit IDs/times are projected; Host3 evidence GET supplies authoritative policy/window/consumption metadata |
| Native delivery | `bridge/raven_chat_bridge/vault.py:store_result/_queue_receipt/_local_permit`, `storage.VAULT/INBOX/OUTBOX` | Implemented native outbox/receipt/card/current-gate and sealed-digest snapshot; never generic Vault content |
| Student view | `bridge/raven_chat_bridge/vault.py:view_answer` GET, returns `{message:{vault_id,status,answer}}`, native session and no-store response | Does not return a view audit/request ID; expose a content-free audit ID if required for wider acceptance |
| Backend job/stages | `scr/DB/models/rag_chat_job.py`, `assistant_v2.py:Checkpoint/Permit/Result/Dependency`; `scr/exchange/service.py`, `scr/permits/service.py`; `scr/runner/dispatcher.py` | Mounted dedicated evidence-purpose GETs under `/v2/bridge/evidence`; full collector/barrier evidence remains uncommissioned |
| API readiness | `scr/main.py:/v1/health/ready` (also chat alias); checks schema/replay continuity | Already usable; no inference provenance in its body |
| Gateway readiness | `scr/gpu_modal/gateway/app.py:/readyz`; upstream verification/circuit/services, `probe=upstream` | Approved manifest pins are projected; a shallow `unverified` pool remains insufficient |
| Gateway generation | `scr/runner/dispatcher.py` creates InferenceRequest ID; `scr/runner/gateway.py` signs it; `gateway/app.py` generates HTTP request ID and sends `X-Request-ID`; `gateway/permits.py:seal_result` binds result to inference request | Inference/result -> HTTP request ID is now sealed and persisted. Platform execution remains null if upstream supplies none; independent corroboration is still required |
| Modal pins | `scr/gpu_modal/manifest.py`, `infrastructure/modal/manifest.toml`, `query_path_inference/{generation_http,http_server,runtime}.py` | Production approval fields are empty; need authenticated account/deployment/execution corroboration. Content-manifest SHA256 is the WP5 `model_digest`, not a claim that it is a single weights-file hash |
| Sealed metadata | `contracts/assistant_v2/models.py:PromptManifest/EncryptedResult`; `scr/exchange/results.py:SqlResultSealer` | Manifest pins/deployment are sealed already. Optional observed platform ID and gateway provenance are bound into AES-GCM AAD; independent account/network/execution proof remains required |
| Local retrieval | `infrastructure/retrieval/server.py:/readyz`, `verify_models` at startup; `scr/stores/library/{retrieval_v2,tuple_schema,qdrant_boundary,indexing_v2}.py` | Readiness now returns loaded configuration SHA256. Library evidence projects actual job/version IDs; active catalog alone never means index-ready |
| Writer/delete | `scr/stores/library/{mediated_writer,sql_v2}.py`, `SQLWriterLedger.pause/drained/mark_purged`, `SQLDerivativePurger`; native `files.py:_journal/_tombstone` | SQL and mediated-writer evidence readers expose fence/drain/counts; operator collector integration and native Vault cleanup confirmation remain required |
| Existing offline flow | `test/end_to_end/test_a0_offline_flow.py` | Kept green. Its inference/native/SQL doubles are not production evidence |

## Required hooks / requests to owners

The proposed paths below appear **only in this harness's fixture plan**. They
are not represented as deployed endpoints. Plan operation names are stable;
owners may choose different protected paths and update the reviewed plan. The original WP10 implementation changed no
`scr/` or `bridge/` files. EVIDENCE-HOOKS subsequently added the readers listed
in [EVIDENCE-HOOKS.md](EVIDENCE-HOOKS.md). The remaining work is explicit: the missing work spans native protected
records, durable audit mapping, contracts and Modal corroboration, so it cannot
honestly be supplied as a tiny read-only endpoint in WP10's scope.

* **WP2, `bridge/raven_chat_bridge/commissioning.py`:** add operator-only,
  read-only `acceptance_canary_state`, `acceptance_chain`,
  `acceptance_revocation_state` projections (proposed native RPCs), with native
  enrollment/course/PDF metadata, outbox/receipt/card/current-delivery-gate IDs.
  Never expose messages, prompts, chunks, ciphertext keys or Vault answer text.
  The runner reads these itself using the admin API token. No backend-to-Frappe
  call is permitted. Coordinate a canary checkpoint hold that cannot affect
  ordinary jobs; merely polling a fast job does not create a revocation barrier.
* **WP3, `scr/main.py`, `scr/DB/models/assistant_v2.py`,
  `scr/runner/dispatcher.py`:** supply a read-only, HMAC-protected metadata
  projection scoped to approved run/source/job/revision, with release commit,
  stage permits and accepted/claimed/attempt IDs. Proposed operations are GET
  `/v2/acceptance/{capabilities,chain,negative_b,revocation_barrier,failure}`.
  `capabilities` must declare `schema=acceptance-v2-evidence`, content-free mode
  and the supported hook names; absence is a preflight FAIL. Add an explicit
  least-purpose route/auth policy; existing control keys do not automatically
  authorize new audit GETs. Never reinstate native readers/browser APIs.
* **WP5 (+ WP1 if sealed schema changes), `gateway/app.py`, `gateway/permits.py`,
  `query_path_inference/http_server.py`, `contracts/assistant_v2/models.py`:**
  expose approved deployment pins in verified readiness; record inference ID,
  gateway HTTP ID, job/permit/manifest hash and university Modal execution ID;
  bind execution provenance into authenticated sealed metadata/audit. Provide
  independent account/workspace/deployment/network corroboration for proposed
  GET `/v2/acceptance/modal_execution`. Supply a canary-job-only unreachable
  drill with verified fault restoration. A model name or self-reported boolean
  from the generation response alone cannot satisfy this requirement.
* **WP4/WP6, `scr/stores/library/{indexing_v2,mediated_writer,sql_v2}.py`,
  `infrastructure/retrieval/server.py`:** expose loaded manifest SHA256 in
  readiness and content-free index/tombstone/drain/purge/readback metadata for
  proposed GET `/v2/acceptance/{index,purge}`. Fence unknown/late producers before
  reporting purged. Native Vault deletion confirmation remains WP2-owned.
* **WP6/operator:** collect complete run-window metadata logs/metrics on each
  host and Modal, with authenticated GET `/v2/acceptance/hygiene` or an equivalent
  operator collector described in the plan. The collector must use local/operator
  collection for Bridge; do not grant the RAG runtime credentials or a connection
  to Frappe. Samples must be metadata-only; unexpected text is scanned in memory
  and discarded. Include network destination/zero backend-to-Frappe evidence.

The full expected response shapes and request bindings are reviewable in
`fixtures/happy.json`; validators in `harness.py` are authoritative for this
runner. Positive chain metadata is split between Host3 and the native snapshot,
so an API projection cannot invent native ownership or current authorization.
TLS verifies origins, redirects and ambient proxies are disabled, responses are
bounded, and new audit requests are signed with the repository RFC 9421 client.
Keys are loaded from private keyring files; the signer is not reimplemented.

## Exact live invocation after hooks and deployment approval exist

Prepare a reviewed plan in a private file, with `synthetic:false`, actual
approved canary/student/channel names, release commit, owner approval digest,
retrieval-manifest SHA256 and `context.deployment` matching the approved WP5
manifest. The two Website Users/Student records, their tokens, native private
DMs, native course selection, published lesson/PDF eligibility, semester mapping
and policy coverage must be commissioned first. The plan reuses those identities;
it does not provision or print credentials. Review native LMS 2.63.0 File and
Enrollment REST fields before applying the sample lifecycle requests; no claim
of live schema verification is made here. `owner_approval_sha256` records the
operator's reviewed approval artifact; a digest is not proof of that approval's
contents or signature.

Set native targets `admin`, `student_a`, `student_b` to exactly
`https://motc.albasarcamp.org`. Tokens use `ACCEPTANCE_ADMIN_TOKEN`,
`ACCEPTANCE_A_TOKEN`, `ACCEPTANCE_B_TOKEN`, or each target's `token_file`; files
must be owner-only regular files without symlinks, as enforced by
`tools/raven_linkage/client.py:load_token`. Set private HTTPS targets `api`,
`gateway`, `retrieval`, `evidence`, `modal_audit` and the last two targets'
private `keyring_file`, `purpose`, `owner_pseudonym`, `channel_id` parameters.
Use a dedicated reviewed audit purpose/key policy, not an unrestricted production
writer credential. `SSL_CERT_FILE` supports the university internal CA.

```sh
"$PY" tools/acceptance_v2/run.py \
  --plan /secure/acceptance/motc-plan.json \
  --manifest /secure/acceptance/approved-modal-manifest.toml \
  --timeout 300 \
  --output /secure/acceptance/runs/motc-20261019-01
```

Today this command is expected to FAIL on missing approved manifests/hooks,
before any canary mutation. Network is unavailable in the WP10 sandbox. Live
Press/Raven/LMS/MariaDB/Qdrant/Modal verification, actual log collection,
job-scoped fault/barrier commissioning and a production cleanup receipt remain
required operator/owner gates. Fixture PASS and existing A0 offline PASS do not
close those gates.

# Deployment Error Log window

Run `python -m tools.acceptance_v2.error_log --evidence <commissioning-evidence.json>`
to classify the report's `phase4` Error Log window (or a standalone object with
`error_count_before`, `error_count_after`, `error_groups: [{method, n}]`). The
command outputs counts only. Exact `Session Stopped` rows are counted separately;
any other error fails the gate. Incomplete counts also fail. Exit codes are
0 for a clean classified window, 1 for a failed gate, and 2 for invalid input.
The recorded phase-4 delta of 63 therefore remains FAIL: 62 session stops and
one other error. This read-only gate does not change errors or acceptance evidence.
