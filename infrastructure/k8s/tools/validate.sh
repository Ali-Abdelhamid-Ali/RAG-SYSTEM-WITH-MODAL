#!/usr/bin/env bash
# Offline renderer and disposable validators only; never use the current kubeconfig.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO="$(cd "$ROOT/../.." && pwd)"
OUT="$ROOT/.validation"
KUBECONFORM_IMAGE="ghcr.io/yannh/kubeconform@sha256:faffaf43f95aa6425306e1ab8d6fcad72acb9049158f38e574c085ea1ec0f64e"
KUBE_LINTER_IMAGE="stackrox/kube-linter@sha256:f2bfce7879206d32f69ab6572c376f916643f54ca291ac38cf7d01ef591ff3f9"
PYTEST_PYTHON="${PYTEST_PYTHON:-python3}"
mkdir -p "$OUT/schema-cache"
cd "$REPO"
: > "$OUT/gates.log"
for file in "$ROOT"/overlays/*/kustomization.yaml; do
    overlay="$(basename "$(dirname "$file")")"
    kubectl kustomize --enable-helm "$(dirname "$file")" > "$OUT/$overlay.yaml"
    printf 'KUSTOMIZE %s: PASS\n' "$overlay" | tee -a "$OUT/gates.log"
    docker run --rm -i -v "$ROOT:/work:ro" -v "$OUT/schema-cache:/cache" \
        "$KUBECONFORM_IMAGE" -strict -summary -kubernetes-version 1.33.0 -cache /cache \
        -schema-location default \
        -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
        -schema-location '/work/schemas/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
        < "$OUT/$overlay.yaml" > "$OUT/kubeconform-$overlay.log" 2>&1
    printf 'KUBECONFORM %s: ' "$overlay" | tee -a "$OUT/gates.log"
    tail -1 "$OUT/kubeconform-$overlay.log" | tee -a "$OUT/gates.log"
    if ! grep -Eq 'Summary: [1-9][0-9]* resources? found' "$OUT/kubeconform-$overlay.log"; then
        printf 'KUBECONFORM %s: FAIL (0 resources or missing summary)\n' "$overlay" | tee -a "$OUT/gates.log" >&2
        exit 1
    fi
    docker run --rm -v "$ROOT:/work:ro" "$KUBE_LINTER_IMAGE" lint \
        --config /work/kube-linter.yaml "/work/.validation/$overlay.yaml" \
        > "$OUT/kube-linter-$overlay.log" 2>&1
    printf 'KUBE-LINTER %s: ' "$overlay" | tee -a "$OUT/gates.log"
    tail -1 "$OUT/kube-linter-$overlay.log" | tee -a "$OUT/gates.log"
done
PYTHONDONTWRITEBYTECODE=1 "$PYTEST_PYTHON" -m pytest test/infrastructure/k8s test/tools/cluster -q -p no:cacheprovider \
    > "$OUT/pytest.log" 2>&1
tail -1 "$OUT/pytest.log" | tee -a "$OUT/gates.log"
printf 'ALL K8S STATIC GATES PASSED\n' | tee -a "$OUT/gates.log"
