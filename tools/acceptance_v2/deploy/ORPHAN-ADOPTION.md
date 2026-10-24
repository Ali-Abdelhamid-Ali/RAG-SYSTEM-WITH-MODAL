# Expired acceptance orphan recovery

This is an operator recovery procedure, not production acceptance evidence.
Press redeploy is required for `commissioning.py`; rebuild the operator image
for `deploy/orphans.py`, the native approval relay and DELETE producer. No RAG
API/gateway/Modal roll or inference is needed. Keep generation, general answers
and library push OFF throughout recovery.

The interrupted run `8fe7f6a37b958a9f9f1d764266013d4d` is historical evidence:
its File `8fc488a5d9`, source Message `7o2vsbpjma`, signed reference card,
encrypted backend Result and ready `result-aes-v2` Vault must be recovered under
a **new** approved run. Original File `56f730f04a` stays detached until completion.
Do not edit its old expiry, signed intent, receipt, approval digest or baseline.

Native guards require the same site/course/chapter/lesson, canary principals and
channels; a fresh owner approval digest; an expired and journaled disarmed old
run; exact `acceptance-<old-run>.pdf`, private File, original operator owner and
creation within the old window; a valid old signed File intent; and original
acceptance-source markers plus signed card creation evidence and matching Vault
bindings/timestamps. The File's `owner` identifies the acceptance operator.
Source messages retain the canary student's native owner and cards retain the
service bot identity: their acceptance marker is the native acceptance-source /
receipt / signed-card chain, not a forged operator owner. IDs and digests only
leave the native authority. Baseline enrollments are never adopted.

The old File must still exist and its DELETE must be unconsumed. Missing or
ambiguous provenance refuses; do not manufacture it. An already-deleted legacy
File lacks owner provenance in its old intent and needs a separately reviewed
recovery design. A general response with no File dependency is included through
its exact old acceptance-source job binding. No unrelated message is selected.

1. Independently stop old controllers, observers, timers and operator processes;
   remove old approval/lease artifacts. Native code observes the three kill
   switches and journals permanent disarm; it cannot attest remote processes.
   Retain the expired run's exact native site_config entry until `prepare` has
   sealed its descriptor. A legacy baseline without a signed descriptor is
   supported only through the existing signed File intent and observed native
   ownership/window. Once disarmed, the old descriptor may be removed from
   site_config; the signed journal remains authoritative and prevents revival.
2. Install a separate owner approval Ed25519 **public** key in a private JSON
   mount `{"owner":"<base64 public key>"}` and set
   `assistant_acceptance_adoption_public_key_file` to its absolute path. The
   private signing key stays with the approving owner. Retain historical cleanup
   and card signature keys. Configure a fresh cleanup-only run with a different
   `owner_approval_sha256`, the same canary scope, current `release_commit` and
   fixed start/expiry. Call bench-only `commissioning.begin_run(new_run_id)`
   after mounting the cleanup key: it seals the new immutable scope/window in
   the original Error Log baseline. A retry cannot reset it. Older baselines
   without that seal cannot authorize adoption; use a new run.
3. Create mode-0600 operator `recovery.json`:

   ```json
   {
     "run_id": "<fresh 32 hex>",
     "expired_run_id": "8fe7f6a37b958a9f9f1d764266013d4d",
     "bench_prefix": ["bench", "--site", "<approved site>"],
     "bench_kwargs_format": "python-literal-v1",
     "context": {"site": "<approved site>", "release_commit": "<40 hex>", "run_id": "<fresh 32 hex>"},
     "targets": {"evidence": "<same signed evidence target config as the live harness>"}
   }
   ```

   Use the exact format returned by deployment transport commissioning (see
   `kwargs_contract.py`). `targets`
   must be the real harness configuration object, with EVIDENCE request and
   RESULT_WRITE response keyrings, current release and A/channel claims. The
   command runs on the native operator authority; no native keys go to RAG.
   Native approval relay transport also supports the four recovery methods;
   its fresh signed `install` action must have exact parameters
   `{"orphan_adoption":"<old run>","lesson":"<canary lesson>"}`.
4. Run `python -m tools.acceptance_v2.deploy.orphans prepare --config recovery.json
   --output disarmed.json`, then `... list --config recovery.json --output preview.json`.
   `list` is a read-only dry run. Review every File/child ID and inventory digest.
   It writes no intents or adoption. Output files are exclusive, never overwritten.
5. The owner reviews an unsigned action containing **exactly**
   `old_run_id`, `new_run_id`, `inventory_sha256` from the preview;
   `owner_approval_sha256` from the fresh run; integer `starts_at_ms` and
   `expires_at_ms` within the fresh run (expiry must equal the run's fixed
   expiry); and `original_file` with `name`, independently checked `sha256` of
   intact bytes, and `attached_to_field` (`content` or `body`). The original
   must be private and detached. Sign using
   `... sign --config recovery.json --preview preview.json --unsigned owner.json
   --owner-key-file /private/owner.key --output approval.json`.
   The domain is `assistant-orphan-adoption-v1\0`; the native method independently
   verifies this signature against the mounted owner public key.
6. Run `... adopt --config recovery.json --preview preview.json --approval approval.json
   --output adoption.json`. Both CLI and native code recheck the inventory.
   One immutable signed `acceptance-adoption` journal links old → new; a second
   new run cannot claim it. Fresh File cleanup intents are bound to this journal
   and the new approval/window. The old records are never rewritten. Retrying
   the exact adoption is idempotent even after its File has been deleted.
7. Use the existing signed cleanup-intent GET → normal REST File DELETE →
   native/writer DELETE producers → signed `/v2/acceptance/native_delete` 200.
   Pass the adopted File ID and fresh run to the ordinary cleanup plan. The
   writer handles the journaled delivered job even if no catalog ever reached
   Host3; explicit adopted jobs must match the approved principal/channel.
   It fences/drains and erases encrypted Results and prompt metadata, verifies
   all catalog versions, then the native producer purges Vault rows. Pending
   checkpoints, unknown generation drain or nonzero derivatives remain pending.
8. Run `... finish --config recovery.json --adoption adoption.json
   --writer-evidence /private/collector-delete_writer-frame.json --output restored.json`.
   It requires a currently signed completion 200 with purge/zero counts. The
   native method independently re-verifies the writer frame, local committed
   native completion and zero Vault count before deleting the adopted card and
   unchanged source Message through normal native permissions. It verifies the
   original File's approved digest and uses its normal save to restore the
   canary attachment. A signed `acceptance-restored` journal records completion.
   A lost response is retryable; new content under a reused source ID refuses.

Closed reasons: `orphan_not_acceptance` (marker/provenance/ownership),
`orphan_other_scope` (site/canary/binding), `run_not_expired`,
`adoption_unapproved` (signature/digest/window), `orphan_not_disarmed`, and
`orphan_completion_required`. Ordinary cleanup's existing refusal remains in
force for expired intents. Malformed/private diagnostics stay suppressed by the
operator boundary. The new adoption journal is metadata only and follows the
existing native derivative retention policy; retain it through cleanup/audit.
