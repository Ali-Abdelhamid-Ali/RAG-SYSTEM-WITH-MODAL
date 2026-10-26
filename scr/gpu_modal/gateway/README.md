# Strict A0 runtime contract

Signed production mode uses per-purpose RFC 9421 authentication and durable
replay protection. `GATEWAY_API_KEY` / `GATEWAY_API_KEYS` are development bearer
credentials; neither is required or accepted as a substitute for signed requests.
Missing/invalid signed keyrings or replay continuity still refuse startup/dispatch.

Use the existing production compose service with these values:

```dotenv
GATEWAY_GENERATION_MODE=strict
GATEWAY_SERVICE_AUTH_MODE=signed
GATEWAY_ENVIRONMENT=production
GATEWAY_SERVICE_AUTH_SITE=<approved-native-site>
RAVEN_SERVICE_AUTH_MODE=signed
RAVEN_SERVICE_AUTH_ENVIRONMENT=production
RAVEN_SERVICE_AUTH_AUTHORITY=gateway:8443
RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP=false
RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL=redis://auth-replay:6379/0
RAVEN_SERVICE_AUTH_KEYRING_FILE=/run/secrets/inbound.keyring
MODAL_PROXY_TOKEN_FILE=/run/secrets/modal-proxy-token
ASSISTANT_RESULT_SEALING_KEY_FILE=/run/secrets/sealing.keyring
RETRIEVAL_TOKEN_FILE=/run/secrets/retrieval-token.key
ASSISTANT_RETRIEVAL_MANIFEST_FILE=/run/config/retrieval.json
SSL_CERT_FILE=/run/secrets/internal-ca.crt
BGE_SERVER_URL=https://retrieval:8443
HYBRID_BGE_SERVER_URL=https://retrieval:8443
RERANKER_SERVER_URL=https://retrieval:8443
GATEWAY_REPLICAS=1
GATEWAY_READYZ_PROBE_UPSTREAMS=false
GATEWAY_FALLBACK_POLICY=graceful_error
```

Generation is deterministic by default: `GATEWAY_GENERATION_TEMPERATURE=0.0`,
`GATEWAY_GENERATION_TOP_P=1.0`, and `GATEWAY_GENERATION_TOP_K=-1` are forwarded
on every MedMo request. Sealed generation provenance records the upstream
finish reason and token usage when supplied, answer character/byte lengths and
SHA-256, plus those sent decoding values; it never records answer text.

Feed prepare2's external endpoint env file into compose interpolation with
`--env-file <production-env> --env-file <prepare2-endpoints-env>`.
Its `MEDMO_SERVER_URL` must equal the approved manifest's `modal_url` byte for
byte, including the SDK-resolved regional `.modal.direct` origin. Keep local
retrieval URLs above; endpoint files do not select a retrieval fallback.
The endpoint file is compose input, not a gateway `_FILE` setting.

Read-only mounts (runtime secret files 0600, readable by UID/GID 10001):

| Host source | Container target |
|---|---|
| `$RAG_SECRETS_DIR/runtime/gateway/modal-proxy-token` | `/run/secrets/modal-proxy-token` |
| `$RAG_SECRETS_DIR/runtime/gateway/inbound.keyring` | `/run/secrets/inbound.keyring` |
| `$RAG_SECRETS_DIR/runtime/gateway/sealing.keyring` | `/run/secrets/sealing.keyring` |
| `$RAG_SECRETS_DIR/runtime/dispatcher/retrieval-token.key` | `/run/secrets/retrieval-token.key` |
| `$RAG_RETRIEVAL_CLIENT_MANIFEST_FILE` | `/run/config/retrieval.json` |
| approved deployment manifest | `/app/infrastructure/modal/manifest.toml` |
| `$RAG_SECRETS_DIR/files/internal-ca.crt` | `/run/secrets/internal-ca.crt` |

Keep compose's existing gateway TLS cert/key, SQL runtime config and runtime-guard
mounts. The manifest contains approvals, not secrets, and must be readable by
UID 10001. Alternatively mount it at an explicit `ASSISTANT_MODAL_MANIFEST` path.
The production compose file bakes the default manifest into the image; ops must
provide the reviewed read-only manifest override when using runtime pins.
No deployer Modal tokens belong in this service.

Runner `ASSISTANT_PIN_MANIFEST_FILE=/run/config/pins.json` and native
`assistant_manifest_pins` retain the grounded base template pair:
`assistant-a0-v1` / `b4d7a028a915adf80a85e13d14142b7a6f5db28b5e086cc605765678c3c50103`.
A negotiated, live-authorized `general-v1` decision selects only the fixed
`assistant-a0-general-v1` / `31207db5c0f640fee374d9b57b0108386b481a181fe5d29cfeec3b403ec717a4`
pair in the prompt manifest before hashing and permit issuance. Other pins stay
identical. Gateway and Vault independently check this exact variant; do not
replace the deployment template digest with the general digest. General still
requires the native flag, question-only dependencies and fresh delivery/view gates.

`GET /readyz?probe=upstream` must return 200, `verified=true`,
`generation=enabled`, the matching deployment and ready pools under a working
upstream. Plain readiness does not wake Modal. Dispatch still requires a fresh,
single-use generation permit and result sealing keys.

Execution evidence joins the request ID carried in the signed body and the
observed execution ID. Modal's rewritten `X-Request-ID` is retained separately
as `modal_http_request_id`; it cannot authorize or replace either join key.
Rebuild gateway and app/dispatcher images and redeploy the exported Bridge via
Press. This change does not prove live acceptance or completion of Press hooks.

## Opt-in purpose-isolated wake

`GATEWAY_WAKE_ENABLED=false` is the default. When enabled, POST `/v1/wake`
accepts exactly `{}` with the closed `assistant-wake-v1` HMAC headers; it never
accepts bearer or generation credentials. Set `GATEWAY_WAKE_KEYRING_FILE` to
a private regular JSON keyring (`active_key_id`, base64 `keys`, 32 bytes/key).
Use independently generated wake keys, provisioned only to the bridge, runner,
and gateway; do not reuse any other purpose key. `GATEWAY_SERVICE_AUTH_SITE`
is the approved native site. Signed production startup must have verified
its durable replay Redis; loss of that store refuses wake. Nonces last 120s;
timestamps tolerate 60s skew. Redis atomically bounds all replicas to 60 new
intents/site/minute and one upstream probe per five seconds. A repeated nonce
is idempotent. No upstream URL or student identifier is accepted in the body.

The gateway performs one GET against its validated MedMo readiness URL with
Modal proxy authentication, timeout 5s/connect 2s. It honors closed-hours and
paid evaluation allocation gates. HTTP 200 means ready, 503 means warming;
other upstream responses/transport failures refuse capacity. The route returns
200/202/429 status-only metadata with no-store. Wake never obtains or consumes
a generation permit. In wake mode public `/readyz` is shallow and explicit
`?probe=upstream` is refused, closing an unauthenticated paid-probe bypass.

The runner uses `ASSISTANT_WAKE_KEYRING_FILE` and separately opts in through
`ASSISTANT_COLD_DISPATCH_ENABLED=true`. A signed native
`JobEnvelope.cold_start_budget_ms` (default 0, maximum 600000) is the approval
manifest for extra waiting. The original job binding, deadline and cold wait
ceiling survive recovery. SQL fencing remains authoritative; expired waits or
unavailable capacity produce a closed refusal. Readiness is checked before
native generation authorization. Generation POST 503/timeouts remain ambiguous
and are never retried as cold starts. No provider/general-answer fallback exists.

Metrics: `gateway_wake_total`, `gateway_wake_readiness_seconds`,
`runner_cold_dispatch_total`, `runner_cold_readiness_seconds`; existing #33/#38
readiness/lock/HTTP stage timings remain separate. Labels contain only closed
outcomes, with no student IDs, prompts or answers.
See [bridge configuration](../../../bridge/README.md) and
[schedule policy](../schedule/README.md). This feature neither changes the
600s scaledown nor enables memory snapshots; #33 owns clean snapshot approval.

The exchange projects durable `cold_status`/`cold_phase` into signed, monotonic
JobStatus events for explicitly negotiated cold-budget jobs. Replayed polls
retain the same event identity; another cold transition or recovered claim
advances it. Status metadata cannot claim ready or override a terminal state.
