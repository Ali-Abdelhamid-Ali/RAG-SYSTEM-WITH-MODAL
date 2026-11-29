# Kubernetes manifests — PREPARED, NOT APPLIED

These manifests replace the legacy Kubernetes draft with the current production
Compose contract (`infrastructure/production/compose.yml`). Production continues
running Compose. This change creates no cluster, deploys no workload, changes no
university service, and makes no model call. The staging overlay is a standalone
Kubernetes configuration, with no connection to the university's forbidden staging
site or database. The owner must authorize any future production deployment.

## Layout and supported compositions

```text
base/                       application namespace, configs, storage, workloads, Jobs, ingress
components/
  security/                 default deny AND explicit traffic allows
  external-secrets/         ExternalSecret keys, never secret values
  stateful-data/            MariaDB, Qdrant, chat Redis, replay Redis and exporters
  external-data/            selectorless ExternalName managed data services
  autoscaling/              API/gateway HPA, dispatcher/library KEDA, replica replacements
  gateway-capacity/         fenced replica/divisor controller, Ready gates and owned scale CRD
  cost/                     spot preference for interruptible ingestion
  observability/            service monitors, read-only queue exporter, SLO rules
  request-rate/             optional Pods requests/s HPA and adapter installation input
  vpa/                      optional recommendations, updateMode Off
  image-policy/             optional cluster-wide digest/latest/restricted admission
  llm-d/                    standalone Envoy+EPP, co-resident SGLang models, KEDA, TLS
    Dockerfile              package the existing GPU runtime for Kubernetes
    router-values.yaml      upstream v1.0.0 chart rendering input
    router.yaml             checked-in generated chart resources with local hardening/TLS
schemas/                    GAIE/native CRD fallbacks, owned scale schema and provenance
# Third-party CRDs/operators are platform prerequisites; owned GatewayCapacity CRD is included.

overlays/{dev,staging,prod,prod-stateful,prod-request-rate,prod-vpa,prod-policy,gpu-llm-d}/
tools/validate.sh            local render + disposable Docker validation + pytest
```

| Overlay | Application | Data | Secret source | Extra requirements |
|---|---|---|---|---|
| `dev` | `rag-assistant` | StatefulSets in `rag-data` | empty Secrets, filled locally | KEDA, metrics-server |
| `staging` | `rag-assistant` | StatefulSets in same namespace | External Secrets | Prometheus Operator |
| `prod` | `rag-assistant` | external managed services | External Secrets | Prometheus Operator |
| `prod-stateful` | `rag-assistant` | optional StatefulSets instead of external services | External Secrets | CSI backups and planned singleton maintenance |
| `prod-request-rate` | extends prod | external | External Secrets | configured Prometheus Adapter |
| `prod-vpa` | extends prod | external | External Secrets | VPA CRDs/recommender |
| `prod-policy` | extends prod | external | External Secrets | Kyverno, all images resolved to digests |
| `gpu-llm-d` | extends prod | external | External Secrets | NVIDIA L40S, GAIE, llm-d router CRDs, Prometheus, KEDA |

Choose one top-level overlay per application installation. Never apply prod and
prod-stateful together: a managed alias and an in-cluster Service cannot share a
name. To combine optional components, create a site overlay over `prod` and list
the desired components; rerun all gates for that composition. Do not apply
`base` or individual components as a deployment: they intentionally require a
complete composition. `dev/data` is an implementation subdirectory, not a separate
application overlay.

## Operator prerequisites and site settings

Target Kubernetes **1.33+** and Kustomize **5.6+** (the local kubectl renderer is
v1.33.9 / Kustomize v5.6.0). The platform supplies these dependencies; application
manifests deliberately do not grant application pods permission to install cluster operators.
The deployment identity must also establish the included, project-owned
`gatewaycapacities.k8s.bdc.internal` CRD before its namespaced resource:

- a NetworkPolicy-enforcing CNI and ordinary kube-dns (or a reviewed NodeLocal DNS
  policy adjustment); namespace labels, Pod Security Admission, metrics-server;
- KEDA with `keda.sh/v1alpha1` ScaledObject/TriggerAuthentication (MySQL and
  Prometheus scalers), External Secrets Operator serving `external-secrets.io/v1`,
  and a separately configured `ClusterSecretStore/rag-secrets`;
- Prometheus Operator serving `monitoring.coreos.com/v1`, kube-state-metrics,
  Alertmanager and Prometheus. Its discovery must select the application's
  ServiceMonitor/PodMonitor/PrometheusRule objects and attach namespace/pod labels;
- a **private** ingress controller with class `nginx-internal` in
  `ingress-internal`. Its load balancer/address must be internal, its source-IP
  chain trusted, and its upstream certificates verified;
- RWX storage class `rag-rwx` supporting `fsGroup` for originals, mobile images,
  reports and the public tokenizer; an appropriate RWO default class for data
  StatefulSets. Retain storage and supply snapshot/restore and encryption policies;
- optional VPA and Kyverno for their corresponding overlays. Kyverno policy uses
  restricted v1.32, supported by the catalog schema; namespace PSA enforces v1.33;
- for GPU: NVIDIA device plugin/GPU operator, nodes labelled
  `nvidia.com/gpu.product=NVIDIA-L40S`, DCGM exporter, GAIE **v1.6.2** CRDs and
  llm-d router **v1.0.0** CRDs for InferenceObjective/InferenceModelRewrite. **LWS
  is unnecessary** for this single-host, co-resident Deployment.

The capacity controller and GPU EPP require the same reviewed Kubernetes API
endpoint allowlist. Every `192.0.2.0/24` address and `.invalid` hostname is a deliberate fail-closed
site input, not a usable production destination. Before rollout the coordinator
must edit and review these inputs together:

1. Frappe HTTPS site, assistant identity, timezone, API authority, key IDs and
   hostAliases in `base/config.yaml` and `base/workloads.yaml`. Keep the **REST**
   integration and disabled legacy/stream settings. The API signing authority must
   exactly match the URL the university proxy signs, including its port convention.
2. Private Frappe/proxy source `192.0.2.20/32`, private data IPs `.10` through `.13`,
   egress CONNECT proxy `.30:3128`, and (GPU only) Kubernetes API `.1:443` in the
   NetworkPolicies. CNI policy enforcement after Service DNAT must allow the
   actual API endpoint IP/port, including 6443 where used. Add all control-plane
   endpoints explicitly for an HA control plane.
3. The four managed DNS names in `external-data/services.yaml`, or select the
   StatefulSet overlay. Use provider-correct DSNs and TLS hostnames/CA settings;
   e.g. a TLS-managed Redis requires `rediss://`, and Qdrant's certificate hostname
   must match its configured URL. ExternalName supplies DNS only; it does not
   change authentication or emulate a TLS certificate for the local alias.
   Managed auth-replay must guarantee AOF + `appendfsync everysec`, no eviction,
   and no shared application data, matching `RAVEN_SERVICE_AUTH_REPLAY_APPENDFSYNC`.
4. Private API ingress hostname, TLS certificate/SANs (`api` for upstream
   verification, external API hostname for clients), source allowlist and trusted
   proxy header hops. Ingress controller and monitoring pod/namespace selectors
   must match the platform's actual labels.
5. Reviewed application and gateway image references. `registry.invalid` references
   fail closed until replaced with the coordinator's immutable release tag/digest
   or preloaded into each node's container runtime under that exact reference.
   Put `images:` transforms in the top-level site overlay so they cover both
   base workloads and component controllers. The application image is the existing CPU-only build. Never deploy an
   arbitrary public image as the application. Do not publish images as part of
   this manifest task. With image-policy enabled, **every** application/vendor/init
   image must resolve to a reviewed sha256 digest; no signatures or fake digests
   are fabricated here. Supply image-pull credentials separately if needed.
6. Storage sizing/class and preprovisioned public tokenizer. Mount a normal file
   `bge-m3-tokenizer.json` on `rag-public-tokenizer`; ConfigMap projection symlinks
   cannot satisfy the semantic preflight's no-symlink contract. Its reviewed
   revision and SHA256 come verbatim from Compose. The preflight verifies bytes
   before the worker starts. Preserve at least 50 GiB free in the mobile-image
   filesystem; the 100 GiB PVC is an initial sizing choice, not measured capacity.

Kubernetes cannot express Compose's `pids_limit` or `cpu_shares` per container.
Set a reviewed kubelet `podPidsLimit` that accommodates dispatcher threads and the
GPU child, and use CPU requests/limits plus PriorityClasses here. CPU/memory
requests conservatively equal the Compose limits; exporter/sidecar resources are
additional platform overhead. Disk-backed emptyDir on `/tmp` keeps OCR/PDF
scratch outside the read-only root; GPU cache and `/dev/shm` mounts are explicit.

## Secrets and initialization

Only `dev` creates Secret objects, all with **empty data maps**. Provision real
values locally through approved secret tooling, outside source control, before
starting dev pods. Empty placeholders intentionally fail closed; they are not
working sample credentials. Staging/prod use ExternalSecret mappings of remote
object/key names only. The store configuration and secret values never belong
in this tree, rendered reports, command-line arguments or chat.

The secret groups are `rag-app-env`, `rag-gateway-env`, `rag-app-files`,
`rag-api-tls`, `rag-gateway-files`, `rag-ingress-ca`, `rag-database`, `rag-qdrant`
and `rag-scaler`. Their exact key names are in the ExternalSecret resources.
`rag-scaler/mysql-connection` uses KEDA's Go MySQL DSN format, with a fully
qualified database Service name, not SQLAlchemy's URL syntax.
`QUEUE_METRICS_DATABASE_URL` uses SQLAlchemy/PyMySQL URL syntax. Give these
identities SELECT on the two queue tables only. `exporter.my.cnf` is a separate
local MariaDB monitoring account configuration; grant only the monitoring
privileges needed by mysqld-exporter, never the root credential.

The API, dispatcher, inbox and worker receive application env keys only. Modal
URLs/token and scale URL belong only to gateway. The optional legacy
`RAVEN_BRIDGE_CALLBACK_TOKEN` and `RAVEN_LMS_SYNC_PRINCIPAL` env-file keys are
intentionally absent in REST mode (also listed with reasons in the tests).
Optional LangSmith tracing stays off by absence: enabling it requires its own
approved secret references, privacy settings and explicit egress path. There is
no mandatory pseudonym-key placeholder when tracing is disabled.

The per-pod `keys-init` initContainer copies projected file secrets into a
memory-backed writable volume as UID 10001 and builds the system+internal CA
bundle. It needs no root/chown privilege. `originals-init` creates the private,
academic and spool directories on the shared volume with `fsGroup` ownership.
The gateway mounts its own keyring/TLS/CA bundle; it never receives Frappe keys.
The ingress trust secret contains `ca.crt` only. In dev the database/qdrant secret
objects must also be populated in `rag-data`. Rotate env-based keys with a
coordinated rollout; copied runtime keys are refreshed by pod restart. TLS
projected files may rotate, but uvicorn's loaded certificate still needs restart.

## Deployment ordering and rollback

Rendering never needs kubeconfig or a cluster:

```bash
kubectl kustomize infrastructure/k8s/overlays/dev
kubectl kustomize infrastructure/k8s/overlays/staging
kubectl kustomize infrastructure/k8s/overlays/prod
kubectl kustomize infrastructure/k8s/overlays/gpu-llm-d
```

**Future operator procedure, only after approval and a verified fresh backup:**

1. Review the chosen render and operator inventory; provision Secrets, storage,
   private DNS/proxy/TLS and managed services first. Verify that the university's
   proxy is the only inbound source.
2. Use Argo sync waves: namespace and owned GatewayCapacity CRD wave `-10`, configuration/secret
   provisioning and storage waves `-5`/`-4` first,
   data wave `-3`, migration and idempotent Qdrant provisioning Sync hook Jobs
   wave `-1`, application wave `0`. The hooks have bounded retries/deadlines,
   `ttlSecondsAfterFinished: 86400` and BeforeHookCreation/HookSucceeded cleanup.
   ExternalSecret Ready and data health must be part of the platform's Argo
   health customizations before progressing to the Jobs. Base Namespace creation
   must precede every namespaced object.
3. A plain `kubectl apply -k` **does not order dependencies** and ignores Argo
   hook semantics. For manual operation, establish the owned scale CRD, apply namespaces/config/secrets/PVCs,
   then selected data resources; wait for readiness, run the rendered migrate
   and qdrant-init Jobs, wait for their success, and only then apply workloads,
   controllers, policies and ingress. Install the complete security policy set
   together before making workloads reachable. Never apply default-deny alone.
4. Confirm TLS, signed replay auth, mounts, ordinary probes, daily LMS enqueue,
   queued job completion, target discovery, alerts and a restore rehearsal on
   synthetic data before routing student traffic.
5. Keep the previous image/config render and PVC snapshots. Roll back images
   through the reviewed deployment controller. Database migration rollback
   requires the labelled database backup and coordinated restoration of Qdrant
   and originals; deleting a Job is not a schema rollback. Do not prune PVCs or
   managed data during application rollback.

The GitOps application must respect controller-owned fields. Configure Argo
`RespectIgnoreDifferences=true` and these application-level ignores before
turning on automated sync (the application manifests cannot configure a separate
Argo Application on the platform's behalf):

```yaml
ignoreDifferences:
  - group: apps
    kind: Deployment
    name: gateway
    namespace: rag-assistant
    jsonPointers: [/spec/replicas]
    jqPathExpressions:
      - '.spec.template.spec.containers[] | select(.name == "gateway") | .env[] | select(.name == "GATEWAY_REPLICAS") | .value'
  - group: k8s.bdc.internal
    kind: GatewayCapacity
    name: gateway
    namespace: rag-assistant
    jsonPointers: [/spec/replicas]
  - group: ""
    kind: ConfigMap
    name: gateway-scale
    namespace: rag-assistant
    jsonPointers: [/data/replicas]
  - group: ""
    kind: ConfigMap
    name: gateway-config
    namespace: rag-assistant
    jsonPointers: [/data/GATEWAY_REPLICAS]
```

The HPA owns GatewayCapacity desired replicas; the capacity controller owns the
Deployment/divisor/settings fields above. Configure ordinary HPA/KEDA replica
ignores for api/dispatcher/library-worker/medmo as well. A manual reapply must
preserve the same ownership; never overwrite a live transition with an old
render. Change min/max policy in source and reconcile that policy, while live
capacity targets go through the custom scale resource/HPA. The deployment
controller remains responsible for image/TLS/config rollouts and storage.

The current GitHub pipeline still deploys Compose when main is updated. Nothing
here changes that routing or grants permission to push, merge, deploy, or write
on a real cluster.

## Security and traffic matrix

All application/data namespaces enforce PSA restricted. Every regular and init
container runs non-root with read-only root, `/tmp`, no privilege escalation,
dropped ALL capabilities and RuntimeDefault seccomp. Every workload has its own
ServiceAccount with token automount disabled. Ordinary application services need
**no RBAC**. The gateway capacity controller can get/patch only Deployment/gateway,
its two public settings ConfigMaps, its own custom-resource status and leader
Lease. It lists namespace pods and patches pod **status** to grant the gateway
Ready condition. Dynamic pod names prevent an RBAC resourceNames restriction on
pod status; the controller code selects only gateway pods and changes only its
own Ready gate. It cannot alter pod specifications or read Secrets. GPU EPP has
namespaced read/watch/list on pods, InferencePools and the router's model/objective
CRDs. Both processes receive short-lived explicitly projected API tokens;
ordinary gateway, Envoy and model containers receive none.
No role grants Secret access or cluster-admin. CNI API egress is explicit.

Default-deny ingress+egress is present **with** the complete allow set in every
application overlay. Data policies work across dev's namespace boundary:

| Source | Destination | Allowed traffic |
|---|---|---|
| university private proxy / private ingress controller | API | TLS 8443 only |
| api, dispatcher, inbox, worker | gateway | TLS 8443 |
| app processes / migration / LMS enqueue / read-only exporter | own MariaDB | 3306, exact selectors |
| API, dispatcher, inbox | chat Redis | 6379 |
| signed verifiers incl. gateway | auth-replay Redis | 6379 |
| library consumers / qdrant-init | Qdrant | 6333 |
| app REST clients | university Frappe private address | HTTPS 443 |
| gateway | approved private CONNECT egress proxy | 3128 |
| Prometheus | explicitly monitored pods | metrics ports, token or TLS as appropriate |
| app pods | kube-dns | UDP/TCP 53 |
| KEDA operator | own MariaDB | 3306, scaler SELECT identity |
| GPU gateway | standalone llm-d Envoy | TLS 8443 |
| EPP/Envoy | co-resident model wrapper | 8080; EPP also reads Kubernetes API |
| gateway capacity controller | Kubernetes API | exact control-plane IP/port; namespaced RBAC |

Standard NetworkPolicy cannot safely allow an elastic Modal hostname by DNS.
The gateway's `HTTPS_PROXY` and `NO_PROXY` route external upstream calls through
a **platform-owned CONNECT proxy**, whose destination allowlist must permit only
the approved Modal HTTPS hosts and block private/link-local/metadata destinations.
There is no unrestricted `0.0.0.0/0` egress. The platform must also allow the KEDA
operator's DNS/SQL/Prometheus connections from its own namespace and the ingress
controller's API/secret access; application policies cannot configure those
operator namespaces. No app pod has a path directly to Modal. The GPU overlay
removes the Modal proxy NetworkPolicy and Modal URL secret mappings entirely.

`image-policy` enforces digest references, forbids latest and applies restricted
pod validation. Digest admission is the selected alternative in the requested
signed/digest rule; signature verification needs an actual organizational trust
root and is not represented by a fake public key. Namespace PSA remains active
without Kyverno.

## Scaling, scheduling and disruption

- API: CPU HPA 2–8 replicas at 700m average CPU per pod, one uvicorn process per pod. Optional
  `prod-request-rate` adds Pods requests/s at 10/pod; first merge the shipped
  adapter rules into the installed Prometheus Adapter configuration and verify
  the custom metrics API. Creating its ConfigMap does not configure an existing
  adapter automatically. The HPA uses the larger recommendation of CPU/rate. Absolute CPU demand
  avoids a GIL-bound process needing >1 core to reach 70% of a 2-core request.
- Dispatcher: KEDA SELECT over open `rag_chat_jobs`, floor 1 / ceiling 4,
  target 48 open jobs per replica. `base/dispatcher-scale.yaml` derives the initial
  Deployment count and KEDA minimum from its `replicas` key and the ceiling from
  `max-replicas`. Processing/generating/delivery rows remain in
  the signal, protecting active work during low arrival periods. The Compose
  96 concurrency is per dispatcher; total DB pool use and GPU capacity must be
  budgeted for the configured ceiling before rollout. Leases/SKIP LOCKED/fences
  allow concurrent processes. Scale thresholds are initial policy, not a load
  measurement or a new claim of 3500-question capacity.
  `database-capacity` distributes the original 200-connection budget: API
  pool/thread count 5 per pod, dispatcher pool 10 per pod, overflow zero.
  Inbox's existing 5+10 and worker's 1+0 are explicit. At configured maxima,
  `(8*5 + 4*10)*2 + 15 + 1 + 20 = 196 <= 200`: the factor of two includes
  old draining API/dispatcher processes while a replacement generation starts;
  Recreate inbox/worker do not overlap. Twenty reserved connections cover
  exporters, scaler queries, LMS enqueue/migration/health and operators. Tests
  enforce this envelope across every overlay. These are deliberate Kubernetes
  capacity overrides of Compose's per-process pool/thread settings, without
  changing SQL/auth/library semantics or raising the database's memory budget.
  Changing replica ceilings or pool sizes requires updating and checking the
  same connection envelope. This is a conservative reservation, not a throughput
  measurement or permission to stack multiple concurrent rollout generations.
- Library worker: KEDA SELECT over `rag_library_jobs` **pending + processing**,
  zero floor and one ceiling. Recreate prevents overlap. An **independent
  CronJob** checks only database scheduling metadata every five minutes. It
  calls the existing `ensure_periodic_lms_sync` interval/busy guards with the
  Compose `RAVEN_LMS_SYNC_INTERVAL_SECONDS=86400`; it does not force an operator
  full-sync command or read the LMS on each check. Thus daily work is queued
  independently of a sleeping worker, without a duplicate full sync each time
  the worker is active. Polling the due timestamp also survives DST shifts,
  restart/time-of-day drift and a missed calendar window: the next successful
  metadata check queues an overdue daily reconciliation. The job is Forbid,
  has a bounded missed-start deadline, and prints no database error details.
  KEDA's SQL trigger wakes the worker from that durable row and retains it while
  pending/processing work remains; no cron warm window is necessary. The worker
  keeps its original interval/busy guards when it is active. Failed scaler reads
  fall back to one worker. Shutdown has the Compose 60-second grace; interrupted
  work recovers through its 720-second lease/fence. The 900-second scaler cooldown
  avoids idle shutdown during normal short provider waits. No daily LMS scheduler
  is hidden solely inside a process that can remain at zero.
- Gateway: CPU HPA **2–8** at 700m average CPU, with optional requests/s, targets the project-owned
  `k8s.bdc.internal/v1alpha1 GatewayCapacity/gateway` scale subresource. Its status
  selector points to the real gateway pods, so native HPA CPU/Pods metrics work.
  `base/gateway-scale.yaml` is the initial source of Deployment replicas,
  GATEWAY_REPLICAS, GatewayCapacity desired replicas and the public settings
  ConfigMap. Its min/max keys also derive the HPA bounds and controller ceiling.
  One uvicorn process runs per pod; never scale the Deployment independently.
  The controller keeps these steady-state counts/divisors in agreement and
  sequences transitions without multiplying the global concurrent budgets:
  - **Up:** raise the divisor, wait for all old pods to adopt it, then add replicas.
  - **Down:** reduce replicas, wait for excess/terminating processes to disappear,
    then lower the divisor on the remaining pods.
  - The `k8s.bdc.internal/gateway-admitted` readiness gate grants each new pod
    Service traffic only when the sum of all live allocations `sum(1/divisor)`
    stays <=1. Already-admitted, unhealthy or terminating pods retain their share
    until their Pod objects disappear. This covers extra draining processes that
    Kubernetes can keep even with maxSurge=0. Fresh pods cannot use an old pod's
    allocation while it is still draining. Existing global 400/100 budgets and
    signed wire contracts are preserved; local rate windows still have their
    ordinary process-restart semantics.
  - A precreated **90-second namespaced Lease**, optimistic resourceVersion
    patches and a 30-second write deadline fence the singleton reconciler. API
    errors pause mutations. If it is unavailable, admitted pods keep serving;
    new pods stay unready and scaling waits. Readiness grants, mixed old/new
    divisors, graceful deletion, reversed targets, SQL metrics failures and a
    competing lease holder are exercised with synthetic state/API tests.
  - The controller never writes the HPA target and never accesses credentials
    through Kubernetes API. It mounts only its short-lived API token and a
    separate metrics credential. Its Deployment is Recreate, with a singleton
    PDB; routine upgrades may pause scaling for the leader-lease handoff.
- Raven inbox: exactly one replica/Recreate, with its existing database cursor
  lease as a second line of leader safety. No Kubernetes leader-election RBAC.
- Critical priority for serving/dispatcher/data stores; batch priority for worker/LMS/GPU.
  Host/zone spreading and preferred pod anti-affinity reduce correlated failure.
  Worker prefers labelled spot nodes, tolerates their taint, and can fall back
  to ordinary capacity when spot is unavailable. Its durable lease makes
  interruption recoverable. VPA `Off` supplies recommendations only; no
  competing automatic updates alongside HPA/KEDA.

Liveness/startup/readiness mirror Compose's local health commands. In particular
worker/dispatcher/inbox probes detect process existence, **not a hung work loop**;
queue-age and exporter alerts cover that limitation. Gateway probes use only
`/healthz`; upstream readiness probing would keep sleeping GPUs billable.
API/gateway/dispatcher drain for 660 seconds, inbox/worker for 60, MariaDB for
120. preStop adds a five-second endpoint-removal delay inside the grace budget.

All Deployments have a PDB. API/gateway/exporter keep one available. Dispatcher
and the interruptible worker allow one disruption, recovering through durable
leases. Data stores, inbox, capacity controller and EPP are intentional singletons with minAvailable
1: planned node drains must coordinate their outage. Their per-object
`ignore-check.kube-linter.io/pdb-min-available` annotations document exactly this
exception; no lint check is disabled globally. `AlwaysAllow` permits eviction
of unhealthy pods. PDBs govern voluntary evictions, not Deployment rolling
updates or loss of a spot node. In-cluster StatefulSets are development/synthetic
staging or an explicit operator choice, not an invented HA database cluster.

Descheduler is optional and deliberately not deployed. If the platform enables
it, honor PDBs and priorities, exclude active ingestion/GPU pods, and start with
a dry run of topology/anti-affinity policies. Forced evictions would discard
expensive GPU caches and complicate singleton maintenance.

## Monitoring and dashboards

ServiceMonitor resources cover all five app services plus queue/capacity controllers and
in-cluster data services. `/metrics` for CPU app processes uses the existing
private exporter on 9108 and a >=32-byte bearer credential. Gateway scrapes use
8443 with CA verification. MariaDB/Redis sidecars export metrics on 9104/9121;
Qdrant uses its native 6333 endpoint and API credential. Managed data monitoring
belongs to the provider/platform; in prod the in-cluster store monitors simply
have no selected backing pods. Dev omits Prometheus dependencies by default;
its data namespace needs a separately placed monitor/credential if monitoring
is enabled there.

The queue exporter holds a SELECT-only credential and reads counts/oldest ages,
with bounded SQL and socket timeouts, bounded concurrent HTTP clients and no
identifiers/content in labels or error logs. It stays up independently of scaled
workers, exposing scrape failure rather than pretending a failed query means an
empty queue. Stage metrics and queue gauges come from actual code/table names. Held
`uncertain` chat jobs remain in the exporter age signal for operator attention,
while KEDA counts actionable/active jobs and never retries uncertain work.
Alerts cover acceptance-to-delivery question p95 >10s, errors >1%, durable queue depth/age,
gateway breaker/5xx, daily enqueue failures, metrics health, and backup freshness.
Question SLOs read the queue's accepted_at/completed_at timestamps, delivered
answers and terminal failures in the last five minutes. The p95 uses the newest
5000 delivered answers (enough for the 3500-question target); truncation has its
own alert. Empty successful windows report zero, while failed reads report
scrape_success=0. Stage histograms remain available for component diagnosis. GPU rules cover DCGM XID errors, KV occupancy and
startup stalls. Backup tooling must emit
`rag_backup_last_success_timestamp_seconds{application="rag-assistant"}` only
after a verified snapshot/restore check; missing data itself alerts. A rule does
not create or prove a backup.

Required dashboards: acceptance-to-completion latency/error by channel (without
student labels), queue depth/oldest/deadline headroom, SQL connections/pool wait,
Redis memory/nonce persistence, Qdrant health/storage/latency, gateway admission
and breaker/TTFT by pool, KEDA/HPA desired/ready pods, gateway capacity/divisor/reconcile health, and cold-start delay, GPU KV/
queue/cache-hit/tokens/DCGM, requests vs limits/VPA recommendations, spot churn,
PVC free capacity and verified backup age/restore status. Calibrate alert windows
and page routing on synthetic staging load before student traffic.

## Optional llm-d GPU backend

`gpu-llm-d` is a separate complete overlay and **is not included by default in
prod**. The route is CPU application → our signed TLS gateway → standalone
TLS Envoy/EPP → InferencePool-selected co-resident model pod. An InferencePool
is an API object, not a DNS endpoint: gateway URLs point to `https://medmo-epp:8443`,
whose Envoy delegates endpoint choice to EPP for pool `medmo`.

The GPU pod runs the project's existing contract-preserving wrapper, which
starts SGLang on loopback 8000 and exposes the wrapper on 8080. This keeps
MedMO-8B-Next-FP8, **BGE-M3 dense+sparse hybrid** and bge-reranker-v2-m3 together
on **one L40S per replica**. A generic embedding service would lose the hybrid
and grouped-rerank contract. The Dockerfile packages the existing GPU runtime;
its dependencies match the current Modal Dockerfile. Build/sign it from the
repository root through the coordinator and set the reviewed resulting image.
The upstream recipe uses SGLang v0.5.22; our existing runtime stays v0.5.19-cu129
because its flags, vision preprocessing and model contracts are pinned there.
No serving upgrade is silently mixed into a Kubernetes migration.

Prepopulate the read-only RWX weights PVC with exactly:

```text
/weights/medmo/MedMO-8B-Next-FP8/    including its .prepare2.json contract receipt
/weights/rag/source/bge-m3/          including pinned Hugging Face download metadata
/weights/rag/source/bge-reranker-v2-m3/  including pinned download metadata
```

Preserve the existing model_contract.json revisions and source quantization/
vision receipt. No startup download, quantization, re-embedding or paid model
measurement is performed by this manifest change. Caches and serving vision
overlay live under writable `/tmp`; `/dev/shm` is bounded at 8 GiB. The model pod
has `nvidia.com/gpu: 1`, nodeSelector L40S, CPU 8 and memory 32 GiB as initial
scheduling reservations pending measurements.

All `burst-3500` fields are copied from `profiles.py` and asserted by tests:
max inputs 320, target 86, max containers 4, SGLang max running/graphs 128,
explicit graph batches 1/2/4/8/16/24/32/48/64/96/128, lpm, direct rerank,
parallel_cpu preload and queue 400. `QueryRuntime.sglang_command()` translates
settings into the already verified flags. TP=1, static memory fraction=.75,
context=32768, automatic KV dtype, embedding/rerank max length=8192 remain the
reviewed runtime settings; FP8 KV or new memory fractions require model replay
measurements and are not assumed safe.

The router uses its documented **request-format-agnostic passthrough parser**,
active-request/session-affinity scoring and in-flight demand producer so all
custom wrapper routes can share the same pool without a fake model parser.
This trades prompt-prefix-aware routing for preservation of the existing
multi-route wire contract. It does not claim the H100/Qwen baseline calibration
for this 8B/L40S deployment. Router metrics are behind NetworkPolicy; only its
self-signed ephemeral metrics TLS scrape skips hostname verification. Gateway
and model-facing TLS verification remain independent and explicit.

KEDA scales the model Deployment 0–4 using the documented EPP
`llm_d_epp_inflight_requests` signal (target 48). An additional SELECT over open
chat/library jobs **wakes the pool from zero before the dispatcher's readiness
gate can block dispatch**. An in-flight gauge alone cannot do that. Active SQL
jobs also retain capacity through a cold start; 900-second cooldown and bounded
scale-up damp startup overshoot. Modal scale hints are disabled in the dispatcher.
Flow Control queue buffering is not enabled, and no unsupported queue metric is
invented: the existing durable SQL queue owns the wait/retry/deadline semantics.
The zero fallback for an empty EPP series is safe only alongside the independent
SQL trigger; scraper/queue alerts expose metric failure.

`rag-router-tls` needs a certificate with `medmo-epp` SAN, trusted by the gateway's
CA bundle. `rag-llmd-client/MODAL_PROXY_TOKEN` supplies the existing gateway's
required non-empty backend credential without using Modal URLs; the local
runtime's authorization boundary is its exclusive NetworkPolicy path from the
router, not a claim that it validates a Modal cloud token. Gateway still performs
its ordinary signed caller authentication.

**Not adopted:** P/D disaggregation, LWS/DisaggregatedSet and NIXL/RDMA transport.
An 8B model fits one L40S; splitting prefill/decode adds interconnect, KV-transfer
and lifecycle cost before a measured bottleneck justifies it. WVA and parallel
Prometheus-Adapter GPU autoscaling are not deployed; KEDA alone owns that HPA.
A real GPU cluster is still needed to prove driver/device visibility, mounted
quantization/vision receipts, non-root SGLang startup, EPP routing/metrics,
first-request activation, cold-start deadlines, recovery and output parity.
All their manifests are present and statically validated; no live result is
claimed.

### Upstream sources read on 2026-11-25

- [llm-d release-1.0 env.sh](https://raw.githubusercontent.com/llm-d/llm-d/release-1.0/guides/env.sh):
  GAIE **v1.6.2**, router chart/EPP **v1.0.0**, optional LWS **1.0.0**.
- [SGLang overlay](https://raw.githubusercontent.com/llm-d/llm-d/release-1.0/guides/optimized-baseline/modelserver/gpu/sglang/base/kustomization.yaml),
  [SGLang patch](https://raw.githubusercontent.com/llm-d/llm-d/release-1.0/guides/optimized-baseline/modelserver/gpu/sglang/base/patch-sglang.yaml),
  [single-host recipe](https://raw.githubusercontent.com/llm-d/llm-d/release-1.0/guides/recipes/modelserver/base/single-host/default/decode-deployment.yaml),
  [release image component](https://raw.githubusercontent.com/llm-d/llm-d/release-1.0/guides/recipes/modelserver/components/images/gpu-sglang/release/kustomization.yaml).
- [router base values](https://raw.githubusercontent.com/llm-d/llm-d/release-1.0/guides/recipes/router/base.values.yaml),
  [optimized values](https://raw.githubusercontent.com/llm-d/llm-d/release-1.0/guides/optimized-baseline/router/optimized-baseline.values.yaml).
  The actual standalone chart was read/rendered from
  `oci://ghcr.io/llm-d/charts/llm-d-router-standalone:v1.0.0`, OCI digest
  `sha256:c1d1af55382ef1097188d188070385c6de02b771f34681678e658a59e975024c`.
  Local changes add restricted contexts, projected API access, /tmp, probes,
  PDB, single-active routing and TLS; no Helm command runs during kustomize.
- [GAIE v1.6.2 v1-manifests.yaml](https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/v1.6.2/v1-manifests.yaml):
  **`apiVersion: inference.networking.k8s.io/v1`, `kind: InferencePool`**, verified
  from the served/storage v1 CRD. See `schemas/README.md` for exact provenance.
  `EndpointPickerConfig`'s **`llm-d.ai/v1`** is a config-file type from the router
  chart, not a made-up Kubernetes CRD.
- [KEDA/EPP architecture](https://raw.githubusercontent.com/llm-d/llm-d/release-1.0/docs/architecture/autoscaling/keda-epp.md),
  [KEDA MySQL scaler](https://keda.sh/docs/2.18/scalers/mysql/),
  [ExternalSecret v1 API](https://external-secrets.io/v0.19.2/api/externalsecret/).

## Repeatable static gates and acceptance limits

```bash
PYTEST_PYTHON="/Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/.venv/bin/python" \
  infrastructure/k8s/tools/validate.sh
```

The script renders **every top-level overlay**, runs kubeconform **-strict** with
Kubernetes 1.33/default + Datree CRD catalog + the source-derived GAIE/native CRD fallbacks and locally defined scale schema,
runs kube-linter defaults plus explicit security/RBAC checks, and runs the
pytest deployment contracts. Official Docker validator images are pinned by
observed digest in the script; nothing is installed on the host. Logs and
rendered non-secret manifests live in ignored `.validation/`. Each lint run
sees one overlay, preventing duplicate identities from unrelated environments
from distorting checks. No missing schema is ignored. Source file changes must
rerun this script, including optional overlays.

These gates prove render/schema/policy contracts, not node storage permissions,
operator reconciliation, private network inventory or performance. A platform
operator must verify its own infrastructure before deployment. Live workload
or GPU behavior is not asserted by offline pytest. The capacity controller is infrastructure code; it does not monkey-patch
application admission or require application-image changes. Its custom scale
API is defined and validated locally, separately from the verified upstream
GAIE APIs.


### Validation snapshot — 2026-11-25

All eight complete overlays passed the local renderer and strict schema checks:

| Overlay | Valid resources | Invalid / errors / skipped | kube-linter |
|---|---:|---|---|
| dev | 114 | 0 / 0 / 0 | No lint errors found! |
| gpu-llm-d | 131 | 0 / 0 / 0 | No lint errors found! |
| prod-policy | 105 | 0 / 0 / 0 | No lint errors found! |
| prod-request-rate | 105 | 0 / 0 / 0 | No lint errors found! |
| prod-stateful | 124 | 0 / 0 / 0 | No lint errors found! |
| prod-vpa | 108 | 0 / 0 / 0 | No lint errors found! |
| prod | 104 | 0 / 0 / 0 | No lint errors found! |
| staging | 124 | 0 / 0 / 0 | No lint errors found! |

`110 passed in 2.22s` and `ALL K8S STATIC GATES PASSED`.
Validators: kubeconform v0.8.0, kube-linter 0.8.3; images pinned in the script.
The per-object singleton-PDB and custom-scale-target linter annotations are the
only documented exceptions. Neither missing schemas nor security checks were
globally disabled. No git command, cluster operation or live GPU call was run.

## Local k3s and server shadow — prepared 2026-11-29

`overlays/local-k3s` composes stateful data, security, autoscaling, the capacity
controller, existing application observability, `observability-stack`, and `local`.
`server-shadow` uses a separate `rag-shadow` namespace, independent synthetic
credentials/data and quotas; it is documentation/preparation only until the owner
explicitly authorizes server installation. Existing Compose stays in place.

See [Arabic local handoff](../../tools/cluster/README.ar.md) and
[server handoff](../../tools/cluster/server/HANDOFF.ar.md) for exact ordering,
secrets, image imports, migration gates, smoke, chaos, backup and rollback.
The new stack is also included in staging/prod/prod-* compositions; the old
`observability` component remains the sole owner of existing app/data monitors.
Chart inputs and outstanding upstream checks are in
[versions.lock.md](observability/versions.lock.md). HelmChart CRs require the k3s
Helm controller; other clusters must install the same pinned inputs with Helm/GitOps.

Application and ordinary monitoring namespaces retain PSA restricted. Kernel NFS
is isolated in `rag-storage` and node-exporter in `monitoring-nodes`, each with an
explicit privileged infrastructure exception. NFS CSI in kube-system provisions
`rag-rwx`; local-path supplies RWO. Neither is production HA/DR storage.
Only the coordinator runs or downloads these components. Placeholder fake sources
fail closed until copied from LOAD using `tools/cluster/sync_fakes.py`; this staging
step preserves the default Kustomize root-only loader without editing LOAD files.
