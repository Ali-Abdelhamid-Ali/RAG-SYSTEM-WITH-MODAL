Strict verification keeps the operator outside student DM permissions. Each
student token must match the sampled user before reading that student's DM,
two member rows, source message and bot card. No operator membership read or
ACL expansion is required.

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
