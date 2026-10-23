# Completion readback regression validation

Offline checks on Python3.12; no production question, generation, deployment or
provider call was performed. The live commission25 evidence is historical
input, not acceptance of this change. No tests or security assertions removed.

All commands ran from the worktree with this interpreter:

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest test/tools/acceptance_v2/test_completion_race.py test/tools/acceptance_v2/test_readback.py test/tools/acceptance_v2/test_delete_preflight.py test/tools/acceptance_v2/test_deployment_adapters.py -q
"$PY" -m pytest test/tools/acceptance_v2 tools/acceptance_v2/tests -q
"$PY" -m pytest -q
"$PY" -m ruff check tools/acceptance_v2 test/tools/acceptance_v2/test_completion_race.py
make lint-ratchet PY="$PY"
git diff --check
```

- Final targeted regression: **85 passed**.
- Final acceptance-tooling suite: **681 passed**.
- Full suite, run once during implementation: **6819 passed,281 skipped,
  3 xfailed,1 xpassed,4 subtests passed**, zero failures (221.11s). Final relay
  transport/adapter/diagnostic refinements were subsequently checked with the
  targeted and acceptance suites above. No flake reruns were necessary.
- Ruff: zero violations in the scoped tooling and new tests.
- Ratchet: **105**, matching baseline105; private imports/unmapped paths0.
- `git diff --check`: clean.

`briefs/wp/land-fast.txt` was absent from the worktree and the supplied
architecture-review tree. The full run had no failed tests to classify/retry.
MariaDB and live-source skips are limitations, not successful integration checks.

The replacement assertions cover completion after50ms/5s/60s, absent completion,
missing/mismatched execution receipts, terminal refusal without waiting, run
expiry overriding the120s floor, exact binding, inner exception type/safe message
across a real subprocess and the actual remote reader code, bounded private
stdin transport, signed-capability-first native mutation, ordered signed Modal/
Vault/card waits and stage-specific timeouts. A real SQL reader test verifies
that no connection stays checked out during a sleep and the next read sees a
separate terminal commit. Adapter tests preserve separate Network/Modal
authority commands and verify temporary metadata inputs are unlinked.

Deployment follow-up: rebuild the operator image and replace private runner/
relay wiring using [README.md](README.md#completion-readback-commission25-replacement).
No RAG application/gateway roll or Press redeploy is needed. Live commissioning
and any assertion of a specific Vault encryption key ID remain unproven here.
