# Interrupted acceptance cleanup recovery

Keep `expired_run_id` set to the original creator run, including after an adoption.
Use the existing `tools.acceptance_v2.deploy.orphans` prepare/list/sign/adopt/finish
commands; no new flag or operator image is required. Before transferring, expire
and disarm the current adopter using the existing prepare command with that
adopter as `expired_run_id`, then list/adopt using the original creator ID.
Keep generation, general answers and library push disabled during recovery.
The new run needs its own frozen begin_run baseline and fresh owner approval.

The list output for a transfer includes `adoption_chain` (creator through current
adopter), `previous_run_id`, and `previous_record_sha256`. These are covered by
the inventory digest in the fresh owner signature. Re-list and re-sign after any
change. A live adopter refuses with `orphan_bound_to_live_run`; an expired adopter
without its signed disarm receipt refuses with `orphan_not_disarmed`.

The original adoption row remains unchanged. Each transfer appends a signed row
in a deterministic successor slot linked to the previous record digest. Existing
single-adoption journals remain readable. Repeating the same signed adoption in
the current run returns the saved record without writing. Chains are bounded at
1000 records and refuse loops or broken links. All native File/source/card/Vault
provenance, scope, operator identity, original File bytes, and approval checks
remain mandatory. Cleanup and restore use the latest binding and fresh intents;
old DELETE approvals are never renewed. The existing 30-day journal sweep applies.

Validation is offline; Press must redeploy the app before live recovery. No live
adoption, delete, restore, deployment, commit, push or merge was performed here.
