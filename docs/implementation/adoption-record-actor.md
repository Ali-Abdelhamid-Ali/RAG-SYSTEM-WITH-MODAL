Historical adoption actor recovery
================================

C40 reached the operator-corrected c36 disarm but refused its historical
Administrator-sealed adoption. Historical records remain immutable. The native
transfer verifier now checks the adoption HMAC first (`adoption_signature_invalid`
on failure), then accepts the operator or an explicitly owner-approved actor
(`adoption_actor_unknown` otherwise). Roles or the Administrator name alone do
not authorize a transfer. Fresh adoptions are still sealed as the current operator.

For a historical administrator record, the fresh acceptance run configuration
must contain `adoption_administrator_approval = {"action": action, "signature": ...}`.
The action must contain exactly:

- `run_id`: fresh acceptance run ID
- `old_run_id`: original creator run ID from the historical adoption
- `adopted_run_id`: historical adoption's `new_run_id`
- `site`: native site
- `administrator`: historical adoption's sealed operator pseudonym
- `owner_approval_sha256`: fresh run's approval digest
- `adoption_record_sha256`: SHA256 of `cleanup_bytes(historical_snapshot)`

The signature is base64 Ed25519 over `b'assistant-adoption-actor-v1\0' +
cleanup_bytes(action)`, verified with the existing owner public key in
`assistant_acceptance_adoption_public_key_file`. This approval permits inventory
verification only; the separate fresh owner-signed inventory approval remains
mandatory for the actual transfer. Existing expiry, scope, disarm, File ownership,
baseline, original-file and chain-link checks remain enforced.

The C40 fixture preserves observed run IDs, actor pseudonyms and disarm metadata,
with site redacted. The evidence did not export the complete adoption snapshot;
tests use a portable synthetic record and ephemeral seals, never live keys or
signatures. No live recovery or commissioning was performed by this code change.
