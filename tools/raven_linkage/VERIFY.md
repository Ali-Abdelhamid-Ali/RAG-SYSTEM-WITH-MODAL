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
and arbitrary content still fail. Raven may expose `content` as an exact copy of
the allowlisted `text` reference, leave it empty, or retain a different native
reference from the same card lineage while updating the two fields separately.
Both fields use the same strict reference parser, with exact key allowlists,
canonical UUIDs, positive integer revisions/sequences, and no duplicate JSON
keys. A sibling question reference may have any native status (`received`,
`searching`, `warming`, `generating`, `deferred`, `ready`, `refused`); ready
requires a UUID answer ID and grounded/general mode, while other states require
a null answer ID. The compact answer reference remains the four-key ready shape.
Only terminal `text` can count as a successful observation. Every sibling must
have the same job, channel, card ID and source revision; expanded siblings also
agree on source ID. When one sibling is compact, the expanded revision must
derive the message's deterministic card ID, and its source ID/revision must
match the owner-read source. Status, sequence and answer mode need not match
between sibling renderings. Plaintext, answer HTML, source labels, attachments,
foreign references and unknown statuses fail even when the signed text is valid.
A duplicate plaintext answer still fails the reference-key allowlist.
Grounded-ready question references are also valid with matching creation mode. Changing today's flags cannot invalidate a historical
refusal or authorize a previously invalid card.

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
The deployed four-key grounded card carries no explicit source fields. Its
message name must equal the native deterministic card ID: SHA256 of compact
UTF-8 JSON `["card", job_id, source_revision]`, using the sampled source modified
time in microseconds. An edited revision, different job, foreign channel or
bot source fails. The fixed unavailable text retains its existing signed-ledger
binding and source positive control. No new keys or ledger access are required.

`test/tools/raven_linkage/fixtures/commission30-reference.json` is an allowlist
projection of the preserved commissioning30 owner GET body, including exact
`text`, `content` and JSON-string metadata bytes: ready compact answer text with
earlier received question content. Audit identities and ancillary fields are
omitted, the bot identity is synthetic, and the source has binding fields only.
Native signature verification is recorded provenance from commissioning; the
fixture contains no private ledger/key and does not claim local HMAC validation.
Its tests cover full student verification, every native sibling status, both
reference shapes, empty/equal content, and foreign/plaintext/malformed payloads.

The bridge persists the native projection together with an immutable HMAC-signed
snapshot in its private Inbox ledger. The signature binds the site, job/source
binding, card/channel IDs, exact text digest, creation time, authorization mode,
deployment and the complete projection. Each status transition appends a snapshot
for that rendering; earlier snapshots are never rewritten. Ready snapshots use
the validated Vault manifest pins, including the general template pair. Native
document reads verify the signature and projection before existing Raven ACLs
can allow access; this adds no operator DM membership or answer access. The
eight-field projection contains no answer, prompt, question or private source text.
Operators can read the same verified object through the existing System Manager
`commissioning.acceptance_chain` response, without reading or joining student DMs.
Without private ledger evidence, the local digest check relies on the
authenticated native GET, which verifies the HMAC before allowing the read.
It is not an independent signature verification or deployment attestation. Live Vault scope/hash/pin/revocation checks remain independent.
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


Commissioning 29 production-shape correction (local verifier only)

`fixtures/commission29-reference.json` preserves the eight-field creation
projection, binding and deployment from the private `synthetic-native-chain.json`.
It contains no question, answer or source labels. The compact four-key text was
rehydrated from `ui_actions.publish`; its exact bytes match the preserved digest
`39970423871c5e7c4a6e02878dbda0a95ea64007aeac2ed597fb95bfeb82eb2c`.
The native Vault diagnostic separately recorded `metadata_signature_verified=true`
and the receipt `reference_only=true`. Ready/grounded naming and metadata keys
already match the verifier; there is no evidence of a mode or HMAC scheme mismatch.

Evidence limit: the preserved owner GET body and private HMAC envelope are absent;
`wp9-native-card-shape-diagnosis.json` reports `already_cleaned=true`. The fixture's
`content=text` models Raven's duplicate field; it is not an observed field from
that deleted card. On this projection the original rejecting predicate is
`any(message.get(key) for key in ("file", "content", "image", "link_preview"))`
in `is_reference_card`, propagated through `not terminal_card_valid(...)` in
`verify_students` (original line 413). It rejects any nonempty `content`, including
a byte-identical reference. Without `content` the digest-proven rendering passes
the old shape check. Therefore the duplicate-content explanation is reproducible
but remains an inference about the original owner GET; this patch does not claim
an independently observed production re-verification or READY.

Operators who have private signed snapshots may call
`verify_students(..., creation_snapshots={card_id: sealed_envelope},
metadata_keys={key_id: decoded_32_byte_key})`. These are trusted operator inputs,
never student samples or fields supplied by the model. The existing CLI keeps
using the native verified projection. `creation_policy` accepts the corresponding
`sealed_metadata`, `metadata_keys` and owner-read `source` keyword arguments for
single-card checks. HMAC-SHA256 covers the canonical sorted compact UTF-8 JSON
`{algorithm,key_id,snapshot}`, prefixed by `assistant-card-creation-v1\x00`,
matching `ui_actions._seal`; comparison is constant-time. Keys are purpose-specific
metadata keys, with historical key IDs supported. Never print or persist key bytes.
Providing keys requires a snapshot for every observed card; missing envelopes,
unknown keys, wrong signatures, unprovenanced snapshots and binding mismatches
fail closed. Without keys an optional envelope still requires the native exact
structure, provenance, positive integer creation timestamp, projection/digest and
source/revision/job/site/channel binding; this is not cryptographic attestation.
Unsigned native cards (missing/legacy/invalid creation projection) still fail.
Fresh-only selection and the operator's native-clock cutoff remain unchanged.

Deployment: bridge changed: **no**; Press redeploy required: **no**;
RAG roll required: **no**; operator image rebuild: **yes**. The preserved
`prepare-runtime-remote.py` builds the operator image with
`COPY --chown=10001:10001 source/ /operator/src/`; that source includes
`tools/raven_linkage`. `tools/acceptance_v2/deploy/{adapters,runtime}.py` also
imports the linkage client. Refresh the reviewed operator checkout/native
operator relay using this core; no serving image or production configuration
was changed by this work package.

WP9 local verification (2026-10-23)

Using `/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python`:
- Targeted production/HMAC/mode regressions: 57 passed, 191 deselected.
- `-m pytest test/tools/raven_linkage -q`: 248 passed.
- `-m pytest -q` (one complete run): 6946 passed, 1 failed, 282 skipped,
  3 xfailed, 1 xpassed, 4 subtests passed. The non-timing failure is
  `test/boundaries/test_tracked_inputs.py::test_no_tracked_file_matches_an_ignore_pattern`:
  `docs/implementation/checkpoint-terminal-void.md` is tracked in base `a03ffac`
  while `.gitignore:262` ignores it. With explicit owner authorization, the note
  was moved intact to `tools/acceptance_v2/CHECKPOINT-TERMINAL-VOID.md`. The isolated
  hygiene test now passes. This failure was not classified as a flake; no
  full-suite rerun was performed, following the supplied land-fast policy.
- Ruff on both changed Python files: passed; `make lint-ratchet`: 105/105;
  `git diff --check`: passed.

WP9 content-reference verification (commissioning30, 2026-10-23)

Using the same Python 3.12 interpreter above:
- `-m pytest test/tools/raven_linkage/test_linkage.py -k 'commission30 or content_validates or sibling_content or expanded_references or duplicate_keys or content_compact' -q`:
  60 passed, 248 deselected.
- `-m pytest test/tools/raven_linkage -q`: 308 passed, including all 248
  existing regressions unchanged. No tests or legacy security assertions removed.
- `-m pytest test/boundaries/test_tracked_inputs.py test/tools/acceptance_v2/test_compact_hygiene.py -q`:
  37 passed. The explicit repository hygiene check
  `-m pytest test/boundaries/test_tracked_inputs.py::test_no_tracked_file_matches_an_ignore_pattern -q`
  also passed (1 test).
- `-m pytest -q` (one full run under the supplied land-fast policy): 7007
  passed, 282 skipped, 3 xfailed, 1 xpassed, 4 subtests passed; 0 failures.
  No timing flakes or isolated failure reruns. MariaDB and other environment
  dependent skips retain their existing prerequisites.
- `-m ruff check tools/raven_linkage/core.py test/tools/raven_linkage/test_linkage.py`:
  all checks passed.
- `make lint-ratchet PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'`:
  105 violations / 105 baseline; private-name imports and unmapped paths both 0.
- `git diff --check`: passed. Only core.py, its tests/fixture and this guide
  changed. The companion native publisher fix remains owned by the Bridge WP.
- Deployment for this verifier change: RAG roll required **no**; operator image
  rebuild **yes**; Press redeploy required **no**. No live commissioning rerun
  or production change was performed.
