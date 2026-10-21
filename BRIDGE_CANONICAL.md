# Canonical bridge source and release packaging

`bridge/` is the canonical Frappe app source in this development monorepo.
Press must consume the generated standalone app repository. The tag workflow
builds and installs its wheel on Python 3.12 and 3.14 before releasing images. The monorepo root
is a `rag-system-dev` tooling project with no runtime packages or dependencies.

Export offline using Python 3.12 or newer:

```sh
python tools/release/export_app_repo.py --ref HEAD --out /tmp/raven-app
python tools/release/export_app_repo.py --verify --out /tmp/raven-app
```

Outputs are physical files: app package (hooks/modules/patches/public/DocTypes),
`deploy/`, bridge tests and their fixtures, `contracts/`, project metadata and
only the reviewed `raven_service_auth-0.2.0` wheel. `contracts/assistant_v2/`
from WP1 is included when present at that revision. No backend, infrastructure,
`.env*`, links or recognized credentials are accepted. The scanner checks
private keys, common provider tokens and literal credential assignments; it is
an additional gate, not a claim to recognize every possible secret.

`SOURCE-REVISION` (legacy `SOURCE-REVISION.json` during transition) binds the monorepo commit, Git bridge tree, file modes,
sizes, SHA-256 digests and export tree hash. The hash covers canonical JSON of
all file entries except that self-referential source record. Files and dirs use
normalized permissions and the commit timestamp. Two exports of the same
revision have identical bytes, modes, timestamps and hashes. `--worktree` is
available for review of uncommitted app changes, marks that provenance and is
refused by the release manifest builder. Outputs never overwrite existing trees.

`SBOM.cdx.json` is an offline CycloneDX 1.5 inventory of direct app requirements,
including the SDK version/hash. Unresolved dependency ranges are explicitly
identified; this is not a transitive lockfile. The local wheel URL deliberately
uses Press's installation path `/home/frappe/frappe-bench/apps/raven_chat_bridge/vendor/`
with a SHA-256 fragment. An installation elsewhere needs the same app path or a
reviewed dependency-location adaptation. No backend dependencies enter Bench.

The `v*` workflow builds the API (`infrastructure/images/api.Dockerfile`), WP5
gateway (`scr/gpu_modal/gateway/Dockerfile`) and retrieval
(`infrastructure/retrieval/Dockerfile`). All use one frozen Git snapshot. OCI
archives include BuildKit SBOM attestations; the manifest verifies their blobs
and source labels and binds their distribution digests, app tree and the API
image's single Alembic head. `app-repo.tar` preserves modes across artifact
upload/download and is verified byte-for-byte against the app tree; use that
archive as the Press repository input. All three image definitions are required before any build; missing retrieval refuses a release.
Set repository variable `RELEASE_PYTHON_BASE` to a reviewed
`python:3.12-slim@sha256:<digest>` and `RELEASE_SBOM_GENERATOR` to a reviewed
`docker/buildkit-syft-scanner@sha256:<digest>` before building. WP5/WP6 own the base/model
pins and runtime content of their Dockerfiles.

Registry publishing is disabled by default. Explicit repository variable
`RELEASE_PUSH_IMAGES=true` enables only the private-registry copy after verified
artifacts are uploaded. Set `RELEASE_REGISTRY=hostname/namespace` and secrets
`RELEASE_REGISTRY_USER` / `RELEASE_REGISTRY_PASSWORD`. Skopeo uses a temporary
private authfile and preserves the bound OCI digests; a registry receipt records
pushed references. No workflow deploys or contacts Press/Modal. The callback-era `tools/production/{build,install}_release.sh` entrypoints are retired. Use `tools/release` and the reviewed Press rollout plan.

During transition ONLY, root Bench discovery can be explicitly enabled:

```sh
RAVEN_BRIDGE_LEGACY_BENCH=1 make legacy-bench-enable PY=python
# Perform the legacy discovery/rehearsal, then restore the tooling metadata:
make legacy-bench-disable PY=python
```

The flag rewrites root packaging metadata; do not commit the temporary change.
Normal builds, CI and exports never enable it. `bridge/pyproject.toml` continues
to describe the actual app. The root `raven_chat_bridge/*` compatibility links
and `infrastructure/frappe_raven_chat_bridge` remain for existing installations;
export does not follow them. After WP8 moves Press App Source to a reviewed,
physical exported repo and proves build/install/migrate/rebuild discovery,
remove those links in a separate change and retire the opt-in command. The old
`BRIDGE_SOURCE_PROVENANCE.json` records the initial import only; current release
parity is proved against canonical source and the generated provenance.

Provenance transition: readers share `PROVENANCE` / `LEGACY_PROVENANCE` and the
selector in `tools/release/export_app_repo.py`; exactly one metadata file is
allowed. `RAVEN_ALLOW_LEGACY_PROVENANCE=1` defaults on for deployed legacy
releases. After the first regular deployment of the new export passes WP9 and
postflight, operators persist `RAVEN_ALLOW_LEGACY_PROVENANCE=0` in verification
processes, refusing the legacy form. See `tools/press_rollout/README.md` for the
flip and historical rollback procedure. Hash inventories and tamper checks do
not change with the filename.
