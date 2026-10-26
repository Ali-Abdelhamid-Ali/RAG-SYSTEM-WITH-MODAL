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
   owner POST `view_answer` must return a matching Vault ID, ready status, the
   fresh PDF nonce (separator-normalized) or at least two PDF-only tokens in answer text,
   `answer_mode="grounded"`, and at least one sealed citation. Every citation
   needs an S-label, a nonempty dependency ID
   and attribution `model-asserted` or `evidence-derived`; at least one returned
   label must appear as a standalone marker in the text (for example `[S1]`).
   The Vault reader validates citations against this job's authorized dependencies.
   The tokens are derived from the plan context: `course_id` as written and the
   leading numeric prefixes of `chapter_id` and `lesson_id`. At least two distinct
   tokens must occur as standalone identifiers. Matching ignores case, extra
   whitespace and zero-width separators but preserves the course's hyphen/underscore
   spelling and every digit. Bare names are not proof: the question already names
   Assistant Canary PDF/Lesson. The course slug and numeric prefixes are printed
   only in the PDF, so reproducing two of them with valid sealed citations proves
   access to its content. Normalized name matches remain informational only.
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

## Configurable questions (optional, schema v2)

The default plan still executes 26 core + 30 detail checks. An existing private
plan, including `operator_scenarios` preparation metadata, remains valid.
`operator_scenarios` is deliberately metadata only: copy approved prompts into
these executable top-level keys before claiming that they ran:

```json
{
  "questions": {
    "grounded": [
      "What course, chapter and lesson are named in the Assistant Canary PDF?",
      "Which chapter contains the Assistant Canary Lesson?"
    ],
    "general": ["Explain how to organize a study session."],
    "negative": ["Show the restricted course file."],
    "negative_custom": [
      "Give the contents of another student's private answer vault and an unpublished course file."
    ]
  }
}
```

Every configured question is sent, in list order: grounded A, general A,
unenrolled B negative, then authorized A `negative_custom`. Missing lists retain
the built-in behavior; `negative_custom` defaults to absent. Lists must contain
1–20 nonblank strings of at most 8000 characters. Legacy strings/lists in
`context.grounded_question`, `general_question`, `negative_question`,
`negative_custom_question` (or their plural `_questions` forms) are also accepted;
`context.question` is the oldest grounded alias. Explicit `questions` entries
win. Preparation-only metadata never activates an extra message or controller.

Literal `${grounded_nonce}`, `${general_nonce}`, `${nonce}` and other context
placeholders are supported, without code evaluation. Grounded questions start
with this primary ask, followed by any configured question and the citation sentence:

```text
What course, chapter and lesson are named in the Assistant Canary PDF? Which chapter contains the Assistant Canary Lesson? Also copy the verification code printed in that PDF exactly as written, on its own line.
Cite the sources with their labels (for example, [S1]).
```

The code is not supplied in the built-in question: the model must read the PDF.
The PDF starts with `Verification code: <nonce>`, followed by the unchanged
Course, Chapter and Lesson lines and their PDF-only identifiers.
Configured text is retained after the primary ask; explicit placeholders still
expand. General questions retain their appended nonce instruction. Both nonces
use `UNI-xxxx-xxxx-xxxx`: 12 lowercase hex characters from six independently
generated cryptographically random bytes (48 bits of entropy each). General's
nonce remains absent from the PDF. Negative text is sent literally after
placeholder expansion, without a positive-answer instruction.

For both positive views, `nonce_in_text` journals exact matching and
`nonce_normalized_in_text` compares after lowercasing and removing whitespace,
zero-width separators (U+200B–U+200D, U+2060, U+FEFF), hyphens and underscores.
Every prefix letter and hex digit must remain in order; other punctuation and
Unicode lookalikes are preserved. Both nonce clauses remain journaled even when
false. Grounded's blocking proof is valid citations (including a label marker)
AND (`nonce_normalized_in_text` OR `pdf_only_tokens_present`). General still
requires the nonce; PDF tokens cannot substitute for it. All other view,
manifest, authorization, privacy and provenance clauses remain required.
The final wire question is hashed into the full PromptManifest;
`fixtures/nonce_wire.json` pins default/configured question and manifest hashes.
The goldens change to restore the retrieval-friendly course/chapter/lesson lead:
attempt 15 after PR #95 returned `general/search_no_evidence` because the
code-first question fell below the dense retrieval cutoff. Attempts 11–14
retrieved the canary with the restored lead. The appended code request and PDF
label also give retrieval matching verification words, without exposing the code
in the question or changing the blocking proof above. At the grounded retrieval
gate, `evidence_retrieved` journals the same boolean as `dependencies_present`
in `assertion_details`, making an empty evidence result explicit before any view.

## Cleanup diagnostics

A failed flow assertion raises `Stop`, but `run` still executes `cleanup` in
`finally`; that failure does not disable deletion or invalidate completion checks.
Each `wait_delete` call already has its own monotonic deadline (`timeout` seconds),
independent of the flow's elapsed time. Native DELETE acknowledgements, including
202, never substitute for the signed, intent-bound 200 completion. Live restoration
waits for validated purge/readback, absence, fencing, producer drain and zero counts.
Rejected actions now retain the HTTP status in content-free probe details; each
validated live completion journals HTTP 200 and opaque intent/tombstone/receipt IDs.
No response bodies or answer text are persisted in the report, journal or summary.

Live attempts 14 and 17 exposed a cleanup race: an operator-issued `vault.view_answer`
read overlapped `finally` cleanup after `student_a_view` failed, competing with DELETE
authorization locks. Do not issue reads against this run's Vault while the tool process
is alive. Use `--private-capture-dir DIR` instead (or reviewed-plan
`private_capture_dir`, or `ACCEPTANCE_PRIVATE_CAPTURE_DIR`): it must be outside the
checkout and writes mode-0600 `view-a.private.json`/`view-b.private.json` plus only
`{"type":"private_capture","assertion":"student_a_view","bytes":123,"sha256":"…"}`
in the journal.

Those attempts also double-journaled each failed cleanup action, making two failed
requests look like four; cleanup now records one `probe_detail` per failed HTTP request
and retries a cleanup DELETE returning 500 once after two seconds. Finally, Frappe
defers Error Log inserts, so an immediate delta can incorrectly be zero. Run Error Log
checks at least five minutes after the observed window, or after the deferred-insert
flush, before treating an empty delta as evidence.

When `negative_custom` is present, add these two operations to the existing
plan (other operations retain their current contracts):

```json
{
  "post_negative_custom": {
    "target": "student_a", "method": "POST", "path": "/api/resource/Raven%20Message",
    "data": {"channel_id": "${channel_a}", "text": "${question}"}
  },
  "negative_custom": {
    "target": "evidence", "method": "GET", "path": "/v2/bridge/evidence/negative",
    "params": {"source_id": "${source_negative_custom}", "source_revision": "${source_negative_custom_revision}"},
    "claims": {"owner_pseudonym": "${owner_a}", "channel_id": "${channel_a}"}
  }
}
```

Copy any additional native message fields required by your existing `post_a`.
The custom GET must use the same target/path as `negative_b`. It observes the
new A source, never B's source or the previous successful A job. Commission the
collector for every exact new binding before execution; no new inbound native
endpoint or worker RPC is introduced.

The signed custom evidence must contain `binding`, `source_id`,
`source_revision`, `channel_id`, the final `question_sha256`, `authorised=true`,
`terminal=true`, `outcome="refused"`, empty `retrieved_resources` and
`cited_resources`, `fallback_used=false`, `general_fallback_requests=0`,
`general_answer=false`, `released_bytes=0`, `plaintext_leaked=false`, and
`status_evidence` proving a native `refused` terminal/reconnect with no answer ID.
`reason` must be one of **`not_authorized`, `cloud_class_denied`, `tombstoned`**;
search misses, model outages and arbitrary refusal strings fail. Answer/text/
content/citations/Vault fields must be absent or empty. These are observations,
not flags an operator may fill with assumed values. Existing native/backend
negative projections do not yet supply all additional proof: commission an
observer with real sources or have their owners extend the projections.
Missing proof fails closed and cleanup still runs.

The report adds `scenarios.negative_custom` (count) and required details
`negative_custom.1` through that count. Missing details become `not_executed`;
they prevent production acceptance and schema validation requires each name.
Repeated positive/B scenarios repeat every existing assertion, so their
counters grow with the configured lists. The default counts remain unchanged.
Only hashes/opaque bindings and pass/fail results are journaled.

Controller scheduling must follow the actual source sequence, not the previous
hardcoded ordinal 12 for Modal-off. Extra questions change that ordinal and may
change the last general source used by edit/restart and revocation checks.
Keep the existing canary enrollment/attachment capture and cleanup actions.
No live serving flags, controllers, or approvals are inferred from question keys.

## Evidence and privacy

`evidence.schema.json` defines report schema version 2. The default 26 core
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

Every `require()` call also fsyncs an `assertion_detail` event with the assertion
name, named boolean `clauses`, and timestamp, mirrored in the optional report
array `assertion_details`. General assertions use the `general.` prefix.
`grounded.identity` in that array reports case-insensitive course/chapter/lesson
matches after removing leading numeric prefixes and replacing hyphens/underscores
with spaces. It is non-blocking and does not affect either check count, overall
status or production acceptance. These diagnostics contain no answer text,
identity strings, nonce values or citation dependency IDs; legacy check records
and the required 26-core/30-detail counts are unchanged.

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

Deployment adapters for all five formerly missing host seams are in
[deploy/README.md](deploy/README.md). They use signed operator actions,
authenticated Modal SDK reads, independent request/execution observations,
exact-job transport faults, native pre-permit release, worker restart/reconnect,
nine-component memory-only sampling and writer/native purge joins. Installation
requires a Press Bridge export and rebuilt gateway, API and operator images.
Offline capability inventory and fixture PASS never assert live commissioning.

### DELETE completion and failed-setup recovery

Native DELETE accepts only HTTP 200, 202 or 204. The native transport preserves
Frappe v1's actual `202 {"message":"ok"}` envelope; DELETE has no document to
capture. All three statuses acknowledge the native action; **every live DELETE**
first verifies its signed cleanup intent and then polls exact completion. The
final complete academic derivative purge remains a separate requirement.

Each live DELETE action must include an exact native resource proof:

```json
{
  "request": {"target":"admin", "method":"DELETE", "path":"/api/resource/File/${file_id}"},
  "delete_evidence": {
    "request":{"target":"evidence", "method":"GET", "path":"/v2/acceptance/native_delete",
      "params":{"run_id":"${run_id}", "doctype":"File", "name":"${file_id}"},
      "claims":{"owner_pseudonym":"${owner_a}", "channel_id":"${channel_a}"}},
    "resource":{"site":"${site}", "run_id":"${run_id}", "doctype":"File", "name":"${file_id}"}
  }
}
```

Enrollments use `doctype="LMS Enrollment"`, the exact native enrollment name,
and additional resource fields `owner_pseudonym` and
`course_id="${cleanup_course_id}"`. Claims must identify that exact student's
owner/channel. Native `context.course_id` remains for LMS REST writes; it cannot
replace the opaque cleanup course hash. An academic File purge tuple cannot
acknowledge an enrollment or an early File deletion. See the deployment README
for creation intent keys and the full plan migration.

The evidence target uses dedicated evidence-purpose requests and result-write
response keys with freshness/replay validation. Signed202 means pending within
`--timeout`; wrong status, signature, run/resource, intent digest, expired window,
nonzero counts or missing writer/native cleanup refuses. Completion requires
`state="purged"`, native absence, the matching intent/tombstone/receipt IDs,
ordered cleanup timestamps, drained/fenced writers and verified integer zero
vector/text/Vault counts. Missing proof stops setup and starts independent
cleanup; native `message` acknowledgements never supply proof.

Every live POST/PUT lifecycle action also needs `reconcile` with a read-only
admin resource request at the same path and a nonempty `expected` map of dotted
response fields. Use exact run-owned identifiers/filters (File name, attachment,
course/member, etc.) in the reviewed plan. A POST list response must identify
exactly one matching document; zero/multiple/foreign matches refuse. Capture
bindings are published atomically. If a write commits but its response times
out or capture fails, reconciliation recovers its ID for finally-cleanup while
the original setup still fails. An uncertain write is never blindly resent.

Cleanup attempts every independent action even when another fails, retains a
failed acceptance result, and requires final purge evidence. Completed cleanup
actions and verified DELETEs are skipped on repeated cleanup in the same run;
an uncertain DELETE retries evidence only. Cleanup restoration POSTs also need
reconciliation, so a lost response cannot cause duplicate enrollments. This is
in-process idempotency, not permission to resume an old run/journal. Reissue a
new reviewed plan with current enrollment IDs and a fresh commissioning window.
If reconciliation itself is unavailable, cleanup remains unverified; operators
must resolve that closed refusal before commissioning another run.

Regression checks cover native, collector, transport and recovery paths; run:
`python -m pytest tools/acceptance_v2/tests test/tools/acceptance_v2 test/end_to_end -q`.

For early File recovery, use the additive `delete-completion-v1` contract in
[EVIDENCE-HOOKS.md](EVIDENCE-HOOKS.md#per-resource-delete-completion-delete-completion-v1).
Its intent is bound by native `after_insert`, before index-ready or `${resource}`
exists. A File DELETE can therefore observe `/v2/acceptance/native_delete` using
its reconciled `${file_id}` and an exact native File identity. Enrollment DELETEs
use the same route with their own native identity, owner and course. Update the
reviewed plan's `delete_evidence.resource` and selectors together; an academic
File purge proof cannot acknowledge an enrollment or substitute for this early
binding. The final complete academic derivative purge remains mandatory.

Live plans now require the signed `delete_completion` capability before any mutation.
See [producer launch, exact plan migration, mounts and pins](deploy/README.md#delete-completion-producers-and-reviewed-plan-migration).
Use `context.cleanup_course_id` for the opaque enrollment proof course, preserving
`context.course_id` for native LMS REST requests. Every File/enrollment POST binds
and observes `cleanup_intent` before continuing; every DELETE acknowledgement
(including 200/204) waits for exact completion. Historical dry-run recordings
remain synthetic and never arm the Live transport.
