# ADR V2-01, V2-02 and V2-04

This is an additive, negotiated assistant-v2 revision. The deployed 27ab084
bridge continues sending legacy envelopes: absent negotiation fields serialize
exactly as before, including manifests, hashes, result AAD, checkpoints and
statuses. Historical results are read as grounded; golden vectors retain their
old bytes. New fields are never accepted from ClientSubmission or native RPC
identity/mode arguments. General remains off by default.

## General answer policy

The new bridge advertises `general_answer_policy=general-v1` only with
`site_config.assistant_general_answer_enabled=true`. Runner chooses mode:

* `search_no_evidence`: a successful, authorized, empty search AND SQL proof
  that every exact tuple's current catalog generation finished indexing and
  has not expired or been tombstoned. Missing/staging/indexing/failed catalogs,
  ambiguous results, timeouts, native denial and service errors refuse.
* `course_no_resources`: explicit `course-question-v1` scope, after live native
  eligibility, enrollment, publication, membership and a complete bounded
  resource inventory. No `allowed=[]` or empty TupleFilter is accepted. Locked
  lessons or incomplete placement metadata do not establish an empty catalog.

`answer_mode`, closed `no_evidence_reason`, `decision_policy_version` and the
pseudonymous `course_id` bind the manifest/hash and result AES-GCM AAD. General
has precisely the bound question dependency; no chunks, neighbors, history,
summary, images or citations. It skips text/rerank, consumes fresh scope and
generation permits, and rechecks native course/question authorization on
both delivery and every view. Generation checkpoints carry the complete
manifest for native digest/mode/course validation; legacy checkpoints omit it.
No error path retries through a different provider or changes answer mode.

Both templates are frozen in `models.py` and `vectors/template_pins.json`.
Grounded uses `assistant-a0-v1` / `GROUNDED_TEMPLATE_DIGEST`; a negotiated,
authorized general decision uses `assistant-a0-general-v1` /
`GENERAL_TEMPLATE_DIGEST`. Runner selects the pair before computing the manifest
hash and requesting its generation permit. The deployment manifest, runner's
base pin file and native `assistant_manifest_pins` keep the grounded pair.
Gateway verifies the exact question-only general prompt and both pins; Vault
allows that same template-only variant of an approved grounded snapshot. All
model/policy/retrieval/deployment pins must still match. Server execution evidence
retains the grounded deployment template, independently of the per-answer pin.
No deployment-wide template switch is needed for alternating answer modes.

Deploy contracts/backend/gateway together and the exported Bridge through Press.
Retain explicitly approved prior pin/deployment snapshots in
`assistant_manifest_legacy_pins` (default empty, maximum 16) for existing Vault
reads. This list does not authorize a current generation permit. Canary both
branches before enabling general. Offline tests do not establish live acceptance.

The existing `library_selection.py` module owns course/question authorization;
`ui_actions.py` owns the native status ledger/projection. Retired RPC names remain
absent; existing Press/export module inventories stay compatible.

The same reference card is updated after Vault storage, with the fixed system
warning **إجابة عامة غير مستندة إلى مواد الجامعة**. The authenticated no-store
viewer adds the same warning locally. No model answer is written into Raven or
realtime. Grounded final cards retain their four-key format; their complete binding and
sequence live in the native status ledger/events. Historical cards remain readable.

## Native status and local label

The bridge advertises `status_protocol=question-card-v1`. Backend only emits
new searching/generating status values to negotiated jobs. Searching follows a
consumed scope operation for a resource-backed search; generating follows the
authoritative generation dispatch marker, never a requested/granted permit.
Backend never emits ready. Vault/card/receipt and the native status ledger share
a transaction; realtime ready is scheduled with `after_commit=True`.

Six UI states are received, searching, generating, deferred, ready and refused.
Each status binds job/channel/source/revision/card, with a durable native
sequence. Backend fence/phase sequence is deduplicated at native ingestion;
terminal states cannot regress. Browser rejects foreign channels, older source
revisions, duplicate/reordered sequences, extra event text and changed sessions.
It updates the existing question card. Reconnect reloads metadata using the
existing authenticated `library_tree(channel_id)` endpoint; there is no eighth
endpoint, inbound S2S route, token stream, new socket, or answer replay buffer.
Opening content always uses the fresh Vault view gate.

`library_tree` returns `channel_id`, `statuses`, and the owner-local
`display_label="مساعد <User.full_name>"` after native channel/session checks.
The bridge renders that label only in its own component for the authorized DM.
It never renames the shared bot/channel, adds an override, or changes ordinary
student/doctor/colleague conversations. The name never enters realtime/model
metadata. Navigation/logout clears the label and any open plaintext viewer.
