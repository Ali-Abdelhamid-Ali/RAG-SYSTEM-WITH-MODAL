# Authentication and call ownership

This reuses `scr/shared/service_auth.py` byte-for-byte request canonicalization:
RFC 9421 HMAC-SHA256, tag `raven-s2s-v1`, version `1`, one signature. Covered
components **in this order**:

```
"@method" "@authority" "@target-uri" "content-digest" "x-raven-version" "x-raven-purpose" "x-raven-site" "x-chat-owner" "x-raven-channel"
```

Canonical lines are `"component": value`, separated by LF, **no final LF**.
The last line is `"@signature-params": (...)`; params are in existing signer
order `created`, `keyid`, `alg="hmac-sha256"`, `expires`, `nonce`,
`tag="raven-s2s-v1"`. Time is integer UTC seconds. Content-Digest is exactly
`sha-256=:BASE64(SHA256(exact body bytes)):`. Signature is base64 HMAC of the
UTF-8 canonical string. `Signature-Input` / `Signature` label is `pyhms` in the
existing library. See the complete strings/signatures in `vectors/hmac.json`.

Method is uppercase; target URI is the final prepared URI including HTTPS,
authority, raw escaped path and raw query in transmitted order. Do not sort,
decode, normalize or rebuild the query at verification. Preserve repeated query
keys in the canonical target (diagnostic golden vector); endpoint parsers still
refuse repeated/unknown keys. Routing claims use UTF-8 percent encoding with
`safe="-._~"`, uppercase escapes, no encoded aliases, empty string for absent.
Canonical helpers are reference code, not an alternate transport/verifier.

Audience is **the configured receiving authority and exact signed target URI**.
The existing profile has no independent audience header/parameter: do not invent
one or change the verifier. Origin TLS certificate, authority setting and route
purpose policy must agree; production Host overrides/insecure HTTP are refused.
Owner is the native-derived pseudonym in v2, never a browser owner claim or
bot ID. All events in a control batch have the same owner/channel, both equal
to signed headers; administrative library traffic has both headers empty.
The legacy UTF-8 header vector is diagnostic compatibility only, not permission
to send personal/native identities in v2.

Keep existing freshness defaults until WP3 explicitly versions the profile:
signature lifetime ≤300s, skew60s, replay TTL420s. Atomically reserve
SHA256(`key_id + NUL + purpose + NUL + site + NUL + nonce`) via dedicated replay
storage before work. Key/site/purpose lookup and freshness failure must not
consume the nonce. Replay outage/state loss denies; after loss quarantine at
least360s (accepted age/future skew) before reopening the same signing epoch,
or rotate/revoke the epoch/key. Durable AOF/noeviction alone is not proof that
state was never lost. Stage permits have an independent ≤1s window and no grace.

## Ownership matrix (deny everything not listed)

| Initiator → receiver | Route/port | Key purpose / holder | Operations |
|---|---|---|---|
| Native `ai_chat` → RAG API | POST `/v2/bridge/control` | `jobs`, separate site key in bridge + API verifier | submit/poll, one native-bound owner/channel |
| Native `ai_chat` → RAG API | POST `/v2/bridge/control` | `chat-metadata`, distinct control key in bridge + API | decisions, receipts, checkpoint/result/status poll |
| Native `assistant_files` → RAG API | POST `/v2/bridge/control` | `library-admin`, distinct key in bridge + API | catalog/tombstone/upload-complete, acks only |
| Native `assistant_files` → RAG API | PUT `/v2/bridge/files/{upload_id}/parts/{part_no}` | same library-admin principal | catalog-bound raw bytes only |
| RAG API → native worker **HTTP response only** | control/file response profile below | `result-write`, separate response-only site key in API + worker verifier | signed bounded typed response, never a new connection |
| Runner → private gateway | POST `/v1/chat/completions` | `gateway`, runner signer + gateway verifier | InferenceRequest + authoritative single-use generation permit |
| Runner/indexer → local BGE/rerank | WP6 private local port | separate scoped local retrieval credential, no native/Vault keys | BGE/rerank, interactive priority; WP6 owns HTTP adapter |
| Trusted assembler → WP4 text store | `AuthorizedTextStore.read` | read/decrypt capability + consumed text permit | exact allowed dependencies only |
| Mediated writer → Qdrant | private write port | exclusive Qdrant-write credential | generation/tombstone fence, drain/purge/readback |
| Runner → Qdrant | private search/scroll/neighbors | read-only credential + tuple filter | pseudonymous metadata only |
| Gateway → university Modal Server | approved HTTPS endpoint | runtime `MODAL_PROXY_TOKEN_FILE` only | minimized ≤256KiB prompt; pins/class/region; no callbacks |
| Native session → Frappe entry/view | WP2 session RPC/UI | session + CSRF for mutations; **no S2S key** | derive owner, live native gates, local Vault viewer |

Native-read/stream-relay/native-feedback/library/admin and legacy result-write
inbound methods have no A₀ route grant. Legacy purposes still in the old enum do
not authorize v2 operations. New `control`/`results` enum strings are deliberately
not needed: existing `chat-metadata`/`result-write` use different keys and tightly
scoped routes/directions. Do not share one secret across purposes or sites.
Modal gets no native, Qdrant or Vault credentials; deploy tokens never runtime.
No NEW RAG→Frappe or University DB connection, even for authorization.

## Poll response signature profile (v2 addition)

To reuse the existing request verifier without introducing a second HMAC format,
treat the response as a **virtual request**, never an actual outgoing request:
use the original request method, HTTPS authority/path/query, with **response raw
body** as its body and `result-write` purpose + original site/owner/channel.
Emit RFC 9421 `Signature`, `Signature-Input`, `Content-Digest` and signed routing
headers on the HTTP response. Sign with fresh response nonce; response-only
key is never installed as an API inbound principal. The canonical vector with
purpose `result-write` demonstrates this profile. WP2 verifies a synthetic
ServiceAuthRequest locally with that separate key/replay namespace and then
checks `poll_nonce` and `request_digest=SHA256(original raw request body)`.

Control body contains poll_nonce/request_digest; file response is
`{"contract":"assistant-v2","site":...,"poll_nonce":...,"request_digest":...,
"receipt":FilePartReceipt}` with poll_nonce equal to the original signature
nonce (raw file requests have no JSON poll body). It uses `FileResponse` schema.
Verify nonce/site/request digest before using part receipt. Response purpose,
headers and cryptographic context cannot be replaced by unsigned JSON claims.
This is a new response transport profile for WP2/WP3, not a claim that the legacy
bridge already implements it. Bind HTTP status through success/refusal schema:
200 must carry the success schema, non-2xx a Refusal; worker never advances
state based on an unauthenticated error. Retry without state mutation on failure.

## Limits requiring implementation changes elsewhere

Existing generic signing cap is 98,304 bytes; library cap≈50MiB and gateway
chat cap14MiB. WP3 must update exact v2 method/path/purpose allowances to 1MiB
control/file and 256KiB inference (including the response verifier), preserving
legacy security regression semantics for non-v2 routes. WP5 enforces256KiB
again; WP2's signer uses the updated standalone auth wheel. Schema maxima
alone cannot constrain raw serialized bytes, tokens, or gateway admission.

## Refusals

`Refusal` carries only code/request ID/retryability, no exception/detail/body.
400 invalid_contract/client_owner_forbidden/cursor_invalid; 401 auth_invalid/
replay; 403 not_authorized/purpose_denied/cloud_class_denied; 404/410
retired_route (404 preferred where existence is sensitive); 409
idempotency_conflict/stale_revision/dependency_mismatch/permit_used/tombstoned/
catalog_stale/part_conflict/upload_incomplete/response_mismatch; 410
permit_expired/deadline_exceeded; 413 size_limit; 422 profile_disabled/
deployment_mismatch/permit_not_yet_valid; 429 budget_exceeded; 503
unavailable/replay_unavailable. Public native viewer collapses ownership and
resource-existence failures into the same generic denial. Auth errors never
echo claims. Retryable only for transient unavailability/admission and explicit
fresh-checkpoint recovery; never retry a consumed permit or replayed nonce.
