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
