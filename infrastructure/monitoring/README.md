# Private local monitoring

This is an opt-in overlay for the isolated API compose stack. It does not deploy
anything automatically or call models. Existing SafeStageTimer terminal events
feed bounded-label counters and histograms in each process. One application
process per container is required; workers expose their own target.

Set `RAG_MONITORING_DIR` to the absolute directory containing this README, and
`RAG_METRICS_SECRET_FILE` / `RAG_GRAFANA_SECRET_FILE` to absolute paths of separately
generated secret files (at least 32 random ASCII characters; mode 0600). Never
commit these files or reuse service signing credentials. Set `RAG_MONITORING_UID`
to their numeric non-root owner UID (`id -u`). The offline storage initializer
sets monitoring volume ownership and copies the metrics token into a separate
volume owned by API UID 10001, mode 0400; applications mount this read-only.
Keep this UID fixed for persistent volumes. Merge `compose.yml` last
with the existing isolated overlays using their original project directory.
Rebuild API and worker images before enabling. The library profile must be active
or its target deliberately reports down. Do not publish port 9108. Prometheus is
loopback-only on 19090 and Grafana on 13000 (login required). Docker network peers
must still present the bearer token. Prometheus/Grafana run as that secret-owner UID. API UID 10001 uses the separate
copy; secret rotation requires rerunning the initializer and recreating readers.
The additional UI bridge permits loopback publication on Docker versions that
suppress published ports for internal-only networks. Disable by removing this overlay and recreating the
application services; histories in the monitoring volumes are retained.

The four provisioned dashboards cover questions, RAG, ingestion and process
resources. Stage duration is the measured stage, not automatically total question
latency. Events are not unique requests. Missing series are not zero values.
The exporter uses monotonic stage durations, caps active connections at eight,
times out sockets after three seconds, and closes its listener at shutdown.
CPU/process RSS are process metrics; they do not represent GPU memory, database
health or queue backlog. GPU/KV, durable queue age, citation correctness and
per-request TTFT need additional instruments and are not fabricated here.

## Target down

Check whether the expected container/profile is running, the image includes the
exporter, the private port is reachable, and credentials/mount permissions match.
Read the Prometheus target error without copying secrets. Do not restart a
possibly in-flight generation just to restore monitoring. No public metrics URL
or wildcard host publication is required.

## Stage failure

Inspect the failed fixed stage label and bounded time window, then correlate with
existing authorized local operational logs. Do not paste student text in an alert.
Check the dependency involved and retain the failed request evidence. Repair the
cause and run the affected regression; never regenerate an uncertain paid job.

## Gateway

Job `model-gateway` discovers every gateway replica by DNS (`dns_sd_configs`,
type A, port 8000): `raven-isolated-query-gateway` (two replicas, `local-query`
profile) and `raven-isolated-gateway` (ingestion). Each replica is its own
target because admission, queue depth and circuit state are per process; sum
across replicas for a global view. A gateway whose profile is not running
contributes no target. Prometheus joins `raven-isolated` for this. The GPU-free
variant has no gateway job because that overlay disables the gateway.

Series (labels are closed vocabularies; `pool` is a `+`-joined route set, never
a URL; `tenant` is a service key ID, capped at 16 per process; no student data):
`gateway_pool_inflight{pool,priority}`, `gateway_pool_queue_depth{pool}`,
`gateway_pool_capacity{pool,limit}`,
`gateway_admission_refusals_total{pool,priority,reason}` (429/503 by class),
`gateway_circuit_state{pool}` (0 closed, 1 half-open, 2 open),
`gateway_circuit_transitions_total{pool,state}`,
`gateway_fallbacks_total{pool,policy,reason}`, `gateway_upstream_ready{pool}`,
`gateway_tokens_total{tenant,route,kind}`,
`gateway_unmetered_responses_total{route}`,
`gateway_time_to_first_token_seconds{pool,priority}`,
`gateway_inter_token_seconds{pool}`, plus the original request, upstream,
cold-start, in-flight, latency and paid-reservation series.

TTFT is gateway receipt to the first content-bearing SSE event; inter-token is
the gap between content-bearing events as seen at the gateway (events that
arrive in one transport read are observed with ~0 gap). Embedding and rerank
upstreams return no `usage`, so they show as unmetered, not as zero tokens.

Circuit open: the pool is refused fast with `503 not-dispatched`; check
`gateway_upstream_ready` and the upstream itself before anything else, and never
restart a possibly in-flight generation to clear it. Interactive refusals mean
students were turned away before dispatch: check `reason` (`pool_capacity`,
`queue_timeout`, `rate_limit`, `circuit_open`) and whether batch load is
holding the pool.

## Validation and acceptance

Python tests cover label privacy, timing and the actual localhost HTTP auth path.
Before activation run `promtool check config /etc/prometheus/prometheus.yml` and
`promtool check rules /etc/prometheus/alerts.yml` using the pinned image. Validate
the merged compose with `docker compose ... config --quiet` (avoid printing the
resolved configuration). Then verify all three scrape targets and four dashboards.
Induce a synthetic stage failure and a stopped disposable target to verify the
rules. Alerts are available in Prometheus/Grafana locally; no external notification
receiver is configured. Image tags are reproducible version candidates, not an
assertion of vulnerability scanning or runtime compatibility. See `.cache/monitoring-smoke/` receipts for staged checks. Production-stack activation,
external notification delivery and image scanning remain acceptance gates.

### Staged validation receipt (2026-10-04)

`receipt-1791105721.json` records real pinned Prometheus/Grafana containers:
production config/rules passed promtool, three synthetic service-labelled scrapes
were up, all four dashboard UIDs were provisioned, datasource health was OK,
a synthetic rerank failure fired RagStageFailures, and stopping its exporter fired
RagMetricsTargetDown after the unchanged two-minute hold. Scrape/evaluation
intervals alone were shortened to one second for this controlled test. These
three targets intentionally shared one disposable exporter; they are not proof
that the actual API/dispatcher/library containers have been rolled out.

The first failed receipt is retained: Docker 29 did not publish ports from an
internal-only network. The UI network amendment addresses that failure. The UID
receipt independently proves the existing API image (UID 10001) can read the
mode0400 copied token. Temporary containers, networks, volume and secret files
were removed; no existing application container was reconfigured.

### Actual GPU-free API activation

Merge `gpu-free.compose.yml` after this monitoring overlay and the isolated
GPU-free API overlay. It selects `prometheus.gpu-free.yml` (only the actual API;
disabled workers are omitted), places Prometheus on the offline application
network plus its own UI bridge, and places Grafana only on the monitoring bridge.
The API remains offline-only with no published ports or working model endpoint.
Persistent data mounts use `nocopy` so Docker cannot overwrite initializer UID
ownership during first image attachment.

The local activation receipt is `.cache/monitoring-live/activation.json`; its
verification proves actual exporter 401/401/200, API target up, four dashboards,
and datasource OK. Credentials are retained mode0600 only under the private
cache; `runtime.env` contains paths/UID for subsequent image recreates. This
activation does not claim worker/GPU telemetry or a successful generated answer.

## Dedicated-VM A0 production

The existing `compose.yml` is a legacy **isolated-development** overlay, not an
A0 production stack. For the new VM use production/compose.yml and
`prometheus.production.yml` as the scrape contract after WP3/4 wire their
metadata-only metrics. Do not attach the extraction sandbox to a metrics
network or mount it a metrics token. Only the trusted writer exports indexing
metadata. Closed labels only: no resource titles, owners, questions or chunks.
Budget monitoring separately from the 48GiB steady content-service envelope.
Never publish Grafana/Prometheus on a public or student-facing address.
