# University generation deployment

`manifest.toml` is the only deployment policy. `scr.gpu_modal.manifest`, query
settings, `prepare2`, and the Modal Server read it. The committed policy is
intentionally **not deployable**: the university must supply compute and routing
regions, workspace, exact authenticated Modal URL, approved cloud classes,
approval/deployment/policy versions, and approved image/template/policy digests.
The image reference must end in `@sha256:<image_digest>`. Do not commit tokens.

Offline plan (no Modal SDK import, sockets, downloads, or GPU allocation):

```sh
python -m scr.gpu_modal.prepare2 plan --json
```

An incomplete approval prints the plan and exits 2. Use
`ASSISTANT_MODAL_MANIFEST=/absolute/path/manifest.toml` for an approved deployment
copy. Then `python -m scr.gpu_modal.prepare2 run --yes` checks the active workspace
before preparing anything. It downloads only the pinned MedMo artifact, deploys
`university-assistant-generation-prod::Server`, and verifies that its resolved
URL equals the approved URL before writing gateway wiring. Generated files stay
under this directory with mode 0600. Deployment incurs a continuous warm-L4 cost;
the preparation cost estimate does not bound the serving bill.

The production pool is L4, min1/max4/buffer0, target/max concurrency 1. Concurrency
2 or 4 requires a manifest change and capacity measurements. The explicit
`ASSISTANT_MODAL_PROFILE=non-serving-test` profile allows min0 and **refuses
inference**. The old `RAG_QUERY_ALLOW_SCALE_TO_ZERO=true` production path is
refused. Legacy co-load diagnostics and unpinned requantization cannot deploy.

Build the generation image from the repository root using
`scr/gpu_modal/query_path_inference/Dockerfile`, record its digest, and set
`image_ref` to that artifact. Deployment mounts the approved manifest without
replacing image code. Before HTTP startup the complete checkpoint and tokenizer
are verified against the hash-pinned content manifest. The public publisher's
recorded hashes are pins, not evidence of a completed live verification.

Only `/v1/chat/completions`, `/health`, and `/readyz` exist on the generation
Server. BGE/reranker weights are neither mounted nor prepared on Modal.
`LOCAL_RETRIEVAL_URL` configures all three gateway retrieval routes to WP6's
private service (`http://retrieval:8080`, or an explicitly configured private IP).
Legacy individual BGE/RERANKER/HYBRID URL variables remain available for local
services. Public or Modal retrieval destinations are refused. Modal credentials
are stripped from requests to retrieval. Redirects and environment HTTP proxies
are disabled; every outbound URL also passes an exact allowlist at send time.

The gateway uses the WP1 `InferenceRequest` envelope, not a bare OpenAI request.
It verifies all dependency and prompt hashes, deployment identity, approved data
class, policy/model/tokenizer/image/template pins, and the generation permit.
Admission and readiness precede atomic permit consumption at dispatch. There is
no generation retry, fallback provider, streaming, or shared answer cache.
Only encrypted `EncryptedResult` envelopes leave the generation gateway.

**WP3 integration:** construct the gateway with
`create_app(..., permit_consumer=<durable adapter>, result_sealer=<Vault adapter>)`.
`consume(permit, *, binding, stage, dependency_hash, now_ms)` must check current
DB time and atomically enforce the stored permit's exact binding, hash, policy,
and single use across replicas/restarts. `seal(*, result_id, manifest, plaintext,
now_ms)` returns WP1 `EncryptedResult` with fresh AES-GCM nonce and canonical AAD.
Both synchronous and async adapters are accepted. No in-memory production
fallback exists: an absent adapter refuses generation. Keep Vault key material
inside the isolated adapter, with per-site and per-purpose key separation.
The schema snapshot in `gateway/assistant_v2.py` mirrors WP1's relevant types so
the gateway image can be packaged independently; update it with contract changes.

Runtime proxy authentication uses `MODAL_PROXY_TOKEN_FILE` (preferred read-only
mount, raw token or prepare2's `MODAL_PROXY_TOKEN=...` file) or
`MODAL_PROXY_TOKEN`. A configured missing/invalid file never falls back to env.
Runtime never reads CI `MODAL_TOKEN_ID`/`MODAL_TOKEN_SECRET`; only the deployment
CLI/SDK uses account credentials. Production gateway service auth must use its
dedicated signed inference key and durable replay store (WP3/WP6 wiring).

Requests are capped at 256 KiB including the authorization envelope. Generation
runs offline with temporary processor/cache directories, disabled radix reuse,
no request logging, discarded child stdout/stderr, and no memory snapshots.
Prompts, chunks, generated text, trace context, and credentials are absent from
logs/metrics. Neither retrieval nor generation writes student content to a model
Volume. Gateway ciphertext/result retention belongs to WP3/WP6's 30-day policy.

Local tests verify configuration, refusal, digest, admission, replay, sealing and
canary behavior. They do not establish GPU memory, throughput, region
availability, actual image/checkpoint compatibility, or live account readiness.
The live authenticated request and metadata-only deployment receipt require the
account/region report and the WP3 adapters; no live call was attempted offline.

WP1 currently pins the inference `Deployment` concurrency fields to literal 1.
The Server manifest supports 2/4, but generation correctly refuses a mismatched
wire deployment until WP1 extends those literals and the snapshot is refreshed.

Private registry image pulls (including GHCR) require a Modal Secret in the
approved university workspace and deployment environment. Activate that
workspace/environment using the Modal CLI, then create the Secret locally:

```sh
modal secret create <name> REGISTRY_USERNAME=… REGISTRY_PASSWORD=…
```

Substitute a registry username and read-only pull token/password locally; never
commit these values or put them in the manifest. Set only
`image_pull_secret = "<name>"` in the approved manifest copy. For GHCR use
`image_ref = "ghcr.io/bdcbiz/rag-assistant-generation:<tag>@sha256:<digest>"`
and the matching `image_digest`. Deployment passes
`secret=modal.Secret.from_name(name)` to `Image.from_registry`; the Secret is
used to pull the image, rather than added to the serving container environment.
Both `prepare2 plan --json` and `prepare2 run --yes` refuse a missing Secret name
outside the public registry allowlist (`docker.io`, `public.ecr.aws`, `nvcr.io`)
and print the name only. Docker references without a registry default to
`docker.io`. Public registry images may also specify a Secret when credentials
are needed. Digest pinning remains mandatory for every image.
