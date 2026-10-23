# Raven reference card content projection contract

`bridge/raven_chat_bridge/ui_actions.py::publish` writes the deterministic card
for a job/source revision. Every insert and status update supplies `text` and
`content` together, with the same compact Unicode JSON reference string and its
creation metadata. Raven's `content` is the plain-text search/notification form;
these references contain no HTML, so that form is identical to `text`. Direct
database updates bypass Raven's ORM derivation of `content` and must supply it.

The supported card statuses are `received`, `searching`, `warming`, `generating`,
`deferred`, `ready`, and `refused`. Backend acceptance/claim (including the queued
phase) maps to `received`; successful delivery leaves the card `ready`.
Transient unavailability maps to `deferred`, and terminal failure to `refused`.
No additional card status or Raven event is introduced for queued/delivered.

Grounded ready cards retain the four-key `assistant_answer_reference` shape:
`type`, `answer_id`, `job_id`, `status`. Other statuses and general ready cards
use `assistant_question_reference`; general cards also retain their warning.
Both fields contain references only: answer plaintext stays in the authorized
Vault viewer. The existing signed creation metadata remains bound to the exact
reference text, now also written verbatim to `content`.

Updates use one `frappe.db.set_value` mapping under the existing source/ledger
locks, within the caller's card/ledger/Vault transaction. Inserts supply both
fields on the existing native document insertion. Duplicate publication and
delivery retries retain their existing no-op semantics, deterministic message
ID, immutable creation evidence, and after-commit status notifications. Hooks,
queue routing, and native permissions are unchanged.

This fix applies to new card projections. It does not scan, backfill, or rewrite
unrelated or historical cards, including terminal cards skipped by the existing
idempotency guard. Deploy the app through Press before recommissioning with a
fresh question; production commissioning was not rerun by this work package.

`bridge/tests/test_card_content_projection.py` covers every status on insert,
grounded/general transitions through delivery, same-write updates, retry and
reordering safety, legacy preservation, plaintext exclusion, signed metadata,
and transaction rollback.
