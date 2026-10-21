# Model gateway and university Modal generation

The authoritative setup is [infrastructure/modal/README.md](../../infrastructure/modal/README.md)
and its single deployment manifest. Production generation is the university
`university-assistant-generation-prod` Modal Server, MedMo 8B FP8 on L4,
min1/max4/buffer0 and concurrency1. Account, regions and approvals are mandatory.

The gateway authenticates assistant-v2 inference requests, verifies dependency
and deployment pins, prioritizes interactive traffic, consumes a fresh permit at
actual dispatch and returns a sealed ciphertext result. Missing durable permit
or Vault adapters refuse generation. There is no external provider fallback,
streaming, prompt logging, persistent prompt cache or runtime CI credential use.

Retrieval routes go to the configurable private local retrieval service.
`prepare2` never deploys or prepares BGE/reranker on Modal. Existing provider,
observability and co-resident runtime helpers remain only for migration tests;
they are not part of the generation Server's lifecycle.

Generation uses **Modal-native builds by default** (`image_source = "modal_build"`).
There is no generation image push, GHCR credential, pull Secret or owner GitHub
Action in this path. Modal 1.6.2 builds the reviewed, base-digest-pinned Dockerfile
using `Image.from_dockerfile(recipe, context_dir=staged_context, ignore=[])`.
`prepare2` creates a fresh temporary context containing exactly the explicit
Dockerfile COPY files; `.git`, secrets, weights, caches and unrelated source never
enter that context. It verifies the three source pins before contacting Modal
and again immediately before SDK image construction. The recipe is staged
separately, outside the upload context. Source inclusion remains disabled.

After filling university account, region, policy and data-class approvals, keep
Bridge generation disabled and the gateway disabled during commissioning:

```sh
python -m scr.gpu_modal.prepare2 pin-image
git add infrastructure/modal/manifest.toml
git commit -m "chore(modal): pin reviewed generation build inputs"
python -m scr.gpu_modal.prepare2 plan --json
# First plan exits 2 while modal_url is empty; inspect every other pin/approval.
python -m scr.gpu_modal.prepare2 run --bootstrap --yes
git add infrastructure/modal/manifest.toml
git commit -m "chore(modal): pin SDK-resolved generation URL"
python -m scr.gpu_modal.prepare2 plan --json
python -m scr.gpu_modal.prepare2 run --yes
```

`pin-image` prints the diff and writes `dockerfile_sha256`,
`requirements_sha256` and `build_context_sha256`; it does not authorize regions,
classes or accounts. Re-pin and commit after any serving source, file-mode,
Dockerfile or requirements change. The deployment policy itself is mounted and
excluded from the build digest, so pinning `modal_url` does not rebuild source.
The non-serving bootstrap listener returns 503 and loads no weights. Bootstrap
resolves the URL through SDK metadata, pins it, then redeploys with strict
readiness and verifies the URL again. Keep the pin on a second-deploy failure
and retry normal `run --yes`. A successful bootstrap is not live acceptance.

The run prints the SDK-reported image ID and Server object ID and writes a
mode-0600 `.modal-endpoints.runtime.image.json` beside the external endpoint
file. `plan` reads matching evidence without network calls (null before a
successful deploy). Both commands accept `--endpoints-file` for another external
location. A Modal image ID is not an OCI digest: the existing signed inference
`image_digest` wire field uses `runtime_image_digest`, a domain-separated SHA256
of all three source pins. Registry fields stay empty in native mode. Match this
wire identity in runner/Bridge/Vault pins before enabling traffic.

Runtime endpoint and credential files remain mode 0600 outside the repository,
by default `~/.local/state/makka-ai/modal` (or under `XDG_STATE_HOME`). The
`--proxy-token-file` run option selects another external credential location.
Mount matching policy and runtime files in gateway/runner/Bridge; complete
authenticated readiness, synthetic generation and signed gateway checks before
enabling generation. No GPU or live acceptance is established by offline tests.

Registry deployment remains available with `image_source = "registry"`: clear
all three build pins, set digest-pinned `image_ref` and matching `image_digest`.
Outside `docker.io`, `public.ecr.aws`, and `nvcr.io`, supply a named Modal pull
Secret through `image_pull_secret`; credentials stay outside the manifest.
The [`generation` release build role](../../tools/release/README.md) remains
available for optional local verification/OCI export and registry deployments;
`tools/release/build_images.py` is not required for the native deployment path.
See the [deployment guide](../../infrastructure/modal/README.md) for details.
