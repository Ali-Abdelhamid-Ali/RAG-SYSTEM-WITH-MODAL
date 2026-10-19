# Storage specification (not migrations)

WP3 implements [DDL.sql](DDL.sql) in RAG MariaDB; WP2 implements the five native
DocTypes below. No connection from RAG to University MariaDB is permitted.
The WP request's five names take precedence over the later gap-map alternatives
`Assistant Work Item` / `Assistant Control State`. No sixth DocType is needed.

RAG tables retain existing job lease/fence semantics. Add composite job-binding
FKs/checks in migrations against the actual job schema, using site + job + source
revision + owner + channel; do not trust a bare job ID. Checkpoint retries that
need a new permit get a new checkpoint ID; a consumed or expired permit is never
extended. Stage transitions and manifest hashes are immutable. Scope permits
bind the fresh allowed tuple set; text permits bind the exact candidate/neighbor
set; generation/delivery/view bind the full prompt manifest. `policy_version`
is metadata and never replaces current native locking reads.

Events use a durable unique `(site, purpose, idempotency_key)` record in the
existing job/inbox ledger, with event ID, canonical payload digest, and saved
ack. Equal key/digest returns that ack; different digest returns conflict and
changes nothing. Add the ledger columns/unique constraint in WP3's existing
storage rather than introducing an unreviewed fifth new table. Upload staging
must persist `(site, upload_id, part_no, catalog_version, generation, digest,
size)` and a unique part binding in existing library storage. Cursor sequences
are shared across checkpoint/result/status events within a site/owner/channel
stream; their unique allocation belongs to WP3's existing job/event storage.

## Native DocTypes (WP2)

All fields below are mandatory unless marked `?`. IDs are bounded Data(128),
site Data(255), digests Data(64); integer revisions are positive, times UTC with
millisecond precision. Standard Frappe fields (`name`, `creation`, `modified`,
`owner`, `docstatus`) remain native and are not external owner claims. Only
trusted worker code writes these DocTypes; no guest, DocShare, generic REST,
search/export or list permissions expose Vault or policy rows. Native user IDs
stay on Host1/2; pseudonyms, never names/emails/student numbers, cross S2S.

| DocType | Field list | Keys and behavior |
|---|---|---|
| Assistant Outbox | `site`, `event_id`, `purpose`, `event_type`, `idempotency_key`, `owner_pseudonym?`, `native_owner?`, `channel_id?`, `source_id?`, `source_revision?`, `job_id?`, `payload_digest`, `payload_json`, `state`, `attempt_count`, `next_attempt_at`, `lease_owner?`, `lease_until?`, `fence`, `last_code?` | Unique site/event and site/purpose/idempotency; index state/next_attempt. Hook row JSON ≤2KiB IDs/revisions/digests only, including envelope overhead. No question/file/network/RQ call in hook. Pump reads source under a fresh gate and builds the larger submit outside that transaction. |
| Assistant Inbox/Receipt | `site`, `record_kind`, `stream_owner?`, `stream_channel?`, `event_id`, `job_id?`, `source_revision?`, `payload_digest?`, `checkpoint_id?`, `stage?`, `dependency_hash?`, `permit_id?`, `permit_consumed_at?`, `result_id?`, `vault_id?`, `card_id?`, `outcome?`, `refusal_code?`, `committed_at?`, `cursor?`, `poll_nonce?`, `leadership_owner?`, `leadership_until?`, `fence` | `record_kind=event/receipt/control-state/permit`. Unique site/record_kind/event; deterministic state-row event ID per stream. Unique site/result for receipts, site/permit for local permit use. Cursor/leadership live in a control-state row, not hook payload. WP2 chooses a legal Frappe internal slug for the display name containing `/`. |
| Assistant Policy Lock | `site`, `scope_kind`, `scope_id`, `policy_version`, `mutation_revision`, `changed_at` | Unique site/scope_kind/scope_id; stable rows provisioned before serving. Shared current reads at gates, exclusive mutation locks in site/course/principal/resource order. Missing lock/mutation coverage denies the resource. No epoch-only grant. |
| Assistant Answer Vault | `site`, `vault_id`, `native_owner`, `owner_pseudonym`, `channel_id`, `source_id`, `source_revision`, `job_id`, `result_id`, `card_id`, `dependency_hash`, `manifest_json`, `algorithm`, `key_id`, `nonce_b64`, `ciphertext_b64`, `ciphertext_digest`, `aad_digest`, `created_at`, `expires_at`, `state`, `delivery_receipt_id` | Unique site/result and site/job/revision and site/key/nonce. Ciphertext Long Text only; key material is external. Manifest metadata includes full dependencies, never text. Explicit session viewer only, current owner/dependency/expiry gates on every read. |
| Assistant Tombstone | `site`, `tombstone_id`, `scope_kind`, `scope_id`, `resource_version?`, `catalog_version`, `generation`, `reason`, `occurred_at`, `state`, `drained_at?`, `purged_at?`, `journal_sequence`, `journal_digest` | Unique site/scope_kind/scope_id/generation; monotonic deletion fence. Index state/occurred_at. Journal outside rollback; deleting remains until old producers drain and purge readback succeeds. |

## Transactions and crash recovery

1. Native message + tiny outbox row commit together. Hook failure isolation uses
   a savepoint only for local recoverable errors; DB-wide failure may roll back.
2. Pump snapshots work and releases DB connections before HTTP. Fresh current
   native reads/locks after each exchange; never keep a DB transaction over TLS.
3. Vault ciphertext + deterministic Raven ID/status card + inbox/receipt commit
   atomically under source revision and native policy locks. Cursor advancement
   records durable handling only. Result receipt leaves via the next exchange.
4. Lost response/receipt repeats the same event IDs/key and returns the same
   logical ack/card. Consumed permits still fail on retry; redo the native gate.
   A failed generation/timeout may have used GPU; there is no exactly-once GPU
   claim. Reconcile request/attempt IDs before another funded generation.
5. Result ciphertext and dependencies expire ≤30 days from generation; no copy
   resets TTL. Library derivatives obey the same 30-day default. Do not delete
   original Raven messages by this rule. Tombstones outlive every restorable
   backup/job; apply journal before enabling any restored reader/writer.

Nonce and signature keys are distinct from Vault keys. Each site Vault sealing
key is accessible only to the trusted result sealer on Host3 (WP3/WP5) and native
viewer on Host1 (WP2), never parser, Qdrant, Modal, logs or untrusted tools.
AES-GCM uses a fresh 96-bit nonce per key (durable nonce uniqueness); ciphertext
includes its 128-bit tag. AAD is the exact canonical object in `result_aad`.
SHA256 of decoded ciphertext detects corruption; authenticated decryption and
binding/AAD validation are still required. No plaintext digest of the answer
is sent or stored. Model output may be transient inside the sealer; SQL and
Raven never persist it unencrypted. Expiry cannot exceed the earliest retained
input/dependency expiry; WP3 enforces that from its authoritative metadata.
