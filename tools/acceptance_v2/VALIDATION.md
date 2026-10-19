# EVIDENCE-HOOKS validation update

The original WP10 handoff below is historical. This follow-up changes runtime
readers, the optional sealed-provenance contract, corresponding packaged copies,
fixtures, and the vendored shared-auth wheel. Hook inventory, security limits and
remaining operator work are in [EVIDENCE-HOOKS.md](EVIDENCE-HOOKS.md).

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest test bridge/tests -q
```

**4874 passed, 0 failed, 282 skipped, 3 xfailed, 1 xpassed; 4 subtests passed.**
The skips include 261 disposable-MariaDB tests, missing local ML/tokenizer
artifacts, sandbox TCP listeners and the absent Raven source cache. No live
MariaDB, Press, native Frappe, model execution, network or production acceptance
is claimed. A subsequent drill-isolation review added explicit protection from
shared circuit-breaker/fallback effects; its final targeted verification was:

```sh
"$PY" -m pytest test/scr/gpu_modal/gateway/test_permits.py -q
```

**40 passed, 0 failed.** The canary test uses a breaker threshold of one, observes
zero generation POSTs for the tagged request, a closed shared breaker, no fallback
header, a consumed permit, a cleared in-worker flag and a successful unrelated ID.

```sh
"$PY" -m ruff check $(git diff --name-only -- '*.py' | rg -v '^tools/press_rollout/') scr/exchange/evidence.py test/scr/integrations/test_evidence.py bridge/tests/test_evidence_hooks.py --output-format concise
make lint-ratchet PY="$PY"
git diff --check
```

Ruff **0 findings** on changed Python files/new hooks; boundary ratchet **PASS,
105/105**, no increase, zero private/unmapped imports or business cycles;
whitespace check **PASS**. Existing parallel `tools/press_rollout` edits are
excluded from this WP's Ruff invocation and were not modified by this WP.
Python 3.14 syntax compilation passed for **81** changed/new Python files; no
Python 3.14 dependency installation or native bench runtime is claimed.

```sh
"$PY" tools/acceptance_v2/run.py --dry-run --output /tmp/evidence-hooks-strict-dryrun
```

**26 assertions PASS, 0 FAIL**, fixture mode, `production_accepted=false`.
The fixture now checks matching native/API AAD and ciphertext digests and the
actual Vault view; a self-reported `seal_verified` boolean cannot pass that check.

No tests were deleted. Legacy absence/route-inventory tests retain their old
refusal checks and enumerate only the added protected audit readers. Provenance
tampering fails real AES-GCM decryption; unknown writers prevent drain proof.
The retrieval input file was renamed `requirements.in` ->
`requirements-input.txt` (pins unchanged), with Docker/test references updated
and the new file explicitly included in the dependency security inventory. This
fixes three inherited full-suite failures without bypassing the security guard.

The shared environment has no `pip`, so the normal offline-wheel shell script
could not build. No installation/download was attempted. The available local
setuptools backend built the SDK directly from the script's staged `scr/shared`
source, with `SOURCE_DATE_EPOCH=1720000000`. Vendored wheel SHA256 is
`db0afc09a8600f854e2ce15782d70cb0eb0512d82d9b7470b5d059af4d4c6fc5`;
Bridge metadata and the exporter pin were refreshed. Release/source-parity tests
passed (**210 passed, 1 skipped**).

Definition of done:

- [x] Protected read-only native chain/current-gate and Host3 evidence readers.
- [x] Gateway manifest/request provenance authenticated in AES-GCM and persisted.
- [x] One exact canary dispatch refusal; zero fallback/shared breaker effects.
- [x] Loaded retrieval manifest fingerprint and writer/index/drain metadata.
- [x] Harness uses actual paths, native revisions/POST view and native AAD proof.
- [x] Tests/gates, packaged auth source parity, no commit or live mutation.
- [ ] Commission an actual revocation hold and native canary/cleanup projection.
- [ ] Finish catalog-to-index completion and wire writer vector readback into the
      operator collector; API SQL snapshots correctly report unknown vector count.
- [ ] Independently corroborate Modal execution/account/network and complete
      metadata log collection; approve production pins and execute live acceptance.

---

# WP10 validation handoff

Only new `tools/acceptance_v2/**`, `test/tools/acceptance_v2/**` and
`test/end_to_end/test_acceptance_v2_entrypoint.py` were written. No existing
code/tests/retirement records were removed or changed. No commit, installation,
download, deployment, live mutation, paid request or sub-agent was used.

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest test/tools/acceptance_v2 test/end_to_end -q
```

**155 passed, 0 failed, 0 skipped**, 13.39s. This includes the unchanged actual
A0 Bridge-pump/exchange/runner/encrypted-Vault offline flow and the standalone
WP10 CLI from both file/module entrypoints. Tests disable sockets. Adversarial
fixtures cover crossed source/job/revision/event/question digest, stage permits,
tuples/semester, gateway inference-vs-HTTP IDs, workspace/model digest/execution,
sealed metadata, receipt/card duplicates, B's retrieval/view, revocation,
job-scoped no-fallback failure, non-vacuous log coverage/leaks, purge/drain,
malformed JSON/HTTP and protected artifacts/credential handling.

```sh
"$PY" -m ruff check tools/acceptance_v2 test/tools/acceptance_v2 test/end_to_end/test_acceptance_v2_entrypoint.py --output-format concise
make lint-ratchet PY="$PY"
git diff --check
```

Ruff **0 findings**. Ratchet **PASS, 105/105**, zero unmapped/private imports or
business cycles. Diff whitespace check passed. Python 3.14 syntax compilation of
all **8 new Python files** passed; no Python 3.14 runtime/bench install is claimed.

```sh
"$PY" -c 'from importlinter.cli import lint_imports_command; lint_imports_command()'
```

Report-only import-linter exits 1: **2 contracts kept, 8 broken** in the existing
`scr` graph (170 files / 309 dependencies). These are inherited, consistent with
`scr/runner/VERIFICATION.md`; WP10 changes no `scr` module or root lint config.

```sh
"$PY" tools/acceptance_v2/run.py --dry-run --output /tmp/wp10-final-evidence
```

**26 assertions PASS, 0 FAIL**, exit 0. Outputs are
`acceptance-report.json`, `evidence-journal.jsonl`, `summary-ar.txt` under that
private directory. `mode=fixture`, `production_accepted=false`. Use a fresh output
directory on repetition. The plan/manifest/IDs are synthetic and are not a
production receipt.

Definition of done:

- [x] Reviewable native REST sequence, bounded HTTPS/HMAC/replay-fixture transport.
- [x] Fresh nonce PDF/citations, source-to-view ID/revision assertions, negatives.
- [x] Real config egress dry-run, metadata-only durable JSON/Arabic output.
- [x] Cleanup in finally, mediated-writer evidence required; unknown cleanup fails.
- [x] Offline adversarial tests, preserved A0 end-to-end and enforced gates green.
- [x] Existing/missing evidence inventory, exact live command and owner requests
  in `README.md`.
- [ ] Native audit projections, platform execution binding in sealed provenance,
  deployment/retrieval readiness pins and complete writer/log evidence hooks.
- [ ] Approved production pins, two commissioned native identities/canary course,
  job-scoped fault/barrier commissioning and real motc/Modal acceptance plus purge.

The last two items require WP2/3/4/5/6/operator work outside this scope. The
missing evidence is broader than a tiny read-only endpoint; no false production
acceptance or fabricated platform identifiers were substituted for it.
