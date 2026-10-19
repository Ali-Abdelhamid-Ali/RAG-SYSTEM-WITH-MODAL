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
Each batch document becomes a separate task. Two independently spawned model
processes avoid holding interactive model locks behind batch BLAS work. On
Linux, SIGSTOP pauses **all CPU threads** of the batch process at priority
checks every50ms (maximum configured100ms) and immediately on query arrival;
SIGCONT resumes only when no interactive work is waiting. This is OS process
suspension, so it also bounds a long CPU forward pass; cancelling a Python
Future alone would not. Responses are read from separate IPC pipes.

The 6vCPU/12GiB container cap covers **both copies** of BGE/reranker, scheduler,
activations and tmpfs. The engine/service default is fp32; explicitly selecting
int8 dynamically quantizes backbone/reranker Linear layers on CPU. The tiny
sparse/ColBERT heads remain fp32. Production must set `RAG_RETRIEVAL_DTYPE=fp32`
until the compose/env owner updates the previous int8 defaults. A 50ms
scheduling quantum is a control interval, not proof of
<=100ms on an oversubscribed/unresponsive kernel; measure it on the actual VM.
OOM/model failures must fail closed. Two fp32 lanes may exceed12GiB: reduce
measured workload or obtain a reviewed capacity change rather than raising
limits silently. Interactive priority can starve batch under overload; alert on
8h indexing backlog and reduce admission or provision capacity.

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
The lock/wheelhouse are release inputs, absent in this network-disabled
worktree. WP7 owns their generation, security scan and SBOM. No production
builder needs Hub/pip access.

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

Acceptance targets are query embedding p95<=150ms and rerank20x512 tokens
p95<=1000ms under concurrent indexing. JSON records dtype, manifest digest,
sample count, batch mode and p95; it never records inputs/vectors. Nonzero exit
means failed acceptance. Also measure cold load/RSS, queue wait, kernel slice
latency, recall/nDCG/int8-vs-fp32 quality and8h ingestion backlog separately.
Failure triggers approved capacity/GPU/retrieval-pool review, never movement of
inference onto the university DB or an unapproved external fallback. These
numbers are thresholds, not results from the offline contract test suite.

## Runtime bring-up fixes

CPU defaults to dynamic `int8`; `RAG_RETRIEVAL_DTYPE=fp32` in compose (or
`RETRIEVAL_DTYPE=fp32` directly) explicitly selects the slower diagnostic path.
`RETRIEVAL_INTERACTIVE_CONCURRENCY` defaults to half the affinity/cgroup CPU
budget, minimum one (three workers for six cores). Each worker owns its model
copy; measure aggregate RSS within the 12GiB cap before increasing concurrency.
The optional CUDA profile retains one interactive worker. `OMP_NUM_THREADS`
defaults to CPU budget / interactive workers; an explicit operator value wins.

`RETRIEVAL_QUEUE_LIMIT=32` bounds pending jobs, with an independent
`RETRIEVAL_QUEUE_TIMEOUT_SECONDS=30` admission deadline. Full/expired admission
returns 429; model unavailability returns 503. Both include `Retry-After: 1`.
`RETRIEVAL_INFERENCE_TIMEOUT_SECONDS=120` counts runnable inference time only:
batch time under SIGSTOP does not consume its watchdog. Interactive arrivals
suspend batch immediately, and batch residency slices remain <=50ms. Dead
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
