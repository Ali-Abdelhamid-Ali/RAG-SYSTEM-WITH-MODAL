# Generation Server

[Deployment policy and integration contract](../../../infrastructure/modal/README.md)
are authoritative. `deployment.py` registers only the authenticated university
Modal `Server`; `generation_http.py` starts SGLang and exposes generation only.
`config.py` reads the shared manifest and refuses serving overrides that drift
from its resource, digest or concurrency policy.

The old co-resident `runtime.py`, `http_server.py`, `providers.py` and their
observability helpers are retained for migration/regression tests. They are
never started by deployment or `prepare2`. No BGE/reranker Volume is mounted.

The approved image must contain this package and its pinned content manifest.
Startup verifies every recorded weight/tokenizer file before HTTP readiness.
Runtime supplies no provider fallback, tools, prompt persistence, snapshots or
streaming. Model quality, GPU fit, image compatibility, throughput and live
residency still require an approved account-level acceptance run.
