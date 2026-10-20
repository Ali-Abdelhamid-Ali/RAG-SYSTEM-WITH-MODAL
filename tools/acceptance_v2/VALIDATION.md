# WP-ACCEPT review validation — 2026-10-20

Changes remain in `tools/acceptance_v2/**`, `test/tools/acceptance_v2/**` and
`tools/raven_linkage/VERIFY.md`. Shared fixtures and other WP runtime paths were
not edited. No commits, pushes, PRs, deployments, university mutations, installs
or provider requests were completed. No production acceptance is claimed.

## Implementation reviewed

- `harness.py`, `assertions.py`, `run.py`, `evidence.schema.json`: both modes,
  full manifest and native bindings, status metadata/reconnect/commit order,
  nine revoke barriers, duplicate/edit/restart, Modal-off and Error Log gates.
- `transport.py`: verify signed evidence response bytes before JSON parsing
  with a separate `result-write` keyring; check target/site/owner/channel,
  freshness and response nonce. A bounded ledger retains all response nonces
  for one run, including pending responses; exhaustion refuses further reads.
  The existing response protocol does not bind request nonce or HTTP status;
  no cross-process replay guarantee is added.
- `run.py`: reject missing response keyrings before any live probe/canary;
  `harness.py`: require an integer capability schema version 2.
- `fixtures/happy.json`: synthetic full transcript and private response-keyring
  configuration examples. Native answers/prompts remain memory-only.
- `README.md`, `EVIDENCE-HOOKS.md`, Raven linkage verifier documentation:
  portable commands, exact mandatory/optional consumers, owner requests and
  Press redeploy requirement. No machine-specific absolute paths remain.

## Commands and results

Commands below use `PY=python3.12` for portability. The actual interpreter for
this review was the shared `repo/.venv312/bin/python` specified by the operator.

```sh
"$PY" -m pytest test/tools/acceptance_v2 test/end_to_end -q
```

Final scoped suite: **360 passed, 0 failed, 0 skipped** (55.26s), up from the
review-start **330 passed**. New coverage verifies actual RFC 9421 signatures,
tampered/unsigned/expired/replayed/wrong-purpose/cross-binding responses,
duplicate headers and missing response keyrings before network use. Every one
of the 12 missing capabilities and invalid schema types fails before writes.

```sh
"$PY" -m pytest -q
```

Review-start full suite: **5085 passed, 282 skipped, 3 xfailed, 1 xpassed,
6 warnings, 4 subtests passed**, exit 0 (406.10s). The MariaDB skip set did not
run without a disposable schema. **Final-source rerun: 5115 passed, 282 skipped,
3 xfailed, 1 xpassed, 6 warnings, 4 subtests passed**, exit 0 (365.01s).

```sh
"$PY" -m ruff check tools/acceptance_v2 test/tools/acceptance_v2 --output-format concise
make lint-ratchet PY="$PY"
git diff --check
"$PY" tools/acceptance_v2/run.py --dry-run --output .cache/wp-accept-reviewed-20261020-final2
```

Ruff: **0 findings**. Ratchet: **105 / baseline 105**, private-name imports and
unmapped paths zero. Whitespace: **PASS**. Dry run: **26 core + 30 v2 details
passed**, exit 0, `mode=fixture`, `production_accepted=false`. Artifacts use
0700 directories / 0600 files. Reuse requires a fresh output directory.

```sh
gitleaks dir --no-banner --redact --config .github/gitleaks.toml tools/acceptance_v2
gitleaks dir --no-banner --redact --config .github/gitleaks.toml test/tools/acceptance_v2
gitleaks dir --no-banner --redact --config .github/gitleaks.toml tools/raven_linkage/VERIFY.md
```

Tools scan: **exit 1, 9 reviewed generic-api-key false positives**, all the
public tokenizer SHA256 already pinned in
`scr/gpu_modal/query_path_inference/medmo_content_manifest.json` and
`infrastructure/modal/manifest.toml`. It is validated by the real manifest
loader and must remain accurate. Test and linkage-document scans: **0 findings**.
No secrets or unrelated files were found in the reviewed diff/untracked set.
No scanner rules or shared allowlists were changed.

## Retirements and replacement coverage

- Legacy unversioned/grounded-only plans are refused with replacement tests.
- The single revocation sample is replaced by nine held decisions and native
  enrollment mutations/view denials, with binding/time/bytes/fallback tests.
- B's former no-citation outcome is refused along with general/ready; only an
  authorization refusal passes. Existing security tests were retained.
- The missing-general-capability regression is generalized to every required
  capability; the original general case remains in that parameterization.

## Landing and required runtime work

The initial restricted session could not write Git metadata. After the operator
enabled full access, `git fetch origin` succeeded and the uncommitted changes
were preserved through a stash/rebase onto `origin/main@50754ac` and reapplied
without conflicts. PR 1 reruns the scoped suite, ratchet, whitespace and dry-run
before commit/push/merge. PR 2 has an explicit ownership override for the runtime
collector sources and their tests; the earlier §7 ownership blocker is lifted
for that follow-up. No live university acceptance is claimed by either PR.

**Required hooks implemented:** existing acceptance consumers plus signed-response
verification; **no missing runtime collector endpoint was implemented**.
All 12 capabilities are required. Required runtime hooks remain owner requests
because §7 explicitly forbids editing WP2/3/4/5 files from WP-ACCEPT. The exact
files/fields and consumers are in `EVIDENCE-HOOKS.md`; advertising capabilities
without records must continue to fail acceptance.

**Optional hooks deferred:** alternate job-ID and standalone library audit
selectors; standalone Error Log invocation (the classifier is integrated).
One valid general no-evidence path suffices. Required underlying index/purge
facts and all release-level operational drills remain required.
**Needs Press redeploy: yes**, for the requested native commissioning/status/
revocation projections. Host3/operator collectors also need rollout.

## Definition of done

- [x] Review scope, security semantics, private artifacts and portable docs.
- [x] Both modes, manifest/status/card/view assertions and nine revoke consumers.
- [x] Signed-response consumer, per-run replay ledger and security regressions.
- [x] Scoped tests, ruff, ratchet, whitespace and synthetic dry run.
- [x] Final-source full suite: 5115 passed, zero failures; skip limits recorded.
- [ ] Fetch/rebase, two reviewed PRs, green remote CI and merge SHAs.
- [ ] Required runtime collectors/holds/fault/restart hooks implemented by owners.
- [ ] Press/Host3 rollout and real native-to-Modal-to-Vault production acceptance.
