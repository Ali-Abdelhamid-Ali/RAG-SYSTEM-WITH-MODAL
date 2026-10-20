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
