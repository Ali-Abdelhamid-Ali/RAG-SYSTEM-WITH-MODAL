# Local offline retrieval

One TLS service on the dedicated RAG VM, no published port, no internet route.
Generation remains on the university-owned Modal deployment. The three JSON
contracts match `scr/gpu_modal/gateway/app.py` and its existing query server:

| Path | Request | Response |
|---|---|---|
| `/v1/embeddings` | `{"model":"bge-m3","input":"text or list"}` | object=list, model, data[{object=embedding,index,embedding[1024]}] |
| `/v1/hybrid/embeddings` | `{"model":"bge-m3-hybrid-v1","input":["text"]}` | same dense embedding plus sparse_embedding{indices,values}, model_revision |
| `/v1/rerank` | `{"model":"bge-reranker-v2-m3","query":"q","documents":["d"]}` | data[{index,relevance_score}], model_revision |

Reranker scores are sigmoid(logits), index order preserved. The original
`bge-m3-hybrid` alias remains accepted on the unconfigured local interface.
The pinned WP4 client uses `bge-m3` on both embedding routes and receives that
same model name in responses; its bearer credential, model/tokenizer digests,
normalization and matching body/header priority remain mandatory. Sparse indices
are sorted, unique, positive finite weights. Dense and hybrid routes use the same BGE forward settings; max_length=512, normalized
1024-dimensional dense vectors. Dense inference uses XLMRobertaModel CLS
pooling and L2 normalization. Sparse inference projects each token with the
safetensors sparse head, applies ReLU, removes special/padding tokens, and
max-pools repeated token IDs. Both heads are converted from fp16 to fp32 for
computation. `Engine(..., enable_colbert=True)` loads the optional safetensors
ColBERT head; `infer(..., return_colbert=True)` exposes projected normalized
token vectors to offline callers. HTTP never requests ColBERT vectors. Clients
must explicitly split long documents; max_length truncates inputs and is not an arbitrary-document ingestion policy.
A request accepts <=32 embedding inputs or <=20 rerank documents, <=16,384
characters per string, and <=256 KiB encoded body. Invalid/unknown model,
priority or input refuses before inference. No chat/completions route exists.

`/health` and `/healthz` are liveness; `/readyz` is ready only after both model
lanes have verified and loaded artifacts. No requests/bodies, exception strings,
prompts or progress output are logged; model subprocess stdout/stderr is closed
to a null sink before importing libraries. No model/tokenizer remote code,
telemetry or online download is allowed. Error responses contain stable codes.
The network is an internal trust boundary shared only by API/dispatcher/writer
and gateway. Do not publish this service to browsers or untrusted containers.

## Priority and resource limits

Query clients omit `X-Retrieval-Priority` (interactive); indexing explicitly sends
`batch`. A bounded queue admits at most32 waiting jobs and returns429 when full.
Each batch document becomes a separate task. On CPU, `RETRIEVAL_SINGLE_PROCESS=1`
(default) shares one spawned model process between both queues: BGE-M3 loads at
startup and the reranker loads once on first use. No second model copy exists for
batch. Interactive work takes priority between batch documents; the current
forward pass is non-preemptible. This trades sub-document preemption for bounded
RSS. Overload can starve indexing; alert on an 8h backlog and reduce admission.

The service's 6-core budget goes to this one worker's torch intra-op threads.
`RETRIEVAL_SINGLE_PROCESS=0` explicitly restores separate interactive/batch
processes and Linux SIGSTOP/SIGCONT preemption (50ms control quantum, not a kernel
latency guarantee). Each process owns BGE-M3 and lazily loads its own reranker.
`RETRIEVAL_INTERACTIVE_CONCURRENCY=1` is the safe default in that mode too; raising
it multiplies model RSS. CUDA defaults to separate lanes, with one GPU interactive
worker and an int8 CPU batch worker.

Memory is resident models + current forward-pass activations + allocator caches
+ IPC/HTTP buffers. The original int8 live measurement was about 5.7GiB **per
worker**, so two lanes consume about 11.4GiB before safety margin; the operator's
18GiB slice of a 20GiB VM cannot safely run four copies. Shared mode should retain
one model pair, but actual RSS and peak lazy-load/quantization memory must be
remeasured. Models stay loaded; temporary tensors are released between batches
and conversion garbage is collected. Python/torch allocators may retain arenas;
this is not a promise that RSS returns to its initial value. Dynamic int8 is the
CPU default; fp32 is an explicit diagnostic setting. OOM/model failures fail
readiness closed. Do not raise container limits or replica counts silently.

The optional `production/retrieval-gpu.compose.yml` replaces the CPU service
under explicit `--profile gpu`; it does not start a second service. It requires
a reviewed CUDA image. Interactive inference uses cuda:0, batch remains CPU
because SIGSTOP cannot preempt an already submitted GPU kernel. Benchmark and
quality-check this configuration separately; no GPU is assumed available.

## Reviewed converted artifacts

[MODEL_PINS.json](MODEL_PINS.json) records the complete reviewed inventory,
upstream repositories/revisions, converted weight hashes, upstream reranker
hashes, tokenizer hashes and manifest digest. BGE-M3 at this revision ships
pickle weights upstream: **do not load upstream .bin/.pt files at runtime**.
Use the already completed, isolated, tensor-by-tensor verified conversion
recorded in `arch-review/deploy/bge-m3-conversion-report.md` and `CONVERSION.json`.
The runtime export must contain only `manifest.json` and its two model directories;
keep the conversion workspace and source pickles outside the mounted root.
No online download or conversion runs in the service.

The production manifest format is `rag-retrieval-models/1`. Its `models` object
maps `bge-m3` and `bge-reranker-v2-m3` to `repository`, `revision` and a `files`
map of relative names to SHA256. The reviewed BGE directory contains backbone,
sparse and ColBERT safetensors, tokenizer/configuration files and CONVERSION.json.
The reranker uses upstream safetensors. Each byte, including tokenizer and
conversion metadata, is verified before importing optional ML libraries.
Missing heads, any extra file/directory, symlinks, traversal and any
.bin/.pt/.pth/.pkl/.pickle/Python file anywhere under the root refuse startup.
The environment manifest digest is the deployment trust anchor; updating it
requires a reviewed release and updating MODEL_PINS.json. Both transformers
loaders explicitly require safetensors, local files and no remote code; missing
or unexpected tensors refuse startup rather than using random parameters.

Compose values (model and TLS/credential/config mounts must already exist):

```dotenv
RAG_MODELS_DIR=/srv/rag-models
RAG_MODEL_MANIFEST_SHA256=28879ae3c86a860044c173c389d1f656fe14f0850362eb2ee05cb2f6087c73cd
RAG_RETRIEVAL_DTYPE=fp32
```

Compose maps the digest to
`RETRIEVAL_MANIFEST_SHA256=28879ae3c86a860044c173c389d1f656fe14f0850362eb2ee05cb2f6087c73cd`
and mounts the export at `RETRIEVAL_MODELS_ROOT=/models` read-only. Copy the
reviewed export to RAG host3's encrypted storage; its current staging location
on db-server is not permission to run retrieval alongside university MariaDB.

The separate `RAG_RETRIEVAL_CLIENT_MANIFEST_FILE` JSON must be regenerated for
these artifacts. It has `embedding` and `reranker` objects with `model`,
`model_digest=sha256(canonical files JSON)` (sorted keys, compact separators),
`tokenizer_digest`, `normalization` (`l2` for embeddings, `none` for reranking),
and `dimension=1024`. The reviewed values are:

| Model | model_digest | tokenizer_digest |
|---|---|---|
| bge-m3 | `e64522482863fc9025b2872d51c9c5fe23bec13ac689e77c025039bed5a41f2f` | `21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08` |
| bge-reranker-v2-m3 | `51bc76d63441742f1add6fe37d31caaf519d91a84b32aad2f8f904cfc41a802d` | `69564b696052886ed0ac63fa393e928384e0f8caada38c1f4864a9bfbf379c15` |

The gateway relay keeps these response shapes. Its local outbound transport
must supply the per-purpose retrieval bearer credential, body digest pins,
normalization and matching priority header/body; generic Modal proxy credentials
cannot authenticate the retrieval service.

## Offline image build

Build only on WP7's connected, approved builder with a Python 3.12 image
**digest** via `--build-arg PYTHON_BASE=...@sha256:...`. Generate a complete
transitive `requirements-lock.txt` with hashes from `requirements-input.txt` and stage
its exact wheels under `wheelhouse/`. The runtime pins match the conversion
verification environment: CPU `torch==2.14.1+cpu`, `transformers==4.57.6`,
`safetensors==0.8.0`; no FlagEmbedding. The Dockerfile constrains the lock to
these pins and verifies installed versions and CPU-only Torch. Installation
uses `--no-index --require-hashes`; HF/Transformers stay offline at runtime,
the service runs as UID/GID 10001, and deployment mounts weights read-only.
The lock and wheelhouse are release inputs; the wheelhouse is absent in this
network-disabled worktree. WP7 owns their generation, security scan and SBOM. The offline image
installation needs no Hub/pip access.

Tests need no downloaded models: tiny random XLM-R models and safetensors
heads/tokenizers are built in temporary test directories. They replace
`torch.load` with a refusal while loading and exercising inference. Torch is
required to execute those tests; missing runtime is reported as a skip, not
inference acceptance. Run:

```sh
python -m pytest test/infrastructure/retrieval -q
```

## Micro-benchmark / acceptance

Within the same 6vCPU/12GiB retrieval image/cgroup on the real VM, run synthetic
inputs only. Use the model directory's reviewed manifest hash. Run int8 and
fp32 separately, with and without a batch producer:

```sh
python -m infrastructure.retrieval.benchmark --models /models --manifest-sha256 "$RAG_MODEL_MANIFEST_SHA256" --dtype int8 --iterations 50 --output int8.json
python -m infrastructure.retrieval.benchmark --models /models --manifest-sha256 "$RAG_MODEL_MANIFEST_SHA256" --dtype int8 --iterations 50 --with-batch --output int8-batch.json
python -m infrastructure.retrieval.benchmark --models /models --manifest-sha256 "$RAG_MODEL_MANIFEST_SHA256" --dtype fp32 --iterations 50 --output fp32.json
python -m infrastructure.retrieval.benchmark --models /models --manifest-sha256 "$RAG_MODEL_MANIFEST_SHA256" --dtype fp32 --iterations 50 --with-batch --output fp32-batch.json
```

Acceptance targets are query embedding p95<=150ms and rerank p95<=1000ms under
concurrent indexing. The benchmark defaults to the CPU pilot shape, 10 pairs at
the configured max length (default256). Its report records pair count and local
max length; HTTP mode labels worker settings as service-controlled. For the
original long-term 20x512 target, use `--rerank-pairs 20` and set
`RETRIEVAL_RERANK_MAX_LENGTH=512` in the measured worker/service. A pass at10x256
does not establish the original20x512 target. JSON records dtype, manifest digest,
sample count, batch mode and p95; it never records inputs/vectors. Nonzero exit
means failed acceptance. Also measure cold load/RSS, queue wait, kernel slice
latency, recall/nDCG/int8-vs-fp32 quality and8h ingestion backlog separately.
Failure triggers approved capacity/GPU/retrieval-pool review, never movement of
inference onto the university DB or an unapproved external fallback. These
numbers are thresholds, not results from the offline contract test suite.

## Runtime bring-up fixes

CPU defaults to dynamic `int8`; `RAG_RETRIEVAL_DTYPE=fp32` in compose (or
`RETRIEVAL_DTYPE=fp32` directly) explicitly selects the slower diagnostic path.
`RETRIEVAL_INTERACTIVE_CONCURRENCY=1` applies in separate-process mode; shared
CPU mode always starts one worker. The service sets `OMP_NUM_THREADS` to the
affinity/cgroup CPU budget divided by interactive workers, and torch uses that
value. In shared mode the default is all six assigned cores; external BLAS
thread settings should match this budget.

`RETRIEVAL_QUEUE_LIMIT=32` bounds pending jobs, with an independent
`RETRIEVAL_QUEUE_TIMEOUT_SECONDS=30` admission deadline. Full/expired admission
returns 429; model unavailability returns 503. Both include `Retry-After: 1`.
`RETRIEVAL_INFERENCE_TIMEOUT_SECONDS=120` counts runnable inference time only:
in separate-process mode, time under SIGSTOP does not consume its watchdog.
In shared mode, interactive work waits for the current batch document to finish. Dead
workers still fail readiness closed. The original live fp32 reranker took ~45s;
wall-clock batch timeout could kill a correctly suspended worker after several
pairs. This change fixes that failure mechanism; it does not establish the SLO.

The benchmark retries 429/503 with bounded exponential backoff and Retry-After,
and always reports completed sample counts, admission attempts/retries/exhaustion
and p95 including backoff. Exhausted interactive or background admission fails
acceptance. To benchmark the running service without extra model copies, add:

```sh
--url https://retrieval:8443 --token-file /run/secrets/retrieval-token.key --ca-file /run/secrets/internal-ca.crt --retrieval-manifest /run/config/retrieval.json
```

Temporary gateway bring-up uses `GATEWAY_GENERATION_MODE=disabled`; default
`strict` continues to require Modal approvals and token. Disabled mode serves
local retrieval, reports `generation=disabled` at `/health/ready` (`/readyz`
alias), and excludes Modal from readiness probes and egress. Authenticated,
structurally valid generation envelopes receive HTTP 503 typed assistant-v2
`code=unavailable`, `retryable=false`, `X-RAG-Refusal-Reason=generation_disabled`
and `X-RAG-Dispatch-State=not-dispatched`. The frozen contract has no separate
generation-disabled enum; the stable reason header supplies that distinction.
The permit remains unconsumed, refusal metrics/stage evidence are recorded,
and the runner persists a failed job. No upstream or fallback runs. Withdraw
this temporary mode only after approved Modal configuration is installed.
Gateway local relays use the retrieval token/pins mounts and priority contract;
Modal proxy credentials never authenticate retrieval.


## Drift port and CPU pilot tuning (2026-10-19)

The deployment patch's signing override is now `http-message-signatures==2.0.1`
in API/chat/test requirements, app metadata and the shared auth SDK metadata.
SDK 0.2.1 is rebuilt offline, vendored and SHA256-bound in the app/release exporter
and sdist manifest. There is no second pip layer that overrides package metadata.
The API apt mirror uses HTTPS. Gateway HTTPX loads `SSL_CERT_FILE` explicitly
while retaining `trust_env=False`, TLS verification and disabled redirects.

The gateway's stale Docker ignore allowlist is replaced with artifact exclusions.
Dead trace-export COPY lines are removed: its entrypoint no longer imports them.
The optional evaluation-budget import executes the library facade, so that source
closure and qdrant-client are included. `python -m tools.release.image_imports`
checks all three image entrypoints' transitive/relative/conditional local imports
against Docker COPY destinations and ignore patterns, without importing app code.
The deployment's hash-locked retrieval dependency inventory is preserved; binary
wheelhouse inputs remain builder-owned and are not copied from private server
paths. Host-specific ops files, secrets, safe.directory changes and resource
limits in the patch are not source defaults.

`RETRIEVAL_RERANK_MAX_LENGTH=256` bounds the **combined query + passage**, including
special tokens; 16..512 is allowed. Long inputs retain head and tail, reserving
at least a quarter of the content budget for a long query, with remaining space
for the passage. Short pairs keep their original token IDs. Rerank uses fixed
micro-batches of 8 (20 becomes 8/8/4), returning the same sigmoid scores in input
order. `RETRIEVAL_RERANK_CAP=10` limits candidates in retrieval_v2 before the text
checkpoint; 1..20 is configurable. Neighbors share the cap. A predeclared manifest
exceeding the cap is refused before reading text rather than silently rewritten.
Changing truncation changes long-passage evidence: remeasure retrieval quality.

The old 20x512 p95<=1s target remains a long-term target, **not** a measured result.
The previous CPU p95 was 14.66s. Fake-model tests establish short-input equivalence,
head/tail bounds and 8/8/4 calls; they do not prove latency or real-model quality.
Benchmark the CPU pilot at 10x256 under indexing and compare recall/nDCG before
claiming its end-to-end p95. Use synthetic inputs and metadata-only output.

## Explicit university Modal retrieval option

Caller defaults: `RETRIEVAL_RERANK_BACKEND=local` and
`RETRIEVAL_EMBEDDING_BACKEND=local`. Set either to `gateway` to use signed private
gateway relay requests. There is no automatic fallback. Native scope and
text-rerank permits remain mandatory in the runner. The old legacy providers
remain retired. A dataset class is assigned by the operator, never a browser;
only use this service configuration for that approved dataset class.

Gateway defaults: `GATEWAY_RERANK_BACKEND=local` and
`GATEWAY_EMBEDDING_BACKEND=local`; set the chosen route to `modal`. Cloud retrieval
requires strict generation policy readiness and signed service authentication,
even if only retrieval is requested. Embeddings remain local unless explicitly
selected; the cloud hybrid route is disabled pending a separate pinned contract.

On both caller and gateway, mount the same `ASSISTANT_RETRIEVAL_MANIFEST_FILE` and
set `ASSISTANT_RETRIEVAL_MANIFEST_SHA256` to its reviewed SHA256. Retain existing
`embedding`, `reranker` and local `approved_origin` fields. Add:

```json
{
  "gateway": {"base_url": "https://gateway.internal.invalid", "approved_origin": "https://gateway.internal.invalid"},
  "cloud": {
    "workspace_id": "university", "compute_region": "APPROVED_REGION", "routing_region": "APPROVED_REGION",
    "data_class": "academic", "approval_version": "APPROVED_VERSION", "policy_digest": "REVIEWED_SHA256",
    "deployment_id": "PINNED_RETRIEVAL_DEPLOYMENT", "image_digest": "REVIEWED_IMAGE_SHA256",
    "reranker_url": "https://university--rerank.modal.run",
    "embedding_url": "https://university--embedding.modal.run"
  }
}
```

Placeholders deliberately fail validation. Cloud class, workspace, regions,
approval version and policy digest must match the approved production generation
manifest. Retrieval deployment/image and each model/tokenizer are independently
pinned by the reviewed retrieval manifest. URLs must belong to that university
workspace, with HTTPS, no path, credentials, query or fragment. Provision the
retrieval Servers with the same pinned-response wire contract; this change does
not deploy GPU services or establish their retention/residency compliance.

The caller's `RETRIEVAL_GATEWAY_KEYRING_FILE` is a dedicated purpose=gateway
signing keyring; configure `RAVEN_SERVICE_AUTH_ENVIRONMENT` and the existing
`RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL`. Provision its verifier key on the gateway.
The gateway's `GATEWAY_RETRIEVAL_PROXY_TOKEN_FILE` is a separate retrieval upstream
credential, never the MedMo credential. Keep the local retrieval token separate.
Internal CA verification uses `SSL_CERT_FILE`; proxies and redirects stay disabled.
Unknown classes, missing approvals, origin/pin mismatches and malformed responses
fail closed. No prompts or passages enter traces/logs. Recommission gateway egress,
Modal readiness/retention, quotas and real latency before enabling this option.

## Reproducible release wheelhouse

From the repository root on an approved **connected** builder/server, with Python
3.12 and pip already installed, produce the offline input with:

```sh
python3.12 tools/release/build_wheelhouse.py --lock infrastructure/retrieval/requirements-lock.txt --wheelhouse infrastructure/retrieval/wheelhouse --python-version 312 --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64
python3.12 tools/release/build_wheelhouse.py --verify-only
```

The tool uses PyPI plus `https://download.pytorch.org/whl/cpu`, CPython `cp312`,
Linux x86_64 manylinux2014/2_17, binary wheels only, and `--require-hashes`.
Pure Python and compatible abi3 wheels are accepted. Every locked package must
have exactly one wheel; unknown packages, wrong versions/targets, non-wheels,
symlinks, missing packages and hash mismatches refuse publication. Output must
be absent (choose a fresh path for rebuilds). A failed download leaves no final
bundle. `MANIFEST.sha256` lists wheel hashes in filename order without timestamps.
Verification needs only the standard library and never uses the network. The
lock is the trust anchor: a manifest alone does not authenticate a bundle.

The checked-in lock already has hashes; they are preserved here, not re-resolved
in the network-disabled workspace. Availability and compatibility of every
pinned wheel still require a successful connected build. If the lock needs
regeneration, use a reviewed Linux x86_64 Python 3.12 builder with `pip-tools`
already installed, then review the full lock diff before producing artifacts:

```sh
python3.12 -m piptools compile --generate-hashes --no-emit-index-url --no-emit-trusted-host --resolver=backtracking --index-url=https://pypi.org/simple --extra-index-url=https://download.pytorch.org/whl/cpu --pip-args='--only-binary=:all: --platform=manylinux2014_x86_64 --platform=manylinux_2_17_x86_64 --python-version=3.12 --implementation=cp --abi=cp312' --output-file=infrastructure/retrieval/requirements-lock.txt infrastructure/retrieval/requirements-input.txt
```

For an explicitly untrusted bootstrap only, `--allow-unhashed` permits missing
hashes, prints a warning, and writes observed hashes to `OBSERVED.sha256` beside
the manifest. Existing lock hashes still must match. Observed hashes are evidence
for review, not approval: add reviewed hashes to the lock and rebuild normally.
Default verification, Docker builds and release CI refuse an unhashed lock.
No production path passes this flag.

The tag workflow uploads `retrieval-wheelhouse-${GITHUB_SHA}` and the image job
fetches and verifies that exact artifact. `build_images.py` verifies against the
**committed** lock and copies the generated bundle into its isolated Git snapshot
before building; uncommitted source changes cannot authorize different wheels.
Docker verifies the manifest and lock before offline installation, and gives an
explicit refusal when the wheelhouse or manifest is absent. Transfer the whole
wheelhouse directory plus its reviewed lock to an offline server; run the same
`--verify-only` command before building with the reviewed Python base digest.
