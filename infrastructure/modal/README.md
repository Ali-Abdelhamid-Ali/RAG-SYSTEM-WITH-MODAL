# University generation deployment

**Serving policy:** إيقاف GPU تمامًا خارج نوافذ الخدمة، ودفء `min1` داخل النافذة المعلنة فقط.
راجع [ADR نوافذ خدمة GPU](../../docs/ADR-GPU-SERVING-WINDOWS.ar.md) قبل تغيير إعدادات التوسعة أو اللقطات.

`manifest.toml` is the only generation deployment policy. `scr.gpu_modal.manifest`, query
settings, `prepare2`, and the Modal Server read it. The committed policy is
intentionally **not deployable**: the university must supply compute and routing
regions, workspace, exact authenticated Modal URL, approved cloud classes,
approval/deployment/policy versions, and reviewed build/template/policy digests.
Registry mode requires `image_ref` ending in `@sha256:<image_digest>`. Do not commit tokens.

The default `image_source = "modal_build"` builds generation directly on Modal
from `scr/gpu_modal/query_path_inference/Dockerfile`. No registry push, GHCR
pull credential or owner GitHub Action is required. Fill the approvals, then:

```sh
python -m scr.gpu_modal.prepare2 pin-image
git add infrastructure/modal/manifest.toml
git commit -m "chore(modal): pin reviewed generation build inputs"
python -m scr.gpu_modal.prepare2 plan --json
# With only modal_url unresolved, plan intentionally exits 2.
python -m scr.gpu_modal.prepare2 run --bootstrap --yes
git add infrastructure/modal/manifest.toml
git commit -m "chore(modal): pin SDK-resolved generation URL"
python -m scr.gpu_modal.prepare2 plan --json
python -m scr.gpu_modal.prepare2 run --yes
```

`ASSISTANT_MODAL_MANIFEST=/absolute/path/manifest.toml` selects an approved copy.
`pin-image` is offline, prints a unified diff, and changes only three input pins:

- `dockerfile_sha256`: SHA256 of the reviewed Dockerfile bytes, including its
  digest-pinned SGLang base image.
- `requirements_sha256`: SHA256 of `requirements-generation.txt` bytes.
- `build_context_sha256`: SHA256 of canonical JSON (`sort_keys=True`, separators
  `(',', ':')`) for a list sorted by repository-relative POSIX path. Each record
  contains `path`, integer permission `mode` (`stat.S_IMODE`) and file `sha256`.

The allowlist in `query_path_inference/image_build.py` must equal the explicit
Dockerfile COPY sources. It includes only regular serving files, the current
policy loader and three shared helpers. Symlinks and any extra staged paths are
refused. `prepare2 plan` and `run` stage only those files into a fresh temporary
context, verify the digest against the pin, and clean up on success or failure.
The separately staged Dockerfile is a build control, outside the context.
Deployment rechecks the staged bytes and modes immediately before calling
`modal.Image.from_dockerfile(recipe, context_dir=context, ignore=[])`.
SDK 1.6.2 supports these arguments; explicit `ignore=[]` disables automatic
checkout `.dockerignore` discovery. No repository-root context is uploaded.
A new serving file requires an allowlist and Dockerfile review, then re-pinning.
`image_ref`, `image_digest`, and `image_pull_secret` must all be empty in this mode.

Only the non-secret policy file is mounted at `/app/infrastructure/modal/manifest.toml`;
serving code is baked in and `include_source=False` prevents source automount.
The image keeps UID 10001, offline model loading, the existing weights Volume,
L4 min1/max4/buffer0 and target/max concurrency1. Weights are verified against
the pinned model-content/tokenizer manifests. Production preparation reuses the
existing verified Volume; do not force-download the adopted university weights.

After deployment, SDK `Server.info(refresh=True).image_info.image_id` and the
Server object ID are printed and stored beside the external endpoint file in
`.modal-endpoints.runtime.image.json` (mode 0600). No runtime image ID is written
to manifest.toml. `plan` reports matching stored evidence without contacting
Modal, or null if none matches. Use `--endpoints-file` on both plan/run to select
another external location. Endpoint and token files remain outside the repo,
by default `${XDG_STATE_HOME:-$HOME/.local/state}/makka-ai/modal`; run also accepts
`--proxy-token-file`. Mount these files explicitly into the gateway.

A Modal image object ID is not a reproducible OCI digest. For native builds the
existing signed inference `image_digest` wire field is `runtime_image_digest`:
SHA256 of `b'university-modal-build-v1\0'` followed by compact JSON of
`[dockerfile_sha256, requirements_sha256, build_context_sha256]`. Registry mode
continues to use its OCI digest. The plan reports this identity. Propagate it to
runner/Bridge/Vault pins, and collect the independent SDK image ID as runtime
evidence. Do not fill the native manifest's empty registry `image_digest` with it.

The [`generation` release role](../../tools/release/README.md) in
`tools/release/build_images.py` remains an **optional local verification build**
and OCI export, useful for registry mode. Native builds do not require Docker,
an OCI archive, a registry digest, registry credentials or a registry upload.
Both image paths preserve the reviewed SGLang base digest and exact requirements.
SDK runtime dependencies are added by Modal; the three pins identify reviewed
build inputs, while the recorded Modal image ID identifies the realized image.

Deployment incurs continuous warm-L4 billing; preparation estimates do not bound
the serving bill. `non-serving-test` permits min0 and refuses inference; production min0 requires the explicit cold-start policy below.
Legacy production scale-to-zero/co-load diagnostic/requantization paths remain
refused. Never enable canary generation before matching pins, readiness,
synthetic and signed gateway checks; offline tests do not establish live GPU,
account, region or model compatibility.

For the **first deployment**, leave only `modal_url` empty after supplying all
other approvals and pins. Keep Bridge `assistant_generation_enabled=false` and
gateway generation non-strict/disabled throughout bootstrap. Use the operator
sequence above with approved university credentials and the selected environment.

`--bootstrap` requires `--yes` and refuses an already pinned URL. It validates
every other approval, checks the active workspace, reuses/verifies the pinned
volume (do not use `--force` for the adopted university weights), then deploys
the same image with a listener that returns an empty 503 on every route and
loads no weights. It reads the actual URL using
`modal.Server.from_name(app_name, server_class).get_url()`; it never constructs
a hostname. Only a base HTTPS hostname in `<workspace>--<label>.modal.run` is
accepted: credentials, ports, paths, queries, fragments and lookalike suffixes
are refused. The tool prints a unified diff and atomically pins this SDK value
in the selected `ASSISTANT_MODAL_MANIFEST` (the repository manifest by default),
preserving other fields and comments. It refuses concurrent operator edits.
The non-secret policy stays mode 0644 so the UID 10001 container can read the
Modal mount; endpoint and credential runtime files remain mode 0600.

The command then redeploys with strict readiness and the newly pinned manifest,
rechecks SDK metadata, and writes runtime wiring only if the URL still matches.
If this second deploy fails, the pin is retained; inspect it and retry with a
normal `run --yes`. If the first deploy or metadata validation fails, no URL is
pinned. Existing runtime files are left unchanged on endpoint failure. Normal
`plan` stays offline and refuses incomplete pins; normal `run` also checks the
resolved SDK URL after deployment. Gateway, runner and generation readiness
always require a pinned URL. Review and commit the printed manifest diff, mount
matching pins in gateway/runner/Bridge, and complete authenticated readiness,
synthetic and signed gateway checks before enabling canary generation. A
successful bootstrap is not live acceptance evidence.

Only `/v1/chat/completions`, `/health`, and `/readyz` exist on the generation
Server. It mounts and prepares MedMo weights only.

BGE embeddings وhybrid retrieval محليان افتراضيًا. يجوز تشغيل BGE reranker في Server مستقلة تديرها الجامعة على bdcenter-ai بعد اعتماد فئة query وجميع candidate passages، وcompute/routing regions والاحتفاظ وmodel/tokenizer/image digests. `prepare2` الخاص بـMedMo لا ينشر reranker. يختار runner المسار الموقع عبر `RETRIEVAL_RERANK_BACKEND=gateway` وتختار gateway `GATEWAY_RERANK_BACKEND=modal`، مع retrieval manifest مشتركة مثبتة SHA256 وcredential مستقلة وegress allowlist للوجهة المعتمدة. native scope وtext-rerank gates إلزامية؛ لا browser credentials أو callbacks أو fallback تلقائي. انتقال embeddings يحتاج قرارًا مستقلًا، وcloud hybrid يبقى مغلقًا حتى عقد مثبت. تُرفض approvals/classes/origins/pins المجهولة، وتُقاس latency وجودة النتائج والكلفة والاحتفاظ قبل التعميم.

`LOCAL_RETRIEVAL_URL` remains the private local default. Local destinations never
receive Modal credentials. Redirects and environment proxies stay disabled;
every destination passes the gateway's exact egress allowlist.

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
no request logging and discarded child stdout/stderr. Memory snapshots default
off; the [opt-in clean initialization experiment](../../scr/gpu_modal/query_path_inference/README.md#opt-in-gpu-memory-snapshots-wp-gpu-snapshot-code-only)
does not capture student traffic or gateway credentials.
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

For the alternative **registry mode**, set `image_source = "registry"`, clear
`dockerfile_sha256`, `requirements_sha256`, and `build_context_sha256`, then
provide matching `image_ref`/`image_digest`. Private image pulls (including GHCR) require a Modal Secret in the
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

## Independent reranker commissioning (ADR V2-05)

`retrieval-manifest.toml` controls the separate
`university-assistant-reranker-prod::Server`. Defaults: L4, min1/max2/buffer0,
target/max concurrency1, 60s request timeout, 256KiB body limit, max20 documents,
256 tokens/pair and micro-batches of 8. `min_containers`/`max_containers` may be
1..2 with min<=max; buffer0 and concurrency1 are mandatory. Scale-to-zero is
refused. T4 is an explicitly selectable cheaper commissioning candidate; select
it only after measuring the same corpus/quality/latency/cost. Numerical behavior
matches the local fp32/sigmoid/head-tail policy; no fp16 or quantization change.
The weights-only Volume is independent of MedMo. Runtime never writes request
content to it; caches use ephemeral temporary directories, snapshots and source
overlays are disabled, and child stdout/stderr/access logs are discarded.

Build the image on an approved connected builder, from the repository root:

```sh
docker build --build-arg GPU_RUNTIME_IMAGE=APPROVED_CUDA_BASE@sha256:REVIEWED_DIGEST -f scr/gpu_modal/retrieval_server/Dockerfile -t UNIVERSITY_RERANKER_IMAGE .
```

The required base contains Python3.12, CUDA torch2.14.1 and Modal1.6.2; the build
asserts these and hash-installs the existing retrieval lock without CPU torch.
Release engineering must supply/scan that base and record the final image digest;
no compatible GPU image or GPU benchmark is established by this offline change.
The image includes the reviewed MODEL_PINS.json, not arbitrary model code.
Preparation downloads only its pinned reranker revision/files, rejects additional
files/pickle/symlinks/digest changes, then publishes verified safetensors weights.
Concurrent preparation commands are unsupported; a corrupt existing Volume
refuses rather than overwriting artifacts. Only weight preparation uses a Modal
Function; student requests always use the authenticated Server.

Create an approved deployment TOML and set:

```sh
export ASSISTANT_MODAL_RETRIEVAL_MANIFEST=/approved/retrieval-manifest.toml
export ASSISTANT_MODAL_MANIFEST=/approved/generation-manifest.toml
export ASSISTANT_RETRIEVAL_MANIFEST_FILE=/approved/shared-retrieval.json
export ASSISTANT_RETRIEVAL_MANIFEST_SHA256=REVIEWED_SHARED_MANIFEST_SHA256
python -m scr.gpu_modal.prepare_retrieval plan --json
python -m scr.gpu_modal.prepare_retrieval run --yes
```

The last line is the deploy command; it incurs continuous warm GPU billing.
`plan` imports no Modal SDK, performs no network/GPU work and returns 2 until
approvals are complete. `run` rechecks the active workspace before preparation,
deploys the pinned image and refuses a resolved URL differing from the approved
origin. The raw deployment entry (normally called by `run`) is
`python -m modal deploy -m scr.gpu_modal.retrieval_server.modal_server::app`.
MedMo `prepare2.py` is unchanged and never prepares this Server.

Fill TOML `workspace` (approved production account bdcenter-ai), compute/routing
regions, `modal_url`, `data_class`, `approval_version`, `policy_digest`,
`deployment_id`, `image_digest`, `image_ref`. Cloud approvals must match the
production generation policy. Private retrieval images also require
`image_pull_secret`, a Modal Secret name; the same public registry allowlist and
pull-only credential handling described above apply to this independent image.
The Secret is never injected into the inference runtime environment.
The SHA256-pinned shared JSON must also match its
`cloud` fields and reranker model/tokenizer pins. Preserve embedding/local-origin
and gateway fields as specified in [retrieval README](../retrieval/README.md#explicit-university-modal-retrieval-option).
The plan reports the exact model digest (canonical file-digest map) and tokenizer
digest; do not substitute the model file hash for that wire digest.

Provision a **separate** Modal proxy token as a raw read-only
`GATEWAY_RETRIEVAL_PROXY_TOKEN_FILE` on the gateway; never use the generation
credential or browser credentials. `unauthenticated=False` delegates transport
authentication to Modal's Server proxy. The internal HTTP socket is not a
standalone public service. Caller/gateway share the reviewed JSON and SHA256;
configure purpose=gateway signing/replay, TLS CA, and exact egress allowlist.
Enable `RETRIEVAL_RERANK_BACKEND=gateway`, `GATEWAY_RERANK_BACKEND=modal` only
after acceptance. Keep embedding backends local. Rollback sets both reranker
backends explicitly to local; there is no automatic fallback.

Use the same questions/corpus and 10×256/cap/neighbors for local and cloud trials:
record warm/cold separately, p95/p99, queue/network time, recall/nDCG, citation
quality, cost and retention evidence under indexing load. Goals rerank<=1s and
query<=150ms are targets, not measured results. Verify authorization before every
candidate release and after any dispatch delay/retry; reranker transport is not
a native permission grant. Cloud rerank 503s return to the trusted caller without
automatic gateway retry; redispatch requires a fresh native text-rerank checkpoint.
Re-run the system acceptance chain after switching.
Offline tests establish contracts/refusals only; live authenticated canaries,
workspace/region/retention checks and load/quality acceptance remain required.

Modal endpoint origins accept both `https://<workspace>--<label>.modal.run` and
`https://<workspace>--<label>.<routing_region>.modal.direct`. Both bind the approved
workspace; direct Server origins also bind the manifest routing region and, when
known, `<app_name>-<lowercased Server name>` (SDK 1.6.2 production example:
`bdcenter-ai--university-assistant-generation-prod-server.us-east.modal.direct`).
Retrieval cloud approvals without a Server name bind workspace and routing region;
the retrieval deployment manifest additionally checks its own app/Server label.
Compute and routing placement retain their separate manifest approvals. Only
canonical HTTPS origins are accepted: no ports, credentials, paths (including `/`),
queries or fragments. `prepare2 run --bootstrap --yes` validates and pins the
SDK-resolved URL unchanged, then redeploys against that exact pin. Gateway URL
configuration must match it exactly; rebuild the gateway image for this rule.
The shared validator is also in the generation build context: rerun
`prepare2 pin-image` and review its updated build pins before deploying that image.


Capacity contracts retain today's min1/max4/buffer0, L4 and concurrency1 defaults.
Serving min0 or max1/max2 requires `cold_start_policy = "min0-snapshot-wake"`,
`cold_start_approval_version` and the existing `approval_version`, all explicitly
approved. `scaledown_window` accepts integer seconds in 2..1200; the owner target
is 600. The optional `gpu_fallback = ["L4", "L40S"]` is an ordered allocation
list, beginning with the primary L4; T4/A10G, unknown GPUs and duplicates are
refused. The intended allocation happens before dispatch and never retries generation.
Deployment passes the approved ordered list to Modal's Server `gpu` argument.
An empty list preserves the single-L4 SDK argument. The deployment/receipt `gpu`
field remains the configured primary L4; it is not proof of the allocated device.
Collect actual GPU identity from independent Modal container metadata for cost
and acceptance evidence; allocation support alone does not prove an L40S run.
The owner-approved fallback reduces capacity waits at a higher rate: L40S is
$1.9512/GPU-hour base, or $3.4146 with the us-east 1.75x multiplier, before
CPU/RAM ([pricing](https://modal.com/pricing),
[region pricing](https://modal.com/docs/guide/region-selection)).

Clean snapshot approval is represented by `enable_memory_snapshot = true`,
`enable_gpu_snapshot = true` and a nonempty `snapshot_policy_version` under the
approved cold-start policy. These fields describe the reviewed target in offline
plans. The landed WP-GPU-SNAPSHOT lifecycle is activated separately with
`memory_snapshot = true`; deployment refuses the new snapshot policy until that
flag is explicitly set. Existing snapshot commissioning remains supported.
No snapshot is enabled by this change.

Service-hours contracts declare `target_concurrency` and `max_concurrency`
(default 1/1; allowed 1, 2, 4 with target <= maximum). A change requires the
contract's approval version and must match the manifest. Runtime batching is
unchanged. The baseline0 controller from WP-SCHEDULE-R2 supports the new cold-start
policy and retains its scaledown600, wake evidence and all-worker drain checks. Non-serving-test still refuses inference. Shared Deployment wire
schemas must be updated together by their owners before serving new resource
values; readiness/pin comparisons continue to fail closed on schema mismatch.

## Runtime cost evidence (read-only)

`python tools/check_modal_runtime_cost.py --json` lists the current Modal
profile/environment without waking a GPU. Production generation, reranker and
historical serving names are protected from the guarded stop command. App age
is never used as billed runtime. Repeat collection for **each** environment.

For a cost gate, keep an owner-approved JSON budget outside **all repository
checkouts**, owned by the invoking uid, mode `0600` (no symlinks). No budget or
spending approval is supplied by default. Example structure (rates are the
cost-plan reference assumptions; the owner must verify current prices/factors):

```json
{"schema":"university-modal-budget-v1","monthly_budget_usd":100,
 "gpu_usd_per_second":{"L4":0.000222,"L40S":0.000542,"T4":0.000164},
 "region_factors":{"us-east":1.75,"eu":1.15},
 "thresholds":{"warm_minutes_per_day":180,"wake_count":20,
               "cold_start_p95_seconds":180,"gpu_minutes_per_answer":10}}
```

Supply a complete observation window as metadata-only JSON, collected from
operator container lifecycle/Billing evidence and gateway metrics; this tool
does not fetch Billing or persist a lifecycle history. Include generation **and**
retrieval, stopped containers, loading time and idle tails, all workers and
all intended environments. Use unique opaque container/wake IDs for deduplication.
Do not feed raw logs, user IDs, prompts, chunks, answers or query hashes.

```json
{"schema":"university-modal-usage-v1",
 "window_start":"2026-10-01T00:00:00Z","window_end":"2026-10-02T00:00:00Z",
 "containers":[{"container_id":"ct-opaque1","gpu":"L4","compute_region":"us-east",
                "started_at":"2026-10-01T10:00:00Z","ready_at":"2026-10-01T10:01:00Z",
                "stopped_at":"2026-10-01T10:20:00Z"}],
 "wakes":[{"wake_id":"opaque1","started_at":"2026-10-01T09:59:00Z",
           "ready_at":"2026-10-01T10:01:00Z"}],
 "successful_answers":2,"billing_total_usd":0.6}
```

`ready_at: null` means readiness was never observed; `stopped_at: null` clips an
active container to the window end. Lifetimes spanning window boundaries are
clipped. Warm minutes sum ready **container** minutes per UTC date, including
busy time and concurrent containers, rather than counting elapsed wall minutes.
Wake time-to-ready includes capacity wait; failed/incomplete wakes are counted
separately and excluded from successful percentiles. Deduplicate successful
answers across restarts and retries using the existing execution/result evidence;
`gateway_sealed_answers_total` counts seals, not unique delivery or student views.

```sh
python tools/check_modal_runtime_cost.py --usage-file /secure/usage.json \
  --budget-file /secure/owner-budget.json --json
```

This mode is offline and cannot be combined with stop arguments. Exit `0` means
configured thresholds passed, `1` means exceeded (or a required metric has no
samples), `2` means unavailable/invalid evidence or budget. Monthly cost is a
30-day linear **GPU-only** projection from summed actual container lifetimes and
configured region factors. CPU/RAM, builds, snapshots, storage, plan, credits and
taxes are excluded. Optional `billing_total_usd` must cover the same window and
scope; compare its delta against the GPU estimate. Alerts at 50/80/95 percent
use the higher of projected GPU cost and the independent Billing total; a Billing
total over the monthly budget also fails the gate. No service is automatically stopped or admission
changed; operators must follow the approved admission/drain procedure.

Gateway `/metrics` adds label-free wake-cycle/failure counters, explicit readiness
probe count, readiness histograms and sealed-answer count. They use the existing
private metrics route; no endpoint or external telemetry is added. Cached/follower
readiness calls do not increment leader wake cycles. A health GET can hit a warm
container, and a 503 can reflect capacity: neither is proof of a billed GPU wake.
Use actual lifecycle evidence for cost and wake reports. Metrics are process-local;
collect counter deltas across every worker/restart using the existing internal
collector. Readiness probes are observed only when already requested; cost
collection never polls a sleeping upstream.
