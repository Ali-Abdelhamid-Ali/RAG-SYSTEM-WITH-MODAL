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

```sh
python -m scr.gpu_modal.prepare2 plan --json
python -m pytest test/scr/gpu_modal -q
```

For a private generation image (including GHCR), create a pull Secret in the
approved university Modal workspace and selected environment:

```sh
modal secret create <name> REGISTRY_USERNAME=… REGISTRY_PASSWORD=…
```

Replace the placeholders locally with a registry username and read-only pull
token/password. Keep credential values out of the repository. In the approved
manifest copy set `image_pull_secret = "<name>"` and keep
`image_ref = "ghcr.io/bdcbiz/rag-assistant-generation:<tag>@sha256:<digest>"`
with the matching `image_digest`. The field stores only the Secret name;
`plan` and `run` print only that name. A Secret is required outside `docker.io`,
`public.ecr.aws`, and `nvcr.io`; it is optional for those public registries.

Generation images bake in the reviewed serving code and main's policy loader,
use the approved SGLang base digest and exact dependency pins, and run as UID
10001. Modal Server source inclusion is explicitly disabled (`include_source=False`
on SDK 1.6.2); only the policy file is mounted under `/app/infrastructure/modal`.
See [`tools/release/README.md`](../../tools/release/README.md) for the generation
build role and immutable artifact checks.

For first deployment, fill all approvals/image pins and the pull Secret while
leaving `modal_url` empty. Keep Bridge generation disabled and the gateway
non-strict/disabled. With the university workspace credentials selected:

```sh
python -m scr.gpu_modal.prepare2 run --bootstrap --yes
git diff -- infrastructure/modal/manifest.toml
python -m scr.gpu_modal.prepare2 plan --json
python -m scr.gpu_modal.prepare2 run --yes
```

Bootstrap initially deploys an HTTP listener that returns 503 and never loads
weights. It obtains the URL from the deployed Server's SDK metadata, validates
the workspace hostname, prints and writes the manifest diff, then redeploys with
strict readiness and rechecks the URL. No runtime wiring is written on mismatch.
Review and commit the manifest; mount matching gateway/runner/Bridge pins and
complete the live checks before enabling generation. If the pinned redeploy
fails, keep the pin and retry normal `run --yes`; bootstrap refuses pinned URLs.
Normal plan remains offline and refuses unpinned URLs; normal run verifies the
resolved URL. Readiness never accepts an empty URL. Runtime files are mode 0600
outside the repository, by default `~/.local/state/makka-ai/modal` (or under
`XDG_STATE_HOME`); `--endpoints-file` and `--proxy-token-file` select other
external paths. See the [deployment guide](../../infrastructure/modal/README.md)
for the complete recovery and activation sequence.
