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
fixed text. Grounded references require creation-time generation ON. Attachments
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

Integration prerequisite: this checkout's native card producers do **not** yet
persist/expose that creation snapshot on Raven Message. Those cards deliberately
remain failures, including old fixed refusal cards. The native owner must supply
an immutable, server-owned creation projection; adding a field to operator
samples does not satisfy it. This WP changes only the operator tool, not Press.
The digest detects text/projection mismatch; it is not a cryptographic signature
or proof of approved deployment pins. Live Vault scope/hash/pin/signature/revocation
checks are untouched; this verifier never grants historical access or decrypts answers.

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
