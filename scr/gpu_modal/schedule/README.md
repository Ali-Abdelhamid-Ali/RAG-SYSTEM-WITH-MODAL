# All-day generation floor (WP-SCHEDULE-R2)

The owner cost plan supersedes ADR V2-03's service-hours floor. The base mode is
**min0 all day, scaledown 600 seconds**, with all-day generation admission.
`enabled=false` disables optional peak warming; it never restores min1. min0 is
an autoscaling floor, not an immediate stop or proof of zero billable containers.
No schedule tick sends a readiness request in base mode: that would keep waking
an idle Server. Request-triggered wake and cold readiness belong to the separate
bridge/dispatch work packages. No prompt, identity or chunk enters this policy.

## Pinned policy

`example.json` is an unapproved, disabled example. `generation-floor-v2` replaces
`service-hours-v1`; old contracts are refused, not silently reinterpreted. Pin
the exact JSON bytes with SHA256 in the operational deployment manifest:

```toml
schedule_enabled = false
schedule_contract_file = "/etc/assistant/floor.json"
schedule_contract_sha256 = "<sha256 of exact approved JSON bytes>"
```

`enabled` and manifest `schedule_enabled` must agree. False means all-day min0;
true means optional peak min1. Enabling requires nonblank `operations_owner`,
`budget_owner`, `approval_version`, explicit windows and `canary_wake` with a
measured time-to-ready **strictly greater than 60 seconds**. An approval does not
prove the collector's observations: operations must review canary evidence for
the approved deployment and the relevant peaks before signing the contract.
Changing the contract requires coordinated digest rollout to all gateway workers.
Do not use `non-serving-test` to control production.

| Field | Meaning |
| --- | --- |
| `timezone` | Installed IANA timezone (example Africa/Cairo); no host inference |
| `weekly` | `{weekday: 0..6, start: "HH:MM", end: "HH:MM"}`; Monday=0 |
| `exceptions` | ISO local date → replacement windows; `[]` means no warm floor |
| `holidays` | ISO local dates; always suppress warming |
| `scaledown_window` | Exactly600 seconds |
| `lease_seconds` | 1..60, default30; reconcile more frequently |
| `drain_grace_seconds` | 2..3600; exceeds the generation permit start window |
| `canary_wake` | Trusted lifecycle measurement; required only for peak approval |

Windows are local, start-inclusive/end-exclusive, minute precision. Split
night-spanning windows at midnight; `24:00` is a valid end. Overlaps form a union.
Nonexistent spring minutes never warm; valid remaining parts do. Both fall folds
obey the same local predicate. Holidays and exceptions use the approved timezone.
**No prewarm lead**: min1 applies only inside configured peaks. Late readiness
leaves admission closed during the peak; count it as availability loss. Outside
peaks all-day min0 admission resumes after any required drain.

## Reconciliation and drain

```sh
python -m scr.gpu_modal.schedule --manifest /etc/assistant/modal.toml --state-file /run/assistant-hours/state.json
python -m scr.gpu_modal.schedule --manifest /etc/assistant/modal.toml --state-file /run/assistant-hours/state.json --apply --workspace UNIVERSITY_WORKSPACE --environment APPROVED_ENVIRONMENT --proxy-token-file /run/secrets/modal-proxy-token --drain-evidence /run/assistant-hours/drain.json
```

Planning performs no SDK import, network, state write or lock. Apply performs one
reconciliation; run on one managed controller host, e.g. every5s for a30s lease,
with an outer timeout shorter than the lease. Local advisory locking serializes
overlapping ticks/restarts; do not use NFS. Mount the state **directory**, not the
atomic-replaced inode, read-only to all gateway workers with suitable UID access.
Keep controller Modal deployer credentials out of gateway/bench. The active
workspace, Server URL, manifest limits and production profile are checked.
Concurrency and container limits come from the manifest; no concurrency1 or max4
assumption is imposed here. Autoscaler writes change only minimum and scaledown600.

Before reducing an existing min1 floor, persist closed admission and require a
trusted collector acknowledgment from **all** gateway workers:

```json
{"contract":"service-hours-drain-v1","closed_since":1792418400.0,"observed_at":1792418403.0,"all_gateways":true,"inflight":0}
```

Evidence must match the barrier, follow grace, be no more than30s old and not be
from the future. Unknown workers, missing/stale evidence or nonzero inflight keep
the existing floor and admission closed. After drain, min0 and all-day admission
resume. A redeploy resetting the floor to min1 requires a new drain; a historical
closed receipt cannot authorize lowering a reset floor. An already-min0 Server
requires no drain or health probe. Peak entry persists prewarm before SDK calls,
sets min1 and authenticates `/health` without redirects or prompt data. Failures
leave closed state or an expiring lease. Missing, corrupt, oversized, mismatched,
expired or future admission state fails closed. Leases end at the next wall minute.

Configure every gateway:

```text
GATEWAY_SCHEDULE_STATE_FILE=/run/assistant-hours/state.json
GATEWAY_SCHEDULE_SHA256=<same contract digest>
```

`GATEWAY_CLOSED_HOURS=true` remains an emergency close. Retrieval/liveness remain
available while generation is closed. Without a configured controller, this WP
cannot change deployment defaults: the currently checked-in serving manifest is
still min1, owned by WP-COST-CONTRACTS. Install the controller and change/pin the
manifest together before claiming the production min0 target is deployed.

## Cold-start evidence without accidental warming

Pass `--wake-evidence /run/assistant-hours/wake.json` to ingest one trusted,
completed wake observation from the bridge/dispatch lifecycle collector:

```json
{"contract":"generation-wake-v1","wake_id":"canary-wake-1","requested_at":100,"allocated_at":150,"ready_at":175}
```

Times are UTC epoch seconds from a common clock: wake request, GPU/container
allocation, authenticated readiness. `allocated_at` may be null when unobserved;
capacity wait then remains **null**, never an invented zero. Ordered finite times,
bounded metadata ID, <=4096-byte input and nonfuture readiness are enforced.
Controller JSON `cold_start` exposes `time_to_ready_seconds` (75 here) and
`capacity_wait_seconds` (50). It retains the newest completed wake in atomic state
across restarts, ignores duplicate/older observations and emits it on subsequent
ticks. Consumers deduplicate by wake ID and retain per-wake controller output as
canary evidence. This is metadata, not a GPU-hours or billing estimate. A new
policy digest starts fresh evidence state. Missing evidence is reported as null.
The same raw measurement shape is used for `canary_wake` in the approved policy.
The schedule controller does not infer allocation time from readiness, deployment
age, or a failed HTTP request, and never polls to manufacture cold-start samples.

## Integration requests / rollout gate

- WP-COST-CONTRACTS: `scr/gpu_modal/manifest.py` and
  `infrastructure/modal/manifest.toml`: permit/pin production min0, scaledown600
  and approved capacity/concurrency limits. Serving manifest changes are outside
  this WP's paths; the controller accepts the manifest's reviewed values.
- WP-BRIDGE-WAKE / WP-COLD-DISPATCH: emit trusted `generation-wake-v1` lifecycle
  samples including allocation timing when available. Enforce actual cold
  readiness before dispatch for all-day min0 admission; no inference retries on
  ambiguous POST. Keep raw canary samples bound to the release for owner review.
- Deployment owner: package/pin SDK on a managed controller host, wire the mounted
  directory/all-worker drain collector, ingest and retain per-wake metadata,
  remove periodic direct-to-Modal probes in base mode, measure actual container
  scale-to-zero and billing after600s. Do not enable peaks without approval.
- Existing typed `closed_hours` refusal and schema integration remain owned by
  the contracts/gateway WPs. No morning queue or enlarged job deadline is added.

No production GPU calls, deployment changes or live acceptance are part of the
local tests. A standalone controller rollout and a gateway image rebuild/redeploy are
required: gateway readers must understand the added `last_wake` state field.
Deploy the compatible reader before publishing the new state. No Press bridge
or API app image deployment is required for this schedule-only diff.


See the [capacity contract](../../../infrastructure/modal/README.md) for explicit
min0 approvals, FP8 GPU allocation candidates and snapshot policy fields.
Pinned floor contracts declare target/max concurrency and must match the
manifest; the landed baseline0 controller retains its wake/drain checks.

## Request-triggered wake integration

The [bridge](../../../bridge/README.md) and
[gateway](../gateway/README.md) document default-off authenticated wake and
bounded cold dispatch. Wake runs only on student intent or an active accepted
job; the scheduler must never poll readiness to maintain min0. The signed
native cold budget is independent of this schedule contract and the 600s
scaledown window. Snapshot opt-in/clean capture belongs to #33, not to wake.
