# Orphan adoption validation

Implemented the scoped native disarm/preview/adopt/finish authority transition
in `bridge/raven_chat_bridge/commissioning.py`; added operator commands and the
closed native deployment relay mapping, and enabled explicitly adopted File jobs
in the existing writer producer with owner/channel checks. The recovery guide is
[ORPHAN-ADOPTION.md](ORPHAN-ADOPTION.md).

No legacy routes or tests were deleted. Ordinary expired cleanup remains refused.
New regressions cover the interrupted run's private acceptance File, native
source Message, signed reference card, delivered encrypted Result and ready
`result-aes-v2` Vault shapes. They exercise changed scope, operator/owner, markers,
source revisions, timestamps, forged signatures, stale approval/inventory,
expired/live runs, cross-principal SQL cleanup, idempotency and restore refusal.
The end-to-end test uses real SQL cleanup, native/writer collector signatures,
and an authenticated completion endpoint returning signed 200 only after purge.
Native deletion/save permissions remain in force; no bypass flag is introduced.

Commands run locally (Python 3.12; no dependency installs):

```sh
ORPHAN_PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$ORPHAN_PY" -m pytest bridge/tests/test_orphan_adoption.py test/tools/acceptance_v2/test_orphan_recovery.py -q
# 42 passed; final targeted rerun after restore-guard tightening.
"$ORPHAN_PY" -m pytest bridge/tests tools/acceptance_v2 test/tools/acceptance_v2 -q
# 1222 passed, 0 failed.
"$ORPHAN_PY" -m pytest -q
# Full suite ONCE: 7042 passed, 282 skipped, 3 xfailed, 1 xpassed,
# 6 warnings, 4 subtests passed; 0 failed (313.83s).
"$ORPHAN_PY" -m ruff check bridge/raven_chat_bridge/commissioning.py bridge/tests/test_orphan_adoption.py tools/acceptance_v2/deploy/orphans.py tools/acceptance_v2/deploy/native_approval_relay.py tools/acceptance_v2/operator_collectors.py test/tools/acceptance_v2/test_orphan_recovery.py
# All checks passed.
make lint-ratchet PY="$ORPHAN_PY"
# 105 violations, baseline 105; unmapped/private imports 0.
git diff --check
git diff --cached --check
# Both clean.
"$ORPHAN_PY" -m tools.acceptance_v2.deploy.orphans --help
# Exit 0; prepare/list/sign/adopt/finish entry point loads.
```

No timing flakes needed isolated reruns. Existing expected-failure/unexpected-pass
boundary markers were preserved. MariaDB tests skipped because no disposable
schema was configured; live Press/Frappe/MariaDB validation was not performed.
Development fixture failures encountered while building the new tests were fixed
before these final gates; they were not classified as timing flakes.

- [x] Fresh owner signature and immutable old → new adoption audit.
- [x] Same native scope, expired/disarmed old run, original operator File marker/window.
- [x] New cleanup intents; old expiry/signatures unchanged; normal DELETE completion.
- [x] Encrypted Result/native Vault purge before source/card cleanup and original restore.
- [x] Closed refusal cases, operator commands, documentation and required offline gates.
- [ ] Production recovery under a fresh owner approval after the required rollout.

Press redeploy required: **yes**. Operator image rebuild: **yes**.
RAG API/gateway/Modal roll required: **no**. No server mutation, paid inference,
production cleanup or acceptance claim was performed. No change outside this WP
is required. Recovery deliberately refuses already-deleted legacy File roots
without provable owner/window metadata; see the guide's operational limits.
