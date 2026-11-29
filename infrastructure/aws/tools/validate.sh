#!/usr/bin/env bash
# Disposable validators only. No current kubeconfig, AWS credentials, plan or apply.
# Coordinator runs this after approving image/provider/schema downloads.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO="$(cd "$ROOT/../.." && pwd)"
OUT="$ROOT/.validation"
TERRAFORM_IMAGE="hashicorp/terraform:1.11.4"
TFLINT_IMAGE="ghcr.io/terraform-linters/tflint:v0.55.1"
CHECKOV_IMAGE="bridgecrew/checkov:3.2.0"
KUBECONFORM_IMAGE="ghcr.io/yannh/kubeconform@sha256:faffaf43f95aa6425306e1ab8d6fcad72acb9049158f38e574c085ea1ec0f64e"
KUBE_LINTER_IMAGE="stackrox/kube-linter@sha256:f2bfce7879206d32f69ab6572c376f916643f54ca291ac38cf7d01ef591ff3f9"
PYTEST_PYTHON="${PYTEST_PYTHON:-python3}"
mkdir -p "$OUT/schema-cache" "$OUT/terraform-data"
: > "$OUT/gates.log"
# Mirror source into disposable scratch: init must not write provider lockfiles into source.
mkdir -p "$OUT/terraform"
cp -R "$ROOT/terraform/." "$OUT/terraform/"
docker run --rm -v "$ROOT/terraform:/src:ro" -w /src "$TERRAFORM_IMAGE" fmt -check -recursive \
    > "$OUT/terraform-fmt.log" 2>&1
printf 'TERRAFORM FMT: PASS\n' | tee -a "$OUT/gates.log"
docker run --rm -v "$OUT/terraform:/src" -w /src/stack "$TERRAFORM_IMAGE" init -backend=false -input=false \
    > "$OUT/terraform-init.log" 2>&1
docker run --rm -e AWS_EC2_METADATA_DISABLED=true -v "$OUT/terraform:/src" -w /src/stack \
    "$TERRAFORM_IMAGE" validate -no-color > "$OUT/terraform-validate.log" 2>&1
printf 'TERRAFORM VALIDATE: ' | tee -a "$OUT/gates.log"
tail -1 "$OUT/terraform-validate.log" | tee -a "$OUT/gates.log"
# Plugin cache must survive init into lint, so run both in one disposable container.
docker run --rm --entrypoint /bin/sh -v "$ROOT/terraform:/src:ro" \
    -v "$ROOT/tools/tflint.hcl:/config.hcl:ro" -w /src "$TFLINT_IMAGE" \
    -ec 'tflint --init --config=/config.hcl && tflint --recursive --config=/config.hcl' \
    > "$OUT/tflint.log" 2>&1
printf 'TFLINT: PASS\n' | tee -a "$OUT/gates.log"
docker run --rm -v "$ROOT/terraform:/src:ro" "$CHECKOV_IMAGE" -d /src --framework terraform --compact \
    > "$OUT/checkov.log" 2>&1
printf 'CHECKOV: PASS\n' | tee -a "$OUT/gates.log"
for composition in aws-prod platform; do
    case "$composition" in
        aws-prod) source="$REPO/infrastructure/k8s/overlays/aws-prod" ;;
        platform) source="$ROOT/platform" ;;
    esac
    kubectl kustomize "$source" > "$OUT/$composition.yaml"
    printf 'KUSTOMIZE %s: PASS\n' "$composition" | tee -a "$OUT/gates.log"
    docker run --rm -i -v "$REPO/infrastructure/k8s:/schemas:ro" -v "$OUT/schema-cache:/cache" \
        "$KUBECONFORM_IMAGE" -strict -summary -kubernetes-version 1.33.0 -cache /cache \
        -schema-location default \
        -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
        -schema-location '/schemas/schemas/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
        < "$OUT/$composition.yaml" > "$OUT/kubeconform-$composition.log" 2>&1
    printf 'KUBECONFORM %s: ' "$composition" | tee -a "$OUT/gates.log"
    tail -1 "$OUT/kubeconform-$composition.log" | tee -a "$OUT/gates.log"
    grep -Eq 'Summary: [1-9][0-9]* resources? found' "$OUT/kubeconform-$composition.log"
    docker run --rm -v "$REPO/infrastructure/k8s/kube-linter.yaml:/config.yaml:ro" \
        -v "$OUT:/out:ro" "$KUBE_LINTER_IMAGE" lint --config /config.yaml "/out/$composition.yaml" \
        > "$OUT/kube-linter-$composition.log" 2>&1
    printf 'KUBE-LINTER %s: ' "$composition" | tee -a "$OUT/gates.log"
    tail -1 "$OUT/kube-linter-$composition.log" | tee -a "$OUT/gates.log"
done
cd "$REPO"
PYTHONDONTWRITEBYTECODE=1 "$PYTEST_PYTHON" -m pytest test/infrastructure/aws \
    test/scr/gpu_modal/test_prepare_weights.py -q -p no:cacheprovider > "$OUT/pytest.log" 2>&1
tail -1 "$OUT/pytest.log" | tee -a "$OUT/gates.log"
printf 'ALL AWS STATIC GATES PASSED\n' | tee -a "$OUT/gates.log"
