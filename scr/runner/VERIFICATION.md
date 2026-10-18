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
