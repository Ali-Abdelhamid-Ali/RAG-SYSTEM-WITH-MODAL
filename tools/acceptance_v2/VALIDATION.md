# WP-ACCEPT landing and evidence-hook validation — 2026-10-21

## Landed harness

[PR 20](https://github.com/bdcbiz/RAG-SYSTEM-MVP-UNI/pull/20) merged as
`5ac5452d84011ea95679b3a25c725d5650fe527b`. Its final local gates were 360
acceptance/end-to-end tests, 5115 full-suite tests, 105 boundary violations
against baseline 105, zero scoped Ruff findings, clean whitespace and a passing
26-core/30-detail fixture run. Remote CI failed before running steps; the
operator explicitly authorized merging on local gates. No live acceptance or
deployment was performed.

## Evidence-hook implementation

The operator assigned runtime ownership for this follow-up. All twelve required
hooks now have sources and tests; see [EVIDENCE-HOOKS.md](EVIDENCE-HOOKS.md) for
source ownership, exact projections and commissioning commands.

- Backend SQL evidence exposes the full content-free manifest, result mode and
  actual retrieval/duplicate-submission counters. It never decrypts an answer.
- Native commissioning observes approved canary status publication, reconnect,
  nine exact release holds, committed enrollment revocation, process identity,
  duplicate/edit lifecycle, Error Log counts and actual Vault row cleanup.
  Existing System Manager authorization and GET-only projections remain.
- Independent local collectors join real writer fence/readback, Modal Server
  logs/image/context and separately signed network observations, fault/process
  controller results and nine-component log scans. They publish closed metadata
  using separate Ed25519 authority keys; the API has only public verification
  keys. Existing RFC 9421 evidence/response purposes protect the read routes.
- Modal execution receipts use a dedicated pipe; arbitrary engine output remains
  suppressed. A server receipt is not described as a Modal FunctionCall ID.
- Evidence expires within 30 days; native retention physically removes canary
  Vault derivatives before discarding source mappings, including when approval
  configuration is removed. Original Raven messages are preserved.
- Main's frozen bridge model copy is synchronized with the approved contract.
  No main contracts, Modal image/bootstrap/schedule or rerank changes were lost.

## Final local commands and results

Commands use `PY=python3.12` for portability. The actual interpreter was the
shared `repo/.venv312/bin/python` supplied by the operator.

```sh
"$PY" -m pytest test/tools/acceptance_v2 test/end_to_end -q
"$PY" -m pytest bridge/tests -q
"$PY" -m pytest -q
git ls-files -z --modified --others --exclude-standard '*.py' | xargs -0 "$PY" -m ruff check --output-format concise
make lint-ratchet PY="$PY"
git diff --check
"$PY" tools/acceptance_v2/run.py --dry-run --output .cache/wp-accept-hooks-release5
```

- Scoped acceptance/end-to-end: **364 passed**, zero failures/skips.
- Bridge suite: **280 passed**, zero failures/skips.
- Full suite: **5517 passed, 279 skipped, 3 xfailed, 1 xpassed, 6 warnings,
  4 subtests passed**, zero failures. Skipped MariaDB tests require a disposable
  schema; no production database was used.
- Ruff: **0 findings** across every changed Python file.
- Ratchet: **105 / baseline 105**; private-name imports and unmapped paths zero.
- Whitespace: **PASS**. Dry run: **26 core + 30 v2 detail checks PASS**,
  `mode=fixture`, `production_accepted=false`. Artifacts remain private.

The modified/untracked file set was scanned using
`gitleaks dir --no-banner --redact --config .github/gitleaks.toml` on an isolated
copy. Exit 1 contained **8 reviewed generic-api-key false positives**, all the
public tokenizer SHA256 in `fixtures/happy.json`, matching the existing pinned
Modal content manifest. Runtime sources/tests introduced no scanner findings.
No secret allowlists were changed. No machine-specific paths, temporary
artifacts or credentials are included in the diff.

## Replacement security coverage and operational limits

No legacy security assertion was deleted. The retired-route inventory explicitly
recognizes the new authenticated read route and tests unsigned GET refusal and
POST refusal. Linkage tests still verify all three commissioning registrations
with a fresh module load. Raw log samples remain fixture-only; live hygiene
requires compact hashes/counts bound to both nonces and both canary identities.
Tests cover each required hook, missing evidence, signature tampering, wrong
binding/authority, unsafe permissions, expiry and failed collection/restoration.

**Required hooks implemented:** chain, general, index, modal_execution, negative,
status, revocation_barrier, failure, lifecycle, hygiene, error_log, purge.
**Optional hooks deferred:** alternate job-ID/standalone-library plan selectors
and a separate Error Log CLI invocation. Underlying facts remain mandatory.

**Needs Press redeploy: yes.** Re-export these six native runtime files under
`bridge/raven_chat_bridge/`: `commissioning.py`, `control.py`, `policy.py`,
`ui_actions.py`, `vault.py`, `v2_models.py`. Registered metadata changes are
`bridge/endpoint_contracts.json` and `bridge/module_boundaries.json`; native
coverage is in `bridge/tests/test_acceptance_collectors.py`.

Operators must deploy the backend/gateway/Modal image, commission independent
observer keys and actual host adapters, configure approved canaries, capture the
Error Log baseline, execute the live plan/fault/restart and verify cleanup. No
production acceptance is claimed by source implementation or synthetic fixtures.

## Definition of done

- [x] Harness landed through PR 20 with local gates and merge evidence.
- [x] Twelve mandatory runtime hooks and per-hook security coverage implemented.
- [x] Scoped/full/bridge suites, Ruff, ratchet, whitespace and dry run pass.
- [x] Exact Press file list and commissioning/retention procedure documented.
- [x] Hook landing prepared with local gates; merge evidence belongs in PR history
  and the final operator handoff.
- [ ] Press/Host3/Modal rollout, observer commissioning and live production run
  (operator deployment work; no source hook is deferred).

## ACCEPT-PROMPTS — configurable questions

Only `tools/acceptance_v2/**` and `test/tools/acceptance_v2/**` changed. No
existing assertion or security test was removed. The runner now preserves
approved custom prompt content, expands literal placeholders, and appends the
nonce/label instruction needed to retain all existing positive answer checks.
Every grounded/general/B-negative list entry executes; A's supplementary
`negative_custom` uses its own source binding and numbered required detail.

Executable plan keys are `questions.grounded`, `questions.general`,
`questions.negative`, `questions.negative_custom`. Legacy `context` singular and
plural question fields remain supported; unchanged private preparation metadata
remains inert. See README's full operation/evidence example. Activating the
custom refusal requires `operations.post_negative_custom` and
`operations.negative_custom`, with A's owner/channel and the newly posted source.
The final question digest binds the signed evidence to the wire question.

Grounded `student_a_view` now blocks on matching Vault ID, ready status, exact or
separator-normalized nonce in answer text, grounded mode, one or more sealed
citations, valid S-label / nonempty dependency ID / closed attribution on every
citation, and at least one
returned label marker in the text. The authenticated Vault reader validates the
citations against authorized job dependencies. Literal course/chapter/lesson IDs
are no longer required in prose. `grounded.identity` is a non-blocking diagnostic
of normalized name matches (case-insensitive, leading numeric prefixes removed,
hyphens/underscores replaced by spaces). General mode retains its warning,
no-citations and no-source-identity checks, with the same nonce OR rule.

All `require()` sites journal named boolean clauses as `assertion_detail` events
and mirror them in optional report `assertion_details`; `$defs/check` and the
26-core/30-detail counts remain unchanged. No nonce, answer, identity text or
dependency ID is included in these diagnostics. `harness.py:make_context` now
instructs grounded questions to cite source labels and ends with:

```text
Cite the sources with their labels (for example, [S1]).
The verification code is on its own line in the source; repeat it exactly on its own line at the end of your answer:
<nonce>
```

The existing final-wire question and full PromptManifest hashing paths are
unchanged. The synthetic
grounded view fixture now includes the sealed citation projection and marker;
its manifest hashes are derived after expansion as before.

Nonce robustness follow-up (2026-10-26): both nonces now use
`UNI-xxxx-xxxx-xxxx`, with 12 lowercase hex characters from `secrets.token_hex(6)`
(48 bits of entropy). `nonce_in_text` remains the primary exact-substring clause;
`nonce_normalized_in_text` compares after lowercasing and removing whitespace,
U+200B–U+200D/U+2060/U+FEFF, hyphens and underscores. The blocking condition is
their OR in both modes; both actual booleans remain in `assertion_details`.
No prefix/hex characters can be substituted, omitted or inserted. Default and
configured question/full-manifest hash goldens in `fixtures/nonce_wire.json`
pin the changed final wire text; dynamic replay digests continue to be derived
after expansion. Production prompt templates in `contracts/` and `scr/` were
read only: neither forbids verbatim copying or imposes a language constraint.
The only brevity rule is “Keep the answer within 512 tokens.” The citation
instruction requires supplied S-labels and does not restrict copying source data.

Local nonce follow-up gates (shared Python 3.12):
`python -m pytest test/tools/acceptance_v2 -q` — **766 passed**, including 31 new
cases covering exact/normalized matches and character mismatches in both modes,
six-byte entropy, and default/configured wire hash goldens.
`ruff check tools/acceptance_v2` plus the changed tests — **zero findings**;
`git diff --check` — **PASS**. Strict replays retain **26 core + 30 details**.
No production, Press or Modal access was used.

Local validation for this view-clause change (2026-10-26, shared Python 3.12):
`python -m pytest test/tools/acceptance_v2 -q` — **735 passed**, including 36 new
view/diagnostic regressions. `ruff check tools/acceptance_v2` and Ruff on the new
test file — **zero findings**; `git diff --check` — **PASS**. Strict synthetic
replays retain **26 core + 30 required details**, with `production_accepted=false`.
No production, Press or Modal access was used.

The synthetic recordings cover default 26-core/30-detail compatibility, multiple
questions in every list, literal custom B/A posts, all three closed refusal
reasons, forbidden citations/general/plaintext, wrong source/revision/owner/site,
wrong question digest, missing evidence, cleanup after failure, optional report
schema requirements and CLI execution without credentials. They never establish
production acceptance. The existing private plan was also validated read-only,
without token access, network calls or native writes.

Local commands (`PY` is the supplied shared Python 3.12 interpreter):

```sh
PY=python3.12
"$PY" -m pytest test/tools/acceptance_v2 test/end_to_end -q
"$PY" -m pytest -q
"$PY" -m ruff check tools/acceptance_v2 test/tools/acceptance_v2 --output-format concise
make lint-ratchet PY="$PY"
git diff --check
"$PY" tools/acceptance_v2/run.py --dry-run --output /tmp/acceptance-prompts-default-20261021-0450
```

Scoped tests: **439 passed**. Ruff: **zero findings**. Ratchet: **105/105**.
Whitespace: **PASS**. Default CLI replay: **26 core + 30 detail PASS**;
custom CLI replay: **26 core + 31 detail PASS**. Both are fixtures with
`production_accepted=false`.

Operational handoff: current `bridge/raven_chat_bridge/commissioning.py`
`acceptance_chain(kind="negative")` and `scr/exchange/evidence.py` negative
projections lack the additional custom proof. Their owners or the commissioned
observer must expose the observed question digest, current A authorization,
closed refusal reason, zero released bytes/general answer and no plaintext
leak, alongside the existing bound native status sequence. Do not populate
assumed proof values. Missing fields fail closed. No runtime code outside this
WP was changed. Extra questions also require controller bindings/scheduling to
follow actual sources rather than the preparation plan's old Modal-off ordinal.

Final full-suite result: **5729 passed, 279 skipped, 3 xfailed, 1 xpassed,
6 warnings, 4 subtests passed**, zero failures (258.39s). The skipped set
includes 261 MariaDB tests without a disposable schema, plus existing optional
local artifacts; no production database or model was contacted.
