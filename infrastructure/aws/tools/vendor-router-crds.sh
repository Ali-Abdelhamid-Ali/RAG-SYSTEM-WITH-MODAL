#!/usr/bin/env bash
# Coordinator-only download step after approval; never applies anything to a cluster.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTEST_PYTHON:-python3}"
CHART="oci://ghcr.io/llm-d/charts/llm-d-router-standalone"
VERSION="1.0.0"
# Provenance: infrastructure/k8s/README.md, upstream sources read 2026-11-25.
DIGEST="sha256:c1d1af55382ef1097188d188070385c6de02b771f34681678e658a59e975024c"
SCRATCH="$(mktemp -d)"
trap 'rm -rf "$SCRATCH"' EXIT
helm pull "$CHART" --version "$VERSION" --destination "$SCRATCH" > "$SCRATCH/pull.log" 2>&1
if ! grep -Fq "Digest: $DIGEST" "$SCRATCH/pull.log"; then
    printf 'ROUTER CRDS: FAIL (OCI digest differs from reviewed chart)\n' >&2
    exit 1
fi
helm show crds "$SCRATCH/llm-d-router-standalone-$VERSION.tgz" > "$SCRATCH/crds.yaml"
"$PYTHON" - "$SCRATCH/crds.yaml" "$ROOT/platform/crds" <<'PY'
from pathlib import Path
import sys
import yaml

source, destination = Path(sys.argv[1]), Path(sys.argv[2])
required = {"InferenceObjective", "InferenceModelRewrite"}
crds = [d for d in yaml.safe_load_all(source.read_text())
        if d and d.get("kind") == "CustomResourceDefinition"
        and d.get("spec", {}).get("names", {}).get("kind") in required]
if {d["spec"]["names"]["kind"] for d in crds} != required:
    raise SystemExit("ROUTER CRDS: FAIL (required CRDs absent; review official release, do not fabricate)")
(destination / "router-crds.yaml").write_text(yaml.safe_dump_all(crds, sort_keys=False))
kustomization = destination / "kustomization.yaml"
config = yaml.safe_load(kustomization.read_text())
config["resources"] = [r for r in config["resources"] if r not in ["required.yaml", "router-crds.yaml"]]
config["resources"].append("router-crds.yaml")
kustomization.write_text(yaml.safe_dump(config, sort_keys=False))
print("ROUTER CRDS: PASS (review staged YAML before manual sync)")
PY
