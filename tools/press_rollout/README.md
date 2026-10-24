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

## Code-only in-place updates (staging first)

This policy targets the inspected Press 0.7.0 / Agent implementation described in
`arch-review/deploy/press-inplace-update-eval.md` (external operations evidence).
Revalidate its filename heuristics when upgrading Press/Agent. The installed
Agent runs migration for **any changed `.json`, any `hooks.py`, or any path
containing `patches`**; Frappe migration then runs hooks/patches and schema sync.
Python dependency triggers include `pyproject.toml`, `setup.py`, `requirements.txt`;
Node manifests/lockfiles trigger Node dependency setup. JS/template paths may
trigger an asset build. In-place also commits a local Docker image and restarts
all processes/workers; there is no built-in backup and no zero-downtime guarantee.

The exporter generates `raven_chat_bridge/source_revision.py` with a literal
`REVISION` constant containing the same source commit, bridge tree, source mode,
file inventory and tree digest. Verification parses literals without importing
or executing candidate code. The module is ordinary Python under the code-only
allowlist; no non-code provenance exception is needed. `MANIFEST.in` is copied
verbatim, and changes to its packaging file list require a regular deploy with
an explicit gate reason. Generated metadata excludes itself from the inventory.

The first transition from either `SOURCE-REVISION.json` or `SOURCE-REVISION`
removes a tracked file and updates packaging: **regular deploy required**.
Bootstrap and verify that release before subsequent code-only updates. A
re-export with only a new source commit changes only the provenance module.

In a local checkout of the exported **press-app/a0** branch, pin full live and
candidate app commit SHAs (not monorepo SHAs), then run:

```bash
python /path/to/monorepo/tools/press_rollout/code_only_check.py "$LIVE_APP_SHA" "$CANDIDATE_APP_SHA"
# Alternatively add --repo /path/to/exported-app-checkout
```

The exporter excludes `bridge/tests/**` from every Press app artifact. For an
intentional historical export that still contains `tests/**`, the offline checker
also treats any regular, non-executable file below that prefix as code-only,
regardless of extension; test fixtures never execute in production. Outside that
prefix it permits only `.py`, `.js`, `.html` files under `raven_chat_bridge/`,
including the verified provenance module. It verifies both frozen export inventories
against Git blobs. It rejects dependencies, all hooks changes, patches, DocType
controllers/schema, Frappe hook fixtures/configuration, build inputs, unknown paths,
deletions/renames, links and mode changes. Review the actual code and focused
tests for new imports/dependencies, install/migration side effects and behavior;
a filename classifier cannot prove semantic safety. A green check is one gate,
not deployment authorization. Other app pins must remain identical; no app
addition/removal is eligible.

The sole patch-file exception is a compatibility-only addition or removal of
Frappe 14+ (production: 16) `[pre_model_sync]` / `[post_model_sync]` section headers while every
executable patch entry remains byte-for-byte equivalent after loader trimming.
The checker does not call that a new migration. Press will still run its normal
migration workflow for the changed file, so this exception is valid only after
the exported `patches.txt` parser test passes; any patch entry change remains a
regular-deploy refusal.

1. Rehearse on an isolated representative staging bench/site group first, with
   the same queues/configuration and the exported `patches.txt` compatibility
   headers (no bench-local `pre_model_sync` workaround).
   Prefer a separate staging Team: the switch exposes every group in that Team.
   A self-hosted Press administrator opens `/app/team/<team-id>` in Desk, enables
   **Enable In Place Updates** (`enable_inplace_updates`), saves, then refreshes
   the Release Group dashboard. There is no persisted group-level enable switch.
   Require the visible eligible **Use in place update** checkbox; never bypass it
   with a direct API call. Keep production disabled until staging acceptance.
2. Select exactly one bench, one site group and **all** its sites. Require Active
   bench/sites, `last_inplace_update_failed=0`, no concurrent deploy/migrate or
   acceptance run, unchanged other app pins, pinned old/candidate App Releases
   and previous working regular image. Production scope is MOTC only, currently
   `motc.albasarcamp.org`; rediscover membership before each run. Drain bridge
   dispatch; capture workers, health, settings/key hashes and a timezone-correct
   Error Log baseline. Prove local compatibility patches survive Git reset/clean.
3. Before updating, take **our own file-inclusive backup** via
   `POST /api/method/press.api.site.backup`, body
   `{"name":"<selected-site>","with_files":true}`. Wait for the new Site Backup
   and Agent Job Success, `files_availability=Available`, `with_files=1`.
   Independently verify database, config, public and private file artifacts.
   Missing/unverified backup means stop. Keep credentials and artifacts private.
4. Require the code-only gate green and content review, then select only the pinned
   bridge release and all bench sites, **Use in place update**, **Update site in
   place**. Observe Agent/recovery jobs and sample TLS root/ping/readiness through
   stable recovery. Unexpected phases/failure fail acceptance; never retry in place.
5. Verify exact live app SHA/provenance, packages, queues/workers, preserved
   settings/key hashes and health. Run the candidate's WP9 strict verifier with
   retained authorized samples and explicit fresh/historical reporting:
   `verified=true`, `failures=[]`; pending fresh messages remain pending. From the
   captured site-time Error Log baseline require zero new bridge errors and no
   unexplained non-session errors; report total delta and Session Stopped
   separately. Existing `motc_web_chat` errors are not success. Resume dispatch
   only after acceptance passes.
6. Rehearse rollback on staging: **regular deploy the previous pinned App Release**
   with other app pins/workaround preserved, then repeat health, WP9 and Error Log
   checks. Never Git-reset production or roll back with another in-place update.
   Automatic recovery is only an attempt; retain the verified backup as the data
   recovery fallback. A failed update requires a regular deploy to a new bench
   before future in-place use. Promote only after Python, JS/build and rollback
   staging trials, recording actual restart/commit gaps and preserved configuration.

### Provenance transition and explicit policy flip

All export, archive, package and manifest readers share the filename constants
and selector in `tools/release/export_app_repo.py`. During the transition,
`RAVEN_ALLOW_LEGACY_PROVENANCE=1` (the default) permits **exactly one** of legacy
`SOURCE-REVISION.json`, extensionless `SOURCE-REVISION`, or the new Python module.
Multiple forms together, none, invalid
policy values, links, changed file sets, hashes or modes remain refusals. The
record schema and canonical digest calculation are unchanged. WP9's runtime
signature, dependency and tamper checks are unchanged; its source artifact
verification must use the same release readers and policy.

After the first **regular deploy** of the new exporter output passes live SHA,
provenance, WP9 and Error Log acceptance, record that deployment/App Release and
set `RAVEN_ALLOW_LEGACY_PROVENANCE=0` in every operator/CI verification process
(including archive/package verification and the code-only checker). This is an
explicit operational policy flip, never inferred from an artifact or performed
by this tool. Thereafter release readers reject both legacy filenames. Keep the value
set for future runs; examples:

```bash
export RAVEN_ALLOW_LEGACY_PROVENANCE=0
python tools/release/export_app_repo.py --verify --out "$APP_EXPORT_OUT"
```

The in-place checker always rejects a changed legacy JSON file or its deletion,
even during the transition. A regular rollback to a pinned legacy release may
require a separately recorded, process-scoped `RAVEN_ALLOW_LEGACY_PROVENANCE=1`
for verifying that historical artifact; restore `0` immediately afterward.

Installed bridge checks can import
`raven_chat_bridge.source_revision.REVISION` to obtain the full record (including
`monorepo_commit`) without Frappe initialization. Operator tools use
`provenance_path` and `parse_provenance` for the module or exactly one historical
JSON file; ambiguity and malformed metadata are refused. Existing acceptance
pins remain the same commit/tree values; artifact verification uses
`verify_export`, not a hardcoded JSON filename.
