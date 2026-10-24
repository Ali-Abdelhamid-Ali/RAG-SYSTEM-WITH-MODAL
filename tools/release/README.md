# Reviewed image builds

The physical Press app exporter copies production app inputs only. In particular,
`bridge/tests/**` and its fixtures are development-only and are excluded from the
export inventory, archive, and Press release.

`build_images.py` builds from `git archive` of the requested commit, using the
repository root as context. Working-tree edits never enter an artifact. Roles:

| Role | Dockerfile | Local tag |
| --- | --- | --- |
| api | `infrastructure/images/api.Dockerfile` | `rag-api:<commit>` |
| gateway | `scr/gpu_modal/gateway/Dockerfile` | `rag-gateway:<commit>` |
| retrieval | `infrastructure/retrieval/Dockerfile` | `rag-retrieval:<commit>` |
| generation | `scr/gpu_modal/query_path_inference/Dockerfile` | `rag-assistant-generation:a0-<7-char-commit>` |

Default builds all four. Repeat `--role` to select roles. A generation-only
build on db-server needs neither retrieval wheels nor a Python base override;
its SGLang base is pinned in its Dockerfile. Supply a reviewed, digest-pinned
SBOM generator through the existing release environment:

```sh
python tools/release/build_images.py --commit HEAD --role generation \
  --out /srv/rag/releases/generation/a0-<commit> \
  --sbom-generator "$REVIEWED_SBOM_GENERATOR"
```

For other roles also pass `--python-base` with the reviewed Python 3.12 digest;
retrieval requires `--wheelhouse` (or the verified repository wheelhouse).
The output includes `generation.oci.tar`, BuildKit SBOM metadata and
`images.json` with source commit, digest, archive checksum and local tag. The
builder tests the same OCI config with `--network none --read-only`: generation
imports deployment/HTTP code and validates the current manifest schema mounted
from the snapshot, without weights, GPU or deployment credentials.

The Dockerfile copies exactly `query_path_inference`, `gpu_modal/{__init__,manifest}.py`,
and `shared/{__init__,model_files,server_process}.py`, plus the generation
requirements file into `/tmp` for installation. No gateway, preparation tools,
weights, runtime secrets or approved deployment policy are baked in. Dependencies
are exact pins; the current main loader is copied verbatim, including additive
policy fields such as `image_pull_secret` and service-hours approvals.

`build_manifest.py` accepts the existing API/gateway/retrieval release and an
additional generation artifact, binding every supplied image to the same source
commit. `publish_images.py` accepts that role and preserves its `a0-<sha>` tag
while copying verified OCI artifacts to an explicitly enabled private registry.
The builder itself never logs into or pushes a registry. Verify the remote
digest after publishing; never use a previous source tag for this new artifact.
Pin that remote digest and the university Modal pull Secret in the policy, then
follow the [bootstrap flow](../../infrastructure/modal/README.md). Rebuild the
gateway with the same current loader before mounting the additive policy fields.

Production image rolls use `python3 -m tools.release.roll {seal,roll,recover} --plan /absolute/private/plan.json`. The mandatory new/rollback image guard
dry-runs, fresh upstream gate, failure classifications, watchdog adapter
contract and exact ops sequence are in the
[production README](../../infrastructure/production/README.md#guarded-image-rolls-mandatory).
Exit 78 means blocked/incomplete; an upstream-only outage must not be wrapped
in an unconditional image rollback.
