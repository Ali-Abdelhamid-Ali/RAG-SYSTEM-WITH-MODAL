# Live permit and DELETE contract alignment

The ninth round-8 attempt at `dbc35bf` failed `fresh_checkpoints` because the
harness required both `start_before_ms - issued_at_ms <= 1000` for every stage
and exactly one row per stage. Its signed evidence contained durations
`[30000, 30000, 1000, 1000]`, with an unused, cancelled generation permit before
the consumed generation permit. Both predicates rejected valid production
history. The subsequent `tombstone_purge/cleanup_unverified` recorded pending
native File completion and an opaque writer `AdapterRefused`. No traceback
identifies that writer's failing internal predicate; this change makes no claim
that the old run's derivatives have been erased.

## Checkpoints

`checkpoints.py` validates permits through `contracts.assistant_v2.StagePermit`,
including stage-specific windows and consumer roles: scope/text-rerank up to
30 seconds, generation/delivery/view up to 1 second. No window is extended.
Live responses must supply the consumer; old offline recordings retain their
fixture-only compatibility.

Every attempt remains in the signed evidence and content-free report audit:

| Outcome | Required reason/proof | Counts as authorization |
|---|---|---|
| consumed | `permit_consumed`, issued <= consumed < start-before | yes |
| expired | `permit_expired`, no consumption, start-before <= observation time | no |
| voided | `job_terminal`, durable decision time, no consumption | no |

Unused cancelled permits qualify only after their original window expires.
Pending attempts, malformed windows (including on voids), wrong bindings,
wrong consumers, stale policies, duplicate/reused permits and missing consumed
release stages refuse. The consumed stages must appear once in release order;
the consumed generation permit must still match the gateway/result digests.

The sole production projection change is
`scr/exchange/evidence.py`: include the existing checkpoint `refusal_code`.
This is a proven contract mismatch: PR #75 persists `voided/job_terminal`, but
the old EvidenceReader omitted the reason. No authorization or lifecycle
decision changes, native bridge changes, or schema migration are needed.

## DELETE and restoration

Live harness cleanup uses signed `GET /v2/acceptance/native_delete` HTTP 200
completion for its exact run/File/intent. It verifies native absence, ordered
deletion/writer/native timestamps, the writer receipt, fence/drain/readback and
integer zero vector/text/Vault counts. A DELETE HTTP 200/202/204 acknowledgement
alone is insufficient. It uses that completion for the final purge assertion;
the historical `purge` hook/`purge_vaults` implementation is fixture-only in the
harness. No second live cleanup RPC/kwargs encoder is introduced.

Ordinary watcher ticks and intent resumption both call `DeleteRuntime.native`
and `DeleteRuntime.writer`, sharing `DeleteBench`, the declared kwargs format,
absence readback, terminal void handling and parser/generation drain checks.
Wrong intent/authority/release/approval/expiry still refuses. Intent resumption
does not issue another DELETE or another generation.

All cleanup DELETEs finish before any original File PUT or registration POST.
Independent DELETEs are still attempted after one fails, but restoration stays
pending until every required completion is verified. Retries skip completed
mutations and retain the original intent. Fixture replay semantics are retained.

`test_live_contract_alignment.py` produces evidence through PermitService,
EvidenceReader, the two independent CollectorStores, mediated-writer absence
readback, actual DeleteRuntime ticks and DeleteBench serialization. It exercises
the live harness hooks with 30-second permits, an expired generation retry,
voids with and without an issued permit, signed DELETE completion, nested
boolean/null receipts, and restoration blocked on pending completion.

Operator image rebuild: **yes**. RAG roll required: **yes** (evidence projection).
Press redeploy required: **no**. Recommission the actual watcher mounts and
transport declaration, then prove signed completion and restoration in a new
approved run before another live acceptance attempt. Do not replay the consumed
ninth run or substitute offline PASS for production acceptance.

## Offline validation

Python is `/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python`
(abbreviated `$PY` below). No package installs or live mutations were performed.

```sh
"$PY" -m pytest test/tools/acceptance_v2/test_live_contract_alignment.py -q
# 24 passed
"$PY" -m pytest test/tools/acceptance_v2 tools/acceptance_v2/tests test/scr/integrations/test_evidence.py test/scr/integrations/test_terminal_checkpoints.py -q
# 735 passed
"$PY" -m pytest test/tools/acceptance_v2/test_live_contract_alignment.py test/tools/acceptance_v2/test_harness.py -q
# 154 passed after the final cleanup predicate adjustment
"$PY" -m pytest -q
# One full run: 7031 passed, 282 skipped, 3 xfailed, 1 xpassed;
# 4 subtests passed, 6 warnings, 0 failures. No timing-flake reruns.
"$PY" -m ruff check tools/acceptance_v2/checkpoints.py tools/acceptance_v2/harness.py tools/acceptance_v2/deploy/runtime.py tools/acceptance_v2/operator_collectors.py scr/exchange/evidence.py test/tools/acceptance_v2/test_live_contract_alignment.py test/tools/acceptance_v2/test_terminal_delete.py
# All checks passed
make lint-ratchet PY="$PY"
# 105 violations, baseline 105; private-name imports/unmapped paths remain 0
git diff --check
# Pass
```

The skipped database/external-runtime checks remain unproven offline. The
non-strict XPASS is the existing
`test_archon_domain_stores_do_not_import_the_application_layer` boundary test.
Initial development runs exposed the newly added report property before its
schema was added and the removed duplicate resume injection point; both were
corrected before these final validation results. No security assertions were
removed; resume tests now inject dependencies at the single runtime boundary.
