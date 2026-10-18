# WP1 validation receipt

2026-10-19, Python 3.12 shared venv, no network, no installs, no delegation,
no commits. Only `contracts/assistant_v2/**` and
`test/contracts/assistant_v2/**` added. No tracked existing files modified.

The shared venv has no jsonschema/referencing/rpds/schema-specifications. Schema
tests used existing local cached packages through PYTHONPATH (cp312 rpds), not
an install or a download. WP7 must add the test dependency for CI/plain pytest.
The following setup expands to the exact paths used in test invocations:

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
C='/Users/ibrahimabosham/.cache/uv/archive-v0'
export PYTHONPATH="$C/4IIRnCe0BQizE2bhpai5C:$C/9M5efRde9BuI4SBuUDXu3:$C/PocN1W6Ks7skN6hGVjs2m:$C/QvhYSZCwWVgwbMJeHDXFo"
"$PY" -m pytest test/contracts/assistant_v2 test/scr/shared/test_service_auth.py -q
```

Final result: **134 passed, 0 failed, 0 skipped** (96 WP1 contract tests,
38 existing auth regression cases), 1.40s. This includes 13 frozen schema roots,
15 valid golden records, four exact signing vectors checked against the existing
signer, structural refusals, G1 missing/unknown versions, one-second start/CAS
reference rules, replay conflicts, tuple filters and real AES-GCM/AAD validation.
No live DB/native Raven/Modal calls are part of this contract-only package.

```sh
"$PY" -m contracts.assistant_v2.generate_schemas
"$PY" -m contracts.assistant_v2.vectors.build_vectors
"$PY" -m ruff check contracts/assistant_v2 test/contracts/assistant_v2
```

Schema/vector generation succeeds; focused Ruff **0 findings**. Early draft
lint findings and two stale fixtures after requiring explicit protocol versions
were corrected before the final successful run.

```sh
make 'PY="/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python"' lint-ratchet
```

**FAIL (exit 2)**: existing `in_function_first_party_import [bridge -> bridge]`
count 12, baseline allowance 5. Overall 285 violations versus baseline300.
Neither bridge source nor the inventory/baseline changed in WP1; do not weaken
the baseline to hide this. The contract package is outside that scanner's
application inventory. This is an inherited repository gate failure.

```sh
make 'PY="/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python"' lint-imports
```

Reporting-only target exits 0 while its checker exits1: **1 kept / 9 broken**
existing import-linter contracts, 185 files /512 dependencies analyzed. Existing
application imports are outside WP1. This is not reported as a clean lint gate.

```sh
git diff --exit-code HEAD -- scr bridge test/inventory test/boundaries
git diff --check
git status --short
```

Tracked-source diff and whitespace checks pass; status shows only the two new
WP1 directories. Retirement census: 60 `/v1` exposures, 52 bridge whitelist
methods, 5 original Raven RPC aliases. Nothing was retired at runtime by WP1;
no old tests were removed. New contract/inventory tests classify the removals,
and RETIRED_ROUTES.md assigns runtime refused/absent-path replacements to owners.

DoD: ✔ frozen schemas/types/ports; ✔ schemas validate golden vectors; ✔ README
sequence flows; ✔ DDL/five DocTypes; ✔ HMAC compatibility; ✔ ownership/retirement
mapping; ✔ scope-only uncommitted diff. WP2–WP5 integration endorsement and
production validation are downstream work, not claimed here.
