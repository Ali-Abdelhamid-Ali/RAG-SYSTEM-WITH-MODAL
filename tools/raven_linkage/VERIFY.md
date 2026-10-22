Strict verification keeps the operator outside student DM permissions. Each
student token must match the sampled user before reading that student's DM,
exactly their own member row, source message and bot card. Raven hides the bot's
member row from the owner; bot participation is proved by the owner-readable
service-bot card. Empty, duplicate or additional visible member rows fail.
The channel must have `is_direct_message=1`, `is_thread=0` and the owner/service
bot `dm_user_1`/`dm_user_2` pair (either order), matching provisioning and its
`events.require_channel` guard. These are the real fields, not `is_ai_thread`.
No operator membership read or ACL expansion is required. The synthetic member
fixture models this owner-visible projection, not the complete native table.

In each `--samples` student object, `message` identifies an existing source
message; omit it only for an identity with no source message yet. Any supplied
source remains an owner-read positive control and a cross-student negative
control. Optional `bot_message` identifies an existing reference/status card;
the verifier performs an authenticated owner GET and validates its channel,
bot identity and contents. Use this ID when native filtered lists hide cards.
Omitting it retains the existing filtered-list check.

Cards are evaluated using their native `assistant_creation_metadata` projection,
never the generation flag returned by today's `linkage_status`. The fixed Arabic
unavailable card requires `answer_mode=refusal` and creation-time generation OFF,
including Raven's duplicate `content` field only when it exactly equals the
fixed text. Grounded references require creation-time generation ON. General-ready cards
require creation-time generation and general-answer flags ON, matching
`answer_mode=general`, a UUID answer reference, and the exact fixed warning
`إجابة عامة غير مستندة إلى مواد الجامعة`. Native question-reference refusals
(`status=refused`, including `not_authorized` decisions) require signed creation
mode `refusal` and a null answer ID; generation may be ON or OFF. The card
retains the attempted grounded/general mode while its metadata records refusal.
A general refusal retains the same fixed general warning. Intermediate states
and arbitrary JSON statuses are not successful terminal observations. Attachments
and arbitrary content still fail. Changing today's flags cannot invalidate a
historical refusal or authorize a previously invalid card.

The native metadata field is an object or JSON object string with exactly:
`schema_version` (integer 1), `policy_version`, `pins` (the complete assistant-v2
VersionPins field set), `flags` (boolean `assistant_generation_enabled` and
`assistant_general_answer_enabled`), `answer_mode`, `card_id`, `channel_id`, and
`text_digest` (SHA-256 of the exact UTF-8 stored text). Policy version must match
the pins; IDs must match the owner-read message. No metadata from samples is
accepted. Missing metadata fails with `student_N_card_creation_metadata_missing`;
malformed or mismatched metadata fails with `student_N_card_creation_metadata_invalid`.
No historical flags or pins are inferred or backfilled from current configuration.

Question-reference cards have an exact allowlist of keys: `type`, `job_id`,
`channel_id`, `source_id`, `source_revision`, `sequence`, `status`, `card_id`,
`answer_id`, `answer_mode`, plus `warning` only for general mode. Channel/card
IDs must match the owner-read message. Source ID/channel must match the sampled
owner-read student message; its native `modified` timestamp must match the
microsecond revision in the card. Revisions and sequences must be positive
integers (booleans fail). This rejects unrelated or edited-source observations.
The deployed four-key grounded card and fixed legacy unavailable text carry
no explicit source fields; their source/job binding remains protected by the
native signed ledger, and the sampled source remains a required positive control.
No new signature keys or private ledger access are needed by the local tool.

The bridge persists the native projection together with an immutable HMAC-signed
snapshot in its private Inbox ledger. The signature binds the site, job/source
binding, card/channel IDs, exact text digest, creation time, authorization mode,
deployment and the complete projection. Each status transition appends a snapshot
for that rendering; earlier snapshots are never rewritten. Ready snapshots use
the validated Vault manifest pins, including the general template pair. Native
document reads verify the signature and projection before existing Raven ACLs
can allow access; this adds no operator DM membership or answer access. The
nine-field projection contains no answer, prompt, question or private source text.
Operators can read the same verified object through the existing System Manager
`commissioning.acceptance_chain` response, without reading or joining student DMs.
The verifier's digest check alone is not a signature verifier or deployment
attestation. Live Vault scope/hash/pin/revocation checks remain independent.
Generation switches stop new generation permits; an already-permitted result
may still be delivered after a switch is turned off. Its card records the actual
creation-time flags. Use fresh scenarios with the required flags on for acceptance;
no historical flag is rewritten to make an in-flight card pass the verifier.

Press redeploy and migrate are required. Mount a dedicated, read-only, mode-0600
`assistant_card_metadata_keyring_file` containing `active_key_id` and `keys`
(key ID to base64-encoded 32-byte key); retain historical verification keys for
the lifetime of their cards. No transport, identity or Vault key is reused.
The post-model-sync patch `raven_chat_bridge.ui_actions` restores projections
only from full signed creation snapshots already in the Inbox/Vault binding.
Unsigned result envelopes/manifests or commissioning records cannot prove missing
historical flags, authorization mode or creation time, even if their digest is
stored. No current configuration is used to invent that evidence. Such cards,
including old fixed refusals, get `{"legacy_unprovenanced":true}` and still fail
strict verification. Conflicting provenance or invalid signatures abort migration.
The acceptance plan **must require fresh cards only**, excluding every legacy
unprovenanced card; rerun the canary scenarios after redeploy/migrate. Adding
metadata to operator samples never satisfies this prerequisite.

Missing cards are reported in `pending` as `student_N_bot_message_not_yet_observed`.
They fail as well only when the plan explicitly sets `expect_bot_message=true`.
Omit that key or use boolean `false` for an identity with no required observation,
regardless of current generation flags. A supplied card ID must still resolve;
403/404 on that GET is not silently converted into pending. Existing eligibility,
DM/member, source/history and cross-student checks run independently. `verified=true`
with pending observations means linkage checks passed, not that every student has
a generated answer. Sample IDs and expectations are operator inputs, not evidence
of a successful generation or production acceptance.

WP-ACCEPT v2 now requires grounded **and** general generation scenarios. The
owner-readable general question card and Vault viewer must carry exactly
`إجابة عامة غير مستندة إلى مواد الجامعة`, with no citations; realtime remains
IDs/status only. See `tools/acceptance_v2/README.md` for the exact live command
and version 2 plan/collector contract. The full harness also verifies native
received/searching/generating/ready or refused sequences, revision/sequence
binding and reconnect, nine live revocation barriers, edit/duplicate/restart,
job-scoped Modal-off and the Error Log classifier. Linkage verification alone
never sets `production_accepted=true`. Missing collectors fail before canary
writes; a synthetic PASS is not production evidence. No live acceptance was
run from the network-isolated WP-ACCEPT worktree.

WP9 verifier mode correction is local tooling only: **no redeploy required**.
The deployment/migration prerequisites above describe the existing signed native
metadata mechanism, not an additional deployment introduced by this correction.
Fresh-only acceptance policy remains unchanged; this verifier does not introduce
a timestamp cutoff or make historical/unprovenanced cards acceptance evidence.
