# Generation Server

[Deployment policy and integration contract](../../../infrastructure/modal/README.md)
are authoritative. `deployment.py` registers only the authenticated university
Modal `Server`; `generation_http.py` starts SGLang and exposes generation only.
`config.py` reads the shared manifest and refuses serving overrides that drift
from its resource, digest or concurrency policy.

The old co-resident `runtime.py`, `http_server.py`, `providers.py` and their
observability helpers are retained for migration/regression tests. They are
never started by deployment or `prepare2`. No BGE/reranker Volume is mounted.

The approved image must contain this package and its pinned content manifest.
Startup verifies every recorded weight/tokenizer file before HTTP readiness.
Runtime supplies no provider fallback, tools, prompt persistence or streaming.
Memory snapshots are disabled by default; the experiment below captures only
clean model initialization. Model quality, GPU fit, image compatibility, throughput and live
residency still require an approved account-level acceptance run.

## Opt-in GPU memory snapshots (WP-GPU-SNAPSHOT, code only)

`infrastructure/modal/manifest.toml` owns `memory_snapshot = false`. Omission
also means false; strings/integers are refused. To commission a candidate,
review an explicit change to `true`; `prepare2 plan --json` prints it.
`RAG_QUERY_ENABLE_MEMORY_SNAPSHOT` must match the manifest and cannot enable
the feature independently. Resource/concurrency/region defaults are unchanged.

Exact APIs verified offline against **Modal SDK 1.6.2** in the shared Python
3.12 venv (`inspect.signature(modal.App.server)` and `modal.enter`):

```python
app.server(
    # ...existing approved image, identity, regions, limits and authentication...
    enable_memory_snapshot=True,
    experimental_options={"enable_gpu_snapshot": True},
)(SnapshotServer)

@modal.enter(snap=True)  # clean model initialization, before capture
def prepare_snapshot(self): ...

@modal.enter()  # snap=False; fresh runtime resources, after restore
def start(self): ...
```

The public registration name remains `Server`. SDK 1.6.2 refuses `snap=True`
hooks with snapshots off, so two importable lifecycle classes are necessary.
Bootstrap uses the ordinary, non-serving class and disables snapshots even
when the manifest opts in. No `App.cls`/Function/web_server transport migration.
API references: [App.server](https://modal.com/docs/sdk/py/latest/App#server),
[memory snapshots](https://modal.com/docs/guide/memory-snapshots).

Capture verifies pinned weights/tokenizer, builds a temporary vision overlay,
then starts SGLang on **127.0.0.1:8000**. Only built-in synthetic engine warmup
runs. `--enable-memory-saver --enable-weights-cpu-backup` and a local POST `{}`
to `/release_memory_occupation` prepare the engine for capture. Restore posts
`{}` to `/resume_memory_occupation`, checks real engine health, and re-verifies
mounted content before starting the transport on 8080. Unsupported memory
APIs or engine failures close the candidate; no silent second engine launch.
The parent owns the restored process; the new HTTP child attaches by PID and
creates its own HTTP client. Audit pipes/threads and execution UUIDs/timestamps
are created after restore. Re-entering capture on an initialized container is
refused. Memory-control routes are absent from the public transport.

References: [Modal's SGLang example](https://modal.com/docs/examples/sglang_snapshot),
[SGLang v0.5.19 flags](https://github.com/sgl-project/sglang/blob/v0.5.19/python/sglang/srt/server_args.py),
[v0.5.19 memory HTTP APIs](https://github.com/sgl-project/sglang/blob/v0.5.19/python/sglang/srt/entrypoints/http_server.py).
These are source/API checks, not a successful MedMo capture/restore measurement.

No gateway/native/application credential, runtime endpoint file, request,
permit, replay state or student KV belongs in the snapshot. The Server never
loads proxy-token or runtime-endpoint files: those remain gateway/operator
resources outside the container and are used only at runtime after model
restore, when issuing authenticated traffic. Deploy options inject only
reviewed non-secret model settings; misplaced application credential/runtime
environment variables are refused before model preparation. Child environments
are allowlisted. Do not mount credential files into the image/weights Volume.
Platform-owned identity/runtime state still requires a live platform privacy
review; source tests cannot certify the contents of a platform snapshot.

GPU snapshots are alpha. This candidate retains TP=1, checkpoint quantization
auto, disabled radix reuse and existing CUDA-graph flags. FP8 support on L4
does not prove kernel/graph checkpoint compatibility. Verify the pinned
MedMo/SGLang/CUDA image on each approved GPU; the official Qwen/H100 example
does not establish L4 or L40S compatibility. `TORCHINDUCTOR_COMPILE_THREADS=1`
is confined to the snapshot engine child. Test graphs enabled first; disabling
them requires a separate reviewed candidate and latency/quality comparison.
CPU weight backup can increase RSS, storage and restore traffic. No latency
improvement or GPU fallback support is claimed by this WP.

Bind each acceptance record to image/model/tokenizer/runtime/GPU/region and
deployment pins. Redeploy after any pin or relevant rotation change; Volume
changes alone do not invalidate Modal snapshots. Re-verification after restore
fails closed if content drifted. Confirm fresh capture/recapture happens before
traffic, snapshot residency/retention/deletion, and platform snapshot-use
metadata. Never recapture a container that has served students. Rollback is an
explicit manifest change to false plus reviewed pin refresh/redeployment, using
the normal cold initialization path. It is not an automatic provider fallback.

## External cold-start evidence (no live calls)

`prepare2 measure-coldstart` imports **metadata-only operator observations**;
it does not wake a GPU, poll, generate, read credentials or certify platform
metadata. Both its input and new output must resolve outside the repository;
output is exclusive-create, mode 0600. It refuses unknown fields and stale
deployment/image/snapshot pins, and prints only durations/completeness.

```sh
python -m scr.gpu_modal.prepare2 measure-coldstart \
  --timeline-file /PRIVATE_OPERATOR_DIR/coldstart-observation.json \
  --output /PRIVATE_OPERATOR_DIR/coldstart-evidence.json
```

Input shape (replace identities with the current plan and times with actual
observations; these numbers are illustrative only):

```json
{
  "schema": "university-modal-coldstart-observation-v1",
  "deployment_id": "CURRENT_DEPLOYMENT_ID",
  "runtime_image_digest": "CURRENT_PLAN_RUNTIME_IMAGE_DIGEST",
  "memory_snapshot": false,
  "snapshot_observation": "disabled",
  "events_ms": {
    "wake": 1000, "allocated": 101000, "init_started": 105000,
    "engine_ready": 125000, "http_ready": 127000,
    "generation_sent": null, "first_token": null
  }
}
```

Use synchronized UTC milliseconds for one container/run. `wake` is the first
authenticated wake, `allocated` the platform allocation event, `init_started`
the actual model-load/restore start, `engine_ready` real engine readiness,
and `http_ready` authenticated transport readiness. Collect allocation and
restore-start from the platform; never derive them from total HTTP latency.
The post-restore hook begins **after platform restoration**, so its
`snapshot_restore_begin` marker alone cannot measure restore time. If those
platform observations are unavailable, no component measurement is established.

Fixed `coldstart_phase`/`unix` markers identify capture initialization,
normal engine load, resumed engine health and public transport readiness.
The HTTP child sends these closed records through the fresh audit pipe; engine
stdout/stderr remain discarded. The relay rejects extra fields, unknown phases
and nonfinite timestamps.
Never feed raw logs to this helper. With snapshots enabled, observation is
`captured`, `restored` or `unconfirmed` from the operator's platform evidence;
speed alone proves nothing. The report explicitly says
`platform_verified_by_helper=false`.

Durations separate capacity wait, container boot, restore/weights load,
transport readiness and total wake-to-ready. `first_token` is measured from
`generation_sent` using an approved synthetic engine observer **after** restore.
The non-streaming completion API does not reveal true TTFT: leave unobserved
times null (`complete=false`), never substitute completion time. No prompt or
generated token is accepted in the input or written to evidence. Pair reports
with independently retained platform metadata and approved synthetic runs;
compare baseline/capture/restore separately, including capacity wait. Live
capture/restore, ≥20 restores per approved GPU, canary privacy, peak capacity,
first-token, RSS/VRAM, and cost acceptance remain deployment work.

See the [capacity contract](../../../infrastructure/modal/README.md) for explicit min0 approvals, FP8 GPU
allocation candidates, snapshot policy fields and schedule concurrency. Current
production defaults are preserved. The approved snapshot policy additionally
requires explicit `memory_snapshot = true` to activate the landed lifecycle;
L40S allocation remains blocked pending actual-GPU execution evidence.
