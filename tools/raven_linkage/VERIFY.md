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
message. Optional `bot_message` identifies an existing reference/status card;
the verifier performs an authenticated owner GET and validates its channel,
bot identity and contents. Use this ID when native filtered lists hide cards.
Omitting it retains the existing filtered-list check.

With generation disabled, the fixed Arabic unavailable card is accepted,
including Raven's duplicate `content` field only when it exactly equals the
fixed text. Attachments and arbitrary content still fail. For a negative student
who is intentionally refused before job creation, set `expect_bot_message` to
`false` and omit `bot_message`. This exception requires generation OFF; the
existing positive source/history and cross-student denial checks still run.
Missing cards otherwise remain failures. Sample IDs and expectations are
operator inputs, not evidence of a successful generation or production acceptance.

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
