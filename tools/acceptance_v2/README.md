# Acceptance v2: «محرك الجامعة أجاب»

This harness requires **both grounded and general** native Raven → university
Modal → encrypted Answer Vault → authenticated view flows. A fixture PASS is
always `production_accepted=false`. The sandbox has no network; no live result
is claimed. The runtime hooks are implemented and must be commissioned with approved
native runs, independent observers and controller bindings. Default partial
capabilities fail preflight **before canary writes**.

```sh
PY=python3.12
"$PY" tools/acceptance_v2/run.py --dry-run --output .cache/wp-accept-fixture-v2
"$PY" -m pytest test/tools/acceptance_v2 test/end_to_end -q
```

Use a new output directory each time. Exit codes are 0 for all required checks
passing, 1 for a reported failure, and 2 for invalid input/output before a journal
exists. Python 3.12/3.14 syntax is supported; no installs or server starts occur.

## Reviewed plan and sequence

`fixtures/happy.json` is a **synthetic** complete plan/transcript, never a live
plan or an approval. Live plans require `schema="acceptance-v2-plan"`, integer
`schema_version=2`, `synthetic=false`, approved canary/identities, release commit,
owner approval SHA256, retrieval manifest SHA256 and approved deployment pins.
Legacy plans are refused rather than silently omitting v2 checks. Existing
stored grounded answers retain their runtime compatibility; this acceptance
plan upgrade does not migrate answers.

1. Probe native linkage, Raven OpenAI settings OFF, API/retrieval/gateway
   readiness, evidence capabilities and both student identities. Require one
   service bot, queues `ai_chat`/`assistant_files`, generation/general/view/library
   flags enabled, facade/token streaming/shared cache/tracing OFF.
   Require explicit `authorization_mode=fresh_reads` with policy coverage false,
   or `policy_locks` with coverage true. Both modes require the actual fresh
   scope/text-rerank/generation checkpoints (general skips text/rerank), native
   delivery gate, successful authorized Vault view and all revocation barriers. Require all 12 evidence hooks and `schema_version=2`; shallow readiness
   or a missing collector is insufficient.
2. Read the approved existing two Website Users/Students/course/chapter/lesson;
   create A's temporary enrollment and private canary PDF via native resource
   REST. B remains unenrolled. Require approved native ownership, exact PDF hash,
   index-ready tuple/version and writer readback. No worker RPC or direct SQL.
3. Post A's grounded question. Match native source revision, owner/site/channel,
   outbox/event/attempt and job across native/Host3 evidence. Require fresh
   scope → text-rerank → generation permits, exact tuple-filter/dependencies,
   canonical **full PromptManifest** hash, approved pins, independent Modal
   account/execution/network proof, native ciphertext/AAD/provenance, one receipt
   and card. Owner GET of the actual Raven Message must be a reference card;
   owner POST `view_answer` must return the fresh PDF nonce and citation labels.
4. Post a second independent general question with a different nonce **absent
   from the PDF**. Require server-selected `general-v1`, an approved reason
   `search_no_evidence` or `course_no_resources`, exactly one question dependency
   (exact source/revision/digest; no ancestors/resources), model/template/policy
   pins and mode/reason bound in the native sealed metadata and result. Require
   scope → generation only, zero text reads/rerank, no retrieval dependencies.
   Successful empty search must retain its exact nonempty tuple filter. The
   explicit empty-course variant requires complete catalog/course authorization
   and no search; an arbitrary empty tuple set is never a grant. General card
   **and view** must carry `إجابة عامة غير مستندة إلى مواد الجامعة`. Require empty
   result citations; view rejects citation labels, numeric reference markers,
   links and canary course/chapter/lesson identifiers. This samples observable
   output and does not prove arbitrary natural-language factual accuracy.
5. For each successful flow require published `received → searching → generating
   → ready` events, exact job/channel/source/revision/card binding, strictly
   increasing integer sequences, nondecreasing commit timestamps, recorded
   stage causes, ready after Vault commit and an identical reconnect snapshot.
   Status payloads have an exact metadata allowlist: no text/tokens/nested
   content. B's denied question must terminate at `refused`, with no retrieval,
   citations or general fallback; B's read of A's Vault must return 403/404.
6. Create a **distinct job at each of nine release barriers**: grounded
   scope/text-rerank/generation/delivery/view, general scope/generation/delivery/
   view. An independently commissioned controller holds immediately before the
   named decision. Delete enrollment through native REST, require a later native
   refusal for the exact binding/checkpoint/stage, zero released bytes and zero
   general fallback, then prove the corresponding previously successful answer
   is unreadable via owner POST. Restore enrollment before the next drill. GETs
   only observe the controller; they never inject faults or release holds.
7. Run a separately authorized, job-scoped Modal-unreachable drill. Require an
   upstream attempt, failed/deferred/uncertain backend outcome, refused/deferred native
   status, no fallback/general/ready/plaintext and restored fault scope. The
   real gateway config validator also rejects OpenAI egress, with a working
   university configuration as positive control. No live settings are changed.
8. Edit the general source using its owner's native Raven Message PUT. Observe
   commissioned duplicate/redelivery and process restart evidence: same original
   event/job, one GPU dispatch/card/receipt, a newer edited revision with another
   job, refused old revision and actual old Vault 403/404. Require changed
   process identity, persisted sequence/cursor and reconnect equal to durable
   metadata after restart. These controller faults require commissioning;
   the harness never restarts university services itself.
9. The operator collector scans nonempty API/Bridge/gateway/retrieval/Modal/
   metrics/card/realtime/generic answer-read samples in memory for **both** nonces and student identity
   canaries; require zero backend-initiated Frappe connections. Classify a
   run-bound Error Log window covering start through hygiene collection, using
   `classify_error_logs`: only exact `Session Stopped` groups are exempt; other
   errors or incomplete counts fail. Live transport carries only sample hashes,
   match counts and scanned-canary hashes; raw samples are fixture-only.
   Persist counts/digests, never methods or samples. Original student messages are excluded from answer/log samples.
10. In `finally`, delete temporary PDF/current enrollment and require mediated
    writer tombstone, fence, producer drain, purge/readback and zero vector/text/
    Vault counts. Existing identities/course remain. Original Raven messages
    retain native policy; derivatives default to 30 days. Ambiguous cleanup
    fails. No direct Qdrant writes, volume deletion or security rollback.

The controller must be commissioned for this canary run and the exact sequence
before enabling its capability. A declaration of a hook alone is not proof of
its outcome. Its read-only signed responses must contain observed records, not
hardcoded `passed` flags. The code verifies IDs/counts/times against native writes
and real owner reads. Full response shapes are in the transcript and validators.

## Evidence and privacy

`evidence.schema.json` defines report schema version 2. The compatible 26 core
checks/counts remain in `assertions`, `passed`, `failed`. Thirty additional required
checks are in `details` and `detail_counts`. Overall `status` and
`production_accepted` depend on **both** groups. Missing details are FAIL /
`not_executed`. Consumers must use overall status, not core counts alone.

Each assertion/detail and verified identifier is fsynced to
`evidence-journal.jsonl`; final artifacts are `acceptance-report.json` and
`summary-ar.txt`. Output directories are new, mode 0700; files are exclusively
created mode 0600. Arabic output names both required flows and reports both
count groups. UUIDs/hash/platform IDs remain readable; native names are SHA256
`ref:` aliases. Questions/PDFs/answers/error bodies/token values remain in
memory. No remote error text is printed. The fixture transport derives only the
canonical manifest digest after fresh question expansion; it executes no code
and cannot be used for live acceptance.

Requests use verified bounded HTTPS, no redirects/ambient proxies, dedicated
RFC 9421 evidence keys and exact owner/channel claims. Native secrets stay in
operator-owned private token files/environment; RAG/Modal receive none. GET
polling accepts 202 only as pending, deadline 120s by default (max 900s). Timed-out
native writes are never retried automatically: reconcile before another run.

## Exact live command

Commission all fields in [EVIDENCE-HOOKS.md](EVIDENCE-HOOKS.md), including two native
identities/private DMs, the approved canary and job-bound controller/audit. Use
an approved **serving** Modal manifest with min1/max4/buffer0/concurrency1,
workspace `bdcenter-ai`, actual deployment/model/image/tokenizer/policy/region
pins. The bundled manifest is fictitious and not deployable. Set `admin`,
`student_a`, `student_b` origins to `https://motc.albasarcamp.org`; provision the
private `api`, `gateway`, `retrieval`, `evidence`, `modal_audit` origins. Native
roles use `ACCEPTANCE_ADMIN_TOKEN`, `ACCEPTANCE_A_TOKEN`, `ACCEPTANCE_B_TOKEN` or
private token files. Evidence/audit require dedicated private keyring files,
purpose and owner/channel claims; `SSL_CERT_FILE` can supply the university CA.
Every target with a request `keyring_file` also requires a separate
`response_keyring_file` containing the server's `result-write` verification key.
The client verifies the exact response bytes, target, site, owner/channel,
freshness and nonce before parsing evidence. Repeated response nonces are refused
throughout one CLI run, including pending responses. The private collectors must
use the existing virtual-request response-signing format in `scr/exchange/http.py`.

```sh
PY=python3.12
"$PY" tools/acceptance_v2/run.py \
  --plan /secure/acceptance/motc-plan-v2.json \
  --manifest /secure/acceptance/approved-modal-manifest.toml \
  --timeout 300 \
  --output /secure/acceptance/runs/motc-20261020-v2-01
```

**NOT RUN live.** Deploy the reviewed code, configure the approved run ID and
observer public keys, and commission actual source collection/controllers before
claiming a production PASS. See EVIDENCE-HOOKS.md for exact source/configuration
and the six changed native runtime files requiring a Press re-export.
A successful live report proves the two-student engine scenario for that release
and site only. FINAL v2 §7 additionally requires operator DR/restore/tombstone,
performance under indexing and LMS baseline, host isolation, and staged rollout
records; this harness does not claim to execute those operational drills.

The standalone deployment classifier is still available:
`"$PY" -m tools.acceptance_v2.error_log --evidence /secure/commissioning.json`.
It accepts `phase4` or a standalone Error Log window and emits counts only.
