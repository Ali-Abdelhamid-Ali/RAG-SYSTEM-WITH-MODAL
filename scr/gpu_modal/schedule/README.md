# Generation service hours (ADR V2-03)

Disabled by default: deployment and serving manifests remain min1/max4/buffer0,
concurrency1. This controller only overrides the live Server's minimum. It never
uses `non-serving-test` to serve and never changes historical answer pins.
No account, GPU, region, timezone or schedule is inferred from the operator's host.

`example.json` is an **unapproved, disabled example**, not the university calendar.
The separate JSON contract has these fields:

| Field | Meaning |
| --- | --- |
| `contract` | `service-hours-v1` |
| `enabled` | Boolean; default false (always warm) |
| `timezone` | Installed IANA name; explicitly approve the university's timezone |
| `weekly` | `{weekday: 0..6, start: "HH:MM", end: "HH:MM"}`; Monday=0 |
| `exceptions` | ISO local date → replacement window list; `[]` closes the day |
| `holidays` | ISO local dates; deny even an exception window |
| `warm_lead_seconds` | 0..86400; measured cold p95 plus owner-approved margin |
| `lease_seconds` | 1..60, default30; reconcile more often than this |
| `drain_grace_seconds` | >=2; exceeds the 1s generation permit start window |
| `operations_owner`, `budget_owner`, `approval_version` | Mandatory nonblank identities when enabled |

Windows are local, start-inclusive/end-exclusive, minute precision. Split an
overnight window at midnight (`24:00` is a valid end). Multiple windows and
overlaps form a union. Spring-forward nonexistent minutes never serve; any
remaining valid part of a window serves. Fall-back repeated minutes follow the
same wall-clock predicate in both folds, including closing/reopening when needed.
Warm lead is elapsed UTC time. Dates/holidays use the university timezone.

Add only these optional fields to the **operational copy** of the deployment TOML:

```toml
schedule_enabled = false
schedule_contract_file = "/etc/assistant/hours.json"
schedule_contract_sha256 = "<sha256 of the exact approved JSON bytes>"
```

Do not change `min_containers=1`, profile, identity or serving pins. When enabled,
both contract and manifest must say true. Pin changes require coordinated rollout;
new gateway pins reject old state until the controller reconciles the new policy.

Commands (Python3.12; the SDK is needed only for apply):

```sh
python -m scr.gpu_modal.schedule --manifest /etc/assistant/modal.toml --state-file /run/assistant-hours/state.json
python -m scr.gpu_modal.schedule --manifest /etc/assistant/modal.toml --state-file /run/assistant-hours/state.json --apply --workspace UNIVERSITY_WORKSPACE --environment APPROVED_ENVIRONMENT --proxy-token-file /run/secrets/modal-proxy-token --drain-evidence /run/assistant-hours/drain.json
```

The first command is dry-run: no SDK import, network, state write or lock. The
second performs **one** reconciliation. Operations must run it on one controller
host, e.g. every5s for a30s lease, with an outer process timeout below the lease.
The local advisory lock serializes restarts/overlapping timers; do not use NFS.
The controller needs deployer-scoped Modal credentials; never mount them in the
gateway or bench. The active workspace and resolved Server URL must match the
approved manifest. The runtime proxy token is read from a separate file.

Mount the **directory**, not the atomic-replaced state file inode, read-only into
every gateway replica/worker. Ensure the controller's mode0600 state is readable
by the gateway UID, while no gateway can write it. Configure every gateway with:

```text
GATEWAY_SCHEDULE_STATE_FILE=/run/assistant-hours/state.json
GATEWAY_SCHEDULE_SHA256=<same contract digest>
```

`GATEWAY_CLOSED_HOURS=true` is an emergency close; false never bypasses a closed,
expired or invalid state. Missing/malformed/oversized state, digest mismatch,
clock rollback or expired lease closes admission. An enabled manifest without
gateway state configuration also closes. Without schedule configuration the
default remains min1. Liveness and retrieval work outside generation hours;
upstream gateway readiness probing returns a typed503 while closed.

Reconciliation closes admission durably before draining. A trusted local
collector must atomically publish metadata evidence for **all** gateway workers,
including every admitted/outbound generation task, after acknowledging the exact
`closed_since` barrier. Do not use a single process's Prometheus gauge as proof:

```json
{"contract":"service-hours-drain-v1","closed_since":1792418400.0,"observed_at":1792418403.0,"all_gateways":true,"inflight":0}
```

The observation must be after grace, not in the future, and <=30s old. Missing,
stale, mismatched or nonzero evidence keeps min1 indefinitely; this is an explicit
integration port, not an assumption that requests drained. Accepted requests
finish or terminate under their existing deadlines; no morning queue or enlarged
job deadline is introduced. The collector must honor the same clock and all
workers must enforce the <=1s permit start window. An incomplete deployment or
unknown worker must never produce `all_gateways=true`.

After proof, set min0. The persisted closed receipt remains valid while the same
policy keeps admission closed; an aged collector sample never reheats a drained
pool. Subsequent closed ticks query the SDK control plane only;
no inference/readiness/canary request warms the Server. Modal may retain idle
containers until its approved scaledown window elapses: min0 is a floor, not an
immediate kill or a promise of zero billing. Operators must remove independent
direct-to-Modal health/canary probes outside service hours.

Prewarm sets min1 and probes the authenticated existing `/health` route without
redirects or prompt data. Admission opens only during the window and after
readiness. A late model remains closed (`prewarm`); record that as availability
loss, not an SLO exemption. The lease ends at the next minute at the latest, so a
controller crash cannot leave service open across a closing boundary. Errors
leave a closed state or an expiring lease. Redeploy-reset autoscaler overrides
are reconciled from the SDK rather than trusted from a local min0 receipt.

The gateway image includes `scr/gpu_modal/schedule`, and the inventory classifies
it as `generation_service_hours` without increasing the ratchet baseline.
Rollout dependencies owned elsewhere: install/pin the controller SDK on its own host, wire shared state
and the all-worker drain collector, and add `closed_hours` to shared refusal
enums/readers. The local typed refusal preserves Refusal's field shape without
editing other WPs' wire contracts. Do not enable until those integrations and
production timezone/owners/budget/lead-time approvals are complete.

Exact cross-WP edits requested:

- `contracts/assistant_v2/models.py` and
  `scr/gpu_modal/gateway/assistant_v2.py`: add `CLOSED_HOURS = "closed_hours"`
  to `ErrorCode`, regenerate affected `contracts/assistant_v2/schemas/*.json`
  with the existing generator, and retain a terminal non-dispatched refusal in
  runner readers. Do not queue jobs until morning.
- `infrastructure/production/compose.yml` (and managed deployment env):
  package the controller separately, mount a shared state directory with the
  gateway UID, configure both gateway schedule variables, and wire a trusted
  all-worker drain collector. Enforce an outer tick timeout below the lease and
  prohibit independent direct-to-Modal probes off-hours.
