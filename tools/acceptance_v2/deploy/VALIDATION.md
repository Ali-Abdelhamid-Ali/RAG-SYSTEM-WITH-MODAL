# WP-ACCEPT-ADAPTERS local validation

The WIP at `e78983e` was reviewed and squashed with follow-up corrections. No
production deployment, native mutation, fault, restart, generation or purge was
executed. All adapter/controller tests use fakes and disabled network sockets.

The deployment README gives per-hook configuration, signed actions, units,
controller commands, cleanup and retention. Native `commissioning.py` changed:
Press must export/redeploy Bridge. Gateway, API/app and operator images must be
rebuilt. No Modal model/server image change is needed for these adapters.

The unsigned `ASSISTANT_CANARY_REFUSE_REQUEST_ID` control was removed. Its test
now proves the environment variable cannot inject a fault and its application
state is absent. Signed exact-binding transport-fault tests replace its former
behavior, including permit consumption, pool isolation, expiry, persistent
one-shot state, disarm replay refusal and restoration on exception.
Request-only network evidence is refused by the platform collector: the
independent observation must carry the same body request and execution IDs.

Actual interpreter for all commands:

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest -q
"$PY" -m pytest bridge/tests -q
"$PY" -m pytest test/tools/acceptance_v2/test_deployment_adapters.py test/scr/gpu_modal/gateway/test_acceptance_fault.py test/scr/integrations/test_acceptance_collectors.py -q
"$PY" -m ruff check tools/acceptance_v2 scr/gpu_modal/gateway/acceptance.py scr/gpu_modal/gateway/app.py scr/exchange/platform_audit.py bridge/raven_chat_bridge/commissioning.py test/tools/acceptance_v2/test_deployment_adapters.py test/scr/gpu_modal/gateway/test_acceptance_fault.py bridge/tests/test_acceptance_collectors.py test/scr/integrations/test_acceptance_collectors.py test/scr/gpu_modal/gateway/test_permits.py
make lint-ratchet PY="$PY"
make lint-ruff PY="$PY"
git diff bacd990 --check
"$PY" tools/acceptance_v2/run.py --dry-run --output /tmp/wp-accept-adapters-dry-final-20261021
"$PY" -m tools.acceptance_v2.deploy.commission --dry-run
```

Full suite: **5782 passed, 279 skipped, 3 xfailed, 1 xpassed, 6 warnings,
4 subtests passed; zero failures**. The latest scoped adapter tests (including
the final additional capture/header cases): **61 passed**. Bridge: 290 passed. Scoped Ruff: zero findings. The
repository-wide `make lint-ruff` remains reporting-only and reports 1766 existing
findings outside this clean scope; they were not automatically changed.
Import-linter reporting target: 2 contracts kept, 8 existing contracts broken
(non-gating). Ratchet: 105 against baseline 105, no regression. Whitespace check: clean.
Fixture acceptance: 26 core and 30 detail checks passed, zero failures.
Commissioning smoke: all five new adapters exercised with synthetic sources;
real capabilities projection advertises all twelve mandatory hooks, with no
operator-required hooks missing. Both dry-runs have `production_accepted=false`.

The opt-in compose overlay was parsed offline and checked for two private,
non-root services, no published ports/Docker socket, read-only filesystems,
dropped capabilities, explicit resource/core/swap limits and restart disabled.
The network observer uses `network_mode: none`. Its gateway journal mount
is read-only; the Modal observer uses a distinct authority/configuration.

Live commissioning still requires actual operator credentials, a fresh approved
window and exact source bindings, retained source coverage, native worker
inspection, a Linux conntrack observer in the namespace owning backend flows,
serving readiness and the documented Press/image deployments. Missing sources,
authentication, reconnect, capture coverage or cleanup proof fail closed.
No production acceptance result is inferred from these local gates.
