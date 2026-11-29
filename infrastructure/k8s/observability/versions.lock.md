# Offline version lock — 2026-11-29

No download, Helm install, cluster, or server operation was performed for this change.
TO-VERIFY means the coordinator must verify the upstream release, chart schema,
chart dependencies/image tags, Helm 4 compatibility, architecture and checksums,
then set `CLUSTER_VERSIONS_VERIFIED=yes`. These are explicit candidates, not
claims of releases checked online. Do not substitute `latest` or floating tags.

| Component | Pinned candidate | Status |
|---|---|---|
| k3s binary | v1.33.6+k3s1 | TO-VERIFY release and binary SHA256 |
| k3d k3s image | rancher/k3s:v1.33.6-k3s1 | TO-VERIFY image architecture/tag |
| kube-prometheus-stack | 69.8.2 | TO-VERIFY Operator CRDs, Helm 4, node-exporter namespaceOverride |
| Loki | 6.29.0 | TO-VERIFY singleBinary and structured metadata values |
| Tempo | 1.18.2 | TO-VERIFY OTLP receiver/service and retention values |
| Grafana Alloy | 0.12.5 | TO-VERIFY River syntax and API log streaming RBAC |
| OpenTelemetry Collector chart | 0.117.3 | TO-VERIFY config null-removal and security contexts |
| Collector contrib image | 0.120.0 | TO-VERIFY tail_sampling and health extension |
| KEDA | 2.16.1 | TO-VERIFY k3s/Helm compatibility |
| CSI NFS chart | v4.9.0 | TO-VERIFY chart and bundled provisioner images |
| NFS server | itsthenetwork/nfs-server-alpine:12 | TO-VERIFY arm64 support, NFSv4 root export and kernel availability in OrbStack |
| app / gateway | 2026.11.25-45893d4f2147 | supplied local image references; inspect before import |

Chart transitive images must be inspected and resolved to digests before any
production policy overlay is deployed. Existing `prod-policy` will deliberately
reject chart images that are only tag-pinned; this is a deployment prerequisite.

Metric interfaces are from CONTRACT.md and the current operational exporter.
OBS must confirm new series/stage labels (particularly end-to-end SLO stages),
OTel span attribute `load.synthetic="true"`, and the waterfall trace fixture.
Existing gateway and database monitors retain their actual native metric ports;
9108 is the app exporter interface, not the Qdrant or gateway listener.
