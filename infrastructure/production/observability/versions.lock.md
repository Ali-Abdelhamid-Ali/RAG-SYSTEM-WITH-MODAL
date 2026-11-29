# Observability image versions

Pinned tags, no `latest`. Upstream release existence checked 2026-11-29 from the
links below. **Registry manifest/digest and native configuration validation:
TO-VERIFY for every image.** This sandbox cannot resolve registry-1.docker.io
and cannot access its Docker daemon. A release page is not a manifest check.
The coordinator verifies/pulls on a build machine, records RepoDigests, scans,
exports with `docker save`, and loads on db-server before `up --pull never`.

| Image | Upstream release | Registry / runtime |
|---|---|---|
| `prom/prometheus:v3.2.1` | [v3.2.1](https://github.com/prometheus/prometheus/releases/tag/v3.2.1) | TO-VERIFY |
| `grafana/grafana:11.6.0` | [v11.6.0](https://github.com/grafana/grafana/releases/tag/v11.6.0) | TO-VERIFY |
| `grafana/loki:3.4.2` | [v3.4.2](https://github.com/grafana/loki/releases/tag/v3.4.2) | TO-VERIFY |
| `grafana/tempo:2.7.2` | [v2.7.2](https://github.com/grafana/tempo/releases/tag/v2.7.2) | TO-VERIFY |
| `otel/opentelemetry-collector-contrib:0.123.0` | [v0.123.0](https://github.com/open-telemetry/opentelemetry-collector-releases/releases/tag/v0.123.0) | TO-VERIFY |
| `grafana/alloy:v1.8.3` | [v1.8.3](https://github.com/grafana/alloy/releases/tag/v1.8.3) | TO-VERIFY |
| `prom/mysqld-exporter:v0.16.0` | [v0.16.0](https://github.com/prometheus/mysqld_exporter/releases/tag/v0.16.0) | TO-VERIFY |
| `oliver006/redis_exporter:v1.69.0` (two instances) | [v1.69.0](https://github.com/oliver006/redis_exporter/releases/tag/v1.69.0) | TO-VERIFY |

Qdrant already has an authenticated Prometheus endpoint; its image remains
owned/pinned by the base Compose file. No additional Qdrant exporter image.
These pins preserve the existing Prometheus/Grafana baseline; they do not assert
that these are the newest releases or have passed a current vulnerability scan.
