# RELAY-KWARGS-CONTRACT — 2026-10-22

Source-only regression fix for the round-8 INSTALL RPC failure. No live
commissioning, production mutation, acceptance claim, or service restart.

## Reviewed behavior

- `kwargs_contract.py`, `controllers.py`: required, versioned format declaration;
  direct Bench receives validated Python literals, relay argv receives JSON.
- `native_approval_relay.py`, `native_rpc{,_client,_server}.py`, `relays.py`:
  installable standard-library native bundle, pinned signed approval checks,
  fixed method/action/binding allowlists, JSON-to-literal translation, bounded
  frames and content-free no-dispatch/ambiguous failure envelopes. The existing
  ERP-initiated SSH channel remains owned by the operator.
- `adapters.py`, `runtime.py`: every Bench/DELETE composition requires the
  transport declaration. Missing declarations publish a signed closed refusal.
- `install.py`: retries only catalog-not-ready or attested no-dispatch transport
  failures; retains the original durable deadline and checks approval each time.
  Ambiguous outcomes and native authorization denials remain terminal. Default
  install/catalog wait is 300 seconds, capped by signed expiry.
- `commission.py`: all three transport smokes carry real nested bool/None/list/
  dict/unicode data through the real sender and receivers.
- `harness.py`, `evidence.schema.json`: terminal index failures preserve closed
  transport reasons and stop polling immediately. Real signed API-read tests
  establish HTTP 200 refusal evidence rather than unsigned HTTP 503.
- `README.md`: exact native bundle/transport migration and timeout instructions.

Removed behavior: unconditional `repr` across relay transports, terminal generic
INSTALL refusal for proven no-dispatch RPC failures, and the 120-second default.
No tests were removed. Existing literal-eval, injection, authorization, durable
restart and ambiguous-outcome assertions remain; new tests reject opposite
encodings and double encoding, exercise the complete installed bundle over a
Unix socket, preserve refusal reasons, and cover 117/240-second catalog latency.
Exact-type validation also rejects a metaclass that spoofs type equality.

## Reproducible checks

The shared interpreter was used without installs/downloads:

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest test/tools/acceptance_v2 tools/acceptance_v2 -q
"$PY" -m pytest -q
"$PY" -m pytest test/boundaries/test_import_baseline.py::test_the_repository_has_not_gained_a_boundary_violation -q
"$PY" -m tools.acceptance_v2.deploy.commission --dry-run
make lint-ratchet PY="$PY"
git diff --check
```

Ruff was run on every changed Python file (18 files):

```sh
"$PY" -m ruff check \
  tools/acceptance_v2/deploy/controllers.py tools/acceptance_v2/deploy/install.py \
  tools/acceptance_v2/deploy/adapters.py tools/acceptance_v2/deploy/runtime.py \
  tools/acceptance_v2/deploy/kwargs_contract.py tools/acceptance_v2/deploy/native_approval_relay.py \
  tools/acceptance_v2/deploy/native_rpc.py tools/acceptance_v2/deploy/native_rpc_client.py \
  tools/acceptance_v2/deploy/native_rpc_server.py tools/acceptance_v2/deploy/relays.py \
  tools/acceptance_v2/deploy/commission.py tools/acceptance_v2/harness.py \
  test/tools/acceptance_v2/test_bench_kwargs.py test/tools/acceptance_v2/test_index_install.py \
  test/tools/acceptance_v2/test_relay_contract.py test/tools/acceptance_v2/test_harness.py \
  test/tools/acceptance_v2/test_deployment_adapters.py test/tools/acceptance_v2/test_delete_runtime.py
```

Results: acceptance-tool suite **648 passed, 0 failed**; standalone installed
bundle contract suite **21 passed**; final targeted serializer/relay suite
**59 passed**. Commissioning dry-run: **3/3 transport smokes**, 5/5 adapter smokes,
12 hooks attached, `production_accepted=false`. Ruff: clean. Boundary ratchet:
**105 / baseline 105**, unmapped/private-name counts zero. Diff whitespace: clean.
The full suite was run **once**: **6780 passed, 1 failed, 281 skipped,
3 xfailed, 1 xpassed, 4 subtests passed** in 486.91 seconds. Its single failure
was `test/boundaries/test_import_baseline.py::test_the_repository_has_not_gained_a_boundary_violation`,
which observed four new lazy first-party imports. Those imports were moved to
the commissioning composition module; the exact failed test then passed in
isolation (**1 passed**) and the ratchet returned to 105. This was a fixed real
regression, not a timing flake. No timing flakes were observed. The full suite
was not repeated, per the supplied land-fast policy. 262 MariaDB tests were
among the skips because no disposable schema was configured.

The macOS test host has LibreSSL without the native Linux OpenSSL Ed25519 CLI.
Tests use a private executable shim that verifies the actual DER public key,
canonical approval frame and Ed25519 signature with the installed cryptography
library. The native bundle itself depends only on the standard library and the
native host's existing OpenSSL. Tests never bypass approval verification.

## Rollout handoff

No `bridge/**` or `scr/**` files changed. No other WP code changes are required.
The operator owner must rebuild the operator image, install and verify the
complete native bundle, replace inherited private wrappers with the declared
RPC prefix, and adopt the 300-second catalog wait and larger outer timeout as
documented in README. Existing ledgers/keys/baselines and ambiguous tasks stay
intact; this patch does not reset or retry the already-refused live run.

- operator image rebuild: yes
- RAG app/gateway roll required: no
- Press redeploy required: no
