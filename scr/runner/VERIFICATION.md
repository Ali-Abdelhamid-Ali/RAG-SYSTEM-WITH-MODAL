# WP3 offline verification

Shared Python executable used for all commands below:

```sh
P='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
```

```sh
"$P" -m pytest test/scr -q --ignore=test/scr/stores --ignore=test/scr/gpu_modal test/alembic test/api_flow
```

**1199 passed, 117 skipped, 0 failed.** Skips: 113 guarded MariaDB tests because
no disposable schema is configured; one explicitly configured replay restart
integration; one Unix-socket Redis integration blocked by the sandbox; two TCP
metrics integrations blocked by the sandbox. Actual replay Lua executes against
a Redis command double offline, including boot/flush/restart and duplicate nonce
paths. No database, model, Modal deployment or university service was contacted.

```sh
"$P" -m pytest test/contracts/assistant_v2/test_contracts.py test/scr/shared/test_service_auth.py -q
```

**132 passed, 0 failed.** Frozen wire/hash/HMAC vectors remain compatible.

```sh
"$P" -m ruff check scr/runner scr/exchange scr/permits scr/main.py scr/shared/assistant_v2.py scr/DB/models/assistant_v2.py scr/DB/crud/jobs.py scr/integrations/service_auth.py scr/integrations/raven_job_dispatcher.py --output-format concise
```

**Passed, 0 findings** for the new runtime and its main persistence/auth seams.

```sh
"$P" -m test.boundaries.baseline
"$P" -c 'from importlinter.cli import lint_imports_command; lint_imports_command()'
git diff --check
```

Ratchet **fails**: 180 total findings versus baseline 300, with per-pair
regressions for 41 unmapped new-package edges and inherited bridge in-function
imports (12 versus baseline 5). The new package cycles were eliminated; overall
cycles decreased 4→3. The root inventory/baseline are outside this WP's explicit
path scope and were not edited. Orchestrator must classify the new prefixes
before reviewing the ratchet; do not blindly regenerate its baseline.

Import-linter (report-only in Makefile): **2 contracts kept, 8 broken**, including
existing stores/GPU and retired persistence dependencies. Its root configuration
also needs WP7/orchestrator review for the new packages. `git diff --check` passes.

Migration tests execute both new revision directions with recorded MariaDB DDL,
check composite binding FKs, binary nonce/ASCII keys, schema/model drift, maximum
permit/result windows, reversed retirement names and downgrade refusal while
live work exists. Real MariaDB execution is **not verified**. The root MariaDB
fixture and legacy head assumptions need a coordinated v2 table-cleanup update
before a live full-suite claim; this offline report does not hide that dependency.

No commits, installs, downloads, server configuration changes or deployments.
See [README.md](README.md) for runtime composition and exact cross-WP requests.

# INTEGRATION-1 — merged A0 review handoff

This section supersedes the WP3-only failures above. The worktree is intentionally
uncommitted. No dependency installs, downloads, live service calls or deployments
were performed. `BRIDGE_SOURCE_PROVENANCE.json` remains a labelled historical
import record; current packaging parity uses the generated physical export's
`SOURCE-REVISION` (legacy `SOURCE-REVISION.json` during transition), canonical-source comparisons and tamper refusal tests.

## Changes by file

- `scr/stores/library/{v2_runtime,retrieval_v2}.py`,
  `scr/runner/{dispatcher,gateway_app}.py`: compose SQL permits, exact tuple
  retrieval, local pinned BGE/reranker and gateway sealing. Request signing and
  decryption use distinct per-purpose keyrings. Internal CA use is explicit;
  ambient proxies, fallback and shared answer caches remain disabled.
- `scr/stores/library/{sql_v2,sandbox,indexing_v2,encrypted_text}.py`,
  `scr/integrations/library_writer.py`: executable pushed-catalog writer,
  networkless bounded PDF extraction, durable producer/drain slots, immutable
  encrypted text retries, registered tuple/profile purge and retention sweeps.
  Restore replays the contiguous native tombstone journal before reader startup;
  unknown sends or missing restored tuple bindings refuse reconciliation.
- `scr/DB/clock.py`, `scr/DB/models/{assistant_v2,library_v2,rag_chat_job,rag_library}.py` and
  `alembic/versions/20261022_assistant_v2.py`: one reversible v2 migration with
  encrypted chunk metadata, catalog, writer slots and tombstones. Source revisions
  and catalog generations use BIGINT; unsafe downgrade refuses before mutation.
- `bridge/raven_chat_bridge/{service_auth,control,storage,vault,events,files}.py` and
  `public/js/assistant.js`: bind signed control nonce to poll_nonce, resource
  checkpoint identity to the actual resource ID and receipt acknowledgement to
  the result event. UUID reference cards carry IDs/status only. Viewer authorization
  is current and local; journal sequence is contiguous across rollback/retry.
- `bridge/raven_chat_bridge/commissioning.py`, `bridge/RAVEN_LINKAGE.md`:
  operator-only GET/POST evidence matches the WP9 verifier, reports installed Raven
  version/resolved hooks/all managed bots and refuses a client-selected unrelated
  bot. Missing guards, version drift, duplicates and ambient tracing fail verify.
- `scr/gpu_modal/gateway/app.py`: consume durable permits once, seal only the
  extracted answer text, propagate signed permit-expiry refusals and reject
  tracing. `scr/shared/{secret_keys,v2_http}.py` share pure adapters without a
  business-layer import cycle; `scr/exchange/{keys,http}.py` retain compatibility.
- `tools/production/{runtime_secrets,prepare_secrets}.py`,
  `infrastructure/production/{compose.yml,.env.production.example}`: strict runtime
  purpose projections, independent AES/cursor/retrieval capabilities, least-purpose
  mounts, approved manifest/pin paths and executable dispatcher/gateway/writer
  composition. Missing existing secrets are never silently regenerated.
- `infrastructure/retrieval/{server.py,Dockerfile}`, API/gateway Dockerfiles,
  `tools/production/{backup-lib,backup,restore}.sh`: local bearer/pin/priority
  contract, complete image source contexts, actual writer pause sets and new
  restore coordinator. Only static Docker configuration was validated.
- `bridge/{pyproject.toml,setup.py,MANIFEST.in,vendor/}`, root `MANIFEST.in`,
  `tools/release/{export_app_repo,check_package,build_images,build_manifest}.py`,
  `infrastructure/raven_isolated/bootstrap.sh`: include canonical contracts and
  the SHA-pinned auth 0.2.0 wheel in physical app exports; require all three OCI
  images. API/backend dependencies stay outside Bench. Root compatibility links
  follow canonical files. New release tests freeze an isolated temporary Git
  snapshot; no commit was made in this worktree.
- `test/conftest.py`, `test/inventory/non_rag_inventory.py`,
  `test/boundaries/import_baseline.json`: v2 MariaDB cleanup, explicit current
  inventory mappings, reviewed ratchet reduction **300 → 105**, zero unmapped
  paths/private imports/business cycles, monolith package cycles **4 → 3**.
- `test/end_to_end/test_a0_offline_flow.py`: actual native pump, signed in-process
  HTTP exchange, dispatcher, tuple retrieval, permit ledger, fake generation,
  encrypted result, receipt, reference card and current-authorized Vault view.
  Asserts plaintext canaries absent from exchange/results/logs/cards, permit
  single use, terminal receipt acknowledgement and refusal after revocation.
  SQLite/native/HTTP/gateway doubles are explicitly not live MariaDB evidence.
- `test/end_to_end/test_a0_linkage.py`,
  `test/scr/stores/library/{test_sql_v2,test_writer_runtime}.py` and updated owning
  suites exercise these integration seams, failure fences, rotation and retries.

## Retirements and preserved refusal coverage

`test/end_to_end/a0_retirements.json` is the exhaustive per-file ledger:
**9 entrypoint files, 7 packages, 67 test modules, 809 historical test function
names**. This is a source-scenario census, not a parametrized pytest item count.
Every retirement records its `RETIRED_ROUTES.md` reason and replacement coverage.
The Markdown surface table and `retired_routes.json` now agree on actual native
session RPCs; no backend reader/callback whitelist was restored.

Removed packages: `tools/{student_simulation,chat_jobs,lms_sync,
langsmith_verification,answer_evaluation,fastapi_modal_validation,dev_console}`.
Removed entrypoints: `scr/stores/library/evaluation_{entrypoint,runtime}.py`,
`scr/stores/llm/medmo_chat_model.py`, `tools/{run_ophthalmology_evaluation,
verify_medmo_stream}.py`, `tools/dev/local_mode.py`,
`tools/production/{build,install}_release.sh`,
`tools/check_isolated_rollout_preflight.py`.

These exercised removed callback/native-reader/browser-stream/LMS-pull/tracing
surfaces or the replaced co-loaded Modal/shared-host activation architecture.
Replacements are `test_a0_retired_entrypoints.py` filesystem/import absence,
`test/api_flow/test_retired_routes.py` 404/410 refusals, v2 runner/security/permit
suites, generation-only server refusals and current release/Press tamper and
unknown-outcome tests. Old semantic-preflight worker execution now refuses
before artifacts or subprocesses. Pure extraction, calibration, batching, HMAC,
provenance, SQL and historical migration tests remain independently exercised.
No legacy production module was resurrected to make imports pass.

## Reproduction and results

From the repository root:

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest test bridge/tests -q --co
"$PY" -m pytest test bridge/tests -q
make lint-ratchet PY="$PY"
git diff --check
```

Before integration: **5,249 collected and 46 collection ImportErrors**. The first
runnable broad pass exposed **113 failures and 124 setup errors**, with 4,682
passing items. Final merged-tree collection: **4,955 tests, 0 collection errors**. The exact
unfiltered full command passed: **4,679 passed, 272 skipped, 3 xfailed,
1 xpassed, 6 warnings, 4 subtests passed; 0 failures/errors** (102.44s (0:01:42)).
All 272 skips require guarded live services or unavailable pinned external
artifacts: 261 disposable MariaDB tests plus Redis/socket/TCP,
pinned public tokenizer and pinned Raven source-cache integrations. The three
boundary xfails and one boundary xpass are inherited measurement decorators;
none was added to waive an integration failure.

Ruff: **103 changed Python files, 0 findings**. Ratchet: **105 current / 105
reviewed baseline, pass** (original baseline 300). `git diff --check`, shell and
JavaScript syntax checks passed. The final focused linkage/contracts/boundary
run passed **218 tests, 3 inherited xfailed, 1 inherited xpassed**.

Changed-Python Ruff gate (includes new files, excludes removed files):

```sh
"$PY" - <<'PYCODE'
import subprocess, sys
from pathlib import Path
paths = set(subprocess.check_output(['git', 'diff', '--name-only', '--diff-filter=ACM', '-z']).decode().split('\0'))
paths.update(subprocess.check_output(['git', 'ls-files', '--others', '--exclude-standard', '-z']).decode().split('\0'))
paths = sorted(p for p in paths if p.endswith('.py') and Path(p).is_file())
raise SystemExit(subprocess.run([sys.executable, '-m', 'ruff', 'check', *paths]).returncode)
PYCODE
bash -n tools/production/backup-lib.sh tools/production/backup.sh tools/production/restore.sh infrastructure/raven_isolated/bootstrap.sh
node --check bridge/raven_chat_bridge/public/js/assistant.js
```

The auth wheel was built offline with the installed setuptools build backend
(the shared virtualenv has no pip), with no dependency resolution. SHA256:
`ea971905d60c33c3916886dfa1be136432c057c0f05835c2995afd1c007ed726`.
Source, exporter, SBOM, metadata and bootstrap pins agree on version 0.2.0.

## Remaining operator/artifact gates

- **WP7/artifact owner:** supply reviewed
  `infrastructure/retrieval/requirements-lock.txt` and `wheelhouse/` with the
  offline CPU inference dependencies/hashes. No replacement lock or artifact
  hashes were invented. The production Docker images were not built here.
- **WP5/operator:** approve account/region/deployment/model/tokenizer/image
  manifest values and authenticate university Modal. Committed incomplete pins
  intentionally refuse serving. No live inference or capacity claim is made.
- **WP8/WP10/operator:** execute MariaDB migration/rollback, durable Redis replay,
  Qdrant crash/drain/restore and Press/Raven/revocation/network acceptance with
  actual approved artifacts. Local doubles do not satisfy live commissioning.
- Import-linter remains report-only: **2 contracts kept, 8 broken**. The enforced
  pure-AST ratchet passes at 105 with explicit mappings; existing import-linter
  facade/layer/independence debt was not presented as a passing gate.

No remaining known offline failure is waived. Production approval and live
commissioning remain separate from the offline implementation definition of done.

Static production Compose validation also passed without contacting a daemon:

```sh
mkdir -p /tmp/a0-compose-check/runtime/{api,dispatcher,mediated-writer,gateway,qdrant}
for service in api dispatcher mediated-writer gateway; do
  touch "/tmp/a0-compose-check/runtime/$service/database.env"
done
touch /tmp/a0-compose-check/runtime/qdrant/qdrant.env
MEDMO_SERVER_URL=https://generation.example.invalid RAG_MODEL_MANIFEST_SHA256=0000000000000000000000000000000000000000000000000000000000000000 RAG_SECRETS_DIR=/tmp/a0-compose-check docker compose --env-file infrastructure/production/.env.production.example -f infrastructure/production/compose.yml config --no-env-resolution --quiet
```

These empty temporary env files and zero digest only satisfy Compose's parser;
they are not runtime credentials, approved pins or deployable configuration.

Offline definition of done:

- ✔ All 46 removed-symbol collection errors retired or ported, with explicit
  replacement/refusal coverage and a complete retirement ledger.
- ✔ Runner/stores/permits/sealing/DDL/key/pin/packaging handoff seams integrated.
- ✔ One signed offline pump-to-Vault flow proves ciphertext/card/receipt/revoke
  behavior; the independent linkage probe passes the actual strict verifier.
- ✔ Unfiltered full suite, changed-file Ruff, smaller boundary ratchet and
  whitespace checks pass. No commits or live changes.
- ✘ Live MariaDB/Redis/Qdrant/Modal/Press acceptance and approved production
  artifact supply remain operator gates, outside this offline implementation.

The former live v1 six-cohort workflow was replaced by 48 in-process route refusals (six synthetic owners × eight legacy library/admin/status paths), including with its former opt-in enabled. It can no longer be silently skipped while targeting removed routes.

Release artifact readers share the provenance selector from
`tools/release/export_app_repo.py`. They accept exactly one legacy/new metadata
file while `RAVEN_ALLOW_LEGACY_PROVENANCE=1` (default). After the first accepted
regular deployment of the new export, persist `RAVEN_ALLOW_LEGACY_PROVENANCE=0`
in verification processes to refuse legacy metadata. The flip is operational;
it does not weaken WP9 signatures, file hash sets or tamper checks. The rollout
README documents the deployment checkpoint and historical rollback exception.
