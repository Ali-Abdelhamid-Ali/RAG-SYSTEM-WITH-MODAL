# WP6 offline validation and remaining gates

All edits are in the authorized WP6 paths; RUNBOOK.md and shared fixtures were
not changed. No commit, deployment, download, package installation or remote
server operation was performed. Docker Compose CLI is installed; the Docker
daemon is unavailable. Torch/FlagEmbedding and actual weights are not present
in the shared API test virtualenv, so inference/SLO/VRAM claims are unmeasured.

The commands below run from the worktree root unless specified. Shell variable
`PY` denotes this exact interpreter:

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest test/infrastructure/production/test_compose.py test/infrastructure/retrieval test/tools/production/test_backup_restore.py test/tools/production/test_prepare_secrets.py -q --tb=short
```

**Final result:120 passed,0 failed,0 skipped (25.56s).** Includes unchanged dump
parsing/content-marker regressions; encrypted corruption/path/symlink refusal;
post-backup tombstone restore, failed replay fencing and no automatic starts;
purpose isolation/private modes/TLS/rotation/vault export; gateway retrieval
contracts, bounded interactive priority and a paused large IPC frame regression.
The fake drill verifies the surviving SQL rows, Qdrant point references and
original file set independently after replay of a deletion newer than the backup.

```sh
"$PY" -m ruff check infrastructure/retrieval infrastructure/production/dr.py infrastructure/production/runtime_guard.py tools/production/prepare_secrets.py test/infrastructure/retrieval test/infrastructure/production/test_compose.py test/tools/production/test_backup_restore.py test/tools/production/test_prepare_secrets.py --output-format concise
git diff --check
```

**Both pass;0 scoped Ruff findings/whitespace errors.** The changed shell
entrypoints also pass `bash -n` through the focused suite.

Compose validation uses a synthetic, empty service-env directory at
`/tmp/wp6-config-secrets` (api/dispatcher/mediated-writer database.env and
qdrant/qdrant.env); it contains no operational credentials. The placeholder
URL/digest below are for config validation only and cannot start inference.

```sh
MEDMO_SERVER_URL=https://university-generation.example.invalid RAG_MODEL_MANIFEST_SHA256=0000000000000000000000000000000000000000000000000000000000000000 RAG_SECRETS_DIR=/tmp/wp6-config-secrets docker compose --env-file infrastructure/production/.env.production.example -f infrastructure/production/compose.yml config --no-env-resolution --quiet
MEDMO_SERVER_URL=https://university-generation.example.invalid RAG_MODEL_MANIFEST_SHA256=0000000000000000000000000000000000000000000000000000000000000000 RAG_SECRETS_DIR=/tmp/wp6-config-secrets docker compose --env-file infrastructure/production/.env.production.example -f infrastructure/production/compose.yml -f infrastructure/production/retrieval-gpu.compose.yml --profile gpu config --no-env-resolution --quiet
```

**Both pass,exit0.** This validates Compose schema/interpolation, not firewall
installation, model loading, actual network reachability or live image startup.

## Broader gate (fails outside WP6-owned tests)

```sh
PATH='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin:/opt/homebrew/opt/openssl@3/bin':"$PATH" "$PY" -m pytest test/infrastructure test/tools/production -q --tb=short
```

Result of the completed broad run before the final added regression tests:
**1025 passed,115 failed,9 skipped,4 subtests passed.** An earlier invocation
without the PATH adjustment produced1022 passed,115 failed,9 skipped,3 errors
(the replay-TLS tests selected the host LibreSSL instead of installed OpenSSL3).
No broad gate is claimed green. The final focused120-test run covers all later
WP6 code changes.

For comparison, read-only `git archive HEAD` was extracted to
`/tmp/wp6-baseline-review` and the same broad command run there:
**1227 passed,82 failed,10 skipped,4 subtests passed.**80 failures are common;
2 baseline-only failures depend on archive context (git-ignore discovery and
tracked secret-file census).35 new failures are32 release packaging assertions
(retrieval image not recognized as first-party) and3 obsolete semantic-worker
startup assertions. Exact owner/file changes are in [INTEGRATION.md](INTEGRATION.md).
Existing Bridge/native-reader fixture and policy failures were not edited.

```sh
PATH='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin':"$PATH" make lint-ratchet PY=python
PATH='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin':"$PATH" make lint-ruff lint-imports PY=python
```

Ratchet **fails identically on worktree and untouched archived HEAD**:
285 total violations vs300 recorded, but `in_function_first_party_import
[bridge -> bridge]` is12 vs allowed5. Reporting-only global Ruff reports3093
findings; import-linter reports1 kept/9 broken contracts. Neither baseline nor
shared roots were changed to hide these failures.

## Definition of done

* ✔ Dedicated-VM topology/resource caps, explicit tailnet guard, private stores,
  writer credential isolation, networkless/secretless sandbox, egress/ingress
  policy template, no callback/native-reader credentials, OFF profile flags.
* ✔ Retrieval server, digest verifier, offline Dockerfile build contract,
  priority scheduler, CPU int8/fp32 benchmark tool and explicit SLO thresholds.
* ✔ Encrypted DR, <=30-day derivative backup retention, external tombstone
  journal/fence/replay receipt, no automatic reader/writer restart after restore.
* ✔ Step-by-step production/retrieval README, static Compose validation and
  all WP6-owned tests passing; uncommitted diff ready for orchestrator review.
* ✘ Broad pytest/ratchet green: baseline failures and cross-WP integration
  changes must be resolved by their owners; see INTEGRATION.md.
* ✘ Real inference/image build, CPU latency/RSS/quality, live firewall/ACL and
  live restore drill: need WP7's hash lock/wheelhouse/image artifacts, WP3/4/5
  runtime entrypoints/loaders and the university's new dedicated VM.
