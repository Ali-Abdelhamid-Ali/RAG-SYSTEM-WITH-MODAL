# Local offline retrieval

One TLS service on the dedicated RAG VM, no published port, no internet route.
Generation remains on the university-owned Modal deployment. The three JSON
contracts match `scr/gpu_modal/gateway/app.py` and its existing query server:

| Path | Request | Response |
|---|---|---|
| `/v1/embeddings` | `{"model":"bge-m3","input":"text or list"}` | object=list, model, data[{object=embedding,index,embedding[1024]}] |
| `/v1/hybrid/embeddings` | `{"model":"bge-m3-hybrid","input":["text"]}` | same dense embedding plus sparse_embedding{indices,values}, model_revision |
| `/v1/rerank` | `{"model":"bge-reranker-v2-m3","query":"q","documents":["d"]}` | data[{index,relevance_score}], model_revision |

Reranker scores are raw logits, index order preserved; downstream code ranks
scores. Sparse indices are sorted, unique, positive finite weights. Dense and
hybrid routes use the same BGE forward settings; max_length=512, normalized
1024-dimensional dense vectors. Clients must explicitly split long documents;
max_length truncates inputs and is not an arbitrary-document ingestion policy.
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
activations and tmpfs. Default int8 quantizes Linear layers dynamically; fp32 is
for comparison. A 50ms scheduling quantum is a control interval, not proof of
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

## Artifact preparation (documented, NOT executed)

On an approved connected university builder, fetch these **exact revisions**
with `huggingface_hub.snapshot_download`, never an unversioned branch:

* `BAAI/bge-m3`: `5617a9f61b028005a4858fdac845db406aefb181`
* `BAAI/bge-reranker-v2-m3`: `953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e`

Export to a new staging directory, dereferencing model-cache links. Retain only
the safetensors model weights, configuration and tokenizer files actually
needed by the reviewed FlagEmbedding runtime. No .bin/.pt/.pth/pickle or Python
model code. Remove download/cache metadata and unrelated docs from runtime
artifacts. Inspect tokenizer/config for remote/custom code and prove offline
load with the target image before approving the export.

Construct `/models/manifest.json` with this shape (placeholders are not pins):

```json
{"format":"rag-retrieval-models/1","models":{
  "bge-m3":{"repository":"BAAI/bge-m3","revision":"5617a9f61b028005a4858fdac845db406aefb181","files":{"config.json":"<sha256>","model.safetensors":"<sha256>","tokenizer.json":"<sha256>"}},
  "bge-reranker-v2-m3":{"repository":"BAAI/bge-reranker-v2-m3","revision":"953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e","files":{"config.json":"<sha256>","model.safetensors":"<sha256>","tokenizer.json":"<sha256>"}}
}}
```

`files` must enumerate **every** actual runtime file, including sharded
safetensors/index files and all tokenizer assets. Compute SHA256 of each byte
stream, review/sign the inventory through the release process, then pin the
SHA256 of the exact manifest bytes in `RAG_MODEL_MANIFEST_SHA256`. Copy the
complete export onto encrypted `/srv/rag-models` on the new VM and mount it
read-only. Startup verifies inventory equality, revisions and every file hash
before importing the ML libraries. A changed/missing/additional artifact or
symlink refuses startup. A Hub revision string alone is not a content pin.

Build the image only in WP7's builder using a Python3.12 base **digest** via
`--build-arg PYTHON_BASE=...@sha256:...`; generate a complete transitive
`requirements-lock.txt` with hashes from `requirements.in` and stage its exact
wheels under `wheelhouse/` before invoking this Dockerfile. The build uses
`--no-index --require-hashes`; these large artifacts/lock are not present in
this network-disabled worktree. WP7 owns the security scan, lock and SBOM.
No production builder access to Hub/pip is needed.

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
