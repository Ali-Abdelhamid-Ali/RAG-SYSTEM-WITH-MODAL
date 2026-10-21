# Deployment adapters (operator authority hosts only)

This code closes deployment seams; it does not commission a live release by
itself. No live acceptance was executed. Existing approval windows in the
2026-10-21 commissioning report have a fixed expiry; use a currently approved
run, never extend an old baseline or reuse its action IDs.

## Install

1. Export/redeploy Bridge through **Press** (`commissioning.py` changed). Rebuild
   the **gateway** image (`app.py`, `acceptance.py`) and the **operator** image
   from the reviewed checkout. Rebuild the API/app image for `platform_audit.py`.
   Keep serving release pins distinct from the operator image revision. Do not
   mount the operator package, native tokens or Modal deploy tokens in the API.
2. Use Python 3.12 and the reviewed application dependency environment; install
   Modal SDK `>=1.5.1,<2` and `websockets>=15,<17` in the operator image only
   (the latter supplies the sync Socket.IO capture transport with proxies off). The SDK API was checked in
   the shared environment; this implementation does not install/download it.
   The flow sensor needs Linux `conntrack` and CAP_NET_ADMIN on the operator
   host. Grant that capability only to the sensor, never to API/gateway.
3. Create separate `actions`, `state`, `journal`, `audit`, `observations`
   directories, mode **0700**. Configuration, approvals, key files, input files
   and records must be **0600**, regular files, not symlinks. Gateway UID 10001
   writes `state`/`journal`; it reads `actions` and the operator **public** key.
   The fault operator writes `actions`/`state`; the independent network authority
   mounts the gateway journal **read-only**. Use identical absolute mount paths
   for the shared gateway configuration in both processes. Keep the seven
   observer private keys distinct and separate from the operator approval key.
4. Copy `infrastructure/production/acceptance-controller@.service` to the
   operator host's systemd units and adapt only the fixed checkout/Python paths.
   It is a template for `record`, `fault`, `restart`, `purge`, etc.; it is not enabled at
   boot. Install `acceptance-samples.service` on that same operator authority
   host for the in-memory sampler; it also remains disabled until an approved run. `acceptance.compose.yml` supplies isolated one-shot network/Modal
   observers. Both files are opt-in; neither changes production compose defaults.
   Restrict the Modal observer's egress to the Modal control plane. Native
   commands execute on the existing native **operator** host/relay, never from
   Host3 application containers. Do not mount the Docker socket into an observer.

Gateway configuration at `ASSISTANT_GATEWAY_ACCEPTANCE_FILE`:

```json
{"public_key_file":"/run/acceptance/operator-public.b64",
 "actions_directory":"/var/lib/acceptance/actions",
 "state_directory":"/var/lib/acceptance/state",
 "journal_directory":"/var/lib/acceptance/journal"}
```

Unset means inert. The public file contains a base64 raw 32-byte Ed25519 key
(without a trailing newline). No HTTP arm, restart or purge endpoint exists.
An invalid/expired action never injects a fault. A used action stays consumed
across restarts; do not delete its ledger to retry a drill.

## Signed actions and operator configuration

Prepare an unsigned JSON with **exactly** these fields:

```json
{"schema":"acceptance-deployment-action-v1","run_id":"<32 hex>",
 "operation":"failure","action_id":"<fresh 32 hex>",
 "starts_at_ms":0,"expires_at_ms":1,
 "binding":{"site":"<site>","owner_pseudonym":"<opaque owner>",
 "channel_id":"<opaque channel>","source_id":"<opaque source>",
 "source_revision":1,"job_id":"<opaque job>"},"parameters":{}}
```

Replace times with the approved current window (at most **four hours**), and
supply the full approved binding learned from the real native source ledger.
Sign **on the approval authority host**, using its pre-provisioned private key:

```sh
python -m tools.acceptance_v2.deploy.sign --unsigned /secure/action-unsigned.json \
  --operator-key-file /secure/operator-private.b64 --output /secure/action.json
```

`modal_execution`, `failure`, `lifecycle`, `hygiene` have empty parameters.
`purge` parameters are `{"resource": <exact fresh academic tuple>}`; `install`
parameters are `{"pdf_sha256":"<digest>","lesson":"<native lesson>"}`.
Approvals cannot select commands or substitute another run/binding. The signer
writes exclusively; it neither creates nor rotates keys.

Each private operator `config.json` supplies:

- `run_id`, `binding`, `approved_bindings` (include both lifecycle revisions),
  `expires_at_ms`, `release_commit`, `public_key_file`, `audit_directory`,
  `state_directory`, `observations_directory`.
- `observer_private_key_file`: JSON mapping **one** role to its base64 seed;
  `observer_public_key_file`: mapping all seven roles to base64 public keys.
  Launch network and Modal with different configs/containers/authority keys.
- `gateway_configuration`, `gateway_journal`: paths described above.
- `native`: `origin` and `token_file` for an existing System Manager REST token.
- `bench_prefix`: fixed argv ending in `bench --site <site>`, or an approved
  SSH/docker-exec prefix ending in that command on the native authority host.
  No shell evaluation. Only five bench methods can be dispatched:
  `release_fault`, `release_recording`, `bind_resource`, `redeliver`, `purge_vaults`.
- `writer_command`: argv ending `python -m tools.acceptance_v2.deploy.readback`
  on the writer authority host; `scope_file`: private exact singleton TupleFilter.
  It requires normal RAG SQL and read-only Qdrant settings, a retrieval manifest
  with **all** `index_schemas`, and refuses unknown physical collections.
- `backend_command` / `lifecycle_backend_command`: fixed argv ending in that
  readback module with `--binding-file <private binding JSON>` for the fault job
  / original lifecycle revision. It reads real EvidenceReader SQL metadata.
- `failure_sample_command`: fixed argv reading the retained gateway log window.
- `process`: `restart_command` and `ensure_command`, exact three-argument argv
  for the inspected Press supervisor `ai_chat` program, e.g.
  `[/usr/bin/supervisorctl,restart,<exact-ai_chat-program>]` and `start`.
  Alternatively use `systemctl restart/start acceptance-canary-<id>.service`
  **only on an isolated canary bench**. Wildcards/group/global restarts fail.
  Do not add a second ai_chat consumer to the live bench. The finally step
  verifies/starts the same program even when restart/redelivery fails.

## Per-hook execution

All commands below use:

```sh
python -m tools.acceptance_v2.deploy.runtime --config /secure/config.json \
  --action /secure/action.json --operation <operation> --input /secure/input.json
```

- **modal_execution**: configure native `record_source_ordinals` for the
  actual positive and lifecycle sources that need gateway transport evidence.
  A recording source waits before generation, without minting a permit. Learn
  its exact binding from the native source ledger, sign `modal_execution`, and
  run `record` on the operator host with access to the gateway action directory.
  It installs the signed recording, calls bench-only `release_recording`, waits
  for the actual response execution header, and removes the arm in **finally**.
  A failure/expiry/timeout remains a refused smoke. Save only its returned
  metadata. The independent network/Modal observers below retain their separate
  private keys/configurations; they need no gateway action write permission. Run `network` with input `gateway`, `approved_url`,
  `deployment_id`, `started_at_ms`, `finished_at_ms`. It signs the real gateway
  transport observation, including body request ID **and** response execution
  ID. Then run `modal` in the other authority process with `gateway` and the
  same two window fields. `modal` configuration includes `token_file` (JSON
  `MODAL_TOKEN_ID`/`MODAL_TOKEN_SECRET`, or use those two environment variables),
  `workspace`, `approved_server_id`, `approved_url`, `approved_image_ref`,
  `approved_image_id`, `deployment`. It opens the authenticated SDK Server by
  ID, verifies image/regions/authentication and exactly one platform execution
  receipt, then joins the separately signed network observation. HTTP header
  identity alone fails. OperatorRun.deployment exposes the same adapters.
- **failure**: before the run, configure native approval's
  `fault_source_ordinal` to the **actual** fault source ordinal in the reviewed
  plan (custom questions change it). That source waits before its generation
  permit. Learn/sign its exact binding, then run `fault`, input
  `{"canaries":["<grounded nonce>","<general nonce>","<identity A>","<identity B>"]}`.
  It installs the one-shot gateway arm, calls local `release_fault`, waits for
  the transport failure, removes the arm in **finally**, observes native status
  and backend termination, scans gateway logs and publishes failure evidence.
  This is an injected unreachable **transport**, not an actual Modal outage:
  journal explicitly records `socket_attempted=false`. It consumes the permit
  and produces the normal network failure, with no shared breaker mutation or
  fallback. Other bindings continue normally. Timeout/expiry never proves PASS.
- **lifecycle**: after duplicate/edit setup, run `restart` with a lifecycle
  approval for the edited binding. It redelivers the native original event,
  restarts the exact worker, polls a changed worker instance, verifies durable
  sequence/cursor/reconnect, then joins native receipt/card counts, real backend
  submissions and gateway dispatch journal via `lifecycle_sources`. Record both
  original and edited dispatches using separate exact recording approvals.
- **purge**: the harness creates its fresh private File through normal native
  REST. After its catalog exists, run `bind-file` with an `install` approval and
  input `file_id`, `pdf_sha256`, `lesson`, `resource`. Native `bind_resource`
  verifies File freshness, bytes digest, current tuple and exact catalog, then
  persists an immutable run binding in its ledger; no Press config rewrite.
  `fresh_file()` is also available for independent commissioning drills; it
  uses normal REST create, binds the catalog, and deletes in finally, including
  reconciling an ambiguous create. Delete the harness File normally. Wait for
  real writer tombstone/fence/drain/purge. Run `purge`: explicit local
  `purge_vaults` is called only after writer proof; native itself requires its
  tombstone. The join requires exact fresh tuple and all vector/text/chunk/Vault
  counts zero. GETs never purge. Original Raven messages remain.
- **hygiene**: start the supplied capture supervisor **before the harness**:

  ```sh
  python -m tools.acceptance_v2.deploy.window --config /secure/window.json \
    --action /secure/hygiene-action.json
  ```

  `window.json` contains `run_id`, `binding`, `public_key_file`, a unique
  `socket_file` under a 0700 directory, an exclusively created `ready_file`,
  optional `interval_seconds` (0.1–5, default 1), and `samples` with exactly
  `api`, `bridge`, `gateway`, `retrieval`, `modal`, `metrics`, `raven-card`,
  `realtime`, `generic-read`. Configure these real sources:

  - API/gateway/retrieval: `kind=docker`, `docker_prefix=[/usr/bin/docker]`,
    `container=<inspected name>`. A failed read invalidates coverage.
  - Bridge: `kind=command`, `argv=<fixed native operator relay command reading
    Bridge worker logs>` with literal `{start_iso}` and `{end_iso}` parameters,
    or `kind=docker` when running on the native operator host. It must return
    the real bounded log window, not a metadata projection of it. No logs
    containing native student messages may be chosen as the sample source.
  - Modal: `kind=modal`, `configuration=<approved SDK configuration above>`.
    The SDK reads stdout **and stderr** in the exact window.
  - Metrics/card/generic-read: `kind=https`, `url`, `ca_file`, optional native
    `token_file`, and `statuses`. Use the real metrics endpoint, the filtered
    canary reference card REST collection, and the generic Vault read API with
    its expected 403/404 (include an unexpected 200 for scanning). These are
    repeated samples during the flow, not an assertion that every HTTP read
    in production was captured. For card sampling, use a normal native Raven
    Message list GET filtered to the approved `channel_id` **and**
    `is_bot_message=1`, requesting only `name,text`. Encode those filters and
    fields in the configured URL; an empty pre-run `data` list is a real API
    sample, and subsequent polls observe this run's reference cards as they
    appear. Never fetch original student message documents. For generic-read,
    use the native Answer Vault list/read API under the canary student's token;
    retain its real denial (or scan any unexpected successful body). Use
    `kind=multi, sources=[<A HTTPS source>, <B HTTPS source>]` for both card
    and generic-read components, so both native DMs/user permissions are sampled;
    the multi adapter concatenates only in memory and enforces the same cap.
  - Realtime: `sessions` is a list of **two** configurations, one per approved
    canary user A/B. Each contains `origin=https://<native-site>`, that user's
    `binding`, `token_file=<existing canary API token>`, optional `ca_file`.
    Both authenticated sessions must stay connected across the requested window.
    This source uses the installed Frappe Socket.IO/Engine.IO v4 handshake,
    authenticates the canary user, handles pings, and observes **all** received
    event frames. A disconnect, auth error or overflow invalidates coverage.

  The operator supervisor holds all raw samples in bounded memory (4 MiB);
  it never writes them to disk or logs. A 0600 Unix socket serves only local
  window requests. Start the harness only after its content-free `ready_file`
  is present **and** the independent flow sensor below has started. Stop it
  after the signed hygiene observation has been collected; finally closes
  sockets and clears process memory. Expiry never returns complete coverage.

  Configure each of the nine `sample_commands` to invoke:

  ```sh
  python -m tools.acceptance_v2.deploy.capture --config /secure/capture.json \
    --action /secure/hygiene-action.json --component <component> \
    --start-ms '{start_ms}' --end-ms '{end_ms}'
  ```

  The private capture config has `run_id`, `binding`, `public_key_file`, and
  `samples` mapping each component to `{"kind":"memory","socket_file":
  "<supervisor socket>"}`. Its raw stdout is piped **only** into
  `NineComponentSampler`; never tee it to a terminal/artifact/service journal.
  Standalone retrospective source reads remain supported with an independent
  `coverage_file`; the supplied supervisor requires no external coverage flags.

  On the **independent network authority**, launch:

  ```sh
  python -m tools.acceptance_v2.deploy.flow --config /secure/flow.json \
    --action /secure/hygiene-action.json --finish-at-ms <approved end> \
    > /secure/signed-flow-window.json
  ```

  Flow config includes approval `run_id/binding/public_key_file`, `conntrack`
  executable, actual backend `backend_networks` and native `native_addresses`
  (cover IPv4 and IPv6), and `network_private_key_file` (base64 seed). Run it
  in the **namespace owning backend conntrack** (normally the Host3 host
  namespace for Docker bridge traffic), with CAP_NET_ADMIN on the operator host. It binds conntrack multicast **before** initial IPv4/IPv6 table
  reads, drains events, refuses packet truncation/overflow and closes in finally.
  Use a finish time that covers the last hygiene request while fitting the
  harness polling deadline; never backdate the sensor start. Its signed output
  contains counts only. Run `hygiene` with both runtime nonces and both identities
  in `canaries`, exact `started_at_ms`/`finished_at_ms`, the **signed**
  `flow_window`, and independently collected `error_window`. All nine sources
  must cover the same window and contain real nonempty records. Hashes/counts
  alone enter signed evidence. Any forbidden match fails acceptance.

  The native `commissioning.error_window` compares an inclusive UTC interval
  against Error Log `creation` values interpreted in the configured Frappe
  System Settings `time_zone`. Preserve its `site_timezone`, `started_at_utc`
  and `finished_at_utc` fields alongside the epoch-millisecond boundaries in
  the signed hygiene `error_log` object. The baseline ledger remains UTC.
  An unresolved site zone, nonexistent local timestamp, or repeated DST hour
  with uncertain interval membership refuses evidence. The reader bounds its
  candidate query to the UTC interval plus 24 hours at each end, then checks
  exact UTC membership; more than 10,000 candidates or a count mismatch refuses.

## Commission and restore

Run per-adapter smoke tests against the actual approved canary, then pass the
attached source inventory and smoke results to `commissioned_hooks()`; it
requires all twelve attachments and successful probes. The executable offline smoke exercises the five new adapters with synthetic
sources, then loads the API's real capability projection:

```sh
python -m tools.acceptance_v2.deploy.commission --dry-run
```

It advertises all twelve mandatory hooks and always `production_accepted=false`. It is
not an automatic instruction to enable missing production capabilities.

Only after all real sources are installed/tested, put the resulting twelve-hook
list in the existing API `ASSISTANT_ACCEPTANCE_COLLECTORS_FILE` alongside the
release commit and observer public keys (see ../EVIDENCE-HOOKS.md). Native/writer
watchers for the existing seven hooks continue. Requests lacking a real signed
outcome stay 202 pending regardless of the advertised inventory. No acceptance
result is inferred from a dry-run or a capability list.

With custom authorized-A negatives, set native `release_source_ordinals` to the
nine actual revocation sources in plan order (for one extra A negative:
`[4,5,6,7,8,9,10,11,12]`, fault ordinal `13`). Omitted configuration retains the
original `[3,...,11]` schedule. The schedule must have exactly nine increasing
ordinals; it never selects ordinary users or another run.

Native `record_source_ordinals` selects only otherwise unheld sources; do not
select one of the nine revocation holds or the fault ordinal for recording. The
recording controller restores its own signed observation arm in finally.

The CLI handles SIGTERM by unwinding finally. Fault arms are removed in finally;
even SIGKILL cannot extend their signed expiry or reuse the consumed-action
ledger. Process finally ensures the same worker is running. The fresh File
context deletes its own attachment in finally; ordinary harness cleanup remains
responsible for enrollment/attachment restoration and native tombstones. Purges
are irreversible approved derivative cleanup, not reversible File edits.
Stop one-shot units/containers after the run; remove only that run's recording
approval files. Never stop Modal globally or change live generation flags here.
Schedule the existing CollectorStore/native expiry sweep and daily:

```sh
python -m tools.acceptance_v2.deploy.retention /var/lib/acceptance/journal
python -m tools.acceptance_v2.deploy.retention /var/lib/acceptance/state
python -m tools.acceptance_v2.deploy.retention /var/lib/acceptance/audit
python -m tools.acceptance_v2.deploy.retention /var/lib/acceptance/actions
```

This removes derivative metadata after 30 days. Keep operator keys separate;
never delete native tombstones or original Raven messages as part of this sweep.
Run `tools/acceptance_v2/run.py --dry-run` and the full local gates before handing
the release to the commissioning operator. Linux sensor privileges, real SDK
account identity, Press program names, retained realtime coverage and serving
readiness still require live commissioning; the offline tests cannot prove them.

## Run-scoped controller storage

Use `acceptance-state.compose.yml` as the production gateway overlay instead of
writable host binds. Its `x-acceptance-controller-state` declaration is part of
each resolved/sealed bundle: owner `acceptance-controller`, UID/GID10001,
mode0700, a 32-hex run ID, UTC epoch-second start/expiry (integers or decimal strings from Compose
interpolation), and a maximum four-hour window.
No wildcard path exception exists. Every other writable runtime bind remains
refused, as does an undeclared acceptance state/journal volume on a production role.
Existing non-acceptance named data volumes retain their current policy.

Provision the **external**, local Docker volumes before sealing. The roll tool
checks actual driver/options/owner label and host mountpoint UID/GID/mode; a
local volume configured with bind/NFS driver options is refused. Ledger/journal
contents are mutable and are deliberately outside the content fingerprint;
volume identity, target, ownership declaration and window remain sealed.
The guard dry-runs still mount these volumes read-only. Forward rolls recheck
the window and actual volume metadata before each recreation. Recovery may use
an expired window to restore the sealed baseline; it still validates storage
identity and permissions. Expiry prevents new rolls; it does not delete state,
stop a running gateway or replace the signed action's own expiry enforcement.

Use `acceptance-controller-state.conf.in` to render a systemd drop-in with the
actual `docker volume inspect` mountpoints. Only a host operator reads Docker
metadata. The controller runs as UID/GID10001 and sees those directories at
`/var/lib/acceptance/state` and `/var/lib/acceptance/journal`. Set the gateway and
fault controller configurations to those same paths. Keep the network observer
in its **separate operator project**: replace its journal host bind with the
same external journal named volume at `/operator/gateway`, read-only; give it
no writable access to the gateway state. Its own operator state stays separate.
The gateway action directory and public key/config remain read-only binds;
private approval/observer keys never enter the production gateway.

The exact db-server quiesce/copy/recreate/rollback sequence is in
[`infrastructure/production/README.md`](../../../infrastructure/production/README.md#acceptance-controller-volume-migration-on-db-server).
