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
  SSH wrapper/docker-exec prefix ending in that command on the native authority host.
  No shell evaluation. Only five bench methods can be dispatched:
  `release_fault`, `release_recording`, `bind_resource`, `redeliver`, `purge_vaults`.
  `DeleteBench` additionally permits `commission_delete` and `purge_delete_vaults`.
  Declare `bench_kwargs_format` explicitly; missing/unknown contracts fail closed.

  | Fixed transport | `bench_kwargs_format` | Consumer |
  | --- | --- | --- |
  | `bench-execute` | `python-literal-v1` | Frappe `bench execute --kwargs` |
  | `delete-bench-execute` | `python-literal-v1` | Frappe, including nested signed DELETE receipts |
  | `native-approval-rpc` | `json-v1` | RPC client/server and `native_approval_relay` |

  `deploy.relays.configuration(prefix, transport=...)` supplies the declaration;
  `approval_configuration(root=..., action=..., python=...)` supplies the fixed
  RPC module prefix and JSON declaration. The approval relay verifies the signed
  action, decodes JSON once, checks the method/action/binding, then re-encodes the
  object as a Python literal for Frappe. It never forwards JSON to Frappe or
  guesses a format. The opposite encoding is refused with `kwargs_json_required`
  or `kwargs_python_literal_required`; double-encoded objects are refused with
  `kwargs_object_required`. Values valid in both grammars (e.g. `{}`) naturally
  overlap; receivers still use only their declared parser.

  Exact built-in dicts with string keys, lists, strings, finite numbers,
  booleans and `None` are accepted. Custom repr hooks, cycles, non-finite numbers,
  and nesting beyond 64 levels fail before invocation. Each payload occupies
  one argv element; subprocesses use argv arrays without shell evaluation.

- `writer_command`: argv ending `python -m tools.acceptance_v2.deploy.readback`
  on the writer authority host; `scope_file`: private exact singleton TupleFilter.
  It requires normal RAG SQL and read-only Qdrant settings, a retrieval manifest
  with **all** `index_schemas`, and refuses unknown physical collections.
- `backend_command` / `lifecycle_backend_command`: fixed argv ending in that
  readback module with `--binding-file <private binding JSON>` for the fault job
  / original lifecycle revision. Add **`--snapshot` for the fault job**: fault
  evidence observes a terminal failure rather than waiting for positive completion.
  The default binding read now polls real EvidenceReader SQL metadata until both
  `completed_at_ms` and matching result/gateway execution IDs exist. Every poll
  opens/closes its own SQL session; no transaction spans a sleep or a command.
- `failure_sample_command`: fixed argv reading the retained gateway log window.
- `process`: `restart_command` and `ensure_command`, exact three-argument argv
  for the inspected Press supervisor `ai_chat` program, e.g.
  `[/usr/bin/supervisorctl,restart,<exact-ai_chat-program>]` and `start`.
  Alternatively use `systemctl restart/start acceptance-canary-<id>.service`
  **only on an isolated canary bench**. Wildcards/group/global restarts fail.
  Do not add a second ai_chat consumer to the live bench. The finally step
  verifies/starts the same program even when restart/redelivery fails.

## Per-hook execution

### Completion readback (commission25 replacement)

Rebuild the **operator image only** from this change. No Bridge/scr changes,
gateway/API/dispatcher roll or Press redeploy are required. The checked-in relay
uses the existing dispatcher's `EvidenceReader.job` as a fresh snapshot source;
polling and the completion join run in the new operator image. Do not copy the
private commission25 runner/relay unchanged into the next operator image.

Replace private `controller_runner.launch` with
`tools.acceptance_v2.deploy.controller_runner.launch`. It preserves the closed
`acceptance-readback-failure-v1` envelope across subprocess boundaries, including
safe inner exception type/message, stage and budget. Arbitrary SQL/provider
messages and tracebacks are redacted. Known local assertion codes are retained.

Replace the private `readback_relay.py` invocation with this reviewed entrypoint:

```sh
python -m tools.acceptance_v2.deploy.readback_relay \
  --binding-file /secure/binding.json --deadline-ms <signed-run-expiry-ms> \
  -- /usr/bin/docker exec -i --workdir /app <inspected-dispatcher> python
```

The exec prefix is inspected local configuration, never supplied by source data.
Bindings/scopes cross stdin; neither selects code or a command. The relay limits
stdout/stderr, closes private input files, kills timed-out children, and emits
only closed failure metadata. Use `--snapshot` for fault/negative collectors and
for the `backend_command` used by the completion join. Keep scope readbacks as
single observations under their existing writer wait.

After **one** `record` call returns its HTTP200 transport metadata, replace the
private `record_source` read-once/assert/retry block with:

```sh
python -m tools.acceptance_v2.deploy.runtime --config /secure/join.json \
  --action /secure/same-modal-action.json --operation complete-recording \
  --input /secure/recorded-transport-metadata.json
```

The join config adds `backend_command` (the relay with `--snapshot`),
`evidence_target` (the normal dedicated evidence-purpose request keyring,
response keyring and exact owner/channel), `completion_timeout_seconds`
(default120, maximum900), `network_command` and `modal_command`. Each observer
command is a fixed argv prefix for the existing runtime `network` or `modal`
operation, with its **own** authority config and the same action. The join appends
`--input <private temporary metadata file>` and unlinks that file in finally.
Do not combine Network and Modal signing keys in the join process. Existing
native, Modal deployment, state-directory, approval and release bindings apply.

The join uses one budget: `min(max(configured_timeout,120s), signed expiry-now)`;
the floor never extends signed approval. Outer `launch` must receive that
remaining budget plus process teardown allowance, replacing the private relay's
45s/50s ceilings. Every backend snapshot is limited to20s; HTTP reads use the
lesser of20s and remaining budget. Observer commands inherit the remaining budget.
The join never retries recording, dispatch or student POST. It collects:

1. Persisted job completion and matching execution receipt metadata.
2. Independent Network/Modal observations, then verified signed
   `/v2/acceptance/modal_execution` HTTP200 (202 remains pending).
3. Native v2 Vault presence, result ID/AAD/ciphertext digests and live allow gate.
4. Exactly one reference card/receipt and native-verified creation metadata for WP9.

The result contains metadata only; it does not decrypt the Vault or collect
answer text. Native v2 metadata does not expose the Vault key ID, so this join
does **not** assert a particular encryption key name. The existing authorized
Vault-view acceptance check remains necessary to prove decryption.

`not_yet_complete` is pending until the shared budget expires; its failure frame
includes stage and budget seconds. `terminal_failure` (refused/failed/cancelled/
expired/uncertain) fails immediately. `controller_refused` identifies an invalid
binding, transport or evidence contract. None authorizes READY. A later read
cannot retroactively turn a timed-out commissioning run into accepted evidence.

For all operator probes, call `Live.start_session(context)` before setup. Bound
`Live.send` sessions also do this automatically: their first request reads and
verifies capabilities using that same transport, before any native mutation.
Missing/invalid/unsigned capabilities still refuse mutation; changing the run
requires a new transport. Explicit failed refresh disarms the session.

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
  REST. Immediately run `bind-file` with an `install` approval and
  input `file_id`, `pdf_sha256`, `lesson`, `resource`. Native `bind_resource`
  verifies File freshness, bytes digest, current tuple and exact catalog, then
  persists an immutable run binding in its ledger; no Press config rewrite.
  Catalog hashing and page probing remain on `assistant_files`. A missing
  catalog is an explicit non-mutating `catalog_not_ready` refusal. The adapter
  retries that response and closed RPC failures that explicitly attest
  `side_effects=none`, rechecking approval on every attempt. Native authorization
  denials remain terminal. Nonzero exits without that attestation, timeouts,
  malformed/lost replies and interrupted calls require reconciliation as
  `install_outcome_unknown`; they never trigger an automatic mutation replay.
  `install_timeout_seconds` defaults to **300 seconds** (maximum 900); set it within the
  harness index timeout, including controller/transport overhead. The first
  deadline is persisted under `state_directory/install-<source hash>.json` and
  bounded by signed expiry. Restart/resume uses the same run/File/digest/tuple
  and deadline. Never delete the task marker or mint a new run to extend it.
  A prior explicit readiness/no-dispatch refusal can resume; a crash during a native call
  or an unrelated refusal requires independent reconciliation and fails closed.
  Raise any outer controller subprocess timeout above the configured install
  budget plus shutdown overhead (the old fixed 125-second launcher cannot
  contain a 900-second install). Retain the state volume across restarts.
  Terminal failures publish `state=refused-<closed reason>` through the existing
  writer-signed index handoff, then exit nonzero with a content-free JSON reason.
  The harness stops on that signed refusal at once and records its precise code;
  it never waits the rest of the index timeout for impossible evidence. Operator
  hooks composing task/evidence directly can use `deploy.install.index_reply`;
  transport exhaustion preserves `install_transport_failed` or the precise
  closed `kwargs_*` reason in the signed state and the harness report schema;
  consult terminal task state before returning old evidence or empty pending.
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
  The collector accepts these three fields only as a complete projection with
  both epoch boundaries: `site_timezone` is a resolvable IANA zone (at most 255
  characters); timestamps are RFC3339 UTC with `Z` or `+00:00`, seconds and up
  to six fractional digits (at most 32 characters). They must match their
  epoch-millisecond boundaries and finish at or after the start. Other string
  fields and the `native_delete` selector vocabulary remain closed. No new
  wire schema version is needed for this signed metadata projection.
  Rebuild API/gateway images from the reviewed release before commissioning;
  an operator-only rebuild cannot update the API's collector validator.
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

## DELETE completion producers and reviewed-plan migration

`delete-completion-v1` supplies two executable watchers. They run on different
university authority hosts with different single-role private keys. Host3 API
only verifies their files; it never connects to Frappe or invokes cleanup.

After setting the native run's immutable window/approval and release pin, run
`commissioning.begin_run(run_id)` once, then bench-only
`commissioning.commission_delete(run_id)`. The latter checks the installed hooks,
verifies key availability, commits initial A/B enrollment intents, and returns
`cleanup_course_id` for the reviewed plan. This is the **opaque course hash**;
`context.course_id` remains the original native course document ID. Neither
operation enables serving flags, sends a student question or invokes a model.
Never reset the Error Log baseline when retrying idempotent commissioning.

Use an existing signed `install` action, dedicated to this cleanup controller,
with exactly these parameters (the normal File-install action cannot substitute):

```json
{"delete_completion":"delete-completion-v1",
 "owner_approval_sha256":"<reviewed owner approval SHA256>",
 "delete_principals":{"<owner_a>":"<channel_a>","<owner_b>":"<channel_b>"}}
```

The action retains the existing signature schema, approved `binding`, fresh
`action_id`, exact run ID and at-most-four-hour window. The binding is the fixed
commissioning approval anchor, not evidence that a new question executed. Both
private operator configs set the same `delete_principals`,
`owner_approval_sha256`, `run_id`, `release_commit`, `expires_at_ms`, and optional
`delete_poll_seconds` (0.25–5; default 0.5). The signed action must cover that
exact roster and expire no earlier than the configured watcher. Never extend
an intent or resurrect an expired run by changing config.

Native authority host (only the `native` observer private key, native REST token
and fixed bench prefix; no RAG SQL credentials):

```sh
python -m tools.acceptance_v2.deploy.runtime --config /operator/private/native-delete.json \
  --action /operator/private/delete-action.json --operation delete-native --watch
```

Writer authority host (only the `writer` observer private key, existing writer
SQL/read-only Qdrant mounts, read-only gateway journal and sandbox directories;
**no native token, native origin or bench prefix**):

```sh
python -m tools.acceptance_v2.deploy.runtime --config /operator/private/writer-delete.json \
  --action /operator/private/delete-action.json --operation delete-writer --watch
```

Omit `--watch` for one bounded tick. Native inventory discovers signed intents
immediately after File/enrollment creation, including a failed setup before
index-ready. A present document publishes only `cleanup_intent`. Committed
consumption plus primary absence publishes the tombstone `delete_native` frame.
The writer verifies that frame and the intent, then reads every bound File
version through the actual all-schema mediated writer. Nonzero vectors/chunks,
remaining SQL original bytes, parser spill files, unknown producers, and
ambiguous generations refuse a receipt. File deletion relies on the normal
writer's existing tombstone/drain/sweep; this observer never invents a vector
count from SQL. An empty, native-signed catalog inventory covers a File that
never reached catalog creation. Enrollments have no vector collection: cleanup
fences and erases the exact held-job SQL derivatives, preserving shared course
vectors and baseline answers needed by lifecycle checks.

A durable completed result proves a generation ended. Otherwise the writer
requires every exact run/binding/request in its actual gateway journal to have
a unique matching HTTP-attempt completion, or the approved injected transport failure with
`socket_attempted=false`. A timeout, lease expiry, unmatched start, foreign
binding, duplicate/orphan attempt or network failure after a socket attempt
remains pending. An idempotent retry without result rows requires the durable
cleanup marker written only after proving that generation ended. The native
watcher verifies the writer's signed receipt before `purge_delete_vaults`, then
publishes the final native readback. Subsequent ticks recover committed cleanup
by readback and preserve the original receipt/time; they do not repeat bench
mutations. The API independently joins both signatures on every completion GET.

Native receipt IDs respect the existing `Assistant Inbox Receipt`
`UNIQUE(site, result_id)` constraint: `acceptance-delete.result_id` is
`intent_id + ':delete'`, and `acceptance-cleaned.result_id` is
`intent_id + ':cleaned'`. Their document/event names remain
`storage.identity(record_kind, intent_id)`. Repeating a kind reuses its committed
receipt and timestamp; a second row with the same site/result ID is refused.
Native readers validate kind, site, run, event, intent digest and result ID.
They also accept the pre-fix delete receipt's bare `intent_id`, so an already
consumed intent can finish without modifying or removing its audit row. New
cleanup receipts always use `:cleaned`. The intent ID, tombstone ID and external
`delete-completion-v1` contract are unchanged; collectors join those identities
and the independent writer receipt, never the two native `result_id` values.

This fix changes native Python only: no DocType/schema/index change, Frappe
patch, data rewrite, dependency change or API image rebuild is required. It is
eligible for the existing code-only update gate, subject to frozen app-export
provenance, the actual deployed-to-candidate diff and the rollout runbook's
staging/backup checks. Deploy the reviewed native source before recommissioning.
Preserve consumed ledgers and immutable baselines. Reverify a real native
DELETE through the watcher, requiring both `writer_receipt_id` and
`native_cleanup_at_ms` before asserting completion or readiness; portable
constraint/collector tests do not establish live acceptance.

Commission `delete` alongside the existing twelve hooks only after both watcher
attachments have passed real readiness checks. `commissioned_hooks` accepts the
additional smoke entry; it refuses a missing/false entry. The capability index
then exposes the exact `delete_completion` contract with `operator_required=[]`.
The harness and verified Live transport both refuse mutations without it.
Historical synthetic fixtures stay offline-only and cannot authorize Live.

### Plan keys the operator must set

Keep the reviewed original native write/reconciliation requests. Change **all**
live DELETE proofs and add creation intents; partial migration fails before the
first mutation, including malformed actions near the end of `cleanup`.

- `context.run_id`: fresh approved 32-hex run, never a consumed run.
- `context.release_commit`: actual signed API/collector release commit.
- `context.cleanup_course_id`: opaque hash returned by native commissioning;
  preserve native `context.course_id`, `chapter_id`, `lesson_id` and deployment pins.
- `context.owner_a`, `owner_b`, `channel_a`, `channel_b`: native derived roster.
- `owner_approval_sha256`: exactly the native run and signed action approval.
- Every File/enrollment creation in `canary[]`, `restore_enrollment[]`, or
  `cleanup[]`: capture its `data.name` once and add `cleanup_intent` with
  `request.path=/v2/acceptance/cleanup_intent`, exact resource and matching selectors.
- Every DELETE in `canary[]`, `revoke[]`, and `cleanup[]`:
  `delete_evidence.request.path=/v2/acceptance/native_delete`,
  `request.params={run_id,doctype,name}`, and exact `delete_evidence.resource`.
- For **both** proof kinds: `request.target=evidence`, `method=GET`, explicit
  `request.claims={owner_pseudonym,channel_id}` for A/File or the exact A/B enrollment.
- Preserve `reconcile.request`, `reconcile.expected`, `capture`, `if_bound` and
  restoration guards. Early File proofs use `${file_id}`, never `${resource}`.

Exact File DELETE example (creation's `cleanup_intent` uses the same resource,
selectors and claims with only the observer path changed):

```json
{"request":{"target":"admin","method":"DELETE","path":"/api/resource/File/${file_id}"},
 "delete_evidence":{
  "request":{"target":"evidence","method":"GET","path":"/v2/acceptance/native_delete",
   "params":{"run_id":"${run_id}","doctype":"File","name":"${file_id}"},
   "claims":{"owner_pseudonym":"${owner_a}","channel_id":"${channel_a}"}},
  "resource":{"site":"${site}","run_id":"${run_id}","doctype":"File","name":"${file_id}"}}}
```

An enrollment resource has exactly `site`, `run_id`, `doctype="LMS Enrollment"`,
`name`, `owner_pseudonym`, `course_id="${cleanup_course_id}"`. Its name is the
exact deleted enrollment ID (`${enrollment_id}` for current A, the explicitly
captured B ID for B); owner/channel claims must match that student. A restored
creation's intent uses `${restored_enrollment_id}` until the harness promotes it
to `${enrollment_id}`. POST capture keys and proof names must agree. Do not pass
raw member emails or native course names to Host3 evidence. The harness verifies
intent approval/window/digest before DELETE, including every 200/204 DELETE,
and requires matching ordered writer/native completion evidence afterwards.
The final academic `operations.purge` contract and complete derivative purge
remain required.

### Ops mounts and release pins — names/paths only

| Authority/config name | Mount path |
|---|---|
| Frappe `assistant_cleanup_intent_keyring_file` | `/run/secrets/assistant-cleanup-intents.json` |
| Frappe `assistant_acceptance_observer_public_key_file` | `/run/secrets/acceptance-observer-public.json` |
| Native `observer_private_key_file` | `/operator/private/acceptance-native-private.json` |
| Writer `observer_private_key_file` | `/operator/private/acceptance-writer-private.json` |
| Both `observer_public_key_file` | `/operator/private/acceptance-observer-public.json` |
| Both `public_key_file` | `/operator/private/operator-public.b64` |
| Both `--action` | `/operator/private/delete-action.json` |
| Both `observations_directory` | `/operator/observations` |
| Writer `gateway_journal` | `/operator/gateway` |
| Writer `delete_sandbox_input_root` | `/var/lib/rag-sandbox/input` |
| Writer `delete_sandbox_output_root` | `/var/lib/rag-sandbox/output` |
| API `ASSISTANT_ACCEPTANCE_COLLECTORS_FILE` | `/run/secrets/acceptance-collectors.json` |
| API collector `observer_public_key_file` | `/run/secrets/acceptance-observer-public.json` |

Release/window pin names:

- `context.release_commit`
- `ASSISTANT_RELEASE_COMMIT`
- API collector config `release_commit`
- Native/writer operator config `release_commit`
- Frappe `assistant_acceptance_runs[run_id].release_commit`
- `operator_runtime_commit` / reviewed operator image digest
- Frappe `assistant_acceptance_runs[run_id].{started_at_ms,expires_at_ms,owner_approval_sha256}`
- Operator config `{run_id,expires_at_ms,owner_approval_sha256,delete_principals}`
- Signed action `{run_id,starts_at_ms,expires_at_ms,parameters}`

The first five release pins identify the same API/collector source release;
the operator image revision and exported Press app revision remain separately
tracked. Preserve #51's rollout-owned observation volume, config inode/lease,
source bind validation and reload guards; attach these producers to that same
approved store rather than replacing another run's state. No secret values,
keys, production plan edits, model starts or deployment are performed here.


### Relay contract rollout (round-8 INSTALL RPC regression)

The former commissioning helper sent `repr(dict)` to a JSON argv consumer,
then forwarded the same bytes to Bench. The reviewed sender now chooses an
explicit format, and the JSON relay translates at the Bench boundary. The
native relay consumer lives under `tools/acceptance_v2/deploy`, outside Bridge;
this change requires an operator image rebuild and native operator relay refresh,
with no RAG application/gateway roll or Press app redeploy.

1. Build the operator from this reviewed source. Replace the inherited private
   copies of `native_approval_relay.py`, `native_rpc_client.py`, and
   `native_rpc_server.py` with the complete `deploy.relays.native_bundle()`.
   Install its `files` with private permissions, preserve package paths, and
   verify every installed byte against its `sha256` map. It contains standard
   library code only; the native machine's OpenSSL verifies Ed25519 approvals.
   Preserve existing keys, ledgers, claim markers, expiry timers and baselines.
2. Use `approval_configuration` for **all five** approval-controlled operations
   and duplicate redelivery. Direct native DELETE watchers use
   `configuration(..., transport='delete-bench-execute')`. Do not keep private
   wrappers that replace JSON failure frames with generic exit text. Every
   wrapper must pass stdout/returncode through unchanged, including on failure.
3. Keep the ERP-initiated SSH connection and the existing remote Unix socket
   proxy. Run the native `native_rpc_server --config <private config>` module on
   its native stdio side. Its config has `local_root`, `registration_file`,
   `run_id`, `expires_at_ms`, and optional fixed `python`. Registration retains
   the signed approval/public-key pins, Bench/supervisor prefixes, native site,
   owner/channel/lesson, temporary/state directories and approved pin bundle.
   For log sampling, set the explicitly inspected `bench_container`. No RAG
   service obtains native credentials or initiates a connection to Frappe.
4. Replace the inherited pre-bind `+120` catalog deadline with
   `deploy.install.wait_catalog(read, expires_at_ms=run_expiry)` (300 seconds,
   or a larger budget up to 900). The read callback returns the exact fresh
   File/digest tuple or `None`; it never provisions catalog rows. Bound the
   whole wait by run expiry. Set outer controller/harness timeouts above the
   catalog/install budget plus shutdown overhead; the old 125-second launcher
   cannot contain it. Retain the first durable install deadline on resume.
5. Run `python -m tools.acceptance_v2.deploy.commission --dry-run`. Its
   `transport_smokes` must contain all three declared pairs with real nested
   bool/None/dict/list/unicode data. Run `test_relay_contract.py` against the
   install bundle; it covers the sender, Unix RPC client, stdio dispatcher,
   signed approval consumer and final eval-compatible Bench argv. Check the
   installed source hashes as well: local source smokes alone do not verify
   an old deployed relay. These offline checks make no acceptance claim.
6. On terminal INSTALL failure, retain the durable task and publish its
   `index_reply` through `DeploymentAdapters.bind_file`'s writer-signed handoff
   before any independent index-ready poll. Do not swallow that exception or
   substitute unsigned HTTP 503. `/v2/acceptance/index` then returns signed HTTP
   200 with `state=refused-<closed reason>`; the harness stops after one read.
   Never manufacture ready evidence or reset a claim to retry an ambiguous call.

### Expired acceptance orphans

Use the [orphan adoption procedure](ORPHAN-ADOPTION.md) for an interrupted run
whose signed cleanup window expired. Preview first; a fresh owner signature and
new run are required. The old expiry and cleanup guards remain unchanged.
