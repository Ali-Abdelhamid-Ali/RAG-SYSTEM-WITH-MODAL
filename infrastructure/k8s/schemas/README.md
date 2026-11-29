# Schema provenance

`inference.networking.k8s.io/inferencepool_v1.json` is the `v1`
`spec.versions[].schema.openAPIV3Schema` of the GAIE **v1.6.2** InferencePool
CRD. Its source was read on 2026-11-25:

- [release bundle](https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/v1.6.2/v1-manifests.yaml)
- [equivalent tagged CRD](https://raw.githubusercontent.com/kubernetes-sigs/gateway-api-inference-extension/v1.6.2/config/crd/bases/inference.networking.k8s.io_inferencepools.yaml)

The tagged CRD SHA256 is
`ff84d3d3b1fbd48ddeb0a2646bba9f008f1692871417dfca30a29a625258e19b`.
`group: inference.networking.k8s.io`, `kind: InferencePool`, version `v1`,
`served: true`, `storage: true` were verified in that source.
The only schema transformation adds `additionalProperties: false` to objects
with declared properties, for kubeconform strict validation. Freeform metadata
and label maps remain freeform. No version, field, or enum was invented.

The validator checks Kubernetes' default schemas, then the Datree CRDs catalog,
then this local fallback. Datree currently has no InferencePool v1 schema.
No CRD is skipped and `-ignore-missing-schemas` is never used. JSON schema
cannot evaluate Kubernetes CEL cross-field rules; integration checks must also
exercise the installed GAIE admission validations.

`k8s.bdc.internal/gatewaycapacity_v1alpha1.json` is project-owned, extracted from
the CRD defined in `components/gateway-capacity/resources.yaml`. It is not an
upstream GAIE/llm-d API. Its scale subresource points to desired/observed replicas
and the gateway pod selector, enabling ordinary Kubernetes HPA metrics. The
same strict-object transformation is applied. The local CRD is shipped alongside
its only namespaced resource and the fenced controller.

`apiextensions.k8s.io/customresourcedefinition_v1.json` is a fallback for the
CRD declaration itself: neither the default 1.33 standalone schema set nor the
Datree catalog currently supplies that kind. It uses the CRD root and its 28
referenced schema definitions streamed individually from the official
[Kubernetes v1.33.0 apiextensions OpenAPI v3 source](https://raw.githubusercontent.com/kubernetes/kubernetes/v1.33.0/api/openapi-spec/v3/apis__apiextensions.k8s.io__v1_openapi.json),
source SHA256
`2b021d3e8de34e7649cd7df3eda92d872bb042229598752d9a68e50acf2301b7`.
References were rewritten from `#/components/schemas/` to `#/definitions/`,
nullable primitive types were converted to JSON Schema unions, and strict
additionalProperties rules were added to objects with declared properties.
The 191 KB source was processed as a stream of individual definitions; the
resulting referenced subset is 66 KB. No schema validation was skipped.

`helm.cattle.io/helmchart_v1.json` is an explicit **project-use offline contract**
for only the HelmChart fields authored here. It is not extracted from a verified
upstream CRD and must not be described as upstream schema certification. The
coordinator must compare it with the CRD shipped by the pinned k3s version
(`TO-VERIFY` in `observability/versions.lock.md`) before installation. It rejects
unknown authored fields and floating chart versions; strict chart rendering and
live operator reconciliation remain required. No missing schema is silently skipped.
