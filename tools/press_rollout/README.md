# Press rollout (WP8)

Phase 1 live inventory (Python 3.12+, credentials loaded from the operator's
private `press.env` into the environment):

```bash
python tools/press_rollout/preflight.py --live --output tools/press_rollout/phase1/preflight-after.json
python tools/press_rollout/phase1_rollback.py
```

`--live` uses the discovered university objects and the `X-Press-Team` header;
it performs GETs only and returns 2 while the build gate is blocked. The
`phase1/` artifacts record the two registration requests, implicit App Release,
before/after metadata, exact rollback requests and pending configuration plan.
`phase1/plan.json` is a separate, **unapplied phase-specific plan**, not input
for the full-rollout `apply.py`. Source polling is disabled; the existing group
row was switched to the exported source with automatic deployment off.
`phase1_rollback.py` defaults to printing requests; `--yes` restores the old
group source and deletes the new release/source after drift/dependency checks.
`--remove-app --yes` instead removes the pre-existing bridge row entirely and
is not the baseline-preserving rollback. Do not use either after phase 2 starts.
Neither rollback command was applied during phase 1.

Standard-library Python 3.12+, also compatible with bench Python 3.14. No server
execution, package installation or network is needed to review a plan. The Arabic
[runbook](../../infrastructure/production/RUNBOOK.md) is the operator sequence.

```bash
python -m tools.press_rollout.plan --dry-run \
  --plan test/tools/press_rollout/fixtures/plan.json \
  --fixture test/tools/press_rollout/fixtures/responses.json \
  --evidence test/tools/press_rollout/fixtures/evidence.json
```

All four entry points also work as files (`python tools/press_rollout/plan.py ...`).
Every entry accepts `--dry-run`. Preflight always performs GETs only. Plan and
apply/rollback dry-runs never open credentials, acquire locks, write journals or
make HTTP requests; an optional fixture runs read-only preflight too. Fixtures
are **synthetic sanitized recordings**, not claims of live operations. Their
fixed evidence date intentionally becomes stale. Never use them for mutations.

A plan is an immutable reviewed JSON artifact with target site/group/bench,
export commit + manifest SHA256, Press commit, source repository/branch,
direction, four metadata GET requests, and the entire ordered `steps` array.
`plan.py` prints its canonical SHA256 and exact requests/read assertions.
It does not invent API parameters or discover mutable names on the operator's
behalf. Rebind fixture request fields, statuses and generated IDs from the
installed Press schema before live use. Preserve non-bridge app pins and group
flags; check full group membership. Generic dashboard run_doc_method cannot
invoke ordinary Frappe-whitelisted methods in this Press revision.

Each REST step has `before`, `request`, `after`. Checks have a GET `request` and
an expected response projection, for example:

```json
{"request":{"method":"GET","path":"/api/resource/Agent%20Job","params":{"filters":{"name":"discovered-job-id","site":"motc.albasarcamp.org"},"fields":["name","status"],"limit_page_length":2}},"expect":{"data":[{"name":"discovered-job-id","status":"Success"}]}}
```

Objects match by selected fields, arrays match exactly, including length and
order. Check count, scope, pins and final status, not merely HTTP acceptance.
For create requests, query the natural identity as the after assertion and stop
on duplicates. A `gate` step is work in the native Press/admin lifecycle or an
external drill, with a release-bound report digest in evidence; the script
verifies its attestation and does not pretend to execute it. Where the source
supports a safe REST resource operation, a reviewed plan can replace a gate
with a REST step. Source/release/candidate/build/deploy gates are available for
version-specific API or hook limitations. Do not turn install/migrate/AI-off
into gates. Plan mutation requests are restricted to supported metadata
resources and purpose-specific Press API methods; no shell or arbitrary URLs.

Evidence is private JSON: `subject`=export commit, timezone-aware `collected_at`,
`disk`={server,total_bytes,free_bytes,build_peak_bytes}, `gates` keyed by step ID
with {passed:true,sha256:<report digest>}. The schema is illustrated in fixtures.
Refresh evidence by collecting actual data, not retimestamping an old file.
For a separate `builder`, also provide `builder_disk` with its own server and
byte measurements. Disk and evidence must be ≤5 minutes old; the build step rechecks the disk gate.
The operator verifies report content; a SHA256 field alone does not prove that
a backup is restorable or an API is safe. Record source/schema hash comparison,
hardening, no-automation inventory, group membership, rehearsal and rollback
compatibility as part of the gate reports. Do not store secrets or student text.

Live preflight:

```bash
python -m tools.press_rollout.preflight --dry-run --url "$PRESS_URL" \
  --token-file "$PRESS_TOKEN_FILE" --plan "$ROLLOUT_PLAN" --evidence "$ROLLOUT_EVIDENCE"
```

`PRESS_URL` is the **Press platform** HTTPS origin. `PRESS_API_TOKEN` is an
alternative to `--token-file`; its value is `api_key:api_secret`. Files must be
regular, owned by the operator, mode0600/0400, no symlinks. No token CLI option.
TLS is verified, redirects refused, responses bounded to2MiB and timeout20s.
Response/error bodies are never printed or journaled. Plan bodies must contain
metadata only; no secret values, environment dumps or request text.

Apply requires `--yes --plan-sha256 <reviewed digest> --journal <private path>`.
Use `--through <step-id>` to stop at a checkpoint. Each operation checks after
first for idempotency, then before to detect drift, records+fsyncs `sending`,
POSTs once, records `submitted`, polls after, then records `verified`.
A rerun of `submitted` only verifies. `sending`/`unknown` never retries a POST:
reconcile actual Press state and let the after assertion prove success, or
prepare a new reviewed plan after manual recovery. A completed run still needs
fresh postflight evidence. Success leaves AI off; enablement belongs to WP9/10.
The operator must serialize writers for this site across journals; local flock
only protects simultaneous use of the same journal. Reads and writes are not
an atomic compare-and-swap in Press.

Rollback uses a separate plan/digest/journal and the sequence AI-off → backup →
schema compatibility → previous candidate → postflight. It never downgrades a
schema, restores an old university DB, drops Vault/tombstones or uninstalls the
app. If compatibility is unproven, stay AI-off and fix forward.
