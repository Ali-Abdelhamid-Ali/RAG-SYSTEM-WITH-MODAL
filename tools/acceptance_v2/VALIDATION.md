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
