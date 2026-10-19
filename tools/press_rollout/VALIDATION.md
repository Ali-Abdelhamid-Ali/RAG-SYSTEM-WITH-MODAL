# WP8 handoff

WP8 made no commit, contacted no production API, and modified only its assigned
paths. Execution is intentionally deferred to the orchestrator.

Implemented:

- `infrastructure/production/RUNBOOK.md`: current Arabic A₀ workflow, three hosts,
  exported app source, exact release/candidate pins, disk/backup/rehearsal gates,
  Press/agent configuration persistence, install/migrate, postflight, compatible
  rollback preserving Vault/tombstones, legacy isolation/decommission.
- `bridge/PRESS_INSTALL.md`, `bridge/deploy/*.conf`: exported packaging contract
  and rehearsal-only queue references; no manual live supervisor installation.
- `tools/press_rollout/{preflight,plan,apply,rollback}.py`, `core.py`, `README.md`:
  standard-library REST client, reviewed plan digest, purpose-scoped endpoints,
  read assertions, dry-run, token-file/env loading, no redirects, bounded replies,
  private durable journals, async resume and unknown-outcome refusal.
- `test/tools/press_rollout/`: synthetic recorded metadata fixtures and behavior
  tests; current runbook safety/refusal tests replace retired shell recipes.
- `tools/production/press_rc2/packet.py`: retired mutation/monitor CLI phases
  refuse before framework import or receipt creation. Historical audit remains.
  Replacement test checks all refused phases; new engine tests preserve unknown
  outcome/no-retry behavior. RC2 receipt tests now use a canonical temporary path
  on macOS, retaining their symlink/public-directory refusal assertions.

The preserved agent source consumes `no_of_wokers` in the regenerate template;
blindly renaming it is unsafe. Press dashboard update_config also reconstructs
bench_config and only supports http_timeout, so it cannot persist gunicorn/caps.
The runbook records native admin gates instead of inventing callable APIs.

Validation executable:

```bash
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest test/tools/press_rollout test/infrastructure/production/test_runbook_safety.py test/tools/production/test_press_rc2_*.py -q
"$PY" -m ruff check tools/press_rollout test/tools/press_rollout test/infrastructure/production/test_runbook_safety.py test/tools/production/test_press_rc2_main.py
"$PY" -m tools.press_rollout.plan --dry-run --plan test/tools/press_rollout/fixtures/plan.json --fixture test/tools/press_rollout/fixtures/responses.json --evidence test/tools/press_rollout/fixtures/evidence.json
make lint-ratchet "PY='$PY'"
git diff --check
```

Focused suite: **112 passed, 4 subtests passed**. Ruff and whitespace checks pass.
Dry-run prints all **15 steps**, ending with postflight; the fixed fixture date
intentionally reports stale evidence. Plan SHA256:
`eb877bf39109e427e6aa70ff237ad8656ab4393bca7a0bb490f2982a9b48cb52`.

Import ratchet fails on an inherited bridge→bridge in-function import count
(12 vs baseline5). A clean `git archive HEAD` in
`/private/tmp/wp8-baseline-06b2753c` reproduces exactly the same failure and total
285 (baseline300). WP8 did not edit bridge runtime Python.

Full definition-of-done command (no selection/exclusions):

```bash
"$PY" -m pytest test/tools/production test/infrastructure/production/test_runbook_safety.py test/tools/press_rollout -q
PATH="/opt/homebrew/opt/openssl@3/bin:$PATH" "$PY" -m pytest test/tools/production test/infrastructure/production/test_runbook_safety.py test/tools/press_rollout -q --tb=short
```

The first completed run before the canonical temp-path fix and four additional
negative cases: 379 passed, 49 failed, 9 skipped, 3 errors, 4 subtests passed.
System `/usr/bin/openssl` is LibreSSL3.3.6; certificate tests produce
CA_MD_TOO_WEAK. The same certificate and missing-tokenizer failures reproduce
on a clean starting archive. Homebrew OpenSSL3 is present; the second command
separates this environment issue from integration changes.

Final OpenSSL3 full run: **421 passed, 14 failed, 9 skipped, 4 subtests passed**;
no setup errors. Failures: 12 obsolete runbook assertions in WP6/WP7 tests,
1 bridge-provenance refresh needed after the new/updated deploy files, and
1 inherited missing-tokenizer failure. The 12 runbook assertions are not waived:
their owners must retain the underlying backup/secret/digest guarantees while
moving them to the supported current RAG workflow. The exact production-suite
DoD is therefore **not green**. Final scoped rerun remains **112 passed**.
Neither skipping these tests nor restoring retired inbound/unsafe operational
recipes was used to manufacture a green result.

Cross-WP requests (not edited because outside WP8 ownership):

1. **WP6** `test/tools/production/test_backup_restore.py` and
   `test/tools/production/test_prepare_secrets.py`: replace expectations of the
   removed §2.x/§5/manual restore/rotation recipes with the current supported RAG
   operations document and contracts. Keep backup-to-migration writer exclusion,
   encryption/restore tests, and add latest-tombstone-before-read/write assertions.
   Provide that separate operations document under `infrastructure/production/`
   so the Press runbook does not reintroduce the retired inbound architecture.
2. **WP7** `test/tools/production/test_release_scripts.py`: migrate RAG release
   installation and private MariaDB shell-example tests to that RAG operations
   document; retain the private-option-file/cleanup and digest-chain guarantees.
   New WP8 tests assert those retired manual recipes are absent from Press flow.
3. **WP7 + orchestrator (assign root-manifest ownership)**
   `BRIDGE_SOURCE_PROVENANCE.json` and
   `test/tools/production/test_bridge_source_parity.py`: regenerate exported
   bridge entries/hashes, including the updated PRESS_INSTALL/deploy files and
   new assistant_files reference. Do not hand-edit old hashes or waive parity.
4. **WP2** `bridge/raven_chat_bridge/**`: resolve inherited in-function import
   regression (12 vs5) in the actual modules; no baseline increase requested.
5. **Release/infra owner** `tools/production/semantic_preflight.py` and
   `test/tools/production/test_semantic_preflight.py`: check/refuse legacy policy
   before attempting to open an unavailable tokenizer, or provide the required
   reviewed local artifact offline. The clean starting tree already fails here.
6. **Press operator, outside monorepo**
   `agent/templates/bench/supervisor.conf`: support no_of_workers with a temporary
   no_of_wokers compatibility fallback, then remove legacy keys only after a
   second rebuild proves one process per queue. Hash/review the production source.
   Confirm group-level resource overrides persist and are not overwritten by the
   dashboard editor or autoscaling. Do not change global agent defaults.

Assumptions/open items: exported artifact filenames and generated Press IDs await
WP7/live inventory; gates are human-verified private reports, not claims of live
execution. Hardening still blocks production builds (84% disk), and backup audit,
actual DB buffer-pool size and source-specific API permissions need closure.
Fixtures are synthetic and cannot authorize writes. External source/controller
operations remain explicit manual gates where REST support has not been proved.

Definition of done: runbook/scripts/fixtures/dry-run/scoped security tests complete;
the full production-suite gate is not green until the integration requests above
are resolved. No hidden skips or security-test weakening were introduced.
