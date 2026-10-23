# Terminal checkpoints and resuming an existing DELETE intent

Dispatcher failure/cancellation and the bounded exchange reconciliation close
unconsumed checkpoints for `failed`, `unavailable`, `cancelled`, `expired`, and
`uncertain` jobs. Reconciliation also expires live jobs past their SQL deadline
or retention ceiling. A generation which may have started stays uncertain.
Consumed permits remain historical evidence, and native denials retain their
original refusal. No lease expiry is proof that a provider has drained.

The durable decision is `rag_checkpoint_requests.state=voided`,
`decided_at=<SQL UTC>`, `refusal_code=job_terminal`. The existing job ledger holds
one deterministic `record_kind=checkpoint-void` row with `ack_json.outcome=void`,
`reason=job_terminal`, checkpoint/job/fence/stage/hash and decision time, plus
the canonical payload digest. There is no schema migration or new key. The
writer's existing Ed25519 observation signature covers the void audit events
on cleanup; it is a writer decision, never a native authorization signature.
The stable cleanup receipt identity excludes observational events/timestamps;
the outer signature binds them, and retries preserve the original signed audit.

A void cannot be looked up as a permit, reallowed, or consumed. Terminal
decisions commit before delete cleanup checks, so an ambiguous provider can
still block deletion without reopening a checkpoint. A genuinely live pending
checkpoint refuses with local diagnostic `checkpoint_pending_live` and the
unchanged `unavailable` wire code. A completed writer observation reports voids
as `events[].outcome=void`, `cause=job_terminal`, with checkpoint ID and time.

## Operator procedure (two separate authorities)

Use the existing commissioning run, owner approval digest, principals, original
intent, observer keys, release pin and volumes. Re-arm the existing approved
delete-completion controller using a fresh signed install action as described
in `tools/acceptance_v2/deploy/README.md` (two DELETE completion producers).
Its parameters must retain `delete_completion=delete-completion-v1`, the exact
owner approval digest and roster. Do not create another run, submit another
question, reissue DELETE, edit SQL, or extend the intent/run expiry.

Run the following on the respective authority hosts, each with only its own
existing signing key/credentials. These are one bounded tick each; repeat
readback/completion ticks if ordinary tombstone/drain work is still pending.

```sh
python -m tools.acceptance_v2.operator_collectors \
  --config /operator/private/native-delete.json \
  --action /operator/private/delete-action.json --authority native \
  --intent-id 4ca8d6666a901908d315013ebcfc02f06426f03a15ab670d92c4d459217d9f56

python -m tools.acceptance_v2.operator_collectors \
  --config /operator/private/writer-delete.json \
  --action /operator/private/delete-action.json --authority writer \
  --intent-id 4ca8d6666a901908d315013ebcfc02f06426f03a15ab670d92c4d459217d9f56

python -m tools.acceptance_v2.operator_collectors \
  --config /operator/private/native-delete.json \
  --action /operator/private/delete-action.json --authority native \
  --intent-id 4ca8d6666a901908d315013ebcfc02f06426f03a15ab670d92c4d459217d9f56
```

The first native tick projects the existing committed consumption and primary
absence. The writer verifies both native signatures, recovers terminal voids,
rechecks vector/text/original/spill-file absence, and signs the cleanup receipt.
The final native tick verifies that receipt before the existing
`purge_delete_vaults` RPC. Completion/resume entries go to the configured audit
journal and signed observations retain the original intent identity. Wrong
intent, role, owner, release, approval, or expiry refuses. This command does not
override the native run gate: if the original run/intent has expired, obtain a
separately reviewed native recovery change; editing expiry is not supported.

Require the existing **signed GET `/v2/acceptance/native_delete` returning 200**
for this run/File and the same intent/writer receipt, plus primary native
readback, before reattaching original File `56f730f04a`. A writer command's
`completed=1` alone is not final native completion. This implementation performs
no production action and makes no claim that the commissioning intent is done.

## Recording budget and deployment

`DeploymentAdapters.record` accepts optional operator configuration
`record_job_deadline_ms` from the immutable submitted job and
`record_cold_start_budget_ms` from its signed envelope. The latter defaults to
zero and is bounded at 600 seconds. For older handoffs without a deadline the
compatibility budget is the current A0 120 seconds from release, rather than
the former fixed 90 seconds.

The wait is remaining job deadline + approved cold budget + two 30-second
runner permit windows + the 1-second generation window + the 65-second
checkpoint/watchdog margin (246 seconds for a fresh normal job). Both action
expiry and operator-run expiry cap this wait. Neither the job deadline nor any
permit is extended. A retained explicit `timeout=90` cannot shorten it. The
monotonic deadline includes the bench handshake. Successful journal observation
or failure always restores the signed recording arm.

The operator-owned outer launcher must use at least this derived wait plus its
process startup margin (e.g. `controller_runner.launch(..., timeout=266)` for a
fresh normal job), capped by the same approval expiry. Its generic default
125-second timeout is not an appropriate enclosing record budget; update the
private commissioned launcher rather than changing all unrelated commands.

RAG roll required: **yes** (dispatcher/API checkpoint lifecycle).
Operator image rebuild: **yes** (record budget and intent resume command).
Press redeploy required: **no** (no `bridge/**`, Frappe schema or native API
change). Preserve existing production state/keys; run a fresh signed readback
after rolling the reviewed code. Expired-run recovery remains a separate native
work package if needed.
