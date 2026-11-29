# كتالوج tools والبنية التحتية

## الفهرس

- [النطاق والإحصاء](#النطاق-والإحصاء)
- [المجلدات](#المجلدات)
- [Workflows](#workflows)
- [شجرة الملفات](#شجرة-الملفات)

## النطاق والإحصاء

- المصدر: `git ls-files` للأنماط المحددة؛ **184 ملفًا** متتبعًا ضمن النطاق الحالي.
- لكل ملف مساره الكامل يمثل ورقة الشجرة؛ المجلدات ومساراتها الوسيطة مفصلة أعلاه. رُوجعت الملفات الأصغر من 100KB، والكبيرة بالبحث عن التعريفات والإعدادات والمقاطع ذات الصلة. تُستخرج أسماء المتغيرات فقط من ملفات `.env*`؛ لا تُدرج القيم، ولا تُقرأ ملفات الأسرار أو المفاتيح.
- عند عدم كفاية الدليل، المدخلات والمخرجات والأمر «غير مؤكد»؛ لا يعني ذلك عدم وجودها. الملفات الثنائية لا تُقرأ كنصوص.

## المجلدات

- `infrastructure/production/`: عقد الإنتاج في `infrastructure/production/RUNBOOK.md:1` و`:6`؛ تشغيل Compose وإجراءات الإصدار والرجوع مفصلة في Runbook.
- `infrastructure/k8s/`: manifests مجهزة؛ يستمر الإنتاج على Compose حسب `infrastructure/k8s/README.md:1` و`:3`، وترد أداة التحقق في `infrastructure/k8s/README.md:34`.
- `.github/`: CI وdeploy وفق `.github/workflows/ci.yml:1` و`.github/workflows/deploy.yml:1`.

- `.github/` — يضم 8 ملفًا متتبعًا؛ من محتوياته `.github/.gitleaksignore`، `.github/PIPELINE.md`، `.github/gitleaks.toml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `.github/scripts/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `.github/scripts/check_workflows.py`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `.github/workflows/` — يضم 3 ملفًا متتبعًا؛ من محتوياته `.github/workflows/checks.yml`، `.github/workflows/ci.yml`، `.github/workflows/deploy.yml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `design/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `design/bridge/STAGING-HANDOFF.ar.md`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `design/bridge/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `design/bridge/STAGING-HANDOFF.ar.md`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/` — يضم 164 ملفًا متتبعًا؛ من محتوياته `infrastructure/ci/allowed-actors.example`، `infrastructure/ci/deploy.sh`، `infrastructure/ci/e2e-known-failures.example`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/ci/` — يضم 10 ملفًا متتبعًا؛ من محتوياته `infrastructure/ci/allowed-actors.example`، `infrastructure/ci/deploy.sh`، `infrastructure/ci/e2e-known-failures.example`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/fastapi_modal_local/` — يضم 3 ملفًا متتبعًا؛ من محتوياته `infrastructure/fastapi_modal_local/RUNBOOK.ar.md`، `infrastructure/fastapi_modal_local/compose.runtime.yml`، `infrastructure/fastapi_modal_local/compose.vendor.yml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/` — يضم 84 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/.gitignore`، `infrastructure/k8s/README.md`، `infrastructure/k8s/base/config.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/base/` — يضم 10 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/base/config.yaml`، `infrastructure/k8s/base/dispatcher-scale.yaml`، `infrastructure/k8s/base/gateway-scale.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/` — يضم 48 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/autoscaling/database-budgets.yaml`، `infrastructure/k8s/components/autoscaling/enqueue_lms.py`، `infrastructure/k8s/components/autoscaling/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/autoscaling/` — يضم 4 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/autoscaling/database-budgets.yaml`، `infrastructure/k8s/components/autoscaling/enqueue_lms.py`، `infrastructure/k8s/components/autoscaling/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/cost/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/cost/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/external-data/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/external-data/kustomization.yaml`، `infrastructure/k8s/components/external-data/services.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/external-secrets/` — يضم 2 ملفًا متتبعًا؛ من محتوياته ملفات أمثلة محجوبة القراءة؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/gateway-capacity/` — يضم 4 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/gateway-capacity/capacity.py`، `infrastructure/k8s/components/gateway-capacity/controller.py`، `infrastructure/k8s/components/gateway-capacity/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/image-policy/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/image-policy/kustomization.yaml`، `infrastructure/k8s/components/image-policy/policy.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/llm-d/` — يضم 7 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/llm-d/Dockerfile`، `infrastructure/k8s/components/llm-d/kustomization.yaml`، `infrastructure/k8s/components/llm-d/modelserver.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/local/` — يضم 8 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/local/backup.py`، `infrastructure/k8s/components/local/backups.yaml`، `infrastructure/k8s/components/local/fake_runner.py`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/local/fakes/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/local/fakes/fake_frappe.py`، `infrastructure/k8s/components/local/fakes/fake_modal.py`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/observability/` — يضم 3 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/observability/kustomization.yaml`، `infrastructure/k8s/components/observability/monitoring.yaml`، `infrastructure/k8s/components/observability/queue_metrics.py`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/observability-stack/` — يضم 7 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/observability-stack/certificate_metrics.py`، `infrastructure/k8s/components/observability-stack/certificates.yaml`، `infrastructure/k8s/components/observability-stack/dashboards.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/request-rate/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/request-rate/adapter-rules.yaml`، `infrastructure/k8s/components/request-rate/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/security/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/security/kustomization.yaml`، `infrastructure/k8s/components/security/network-policies.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/stateful-data/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/stateful-data/kustomization.yaml`، `infrastructure/k8s/components/stateful-data/stores.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/components/vpa/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/components/vpa/kustomization.yaml`، `infrastructure/k8s/components/vpa/recommendations.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/observability/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/observability/versions.lock.md`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/` — يضم 16 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/dev/data-aliases.yaml`، `infrastructure/k8s/overlays/dev/data/kustomization.yaml`، `infrastructure/k8s/overlays/dev/data/namespace.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/dev/` — يضم 6 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/dev/data-aliases.yaml`، `infrastructure/k8s/overlays/dev/data/kustomization.yaml`، `infrastructure/k8s/overlays/dev/data/namespace.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/dev/data/` — يضم 3 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/dev/data/kustomization.yaml`، `infrastructure/k8s/overlays/dev/data/namespace.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/gpu-llm-d/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/gpu-llm-d/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/local-k3s/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/local-k3s/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/prod/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/prod/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/prod-policy/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/prod-policy/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/prod-request-rate/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/prod-request-rate/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/prod-stateful/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/prod-stateful/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/prod-vpa/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/prod-vpa/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/server-shadow/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/server-shadow/kustomization.yaml`، `infrastructure/k8s/overlays/server-shadow/quota.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/overlays/staging/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/overlays/staging/kustomization.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/schemas/` — يضم 5 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/schemas/README.md`، `infrastructure/k8s/schemas/apiextensions.k8s.io/customresourcedefinition_v1.json`، `infrastructure/k8s/schemas/helm.cattle.io/helmchart_v1.json`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/schemas/apiextensions.k8s.io/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/schemas/apiextensions.k8s.io/customresourcedefinition_v1.json`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/schemas/helm.cattle.io/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/schemas/helm.cattle.io/helmchart_v1.json`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/schemas/inference.networking.k8s.io/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/schemas/inference.networking.k8s.io/inferencepool_v1.json`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/schemas/k8s.bdc.internal/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/schemas/k8s.bdc.internal/gatewaycapacity_v1alpha1.json`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/k8s/tools/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/k8s/tools/validate.sh`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/local_backend/` — يضم 3 ملفًا متتبعًا؛ من محتوياته `infrastructure/local_backend/compose.yml`، `infrastructure/local_backend/dev-identities.example.json`، `infrastructure/local_backend/seed-courses.example.json`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/modal/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/modal/README.md`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/monitoring/` — يضم 12 ملفًا متتبعًا؛ من محتوياته `infrastructure/monitoring/README.md`، `infrastructure/monitoring/alerts.yml`، `infrastructure/monitoring/compose.yml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/monitoring/dashboards/` — يضم 4 ملفًا متتبعًا؛ من محتوياته `infrastructure/monitoring/dashboards/library.json`، `infrastructure/monitoring/dashboards/questions.json`، `infrastructure/monitoring/dashboards/rag.json`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/monitoring/provisioning/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/monitoring/provisioning/dashboards/default.yml`، `infrastructure/monitoring/provisioning/datasources/prometheus.yml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/monitoring/provisioning/dashboards/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/monitoring/provisioning/dashboards/default.yml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/monitoring/provisioning/datasources/` — يضم 1 ملفًا متتبعًا؛ من محتوياته `infrastructure/monitoring/provisioning/datasources/prometheus.yml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/mvp_validation/` — يضم 7 ملفًا متتبعًا؛ من محتوياته `infrastructure/mvp_validation/Dockerfile`، `infrastructure/mvp_validation/Dockerfile.ops`، `infrastructure/mvp_validation/OPS.md`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/production/` — يضم 15 ملفًا متتبعًا؛ من محتوياته `infrastructure/production/RUNBOOK.md`، `infrastructure/production/compose.build.yml`، `infrastructure/production/compose.yml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/production/owned-lifecycle/` — يضم 5 ملفًا متتبعًا؛ من محتوياته `infrastructure/production/owned-lifecycle/G2_SUPPLEMENT.md`، `infrastructure/production/owned-lifecycle/VM_TEST_RECIPE.md`، `infrastructure/production/owned-lifecycle/rag-port-guard.service`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/production/secrets.example/` — يضم 4 ملفًا متتبعًا؛ من محتوياته ملفات أمثلة محجوبة القراءة؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/production/systemd/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/production/systemd/rag-log-archive.service`، `infrastructure/production/systemd/rag-log-archive.timer`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/qdrant/` — يضم 2 ملفًا متتبعًا؛ من محتوياته `infrastructure/qdrant/README.md`، `infrastructure/qdrant/compose.yaml`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.
- `infrastructure/raven_isolated/` — يضم 27 ملفًا متتبعًا؛ من محتوياته `infrastructure/raven_isolated/.gitignore`، `infrastructure/raven_isolated/DEV_CONSOLE.md`، `infrastructure/raven_isolated/LANGSMITH.md`؛ المسؤولية التفصيلية لكل ملف ومرجعه أدناه.

## Workflows

| الملف | triggers | jobs وما تفعله |
|---|---|---|
| `.github/workflows/checks.yml` | `workflow_call` (`:9`) | `checks`: checkout ثم `bash infrastructure/ci/run_checks.sh "$GITHUB_WORKSPACE"`؛ lint وworkflow policy وsecret scan والاختبارات على MariaDB (`:19`–`:29`). |
| `.github/workflows/ci.yml` | push باستثناء main وpull_request إلى main أو dev (`:4`–`:8`) | `checks` يستدعي workflow المشترك (`:17`–`:19`). |
| `.github/workflows/deploy.yml` | push إلى main و`workflow_dispatch` (`:10`–`:13`) | `checks` يستدعي المشترك، و`release` يعتمد عليه ويبدأ بناء bundle (`:22`–`:38`). التعليق يذكر `e2e` وrollback عند فشله (`:1`–`:5`)؛ `e2e` يعتمد على `release` ويشغّل `infrastructure/ci/e2e.sh`، وعند الفشل يشغّل rollback (`.github/workflows/deploy.yml:58`–`:72`). |

## شجرة الملفات

`tools/`: راجع [CATALOG-tools.md](CATALOG-tools.md).


### الجذر

- `.env.example` — أسماء إعدادات البيئة دون قيم: `RAVEN_SERVICE_AUTH_MODE` (`.env.example:24`)، `RAVEN_SERVICE_AUTH_ENVIRONMENT` (`.env.example:25`)، `RAVEN_SERVICE_AUTH_AUTHORITY` (`.env.example:27`)، `RAVEN_SERVICE_AUTH_KEYRING_FILE` (`.env.example:28`)، `RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL` (`.env.example:36`)، `RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP` (`.env.example:39`)، `RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS` (`.env.example:46`)، `DATABASE_CONNECTION_MODE` (`.env.example:58`)، `DATABASE_URL` (`.env.example:59`)، `DB_POOL_SIZE` (`.env.example:63`)، `DB_MAX_OVERFLOW` (`.env.example:64`)، `DB_POOL_TIMEOUT` (`.env.example:65`)، `DB_POOL_RECYCLE` (`.env.example:66`)، `MODEL_GATEWAY_URL` (`.env.example:77`)، `MODEL_GATEWAY_API_KEY` (`.env.example:78`)، `MEDMO_SERVED_MODEL_NAME` (`.env.example:79`)، `MEDMO_CONTEXT_LENGTH` (`.env.example:100`)، `MEDMO_DEFAULT_MAX_NEW_TOKENS` (`.env.example:101`)، `MAX_IMAGE_BYTES` (`.env.example:119`)، `MAX_UPLOAD_BYTES` (`.env.example:120`)، `MAX_DOCUMENT_SOURCE_BYTES` (`.env.example:122`)، `MAX_EXTRACTED_CHARACTERS` (`.env.example:123`)، `MAX_DOCUMENT_CHUNKS` (`.env.example:124`)، `MAX_EMBEDDING_BATCH_SIZE` (`.env.example:125`)، `MAX_PDF_PAGES` (`.env.example:126`)، `MAX_DIRECTORY_FILES` (`.env.example:127`)، `MAX_WEB_RESPONSE_BYTES` (`.env.example:128`)، `WEB_FETCH_TIMEOUT_SECONDS` (`.env.example:129`)، `INGESTION_TIMEOUT_SECONDS` (`.env.example:130`)، `RAG_CHUNK_TOKENS` (`.env.example:131`)، `RAG_CHUNK_OVERLAP_TOKENS` (`.env.example:132`)، `RAG_OCR_DOCUMENT_TIMEOUT_SECONDS` (`.env.example:144`)، `RAG_OCR_LANGUAGES` (`.env.example:145`)، `RAG_OCR_RENDERER` (`.env.example:146`)، `RAG_OCR_TESSERACT` (`.env.example:147`)، `QDRANT_TIMEOUT_SECONDS` (`.env.example:157`)، `BGE_MAX_LENGTH` (`.env.example:159`)، `RAG_METRICS_ENABLED` (`.env.example:177`)، `RAG_METRICS_BIND` (`.env.example:179`)، `RAG_METRICS_PORT` (`.env.example:180`)، `RAG_TRACE_EXPORT_ENABLED` (`.env.example:190`)، `RAG_TRACE_REDACTION_MODE` (`.env.example:191`)، `RAVEN_CHAT_SITE` (`.env.example:210`)، `RAVEN_CHAT_SERVICE_TOKEN` (`.env.example:211`)، `RAVEN_CHAT_REDIS_URL` (`.env.example:212`)، `RAVEN_CHAT_CURSOR_SECRET` (`.env.example:213`)، `RAVEN_CHAT_GATEWAY_KEY_ID` (`.env.example:215`)، `RAVEN_CHAT_REQUEST_TIMEOUT_SECONDS` (`.env.example:217`)، `RAVEN_CHAT_CONNECT_TIMEOUT_SECONDS` (`.env.example:218`)، `RAVEN_CHAT_LOCK_LEASE_SECONDS` (`.env.example:219`)، `RAVEN_CHAT_MAX_INFLIGHT` (`.env.example:220`)، `RAVEN_CHAT_HISTORY_LIMIT` (`.env.example:221`)، `RAVEN_CHAT_HISTORY_CHAR_BUDGET` (`.env.example:222`)، `RAVEN_CHAT_MAX_NEW_TOKENS` (`.env.example:224`)، `RAVEN_CHAT_MEMORY_TOKEN_BUDGET` (`.env.example:225`)، `RAVEN_CHAT_SUMMARY_SOURCE_LIMIT` (`.env.example:226`)، `RAVEN_CHAT_SUMMARY_MAX_TOKENS` (`.env.example:227`)، `RAVEN_CHAT_SUMMARY_TIMEOUT_SECONDS` (`.env.example:228`)، `RAVEN_CHAT_SUMMARY_TOTAL_TIMEOUT_SECONDS` (`.env.example:229`)، `RAVEN_CHAT_SUMMARY_CHAR_BUDGET` (`.env.example:230`)، `RAVEN_NATIVE_PERSISTENCE_ENABLED` (`.env.example:237`)، `RAVEN_BRIDGE_CALLBACK_URL` (`.env.example:240`)، `RAVEN_BRIDGE_CALLBACK_TOKEN` (`.env.example:241`)، `GATEWAY_API_KEY` (`.env.example:252`)، `GATEWAY_API_KEYS` (`.env.example:253`)، `MODAL_PROXY_TOKEN` (`.env.example:254`)، `MEDMO_SERVER_URL` (`.env.example:255`)، `BGE_SERVER_URL` (`.env.example:256`)، `RERANKER_SERVER_URL` (`.env.example:257`)، `HYBRID_BGE_SERVER_URL` (`.env.example:259`)، `GATEWAY_MEDMO_READINESS_PATH` (`.env.example:261`)، `GATEWAY_MEDMO_READINESS_TTL_SECONDS` (`.env.example:262`)، `GATEWAY_REQUEST_TIMEOUT_SECONDS` (`.env.example:263`)، `GATEWAY_CONNECT_TIMEOUT_SECONDS` (`.env.example:264`)، `GATEWAY_MAX_REQUEST_BYTES` (`.env.example:265`)، `GATEWAY_MAX_CHAT_IMAGE_REQUEST_BYTES` (`.env.example:267`)، `GATEWAY_MAX_INFLIGHT_REQUESTS` (`.env.example:268`)، `GATEWAY_MAX_INFLIGHT_CHAT` (`.env.example:269`)، `GATEWAY_MAX_INFLIGHT_EMBEDDING` (`.env.example:270`)، `GATEWAY_MAX_INFLIGHT_RERANK` (`.env.example:271`)، `GATEWAY_RATE_LIMIT_REQUESTS_PER_MINUTE` (`.env.example:272`)، `GATEWAY_COLD_START_RETRY_BUDGET_SECONDS` (`.env.example:273`)، `GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS` (`.env.example:279`)، `GATEWAY_SERVICE_AUTH_MODE` (`.env.example:282`)، `GATEWAY_ENVIRONMENT` (`.env.example:283`).

### `.github/`

- `.github/.gitleaksignore` — ملف إعداد أو بيانات؛ بداية المحتوى `.github/.gitleaksignore:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `Makefile:138`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `Makefile:138`.
- `.github/PIPELINE.md` — عنوان المستند: «CI/CD pipeline (owner decision, 2026-11-24)» (`.github/PIPELINE.md:1`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `README.md:253`، `Makefile:4`، `Makefile:96`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `README.md:253`، `Makefile:4`، `Makefile:96`.
- `.github/gitleaks.toml` — إعداد TOML؛ بداية المحتوى `.github/gitleaks.toml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `Makefile:137`، `test/tools/test_gitleaks_public_pins.py:7`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/.gitleaksignore:7`، `Makefile:137`، `test/tools/test_gitleaks_public_pins.py:7`.
- `.github/pull_request_template.md` — عنوان المستند: «Why» (`.github/pull_request_template.md:15`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.

### `.github/scripts/`

- `.github/scripts/check_workflows.py` — وصف الوحدة في `.github/scripts/check_workflows.py:1`: «Static policy check over .github/workflows/*.yml (owner, 2026-11-24: clean CI/CD).». مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `.github/PIPELINE.md:14`، `Makefile:144`، `Makefile:145`. نقطة تنفيذ مباشرة عند `.github/scripts/check_workflows.py:230`؛ معاملات التشغيل تحددها الوحدة.
  - الواجهة العامة: `check` (`.github/scripts/check_workflows.py:68`)، `referenced_paths` (`.github/scripts/check_workflows.py:142`)، `untracked` (`.github/scripts/check_workflows.py:151`)، `selftest` (`.github/scripts/check_workflows.py:190`)، `main` (`.github/scripts/check_workflows.py:210`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/PIPELINE.md:14`، `Makefile:144`، `Makefile:145`، `Makefile:150`، `test/tools/test_check_workflows.py:9`.

### `.github/workflows/`

- `.github/workflows/checks.yml` — إعداد YAML؛ بداية المحتوى `.github/workflows/checks.yml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `.github/workflows/deploy.yml:24`، `.github/workflows/ci.yml:19`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/workflows/deploy.yml:2`، `.github/workflows/deploy.yml:24`، `.github/workflows/ci.yml:19`، `.github/PIPELINE.md:10`، `.github/PIPELINE.md:11`.
  - عناصر مصرح بها: `checks` (`.github/workflows/checks.yml:7`).
- `.github/workflows/ci.yml` — إعداد YAML؛ بداية المحتوى `.github/workflows/ci.yml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/ci/test_runner_guard.py:48`، `test/infrastructure/ci/test_runner_guard.py:60`، `test/infrastructure/ci/test_runner_guard.py:91`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/infrastructure/ci/test_runner_guard.py:48`، `test/infrastructure/ci/test_runner_guard.py:60`، `test/infrastructure/ci/test_runner_guard.py:91`، `test/infrastructure/ci/test_runner_guard.py:102`، `test/infrastructure/ci/test_runner_guard.py:116`.
  - عناصر مصرح بها: `ci` (`.github/workflows/ci.yml:2`).
- `.github/workflows/deploy.yml` — إعداد YAML؛ بداية المحتوى `.github/workflows/deploy.yml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/ci/runner_guard.sh:17`، `test/infrastructure/ci/test_runner_guard.py:34`، `test/infrastructure/ci/test_runner_guard.py:62`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/workflows/checks.yml:1`، `.github/scripts/check_workflows.py:19`، `.github/scripts/check_workflows.py:20`، `.github/scripts/check_workflows.py:42`، `.github/PIPELINE.md:12`.
  - عناصر مصرح بها: `deploy` (`.github/workflows/deploy.yml:8`).

### الجذر

- `.gitignore` — ملف إعداد أو بيانات؛ بداية المحتوى `.gitignore:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `scr/gpu_modal/prepare2.py:98`، `test/boundaries/test_dependency_security_floors.py:1350`، `test/infrastructure/raven_isolated/test_api_compose.py:191`.
- `LICENSE` — ملف إعداد أو بيانات؛ بداية المحتوى `LICENSE:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `README.md:156`، `README.md:350`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `README.md:156`، `README.md:350`.
- `Makefile` — ملف إعداد أو بيانات؛ بداية المحتوى `Makefile:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `.github/scripts/check_workflows.py:64`، `.github/scripts/check_workflows.py:194`، `.github/pull_request_template.md:34`. أمر التشغيل: `make <target>` (`Makefile:3`).
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/pull_request_template.md:34`، `.github/scripts/check_workflows.py:64`، `.github/scripts/check_workflows.py:194`، `README.md:157`، `README.md:224`.
- `README.md` — عنوان المستند: «Medical College Study Assistant» (`README.md:1`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `.github/.gitleaksignore:90`، `infrastructure/k8s/README.md:550`، `infrastructure/monitoring/alerts.yml:10`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/.gitleaksignore:90`، `infrastructure/k8s/README.md:550`، `scr/gpu_modal/README.md:8`، `infrastructure/modal/README.md:22`، `infrastructure/monitoring/alerts.yml:10`.
- `alembic.ini` — إعداد INI؛ بداية المحتوى `alembic.ini:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `alembic/env.py:58`، `infrastructure/raven_isolated/api.Dockerfile:22`، `scr/DB/alembic_ownership.py:441`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `alembic/env.py:58`، `infrastructure/raven_isolated/api.Dockerfile.dockerignore:5`، `infrastructure/raven_isolated/api.Dockerfile:22`، `scr/DB/alembic_ownership.py:441`، `test/alembic/versions/test_20261005_rag_library_core.py:79`.

### `design/bridge/`

- `design/bridge/STAGING-HANDOFF.ar.md` — عنوان المستند: «ملف تسليم: تجربة الربط الجديد على الـstaging» (`design/bridge/STAGING-HANDOFF.ar.md:1`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.

### `infrastructure/ci/`

- `infrastructure/ci/allowed-actors.example` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/ci/allowed-actors.example:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/ci/install_runner.sh:45`، `infrastructure/ci/install_runner.sh:56`.
- `infrastructure/ci/deploy.sh` — برنامج shell؛ بداية المحتوى `infrastructure/ci/deploy.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/ci/test_deploy_health.py:13`، `test/infrastructure/ci/test_deploy_recovery.py:40`، `test/infrastructure/ci/test_gpu_release.py:61`. أمر التشغيل: `sudo /opt/rag-assistant/ci/deploy.sh "dist/release-$GITHUB_SHA" "$SUMS" "$GPU_REVISION"` (`.github/workflows/deploy.yml:52`).
  - الواجهة العامة: `valid_gpu` (`infrastructure/ci/deploy.sh:20`)، `set_phase` (`infrastructure/ci/deploy.sh:74`)، `start_services` (`infrastructure/ci/deploy.sh:75`)، `services_healthy` (`infrastructure/ci/deploy.sh:82`)، `wait_services_healthy` (`infrastructure/ci/deploy.sh:105`)، `recover` (`infrastructure/ci/deploy.sh:113`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/scripts/check_workflows.py:17`، `.github/scripts/check_workflows.py:18`، `.github/scripts/check_workflows.py:183`، `.github/workflows/deploy.yml:43`، `.github/workflows/deploy.yml:47`.
- `infrastructure/ci/e2e-known-failures.example` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/ci/e2e-known-failures.example:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/ci/install_runner.sh:46`.
- `infrastructure/ci/e2e.sh` — برنامج shell؛ بداية المحتوى `infrastructure/ci/e2e.sh:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق. أمر التشغيل: `sudo /opt/rag-assistant/ci/e2e.sh "$GITHUB_WORKSPACE"` (`.github/workflows/deploy.yml:67`).
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
- `infrastructure/ci/gpu_deploy.sh` — برنامج shell؛ بداية المحتوى `infrastructure/ci/gpu_deploy.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `.github/workflows/deploy.yml:47`، `test/infrastructure/ci/test_gpu_release.py:43`. أمر التشغيل: `bash infrastructure/ci/gpu_deploy.sh "$GITHUB_WORKSPACE" "$live"` (`.github/workflows/deploy.yml:47`).
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/scripts/check_workflows.py:18`، `.github/workflows/deploy.yml:47`، `.github/PIPELINE.md:39`، `test/infrastructure/ci/test_gpu_release.py:43`.
- `infrastructure/ci/install_runner.sh` — برنامج shell؛ بداية المحتوى `infrastructure/ci/install_runner.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `.github/PIPELINE.md:22`. أمر التشغيل: `sudo bash infrastructure/ci/install_runner.sh <ci|prod> <runner-tarball-url> <tarball-sha256> < token.txt` (`infrastructure/ci/install_runner.sh:5`).
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/PIPELINE.md:22`، `.github/PIPELINE.md:51`، `.github/PIPELINE.md:53`، `infrastructure/ci/deploy.sh:4`.
- `infrastructure/ci/rollback.sh` — برنامج shell؛ بداية المحتوى `infrastructure/ci/rollback.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/ci/test_gpu_release.py:27`. أمر التشغيل: `sudo /opt/rag-assistant/ci/rollback.sh` (`.github/workflows/deploy.yml:70`).
  - الواجهة العامة: `head` (`infrastructure/ci/rollback.sh:21`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/scripts/check_workflows.py:17`، `.github/workflows/deploy.yml:70`، `.github/PIPELINE.md:29`، `.github/PIPELINE.md:40`، `.github/PIPELINE.md:44`.
- `infrastructure/ci/run_checks.sh` — برنامج shell؛ بداية المحتوى `infrastructure/ci/run_checks.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `.github/workflows/checks.yml:4`، `.github/workflows/checks.yml:29`، `.github/PIPELINE.md:10`. أمر التشغيل: `bash infrastructure/ci/run_checks.sh "$GITHUB_WORKSPACE"` (`.github/workflows/checks.yml:29`).
  - الواجهة العامة: `cleanup` (`infrastructure/ci/run_checks.sh:34`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/workflows/checks.yml:4`، `.github/workflows/checks.yml:29`، `.github/PIPELINE.md:10`، `.github/.gitleaksignore:3`، `Makefile:4`.
- `infrastructure/ci/runner_guard.sh` — برنامج shell؛ بداية المحتوى `infrastructure/ci/runner_guard.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `.github/workflows/checks.yml:5`، `.github/scripts/check_workflows.py:24`، `test/infrastructure/ci/test_runner_guard.py:17`. يعمل pre-job hook (`.github/PIPELINE.md:24`) ويُنشئ installer أمر تشغيله (`infrastructure/ci/install_runner.sh:58`).
  - الواجهة العامة: `refuse` (`infrastructure/ci/runner_guard.sh:21`)، `allowed` (`infrastructure/ci/runner_guard.sh:26`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.github/workflows/checks.yml:5`، `.github/scripts/check_workflows.py:24`، `.github/PIPELINE.md:24`، `infrastructure/ci/install_runner.sh:13`، `infrastructure/ci/install_runner.sh:42`.
- `infrastructure/ci/test.Dockerfile` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/ci/test.Dockerfile:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `Makefile:134`، `infrastructure/ci/run_checks.sh:24`، `infrastructure/ci/run_checks.sh:29`. أمر التشغيل المستقل غير مؤكد: لم تظهر نقطة تنفيذ مباشرة مثبتة في المراجعة الآلية.
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/ci/run_checks.sh:24`، `infrastructure/ci/run_checks.sh:29`، `Makefile:134`، `scr/pyproject.toml:20`، `test/boundaries/test_dependency_security_floors.py:170`.

### `infrastructure/fastapi_modal_local/`

- `infrastructure/fastapi_modal_local/RUNBOOK.ar.md` — عنوان المستند: «تجهيز الربط المحلي — دون بناء صور أو تشغيل تلقائي» (`infrastructure/fastapi_modal_local/RUNBOOK.ar.md:1`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
- `infrastructure/fastapi_modal_local/compose.runtime.yml` — تعريف خدمات Compose (`infrastructure/fastapi_modal_local/compose.runtime.yml:26`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:6`، `test/tools/fastapi_modal_local/test_runtime.py:30`، `test/tools/fastapi_modal_local/test_fresh_migration.py:6`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/fastapi_modal_local/RUNBOOK.ar.md:43`، `test/inventory/non_rag_inventory.json:6`، `test/tools/fastapi_modal_local/test_runtime.py:30`، `test/tools/fastapi_modal_local/test_fresh_migration.py:6`.
  - عناصر مصرح بها: `rag-fastapi-modal-20261016` (`infrastructure/fastapi_modal_local/compose.runtime.yml:2`).
- `infrastructure/fastapi_modal_local/compose.vendor.yml` — تعريف خدمات Compose (`infrastructure/fastapi_modal_local/compose.vendor.yml:3`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:13`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/fastapi_modal_local/RUNBOOK.ar.md:43`، `infrastructure/fastapi_modal_local/compose.runtime.yml:1`، `test/inventory/non_rag_inventory.json:13`.
  - عناصر مصرح بها: `rag-fastapi-modal-20261016` (`infrastructure/fastapi_modal_local/compose.vendor.yml:2`).

### `infrastructure/k8s/`

- `infrastructure/k8s/.gitignore` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/k8s/.gitignore:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
- `infrastructure/k8s/README.md` — عنوان المستند: «Kubernetes manifests — PREPARED, NOT APPLIED» (`infrastructure/k8s/README.md:1`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.

### `infrastructure/k8s/base/`

- `infrastructure/k8s/base/config.yaml` — موارد معلنة: `ConfigMap` (`infrastructure/k8s/base/config.yaml:2`)، `ConfigMap` (`infrastructure/k8s/base/config.yaml:176`)، `ConfigMap` (`infrastructure/k8s/base/config.yaml:346`)، `ConfigMap` (`infrastructure/k8s/base/config.yaml:518`)، `ConfigMap` (`infrastructure/k8s/base/config.yaml:703`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/request-rate/adapter-rules.yaml:11`، `infrastructure/k8s/README.md:91`، `infrastructure/k8s/base/kustomization.yaml:6`، `tools/cluster/server/install.sh:17`، `tools/cluster/server/install.sh:39`.
  - عناصر مصرح بها: `ConfigMap` (`infrastructure/k8s/base/config.yaml:2`)، `api-config` (`infrastructure/k8s/base/config.yaml:4`)، `ConfigMap` (`infrastructure/k8s/base/config.yaml:176`)، `dispatcher-config` (`infrastructure/k8s/base/config.yaml:178`)، `ConfigMap` (`infrastructure/k8s/base/config.yaml:346`)، `raven-inbox-config` (`infrastructure/k8s/base/config.yaml:348`)، `ConfigMap` (`infrastructure/k8s/base/config.yaml:518`)، `library-worker-config` (`infrastructure/k8s/base/config.yaml:520`).
- `infrastructure/k8s/base/dispatcher-scale.yaml` — موارد معلنة: `ConfigMap` (`infrastructure/k8s/base/dispatcher-scale.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/README.md:314`، `infrastructure/k8s/base/kustomization.yaml:12`.
  - عناصر مصرح بها: `ConfigMap` (`infrastructure/k8s/base/dispatcher-scale.yaml:2`)، `dispatcher-scale` (`infrastructure/k8s/base/dispatcher-scale.yaml:4`).
- `infrastructure/k8s/base/gateway-scale.yaml` — موارد معلنة: `ConfigMap` (`infrastructure/k8s/base/gateway-scale.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/README.md:356`، `infrastructure/k8s/base/kustomization.yaml:7`، `test/infrastructure/k8s/test_manifests.py:243`.
  - عناصر مصرح بها: `ConfigMap` (`infrastructure/k8s/base/gateway-scale.yaml:2`)، `gateway-scale` (`infrastructure/k8s/base/gateway-scale.yaml:4`).
- `infrastructure/k8s/base/ingress.yaml` — موارد معلنة: `Ingress` (`infrastructure/k8s/base/ingress.yaml:3`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/base/kustomization.yaml:11`.
  - عناصر مصرح بها: `Ingress` (`infrastructure/k8s/base/ingress.yaml:3`)، `api-internal` (`infrastructure/k8s/base/ingress.yaml:5`).
- `infrastructure/k8s/base/jobs.yaml` — موارد معلنة: `ConfigMap` (`infrastructure/k8s/base/jobs.yaml:2`)، `ServiceAccount` (`infrastructure/k8s/base/jobs.yaml:167`)، `Job` (`infrastructure/k8s/base/jobs.yaml:178`)، `ConfigMap` (`infrastructure/k8s/base/jobs.yaml:278`)، `ServiceAccount` (`infrastructure/k8s/base/jobs.yaml:298`)، `Job` (`infrastructure/k8s/base/jobs.yaml:309`)، `ServiceAccount` (`infrastructure/k8s/base/jobs.yaml:410`)، `CronJob` (`infrastructure/k8s/base/jobs.yaml:421`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/base/kustomization.yaml:10`.
  - عناصر مصرح بها: `ConfigMap` (`infrastructure/k8s/base/jobs.yaml:2`)، `migrate-config` (`infrastructure/k8s/base/jobs.yaml:4`)، `ServiceAccount` (`infrastructure/k8s/base/jobs.yaml:167`)، `migrate` (`infrastructure/k8s/base/jobs.yaml:169`)، `Job` (`infrastructure/k8s/base/jobs.yaml:178`)، `migrate` (`infrastructure/k8s/base/jobs.yaml:180`)، `ConfigMap` (`infrastructure/k8s/base/jobs.yaml:278`)، `qdrant-init-config` (`infrastructure/k8s/base/jobs.yaml:280`).
- `infrastructure/k8s/base/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/base/kustomization.yaml:2`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:83`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:83`.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/base/kustomization.yaml:2`).
- `infrastructure/k8s/base/namespace.yaml` — موارد معلنة: `Namespace` (`infrastructure/k8s/base/namespace.yaml:2`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:97`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:97`.
  - عناصر مصرح بها: `Namespace` (`infrastructure/k8s/base/namespace.yaml:2`)، `rag-assistant` (`infrastructure/k8s/base/namespace.yaml:4`).
- `infrastructure/k8s/base/priorityclasses.yaml` — موارد معلنة: `PriorityClass` (`infrastructure/k8s/base/priorityclasses.yaml:2`)، `PriorityClass` (`infrastructure/k8s/base/priorityclasses.yaml:15`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/base/kustomization.yaml:5`.
  - عناصر مصرح بها: `PriorityClass` (`infrastructure/k8s/base/priorityclasses.yaml:2`)، `rag-critical` (`infrastructure/k8s/base/priorityclasses.yaml:4`)، `PriorityClass` (`infrastructure/k8s/base/priorityclasses.yaml:15`)، `rag-batch` (`infrastructure/k8s/base/priorityclasses.yaml:17`).
- `infrastructure/k8s/base/storage.yaml` — موارد معلنة: `PersistentVolumeClaim` (`infrastructure/k8s/base/storage.yaml:2`)، `PersistentVolumeClaim` (`infrastructure/k8s/base/storage.yaml:19`)، `PersistentVolumeClaim` (`infrastructure/k8s/base/storage.yaml:36`)، `PersistentVolumeClaim` (`infrastructure/k8s/base/storage.yaml:53`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `PersistentVolumeClaim` (`infrastructure/k8s/base/storage.yaml:2`)، `rag-library-originals` (`infrastructure/k8s/base/storage.yaml:4`)، `PersistentVolumeClaim` (`infrastructure/k8s/base/storage.yaml:19`)، `rag-mobile-images` (`infrastructure/k8s/base/storage.yaml:21`)، `PersistentVolumeClaim` (`infrastructure/k8s/base/storage.yaml:36`)، `rag-lms-sync-reports` (`infrastructure/k8s/base/storage.yaml:38`)، `PersistentVolumeClaim` (`infrastructure/k8s/base/storage.yaml:53`)، `rag-public-tokenizer` (`infrastructure/k8s/base/storage.yaml:55`).
- `infrastructure/k8s/base/workloads.yaml` — موارد معلنة: `ServiceAccount` (`infrastructure/k8s/base/workloads.yaml:2`)، `Deployment` (`infrastructure/k8s/base/workloads.yaml:13`)، `PodDisruptionBudget` (`infrastructure/k8s/base/workloads.yaml:289`)، `Service` (`infrastructure/k8s/base/workloads.yaml:303`)، `ServiceAccount` (`infrastructure/k8s/base/workloads.yaml:325`)، `Deployment` (`infrastructure/k8s/base/workloads.yaml:336`)، `PodDisruptionBudget` (`infrastructure/k8s/base/workloads.yaml:558`)، `Service` (`infrastructure/k8s/base/workloads.yaml:572`)، `ServiceAccount` (`infrastructure/k8s/base/workloads.yaml:591`)، `Deployment` (`infrastructure/k8s/base/workloads.yaml:602`)، `PodDisruptionBudget` (`infrastructure/k8s/base/workloads.yaml:856`)، `Service` (`infrastructure/k8s/base/workloads.yaml:874`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/README.md:91`، `infrastructure/k8s/base/kustomization.yaml:9`.
  - عناصر مصرح بها: `ServiceAccount` (`infrastructure/k8s/base/workloads.yaml:2`)، `api` (`infrastructure/k8s/base/workloads.yaml:4`)، `Deployment` (`infrastructure/k8s/base/workloads.yaml:13`)، `api` (`infrastructure/k8s/base/workloads.yaml:15`)، `PodDisruptionBudget` (`infrastructure/k8s/base/workloads.yaml:289`)، `api` (`infrastructure/k8s/base/workloads.yaml:291`)، `Service` (`infrastructure/k8s/base/workloads.yaml:303`)، `api` (`infrastructure/k8s/base/workloads.yaml:305`).

### `infrastructure/k8s/components/autoscaling/`

- `infrastructure/k8s/components/autoscaling/database-budgets.yaml` — موارد معلنة: `ConfigMap` (`infrastructure/k8s/components/autoscaling/database-budgets.yaml:3`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/autoscaling/kustomization.yaml:5`.
  - عناصر مصرح بها: `ConfigMap` (`infrastructure/k8s/components/autoscaling/database-budgets.yaml:3`)، `database-capacity` (`infrastructure/k8s/components/autoscaling/database-budgets.yaml:5`).
- `infrastructure/k8s/components/autoscaling/enqueue_lms.py` — وصف الوحدة في `infrastructure/k8s/components/autoscaling/enqueue_lms.py:1`: «Queue the existing daily reconciliation even while every worker is at zero.». مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/k8s/test_lms_schedule.py:6`. نقطة تنفيذ مباشرة عند `infrastructure/k8s/components/autoscaling/enqueue_lms.py:37`؛ معاملات التشغيل تحددها الوحدة.
  - الواجهة العامة: `enqueue_if_due` (`infrastructure/k8s/components/autoscaling/enqueue_lms.py:8`)، `runtime_configuration` (`infrastructure/k8s/components/autoscaling/enqueue_lms.py:18`)، `main` (`infrastructure/k8s/components/autoscaling/enqueue_lms.py:26`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/autoscaling/kustomization.yaml:118`، `infrastructure/k8s/base/jobs.yaml:486`، `test/infrastructure/k8s/test_manifests.py:272`، `test/infrastructure/k8s/test_manifests.py:276`، `test/infrastructure/k8s/test_lms_schedule.py:6`.
- `infrastructure/k8s/components/autoscaling/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/autoscaling/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/autoscaling/kustomization.yaml:2`).
- `infrastructure/k8s/components/autoscaling/scalers.yaml` — موارد معلنة: `ScaledObject` (`infrastructure/k8s/components/autoscaling/scalers.yaml:2`)، `ScaledObject` (`infrastructure/k8s/components/autoscaling/scalers.yaml:39`)، `TriggerAuthentication` (`infrastructure/k8s/components/autoscaling/scalers.yaml:76`)، `HorizontalPodAutoscaler` (`infrastructure/k8s/components/autoscaling/scalers.yaml:89`)، `HorizontalPodAutoscaler` (`infrastructure/k8s/components/autoscaling/scalers.yaml:116`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/autoscaling/kustomization.yaml:4`.
  - عناصر مصرح بها: `ScaledObject` (`infrastructure/k8s/components/autoscaling/scalers.yaml:2`)، `dispatcher` (`infrastructure/k8s/components/autoscaling/scalers.yaml:4`)، `ScaledObject` (`infrastructure/k8s/components/autoscaling/scalers.yaml:39`)، `library-worker` (`infrastructure/k8s/components/autoscaling/scalers.yaml:41`)، `TriggerAuthentication` (`infrastructure/k8s/components/autoscaling/scalers.yaml:76`)، `rag-mysql-scaler` (`infrastructure/k8s/components/autoscaling/scalers.yaml:78`)، `HorizontalPodAutoscaler` (`infrastructure/k8s/components/autoscaling/scalers.yaml:89`)، `api` (`infrastructure/k8s/components/autoscaling/scalers.yaml:91`).

### `infrastructure/k8s/components/cost/`

- `infrastructure/k8s/components/cost/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/cost/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/cost/kustomization.yaml:2`).

### `infrastructure/k8s/components/external-data/`

- `infrastructure/k8s/components/external-data/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/external-data/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/external-data/kustomization.yaml:2`).
- `infrastructure/k8s/components/external-data/services.yaml` — موارد معلنة: `Service` (`infrastructure/k8s/components/external-data/services.yaml:2`)، `Service` (`infrastructure/k8s/components/external-data/services.yaml:20`)، `Service` (`infrastructure/k8s/components/external-data/services.yaml:38`)، `Service` (`infrastructure/k8s/components/external-data/services.yaml:56`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/README.md:99`، `infrastructure/k8s/components/external-data/kustomization.yaml:4`.
  - عناصر مصرح بها: `Service` (`infrastructure/k8s/components/external-data/services.yaml:2`)، `mariadb-rag` (`infrastructure/k8s/components/external-data/services.yaml:4`)، `Service` (`infrastructure/k8s/components/external-data/services.yaml:20`)، `redis` (`infrastructure/k8s/components/external-data/services.yaml:22`)، `Service` (`infrastructure/k8s/components/external-data/services.yaml:38`)، `auth-replay` (`infrastructure/k8s/components/external-data/services.yaml:40`)، `Service` (`infrastructure/k8s/components/external-data/services.yaml:56`)، `qdrant` (`infrastructure/k8s/components/external-data/services.yaml:58`).

### `infrastructure/k8s/components/external-secrets/`

- `infrastructure/k8s/components/external-secrets/kustomization.yaml` — محجوب بموجب حظر قراءة `.env*` والأسرار؛ المحتوى والواجهة والإعدادات والأمر غير مؤكد لأن القراءة محظورة.
- `infrastructure/k8s/components/external-secrets/secrets.yaml` — محجوب بموجب حظر قراءة `.env*` والأسرار؛ المحتوى والواجهة والإعدادات والأمر غير مؤكد لأن القراءة محظورة.

### `infrastructure/k8s/components/gateway-capacity/`

- `infrastructure/k8s/components/gateway-capacity/capacity.py` — وصف الوحدة في `infrastructure/k8s/components/gateway-capacity/capacity.py:1`: «Pure reconciliation policy for the gateway's process-local admission divisor.». مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/k8s/test_gateway_capacity.py:12`. أمر التشغيل المستقل غير مؤكد: لم تظهر نقطة تنفيذ مباشرة مثبتة في المراجعة الآلية.
  - الواجهة العامة: `PodState` (`infrastructure/k8s/components/gateway-capacity/capacity.py:16`)، `State` (`infrastructure/k8s/components/gateway-capacity/capacity.py:25`)، `Action` (`infrastructure/k8s/components/gateway-capacity/capacity.py:38`)، `next_action` (`infrastructure/k8s/components/gateway-capacity/capacity.py:43`)، `admission_candidate` (`infrastructure/k8s/components/gateway-capacity/capacity.py:62`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/gateway-capacity/kustomization.yaml:9`، `infrastructure/production/compose.yml:254`، `test/inventory/non_rag_inventory.py:67`، `test/inventory/non_rag_inventory.py:1075`، `test/inventory/non_rag_inventory.py:1076`.
- `infrastructure/k8s/components/gateway-capacity/controller.py` — وصف الوحدة في `infrastructure/k8s/components/gateway-capacity/controller.py:1`: «Namespaced gateway capacity reconciler; executed only by its Kubernetes pod.». إعدادات البيئة: `KUBERNETES_SERVICE_HOST` (`infrastructure/k8s/components/gateway-capacity/controller.py:46`)، `KUBERNETES_SERVICE_PORT_HTTPS` (`infrastructure/k8s/components/gateway-capacity/controller.py:49`)، `GATEWAY_MAX_REPLICAS` (`infrastructure/k8s/components/gateway-capacity/controller.py:182`)، `POD_UID` (`infrastructure/k8s/components/gateway-capacity/controller.py:214`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق. نقطة تنفيذ مباشرة عند `infrastructure/k8s/components/gateway-capacity/controller.py:224`؛ معاملات التشغيل تحددها الوحدة.
  - الواجهة العامة: `Kubernetes` (`infrastructure/k8s/components/gateway-capacity/controller.py:43`)، `gateway_container` (`infrastructure/k8s/components/gateway-capacity/controller.py:78`)، `divisor_of` (`infrastructure/k8s/components/gateway-capacity/controller.py:82`)، `read_state` (`infrastructure/k8s/components/gateway-capacity/controller.py:86`)، `deployment_patch` (`infrastructure/k8s/components/gateway-capacity/controller.py:102`)، `acquire_leadership` (`infrastructure/k8s/components/gateway-capacity/controller.py:117`)، `reconcile` (`infrastructure/k8s/components/gateway-capacity/controller.py:136`)، `main` (`infrastructure/k8s/components/gateway-capacity/controller.py:180`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/gateway-capacity/resources.yaml:265`، `infrastructure/k8s/components/gateway-capacity/kustomization.yaml:10`، `test/inventory/non_rag_inventory.py:606`، `test/inventory/non_rag_inventory.py:607`، `test/inventory/non_rag_inventory.py:608`.
- `infrastructure/k8s/components/gateway-capacity/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/gateway-capacity/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/gateway-capacity/kustomization.yaml:2`).
- `infrastructure/k8s/components/gateway-capacity/resources.yaml` — موارد معلنة: `CustomResourceDefinition` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:3`)، `GatewayCapacity` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:75`)، `Lease` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:87`)، `ServiceAccount` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:99`)، `Role` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:110`)، `RoleBinding` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:177`)، `Deployment` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:195`)، `PodDisruptionBudget` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:359`)، `Service` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:376`)، `NetworkPolicy` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:395`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/schemas/README.md:25`، `infrastructure/k8s/components/gateway-capacity/kustomization.yaml:4`.
  - عناصر مصرح بها: `CustomResourceDefinition` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:3`)، `gatewaycapacities.k8s.bdc.internal` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:5`)، `GatewayCapacity` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:75`)، `gateway` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:77`)، `Lease` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:87`)، `gateway-capacity` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:89`)، `ServiceAccount` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:99`)، `gateway-capacity` (`infrastructure/k8s/components/gateway-capacity/resources.yaml:101`).

### `infrastructure/k8s/components/image-policy/`

- `infrastructure/k8s/components/image-policy/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/image-policy/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/image-policy/kustomization.yaml:2`).
- `infrastructure/k8s/components/image-policy/policy.yaml` — موارد معلنة: `ClusterPolicy` (`infrastructure/k8s/components/image-policy/policy.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/image-policy/kustomization.yaml:4`، `test/inventory/non_rag_inventory.json:27`.
  - عناصر مصرح بها: `ClusterPolicy` (`infrastructure/k8s/components/image-policy/policy.yaml:2`)، `rag-image-and-pod-security` (`infrastructure/k8s/components/image-policy/policy.yaml:4`).

### `infrastructure/k8s/components/llm-d/`

- `infrastructure/k8s/components/llm-d/Dockerfile` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/k8s/components/llm-d/Dockerfile:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/boundaries/test_dependency_security_floors.py:171`، `test/boundaries/test_dependency_security_floors.py:186`. أمر التشغيل المستقل غير مؤكد: لم تظهر نقطة تنفيذ مباشرة مثبتة في المراجعة الآلية.
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/boundaries/test_dependency_security_floors.py:171`، `test/boundaries/test_dependency_security_floors.py:186`.
- `infrastructure/k8s/components/llm-d/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/llm-d/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/llm-d/kustomization.yaml:2`).
- `infrastructure/k8s/components/llm-d/modelserver.yaml` — موارد معلنة: `ServiceAccount` (`infrastructure/k8s/components/llm-d/modelserver.yaml:2`)، `ConfigMap` (`infrastructure/k8s/components/llm-d/modelserver.yaml:13`)، `Deployment` (`infrastructure/k8s/components/llm-d/modelserver.yaml:55`)، `PodDisruptionBudget` (`infrastructure/k8s/components/llm-d/modelserver.yaml:199`)، `PodDisruptionBudget` (`infrastructure/k8s/components/llm-d/modelserver.yaml:213`)، `PersistentVolumeClaim` (`infrastructure/k8s/components/llm-d/modelserver.yaml:231`)، `Service` (`infrastructure/k8s/components/llm-d/modelserver.yaml:248`)، `ScaledObject` (`infrastructure/k8s/components/llm-d/modelserver.yaml:267`)، `ExternalSecret` (`infrastructure/k8s/components/llm-d/modelserver.yaml:309`)، `ExternalSecret` (`infrastructure/k8s/components/llm-d/modelserver.yaml:332`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/llm-d/kustomization.yaml:5`.
  - عناصر مصرح بها: `ServiceAccount` (`infrastructure/k8s/components/llm-d/modelserver.yaml:2`)، `medmo` (`infrastructure/k8s/components/llm-d/modelserver.yaml:4`)، `ConfigMap` (`infrastructure/k8s/components/llm-d/modelserver.yaml:13`)، `medmo-config` (`infrastructure/k8s/components/llm-d/modelserver.yaml:15`)، `Deployment` (`infrastructure/k8s/components/llm-d/modelserver.yaml:55`)، `medmo` (`infrastructure/k8s/components/llm-d/modelserver.yaml:57`)، `PodDisruptionBudget` (`infrastructure/k8s/components/llm-d/modelserver.yaml:199`)، `medmo` (`infrastructure/k8s/components/llm-d/modelserver.yaml:201`).
- `infrastructure/k8s/components/llm-d/monitoring.yaml` — موارد معلنة: `ServiceMonitor` (`infrastructure/k8s/components/llm-d/monitoring.yaml:2`)، `PodMonitor` (`infrastructure/k8s/components/llm-d/monitoring.yaml:21`)، `PrometheusRule` (`infrastructure/k8s/components/llm-d/monitoring.yaml:37`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `ServiceMonitor` (`infrastructure/k8s/components/llm-d/monitoring.yaml:2`)، `medmo-epp` (`infrastructure/k8s/components/llm-d/monitoring.yaml:4`)، `PodMonitor` (`infrastructure/k8s/components/llm-d/monitoring.yaml:21`)، `medmo` (`infrastructure/k8s/components/llm-d/monitoring.yaml:23`)، `PrometheusRule` (`infrastructure/k8s/components/llm-d/monitoring.yaml:37`)، `rag-gpu` (`infrastructure/k8s/components/llm-d/monitoring.yaml:39`).
- `infrastructure/k8s/components/llm-d/network-policies.yaml` — موارد معلنة: `NetworkPolicy` (`infrastructure/k8s/components/llm-d/network-policies.yaml:2`)، `NetworkPolicy` (`infrastructure/k8s/components/llm-d/network-policies.yaml:32`)، `NetworkPolicy` (`infrastructure/k8s/components/llm-d/network-policies.yaml:62`)، `NetworkPolicy` (`infrastructure/k8s/components/llm-d/network-policies.yaml:98`)، `NetworkPolicy` (`infrastructure/k8s/components/llm-d/network-policies.yaml:128`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `NetworkPolicy` (`infrastructure/k8s/components/llm-d/network-policies.yaml:2`)، `allow-gateway-router` (`infrastructure/k8s/components/llm-d/network-policies.yaml:4`)، `NetworkPolicy` (`infrastructure/k8s/components/llm-d/network-policies.yaml:32`)، `allow-router-gateway` (`infrastructure/k8s/components/llm-d/network-policies.yaml:34`)، `NetworkPolicy` (`infrastructure/k8s/components/llm-d/network-policies.yaml:62`)، `allow-router-models` (`infrastructure/k8s/components/llm-d/network-policies.yaml:64`)، `NetworkPolicy` (`infrastructure/k8s/components/llm-d/network-policies.yaml:98`)، `allow-models-router` (`infrastructure/k8s/components/llm-d/network-policies.yaml:100`).
- `infrastructure/k8s/components/llm-d/router-values.yaml` — إعداد YAML؛ بداية المحتوى `infrastructure/k8s/components/llm-d/router-values.yaml:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/README.md:28`.
- `infrastructure/k8s/components/llm-d/router.yaml` — موارد معلنة: `ServiceAccount` (`infrastructure/k8s/components/llm-d/router.yaml:5`)، `ConfigMap` (`infrastructure/k8s/components/llm-d/router.yaml:18`)، `ConfigMap` (`infrastructure/k8s/components/llm-d/router.yaml:55`)، `Role` (`infrastructure/k8s/components/llm-d/router.yaml:301`)، `Role` (`infrastructure/k8s/components/llm-d/router.yaml:322`)، `RoleBinding` (`infrastructure/k8s/components/llm-d/router.yaml:352`)، `RoleBinding` (`infrastructure/k8s/components/llm-d/router.yaml:370`)، `Service` (`infrastructure/k8s/components/llm-d/router.yaml:388`)، `Deployment` (`infrastructure/k8s/components/llm-d/router.yaml:417`)، `InferencePool` (`infrastructure/k8s/components/llm-d/router.yaml:688`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/README.md:29`، `infrastructure/k8s/components/llm-d/kustomization.yaml:4`.
  - عناصر مصرح بها: `ServiceAccount` (`infrastructure/k8s/components/llm-d/router.yaml:5`)، `medmo-epp` (`infrastructure/k8s/components/llm-d/router.yaml:7`)، `ConfigMap` (`infrastructure/k8s/components/llm-d/router.yaml:18`)، `medmo-epp` (`infrastructure/k8s/components/llm-d/router.yaml:20`)، `ConfigMap` (`infrastructure/k8s/components/llm-d/router.yaml:55`)، `envoy` (`infrastructure/k8s/components/llm-d/router.yaml:57`)، `Role` (`infrastructure/k8s/components/llm-d/router.yaml:301`)، `medmo-epp-sa` (`infrastructure/k8s/components/llm-d/router.yaml:303`).

### `infrastructure/k8s/components/local/`

- `infrastructure/k8s/components/local/backup.py` — وصف الوحدة في `infrastructure/k8s/components/local/backup.py:1`: «Local/shadow backups only. No production endpoint or student data is accepted.». إعدادات البيئة: `DATABASE_URL` (`infrastructure/k8s/components/local/backup.py:16`)، `QDRANT_API_KEY` (`infrastructure/k8s/components/local/backup.py:47`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/tools/cluster/test_orchestration.py:186`. نقطة تنفيذ مباشرة عند `infrastructure/k8s/components/local/backup.py:98`؛ معاملات التشغيل تحددها الوحدة.
  - الواجهة العامة: `database_backup` (`infrastructure/k8s/components/local/backup.py:14`)، `qdrant_backup` (`infrastructure/k8s/components/local/backup.py:46`)، `main` (`infrastructure/k8s/components/local/backup.py:71`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/local/backups.yaml:66`، `infrastructure/k8s/components/local/backups.yaml:154`، `infrastructure/k8s/components/local/kustomization.yaml:17`، `test/tools/cluster/test_orchestration.py:186`.
- `infrastructure/k8s/components/local/backups.yaml` — موارد معلنة: `ServiceAccount` (`infrastructure/k8s/components/local/backups.yaml:2`)، `PersistentVolumeClaim` (`infrastructure/k8s/components/local/backups.yaml:12`)، `CronJob` (`infrastructure/k8s/components/local/backups.yaml:28`)، `CronJob` (`infrastructure/k8s/components/local/backups.yaml:116`)، `NetworkPolicy` (`infrastructure/k8s/components/local/backups.yaml:204`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/local/kustomization.yaml:6`.
  - عناصر مصرح بها: `ServiceAccount` (`infrastructure/k8s/components/local/backups.yaml:2`)، `rag-backup` (`infrastructure/k8s/components/local/backups.yaml:4`)، `PersistentVolumeClaim` (`infrastructure/k8s/components/local/backups.yaml:12`)، `rag-backups` (`infrastructure/k8s/components/local/backups.yaml:14`)، `CronJob` (`infrastructure/k8s/components/local/backups.yaml:28`)، `rag-backup-mariadb` (`infrastructure/k8s/components/local/backups.yaml:30`)، `CronJob` (`infrastructure/k8s/components/local/backups.yaml:116`)، `rag-backup-qdrant` (`infrastructure/k8s/components/local/backups.yaml:118`).
- `infrastructure/k8s/components/local/fake_runner.py` — وصف الوحدة في `infrastructure/k8s/components/local/fake_runner.py:1`: «ASGI instrumentation around LOAD-owned fakes; no fake protocol/content is duplicated.». إعدادات البيئة: `FAKE_MODULE` (`infrastructure/k8s/components/local/fake_runner.py:36`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/tools/cluster/test_orchestration.py:155`. يُشغّل `fake_runner:create_app` ضمن موارد Kubernetes (`infrastructure/k8s/components/local/fakes.yaml:46`).
  - الواجهة العامة: `instrument` (`infrastructure/k8s/components/local/fake_runner.py:15`)، `create_app` (`infrastructure/k8s/components/local/fake_runner.py:35`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/local/kustomization.yaml:13`، `test/tools/cluster/test_orchestration.py:155`.
- `infrastructure/k8s/components/local/fakes.yaml` — موارد معلنة: `ServiceAccount` (`infrastructure/k8s/components/local/fakes.yaml:2`)، `Deployment` (`infrastructure/k8s/components/local/fakes.yaml:12`)، `Service` (`infrastructure/k8s/components/local/fakes.yaml:121`)، `PodDisruptionBudget` (`infrastructure/k8s/components/local/fakes.yaml:140`)، `ServiceMonitor` (`infrastructure/k8s/components/local/fakes.yaml:155`)، `NetworkPolicy` (`infrastructure/k8s/components/local/fakes.yaml:180`)، `ServiceAccount` (`infrastructure/k8s/components/local/fakes.yaml:214`)، `Deployment` (`infrastructure/k8s/components/local/fakes.yaml:224`)، `Service` (`infrastructure/k8s/components/local/fakes.yaml:344`)، `PodDisruptionBudget` (`infrastructure/k8s/components/local/fakes.yaml:363`)، `ServiceMonitor` (`infrastructure/k8s/components/local/fakes.yaml:378`)، `NetworkPolicy` (`infrastructure/k8s/components/local/fakes.yaml:403`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/local/kustomization.yaml:4`.
  - عناصر مصرح بها: `ServiceAccount` (`infrastructure/k8s/components/local/fakes.yaml:2`)، `fake-frappe` (`infrastructure/k8s/components/local/fakes.yaml:4`)، `Deployment` (`infrastructure/k8s/components/local/fakes.yaml:12`)، `fake-frappe` (`infrastructure/k8s/components/local/fakes.yaml:14`)، `Service` (`infrastructure/k8s/components/local/fakes.yaml:121`)، `fake-frappe` (`infrastructure/k8s/components/local/fakes.yaml:123`)، `PodDisruptionBudget` (`infrastructure/k8s/components/local/fakes.yaml:140`)، `fake-frappe` (`infrastructure/k8s/components/local/fakes.yaml:142`).

### `infrastructure/k8s/components/local/fakes/`

- `infrastructure/k8s/components/local/fakes/fake_frappe.py` — وصف الوحدة في `infrastructure/k8s/components/local/fakes/fake_frappe.py:1`: «Stateful, isolated Raven 3 load fixture; never point real users at this service.». إعدادات البيئة: `FAKE_FRAPPE_MS` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:50`)، `FAKE_FRAPPE_429_RATE` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:50`)، `FAKE_FRAPPE_503_RATE` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:51`)، `FAKE_FRAPPE_MAX_RUNNING` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:51`)، `FAKE_FRAPPE_ASSISTANT` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:52`)، `FAKE_FRAPPE_COURSES` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:53`)، `FAKE_FRAPPE_CLIENT_ID` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:50`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق. يُضمّن عبر Kustomize (`infrastructure/k8s/components/local/kustomization.yaml:11`) ويختاره fake runner (`infrastructure/k8s/components/local/fakes.yaml:80`).
  - الواجهة العامة: `Settings` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:30`)، `student_user` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:58`)، `match` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:67`)، `RavenState` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:92`)، `create_app` (`infrastructure/k8s/components/local/fakes/fake_frappe.py:346`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/local/kustomization.yaml:11`، `test/inventory/non_rag_inventory.py:27`، `test/inventory/non_rag_inventory.py:2058`، `tools/cluster/sync_fakes.py:10`، `test/tools/cluster/test_orchestration.py:96`.
- `infrastructure/k8s/components/local/fakes/fake_modal.py` — وصف الوحدة في `infrastructure/k8s/components/local/fakes/fake_modal.py:1`: «A fake of the Modal GPU server (``query_path_inference/http_server.py``) for the local load test.». إعدادات البيئة: `FAKE_LATENCY` (`infrastructure/k8s/components/local/fakes/fake_modal.py:45`)، `FAKE_MAX_RUNNING` (`infrastructure/k8s/components/local/fakes/fake_modal.py:45`)، `FAKE_QUEUE_LIMIT` (`infrastructure/k8s/components/local/fakes/fake_modal.py:46`)، `FAKE_PREFILL_TPS` (`infrastructure/k8s/components/local/fakes/fake_modal.py:46`)، `FAKE_DECODE_TPS` (`infrastructure/k8s/components/local/fakes/fake_modal.py:47`)، `FAKE_SEQUENCE_DECODE_TPS` (`infrastructure/k8s/components/local/fakes/fake_modal.py:47`)، `FAKE_COLD_SECONDS` (`infrastructure/k8s/components/local/fakes/fake_modal.py:48`)، `FAKE_OUTPUT_TOKENS` (`infrastructure/k8s/components/local/fakes/fake_modal.py:48`)، `FAKE_INPUT_TOKENS` (`infrastructure/k8s/components/local/fakes/fake_modal.py:49`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق. يُضمّن عبر Kustomize (`infrastructure/k8s/components/local/kustomization.yaml:12`) ويختاره fake runner (`infrastructure/k8s/components/local/fakes.yaml:296`).
  - الواجهة العامة: `CapacitySettings` (`infrastructure/k8s/components/local/fakes/fake_modal.py:28`)، `Full` (`infrastructure/k8s/components/local/fakes/fake_modal.py:52`)، `Capacity` (`infrastructure/k8s/components/local/fakes/fake_modal.py:56`)، `health` (`infrastructure/k8s/components/local/fakes/fake_modal.py:172`)، `readyz` (`infrastructure/k8s/components/local/fakes/fake_modal.py:177`)، `stats` (`infrastructure/k8s/components/local/fakes/fake_modal.py:183`)، `hybrid` (`infrastructure/k8s/components/local/fakes/fake_modal.py:188`)، `dense` (`infrastructure/k8s/components/local/fakes/fake_modal.py:201`)، `rerank` (`infrastructure/k8s/components/local/fakes/fake_modal.py:220`)، `chat` (`infrastructure/k8s/components/local/fakes/fake_modal.py:267`)، `scale` (`infrastructure/k8s/components/local/fakes/fake_modal.py:316`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/local/kustomization.yaml:12`، `test/inventory/non_rag_inventory.py:28`، `test/inventory/non_rag_inventory.py:2059`، `tools/cluster/sync_fakes.py:11`، `test/tools/cluster/test_orchestration.py:99`.

### `infrastructure/k8s/components/local/`

- `infrastructure/k8s/components/local/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/local/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/local/kustomization.yaml:2`).
- `infrastructure/k8s/components/local/storage.yaml` — موارد معلنة: `Namespace` (`infrastructure/k8s/components/local/storage.yaml:2`)، `PersistentVolumeClaim` (`infrastructure/k8s/components/local/storage.yaml:15`)، `Deployment` (`infrastructure/k8s/components/local/storage.yaml:31`)، `Service` (`infrastructure/k8s/components/local/storage.yaml:93`)، `StorageClass` (`infrastructure/k8s/components/local/storage.yaml:110`)، `HelmChart` (`infrastructure/k8s/components/local/storage.yaml:128`)، `HelmChart` (`infrastructure/k8s/components/local/storage.yaml:166`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/base/kustomization.yaml:8`، `infrastructure/k8s/components/local/kustomization.yaml:5`.
  - عناصر مصرح بها: `Namespace` (`infrastructure/k8s/components/local/storage.yaml:2`)، `rag-storage` (`infrastructure/k8s/components/local/storage.yaml:4`)، `PersistentVolumeClaim` (`infrastructure/k8s/components/local/storage.yaml:15`)، `nfs-data` (`infrastructure/k8s/components/local/storage.yaml:17`)، `Deployment` (`infrastructure/k8s/components/local/storage.yaml:31`)، `nfs-server` (`infrastructure/k8s/components/local/storage.yaml:33`)، `Service` (`infrastructure/k8s/components/local/storage.yaml:93`)، `nfs-server` (`infrastructure/k8s/components/local/storage.yaml:95`).

### `infrastructure/k8s/components/observability-stack/`

- `infrastructure/k8s/components/observability-stack/certificate_metrics.py` — وصف الوحدة في `infrastructure/k8s/components/observability-stack/certificate_metrics.py:1`: «Export only public certificate expiry; certificate/private key contents never leave the pod.». لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق. نقطة تنفيذ مباشرة عند `infrastructure/k8s/components/observability-stack/certificate_metrics.py:34`؛ معاملات التشغيل تحددها الوحدة.
  - الواجهة العامة: `expiry` (`infrastructure/k8s/components/observability-stack/certificate_metrics.py:10`)، `serve` (`infrastructure/k8s/components/observability-stack/certificate_metrics.py:14`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/observability-stack/kustomization.yaml:13`، `infrastructure/k8s/components/observability-stack/certificates.yaml:86`.
- `infrastructure/k8s/components/observability-stack/certificates.yaml` — موارد معلنة: `ServiceAccount` (`infrastructure/k8s/components/observability-stack/certificates.yaml:2`)، `Deployment` (`infrastructure/k8s/components/observability-stack/certificates.yaml:13`)، `PodDisruptionBudget` (`infrastructure/k8s/components/observability-stack/certificates.yaml:163`)، `Service` (`infrastructure/k8s/components/observability-stack/certificates.yaml:177`)، `ServiceMonitor` (`infrastructure/k8s/components/observability-stack/certificates.yaml:196`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/observability-stack/kustomization.yaml:8`.
  - عناصر مصرح بها: `ServiceAccount` (`infrastructure/k8s/components/observability-stack/certificates.yaml:2`)، `certificate-metrics` (`infrastructure/k8s/components/observability-stack/certificates.yaml:4`)، `Deployment` (`infrastructure/k8s/components/observability-stack/certificates.yaml:13`)، `certificate-metrics` (`infrastructure/k8s/components/observability-stack/certificates.yaml:15`)، `PodDisruptionBudget` (`infrastructure/k8s/components/observability-stack/certificates.yaml:163`)، `certificate-metrics` (`infrastructure/k8s/components/observability-stack/certificates.yaml:165`)، `Service` (`infrastructure/k8s/components/observability-stack/certificates.yaml:177`)، `certificate-metrics` (`infrastructure/k8s/components/observability-stack/certificates.yaml:179`).
- `infrastructure/k8s/components/observability-stack/dashboards.yaml` — موارد معلنة: `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:2`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:26`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:51`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:76`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:99`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:124`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:147`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:176`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/observability-stack/kustomization.yaml:5`.
  - عناصر مصرح بها: `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:2`)، `rag-dashboard-overview-slo` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:4`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:26`)، `rag-dashboard-mobile-waterfall` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:28`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:51`)، `rag-dashboard-raven-waterfall` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:53`)، `ConfigMap` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:76`)، `rag-dashboard-queue-dispatcher` (`infrastructure/k8s/components/observability-stack/dashboards.yaml:78`).
- `infrastructure/k8s/components/observability-stack/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/observability-stack/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/observability-stack/kustomization.yaml:2`).
- `infrastructure/k8s/components/observability-stack/network.yaml` — موارد معلنة: `NetworkPolicy` (`infrastructure/k8s/components/observability-stack/network.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/observability-stack/kustomization.yaml:7`.
  - عناصر مصرح بها: `NetworkPolicy` (`infrastructure/k8s/components/observability-stack/network.yaml:2`)، `allow-rag-otlp` (`infrastructure/k8s/components/observability-stack/network.yaml:4`).
- `infrastructure/k8s/components/observability-stack/rules.yaml` — موارد معلنة: `PrometheusRule` (`infrastructure/k8s/components/observability-stack/rules.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/observability-stack/kustomization.yaml:6`، `infrastructure/k8s/components/request-rate/kustomization.yaml:4`، `test/inventory/non_rag_inventory.json:48`.
  - عناصر مصرح بها: `PrometheusRule` (`infrastructure/k8s/components/observability-stack/rules.yaml:2`)، `rag-platform-slos` (`infrastructure/k8s/components/observability-stack/rules.yaml:4`).
- `infrastructure/k8s/components/observability-stack/stack.yaml` — موارد معلنة: `Namespace` (`infrastructure/k8s/components/observability-stack/stack.yaml:2`)، `Namespace` (`infrastructure/k8s/components/observability-stack/stack.yaml:16`)، `HelmChart` (`infrastructure/k8s/components/observability-stack/stack.yaml:30`)، `HelmChart` (`infrastructure/k8s/components/observability-stack/stack.yaml:202`)، `HelmChart` (`infrastructure/k8s/components/observability-stack/stack.yaml:283`)، `HelmChart` (`infrastructure/k8s/components/observability-stack/stack.yaml:327`)، `HelmChart` (`infrastructure/k8s/components/observability-stack/stack.yaml:392`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/observability-stack/kustomization.yaml:4`.
  - عناصر مصرح بها: `Namespace` (`infrastructure/k8s/components/observability-stack/stack.yaml:2`)، `monitoring` (`infrastructure/k8s/components/observability-stack/stack.yaml:4`)، `Namespace` (`infrastructure/k8s/components/observability-stack/stack.yaml:16`)، `monitoring-nodes` (`infrastructure/k8s/components/observability-stack/stack.yaml:18`)، `HelmChart` (`infrastructure/k8s/components/observability-stack/stack.yaml:30`)، `rag-monitoring` (`infrastructure/k8s/components/observability-stack/stack.yaml:32`)، `HelmChart` (`infrastructure/k8s/components/observability-stack/stack.yaml:202`)، `loki` (`infrastructure/k8s/components/observability-stack/stack.yaml:204`).

### `infrastructure/k8s/components/observability/`

- `infrastructure/k8s/components/observability/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/observability/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/observability/kustomization.yaml:2`).
- `infrastructure/k8s/components/observability/monitoring.yaml` — موارد معلنة: `ServiceAccount` (`infrastructure/k8s/components/observability/monitoring.yaml:2`)، `Deployment` (`infrastructure/k8s/components/observability/monitoring.yaml:13`)، `PodDisruptionBudget` (`infrastructure/k8s/components/observability/monitoring.yaml:154`)، `Service` (`infrastructure/k8s/components/observability/monitoring.yaml:168`)، `ServiceMonitor` (`infrastructure/k8s/components/observability/monitoring.yaml:187`)، `ServiceMonitor` (`infrastructure/k8s/components/observability/monitoring.yaml:214`)، `ServiceMonitor` (`infrastructure/k8s/components/observability/monitoring.yaml:241`)، `ServiceMonitor` (`infrastructure/k8s/components/observability/monitoring.yaml:268`)، `ServiceMonitor` (`infrastructure/k8s/components/observability/monitoring.yaml:295`)، `ServiceMonitor` (`infrastructure/k8s/components/observability/monitoring.yaml:322`)، `ServiceMonitor` (`infrastructure/k8s/components/observability/monitoring.yaml:351`)، `ServiceMonitor` (`infrastructure/k8s/components/observability/monitoring.yaml:373`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/llm-d/kustomization.yaml:7`، `infrastructure/k8s/components/observability/kustomization.yaml:4`.
  - عناصر مصرح بها: `ServiceAccount` (`infrastructure/k8s/components/observability/monitoring.yaml:2`)، `queue-metrics` (`infrastructure/k8s/components/observability/monitoring.yaml:4`)، `Deployment` (`infrastructure/k8s/components/observability/monitoring.yaml:13`)، `queue-metrics` (`infrastructure/k8s/components/observability/monitoring.yaml:15`)، `PodDisruptionBudget` (`infrastructure/k8s/components/observability/monitoring.yaml:154`)، `queue-metrics` (`infrastructure/k8s/components/observability/monitoring.yaml:156`)، `Service` (`infrastructure/k8s/components/observability/monitoring.yaml:168`)، `queue-metrics` (`infrastructure/k8s/components/observability/monitoring.yaml:170`).
- `infrastructure/k8s/components/observability/queue_metrics.py` — وصف الوحدة في `infrastructure/k8s/components/observability/queue_metrics.py:1`: «Bounded, read-only queue/SLO metrics independent of scaled application workers.». إعدادات البيئة: `QUEUE_METRICS_DATABASE_URL` (`infrastructure/k8s/components/observability/queue_metrics.py:70`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/k8s/test_queue_metrics.py:5`. نقطة تنفيذ مباشرة عند `infrastructure/k8s/components/observability/queue_metrics.py:103`؛ معاملات التشغيل تحددها الوحدة.
  - الواجهة العامة: `collect_metrics` (`infrastructure/k8s/components/observability/queue_metrics.py:39`)، `main` (`infrastructure/k8s/components/observability/queue_metrics.py:66`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/observability/kustomization.yaml:9`، `infrastructure/k8s/components/observability/monitoring.yaml:83`، `test/infrastructure/k8s/test_queue_metrics.py:5`.

### `infrastructure/k8s/components/request-rate/`

- `infrastructure/k8s/components/request-rate/adapter-rules.yaml` — موارد معلنة: `ConfigMap` (`infrastructure/k8s/components/request-rate/adapter-rules.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/request-rate/kustomization.yaml:4`، `test/inventory/non_rag_inventory.json:48`.
  - عناصر مصرح بها: `ConfigMap` (`infrastructure/k8s/components/request-rate/adapter-rules.yaml:2`)، `rag-prometheus-adapter-rules` (`infrastructure/k8s/components/request-rate/adapter-rules.yaml:4`).
- `infrastructure/k8s/components/request-rate/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/request-rate/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/request-rate/kustomization.yaml:2`).

### `infrastructure/k8s/components/security/`

- `infrastructure/k8s/components/security/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/security/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/security/kustomization.yaml:2`).
- `infrastructure/k8s/components/security/network-policies.yaml` — موارد معلنة: `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:2`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:19`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:46`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:96`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:142`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:190`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:238`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:271`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:307`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:336`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:359`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:386`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/security/kustomization.yaml:4`، `infrastructure/k8s/components/llm-d/kustomization.yaml:6`.
  - عناصر مصرح بها: `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:2`)، `default-deny` (`infrastructure/k8s/components/security/network-policies.yaml:4`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:19`)، `allow-dns` (`infrastructure/k8s/components/security/network-policies.yaml:21`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:46`)، `allow-mariadb-rag` (`infrastructure/k8s/components/security/network-policies.yaml:48`)، `NetworkPolicy` (`infrastructure/k8s/components/security/network-policies.yaml:96`)، `allow-redis` (`infrastructure/k8s/components/security/network-policies.yaml:98`).

### `infrastructure/k8s/components/stateful-data/`

- `infrastructure/k8s/components/stateful-data/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/stateful-data/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/stateful-data/kustomization.yaml:2`).
- `infrastructure/k8s/components/stateful-data/stores.yaml` — موارد معلنة: `ServiceAccount` (`infrastructure/k8s/components/stateful-data/stores.yaml:2`)، `StatefulSet` (`infrastructure/k8s/components/stateful-data/stores.yaml:13`)، `Service` (`infrastructure/k8s/components/stateful-data/stores.yaml:230`)، `PodDisruptionBudget` (`infrastructure/k8s/components/stateful-data/stores.yaml:253`)، `ConfigMap` (`infrastructure/k8s/components/stateful-data/stores.yaml:271`)، `NetworkPolicy` (`infrastructure/k8s/components/stateful-data/stores.yaml:287`)، `ServiceAccount` (`infrastructure/k8s/components/stateful-data/stores.yaml:333`)، `StatefulSet` (`infrastructure/k8s/components/stateful-data/stores.yaml:344`)، `Service` (`infrastructure/k8s/components/stateful-data/stores.yaml:536`)، `PodDisruptionBudget` (`infrastructure/k8s/components/stateful-data/stores.yaml:559`)، `NetworkPolicy` (`infrastructure/k8s/components/stateful-data/stores.yaml:577`)، `ServiceAccount` (`infrastructure/k8s/components/stateful-data/stores.yaml:609`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/stateful-data/kustomization.yaml:4`.
  - عناصر مصرح بها: `ServiceAccount` (`infrastructure/k8s/components/stateful-data/stores.yaml:2`)، `mariadb-rag` (`infrastructure/k8s/components/stateful-data/stores.yaml:4`)، `StatefulSet` (`infrastructure/k8s/components/stateful-data/stores.yaml:13`)، `mariadb-rag` (`infrastructure/k8s/components/stateful-data/stores.yaml:15`)، `Service` (`infrastructure/k8s/components/stateful-data/stores.yaml:230`)، `mariadb-rag` (`infrastructure/k8s/components/stateful-data/stores.yaml:232`)، `PodDisruptionBudget` (`infrastructure/k8s/components/stateful-data/stores.yaml:253`)، `mariadb-rag` (`infrastructure/k8s/components/stateful-data/stores.yaml:255`).

### `infrastructure/k8s/components/vpa/`

- `infrastructure/k8s/components/vpa/kustomization.yaml` — موارد معلنة: `Component` (`infrastructure/k8s/components/vpa/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Component` (`infrastructure/k8s/components/vpa/kustomization.yaml:2`).
- `infrastructure/k8s/components/vpa/recommendations.yaml` — موارد معلنة: `VerticalPodAutoscaler` (`infrastructure/k8s/components/vpa/recommendations.yaml:2`)، `VerticalPodAutoscaler` (`infrastructure/k8s/components/vpa/recommendations.yaml:17`)، `VerticalPodAutoscaler` (`infrastructure/k8s/components/vpa/recommendations.yaml:32`)، `VerticalPodAutoscaler` (`infrastructure/k8s/components/vpa/recommendations.yaml:47`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/components/vpa/kustomization.yaml:4`.
  - عناصر مصرح بها: `VerticalPodAutoscaler` (`infrastructure/k8s/components/vpa/recommendations.yaml:2`)، `api` (`infrastructure/k8s/components/vpa/recommendations.yaml:4`)، `VerticalPodAutoscaler` (`infrastructure/k8s/components/vpa/recommendations.yaml:17`)، `gateway` (`infrastructure/k8s/components/vpa/recommendations.yaml:19`)، `VerticalPodAutoscaler` (`infrastructure/k8s/components/vpa/recommendations.yaml:32`)، `dispatcher` (`infrastructure/k8s/components/vpa/recommendations.yaml:34`)، `VerticalPodAutoscaler` (`infrastructure/k8s/components/vpa/recommendations.yaml:47`)، `library-worker` (`infrastructure/k8s/components/vpa/recommendations.yaml:49`).

### `infrastructure/k8s/`

- `infrastructure/k8s/kube-linter.yaml` — إعداد YAML؛ بداية المحتوى `infrastructure/k8s/kube-linter.yaml:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/tools/validate.sh:30`.

### `infrastructure/k8s/observability/`

- `infrastructure/k8s/observability/versions.lock.md` — عنوان المستند: «Offline version lock — 2026-11-29» (`infrastructure/k8s/observability/versions.lock.md:1`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `tools/cluster/README.ar.md:16`، `tools/cluster/REPORT.ar.md:33`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/README.md:618`، `infrastructure/k8s/schemas/README.md:48`، `test/infrastructure/k8s/test_cluster_profiles.py:147`، `tools/cluster/server/install.sh:14`، `tools/cluster/README.ar.md:16`.

### `infrastructure/k8s/overlays/dev/`

- `infrastructure/k8s/overlays/dev/data-aliases.yaml` — موارد معلنة: `Service` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:2`)، `Service` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:19`)، `Service` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:36`)، `Service` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:53`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/overlays/dev/kustomization.yaml:6`.
  - عناصر مصرح بها: `Service` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:2`)، `mariadb-rag` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:4`)، `Service` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:19`)، `redis` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:21`)، `Service` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:36`)، `auth-replay` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:38`)، `Service` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:53`)، `qdrant` (`infrastructure/k8s/overlays/dev/data-aliases.yaml:55`).

### `infrastructure/k8s/overlays/dev/data/`

- `infrastructure/k8s/overlays/dev/data/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/dev/data/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/dev/data/kustomization.yaml:2`).
- `infrastructure/k8s/overlays/dev/data/namespace.yaml` — موارد معلنة: `Namespace` (`infrastructure/k8s/overlays/dev/data/namespace.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/base/kustomization.yaml:4`، `infrastructure/k8s/overlays/dev/data/kustomization.yaml:4`، `test/inventory/non_rag_inventory.json:97`.
  - عناصر مصرح بها: `Namespace` (`infrastructure/k8s/overlays/dev/data/namespace.yaml:2`)، `rag-data` (`infrastructure/k8s/overlays/dev/data/namespace.yaml:4`).
- `infrastructure/k8s/overlays/dev/data/secrets.yaml` — محجوب بموجب حظر قراءة `.env*` والأسرار؛ المحتوى والواجهة والإعدادات والأمر غير مؤكد لأن القراءة محظورة.

### `infrastructure/k8s/overlays/dev/`

- `infrastructure/k8s/overlays/dev/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/dev/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/dev/kustomization.yaml:2`).
- `infrastructure/k8s/overlays/dev/secrets.yaml` — محجوب بموجب حظر قراءة `.env*` والأسرار؛ المحتوى والواجهة والإعدادات والأمر غير مؤكد لأن القراءة محظورة.

### `infrastructure/k8s/overlays/gpu-llm-d/`

- `infrastructure/k8s/overlays/gpu-llm-d/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/gpu-llm-d/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/gpu-llm-d/kustomization.yaml:2`).

### `infrastructure/k8s/overlays/local-k3s/`

- `infrastructure/k8s/overlays/local-k3s/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/local-k3s/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/local-k3s/kustomization.yaml:2`).

### `infrastructure/k8s/overlays/prod-policy/`

- `infrastructure/k8s/overlays/prod-policy/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/prod-policy/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/prod-policy/kustomization.yaml:2`).

### `infrastructure/k8s/overlays/prod-request-rate/`

- `infrastructure/k8s/overlays/prod-request-rate/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/prod-request-rate/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/prod-request-rate/kustomization.yaml:2`).

### `infrastructure/k8s/overlays/prod-stateful/`

- `infrastructure/k8s/overlays/prod-stateful/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/prod-stateful/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/prod-stateful/kustomization.yaml:2`).

### `infrastructure/k8s/overlays/prod-vpa/`

- `infrastructure/k8s/overlays/prod-vpa/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/prod-vpa/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/prod-vpa/kustomization.yaml:2`).

### `infrastructure/k8s/overlays/prod/`

- `infrastructure/k8s/overlays/prod/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/prod/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/prod/kustomization.yaml:2`).

### `infrastructure/k8s/overlays/server-shadow/`

- `infrastructure/k8s/overlays/server-shadow/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/server-shadow/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/server-shadow/kustomization.yaml:2`).
- `infrastructure/k8s/overlays/server-shadow/quota.yaml` — موارد معلنة: `ResourceQuota` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:2`)، `ResourceQuota` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:18`)، `ResourceQuota` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:32`)، `ResourceQuota` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:46`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/overlays/server-shadow/kustomization.yaml:5`.
  - عناصر مصرح بها: `ResourceQuota` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:2`)، `shadow-budget` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:4`)، `ResourceQuota` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:18`)، `shadow-budget` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:20`)، `ResourceQuota` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:32`)، `shadow-budget` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:34`)، `ResourceQuota` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:46`)، `shadow-budget` (`infrastructure/k8s/overlays/server-shadow/quota.yaml:48`).

### `infrastructure/k8s/overlays/staging/`

- `infrastructure/k8s/overlays/staging/kustomization.yaml` — موارد معلنة: `Kustomization` (`infrastructure/k8s/overlays/staging/kustomization.yaml:2`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - عناصر مصرح بها: `Kustomization` (`infrastructure/k8s/overlays/staging/kustomization.yaml:2`).

### `infrastructure/k8s/schemas/`

- `infrastructure/k8s/schemas/README.md` — عنوان المستند: «Schema provenance» (`infrastructure/k8s/schemas/README.md:1`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.

### `infrastructure/k8s/schemas/apiextensions.k8s.io/`

- `infrastructure/k8s/schemas/apiextensions.k8s.io/customresourcedefinition_v1.json` — بيانات JSON؛ بداية المحتوى `infrastructure/k8s/schemas/apiextensions.k8s.io/customresourcedefinition_v1.json:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/schemas/README.md:31`.

### `infrastructure/k8s/schemas/helm.cattle.io/`

- `infrastructure/k8s/schemas/helm.cattle.io/helmchart_v1.json` — بيانات JSON؛ بداية المحتوى `infrastructure/k8s/schemas/helm.cattle.io/helmchart_v1.json:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/schemas/README.md:44`.

### `infrastructure/k8s/schemas/inference.networking.k8s.io/`

- `infrastructure/k8s/schemas/inference.networking.k8s.io/inferencepool_v1.json` — بيانات JSON؛ بداية المحتوى `infrastructure/k8s/schemas/inference.networking.k8s.io/inferencepool_v1.json:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/schemas/README.md:3`، `test/infrastructure/k8s/test_manifests.py:397`.

### `infrastructure/k8s/schemas/k8s.bdc.internal/`

- `infrastructure/k8s/schemas/k8s.bdc.internal/gatewaycapacity_v1alpha1.json` — بيانات JSON؛ بداية المحتوى `infrastructure/k8s/schemas/k8s.bdc.internal/gatewaycapacity_v1alpha1.json:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/schemas/README.md:24`.

### `infrastructure/k8s/tools/`

- `infrastructure/k8s/tools/validate.sh` — برنامج shell؛ بداية المحتوى `infrastructure/k8s/tools/validate.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/k8s/README.md:561`، `tools/cluster/README.ar.md:63`. أمر التشغيل: `infrastructure/k8s/tools/validate.sh` (`infrastructure/k8s/README.md:561`).
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/k8s/README.md:34`، `infrastructure/k8s/README.md:561`، `test/infrastructure/k8s/test_cluster_profiles.py:179`، `test/infrastructure/k8s/test_manifests.py:195`، `test/infrastructure/k8s/test_manifests.py:200`.

### `infrastructure/local_backend/`

- `infrastructure/local_backend/compose.yml` — تعريف خدمات Compose (`infrastructure/local_backend/compose.yml:12`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:111`، `tools/load/rig/compose.override.yml:1`، `tools/load/rig/README.md:9`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:111`، `tools/load/rig/compose.override.yml:1`، `tools/dev/local_backend.py:6`، `tools/load/rig/README.md:9`.
  - عناصر مصرح بها: `rag-local-backend` (`infrastructure/local_backend/compose.yml:10`).
- `infrastructure/local_backend/dev-identities.example.json` — بيانات JSON؛ بداية المحتوى `infrastructure/local_backend/dev-identities.example.json:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:118`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:118`، `tools/dev/local_backend.py:47`.
- `infrastructure/local_backend/seed-courses.example.json` — بيانات JSON؛ بداية المحتوى `infrastructure/local_backend/seed-courses.example.json:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:125`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:125`، `tools/dev/local_backend.py:48`.

### `infrastructure/modal/`

- `infrastructure/modal/README.md` — عنوان المستند: «Modal HTTP inference» (`infrastructure/modal/README.md:1`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `scr/pyproject.toml:62`، `scr/requirements.txt:1`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `scr/requirements.txt:1`، `scr/pyproject.toml:62`.

### `infrastructure/monitoring/`

- `infrastructure/monitoring/README.md` — عنوان المستند: «Private local monitoring» (`infrastructure/monitoring/README.md:1`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/monitoring/alerts.yml:10`، `infrastructure/monitoring/alerts.yml:16`، `infrastructure/monitoring/alerts.yml:25`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/monitoring/alerts.yml:10`، `infrastructure/monitoring/alerts.yml:16`، `infrastructure/monitoring/alerts.yml:25`، `infrastructure/monitoring/alerts.yml:32`، `infrastructure/monitoring/alerts.yml:39`.
- `infrastructure/monitoring/alerts.yml` — إعداد YAML؛ بداية المحتوى `infrastructure/monitoring/alerts.yml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:132`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/monitoring/prometheus.gpu-free.yml:7`، `infrastructure/monitoring/README.md:90`، `infrastructure/monitoring/compose.yml:43`، `infrastructure/monitoring/prometheus.yml:4`، `test/scr/gpu_modal/gateway/test_deployment_config.py:86`.
- `infrastructure/monitoring/compose.yml` — تعريف خدمات Compose (`infrastructure/monitoring/compose.yml:6`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:139`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:139`.

### `infrastructure/monitoring/dashboards/`

- `infrastructure/monitoring/dashboards/library.json` — بيانات JSON؛ بداية المحتوى `infrastructure/monitoring/dashboards/library.json:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:146`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/prepare_service_auth_keyrings.py:39`، `infrastructure/raven_isolated/prepare_service_auth_keyrings.py:46`، `infrastructure/raven_isolated/prepare_service_auth_keyrings.py:56`، `infrastructure/raven_isolated/DEV_CONSOLE.md:22`، `infrastructure/raven_isolated/dev-console.compose.yml:37`.
- `infrastructure/monitoring/dashboards/questions.json` — بيانات JSON؛ بداية المحتوى `infrastructure/monitoring/dashboards/questions.json:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:153`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `tools/dev/harness_eval/build_cases_v2.py:15`، `tools/dev/harness_eval/build_cases_v2.py:217`، `test/inventory/non_rag_inventory.json:153`، `test/tools/dev/test_assistant_eval.py:12`، `test/tools/dev/test_turn_analysis_cases.py:11`.
- `infrastructure/monitoring/dashboards/rag.json` — بيانات JSON؛ بداية المحتوى `infrastructure/monitoring/dashboards/rag.json:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:160`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:160`.
- `infrastructure/monitoring/dashboards/resources.json` — بيانات JSON؛ بداية المحتوى `infrastructure/monitoring/dashboards/resources.json:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:167`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:167`.

### `infrastructure/monitoring/`

- `infrastructure/monitoring/gpu-free.compose.yml` — تعريف خدمات Compose (`infrastructure/monitoring/gpu-free.compose.yml:3`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:174`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/monitoring/README.md:118`، `test/inventory/non_rag_inventory.json:174`.
- `infrastructure/monitoring/prometheus.gpu-free.yml` — إعداد YAML؛ بداية المحتوى `infrastructure/monitoring/prometheus.gpu-free.yml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:181`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/monitoring/README.md:119`، `infrastructure/monitoring/gpu-free.compose.yml:6`، `test/scr/gpu_modal/gateway/test_deployment_config.py:78`، `test/inventory/non_rag_inventory.json:181`.
- `infrastructure/monitoring/prometheus.yml` — إعداد YAML؛ بداية المحتوى `infrastructure/monitoring/prometheus.yml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:188`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:188`.

### `infrastructure/monitoring/provisioning/dashboards/`

- `infrastructure/monitoring/provisioning/dashboards/default.yml` — إعداد YAML؛ بداية المحتوى `infrastructure/monitoring/provisioning/dashboards/default.yml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:195`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:195`.

### `infrastructure/monitoring/provisioning/datasources/`

- `infrastructure/monitoring/provisioning/datasources/prometheus.yml` — إعداد YAML؛ بداية المحتوى `infrastructure/monitoring/provisioning/datasources/prometheus.yml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:202`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/monitoring/prometheus.gpu-free.yml:3`، `infrastructure/monitoring/README.md:89`، `infrastructure/monitoring/compose.yml:39`، `infrastructure/monitoring/compose.yml:42`، `infrastructure/monitoring/compose.yml:50`.

### `infrastructure/mvp_validation/`

- `infrastructure/mvp_validation/Dockerfile` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/mvp_validation/Dockerfile:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/mvp_validation/compose.ops.yml:10`، `infrastructure/mvp_validation/compose.yml:28`، `test/boundaries/test_dependency_security_floors.py:172`. يختاره Compose للبناء (`infrastructure/mvp_validation/compose.yml:28`).
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/ci/run_checks.sh:24`، `infrastructure/ci/run_checks.sh:29`، `Makefile:51`، `Makefile:121`، `Makefile:134`.
- `infrastructure/mvp_validation/Dockerfile.ops` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/mvp_validation/Dockerfile.ops:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/mvp_validation/compose.ops.yml:10`، `test/boundaries/test_dependency_security_floors.py:173`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/mvp_validation/compose.ops.yml:10`، `test/boundaries/test_dependency_security_floors.py:173`.
- `infrastructure/mvp_validation/OPS.md` — عنوان المستند: «اختبار backup/restore المحلي عبر Compose» (`infrastructure/mvp_validation/OPS.md:1`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
- `infrastructure/mvp_validation/bootstrap.py` — وحدة Python؛ بداية المحتوى `infrastructure/mvp_validation/bootstrap.py:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق. أمر التشغيل المستقل غير مؤكد: لم تظهر نقطة تنفيذ مباشرة مثبتة في المراجعة الآلية.
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
- `infrastructure/mvp_validation/compose.ops.yml` — تعريف خدمات Compose (`infrastructure/mvp_validation/compose.ops.yml:3`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/mvp_validation/OPS.md:19`، `infrastructure/mvp_validation/OPS.md:22`، `test/inventory/non_rag_inventory.json:216`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/mvp_validation/OPS.md:19`، `infrastructure/mvp_validation/OPS.md:22`، `test/inventory/non_rag_inventory.json:216`.
- `infrastructure/mvp_validation/compose.yml` — تعريف خدمات Compose (`infrastructure/mvp_validation/compose.yml:2`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/mvp_validation/OPS.md:18`، `infrastructure/mvp_validation/OPS.md:21`، `test/inventory/non_rag_inventory.json:223`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/mvp_validation/OPS.md:18`، `infrastructure/mvp_validation/OPS.md:21`، `test/inventory/non_rag_inventory.json:223`.
  - عناصر مصرح بها: `rag-mvp-validation-20261017` (`infrastructure/mvp_validation/compose.yml:1`).
- `infrastructure/mvp_validation/probe.py` — وصف الوحدة في `infrastructure/mvp_validation/probe.py:1`: «Real disposable service probes; execute only with docker compose run.». لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق. أمر التشغيل المستقل غير مؤكد: لم تظهر نقطة تنفيذ مباشرة مثبتة في المراجعة الآلية.
  - الواجهة العامة: `check` (`infrastructure/mvp_validation/probe.py:17`)، `seed` (`infrastructure/mvp_validation/probe.py:25`)، `read` (`infrastructure/mvp_validation/probe.py:35`)، `atomic` (`infrastructure/mvp_validation/probe.py:42`)، `search` (`infrastructure/mvp_validation/probe.py:49`)، `rollback` (`infrastructure/mvp_validation/probe.py:54`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.py:1418`، `test/inventory/non_rag_inventory.py:1419`، `test/inventory/non_rag_inventory.py:1420`، `test/inventory/non_rag_inventory.py:1421`، `test/inventory/non_rag_inventory.py:1422`.

### `infrastructure/production/`

- `infrastructure/production/.env.production.example` — أسماء إعدادات البيئة دون قيم: `RAG_APP_IMAGE` (`infrastructure/production/.env.production.example:16`)، `RAG_GATEWAY_IMAGE` (`infrastructure/production/.env.production.example:17`)، `RAG_SECRETS_DIR` (`infrastructure/production/.env.production.example:21`)، `RAG_API_BIND_IP` (`infrastructure/production/.env.production.example:26`)، `RAG_API_PORT` (`infrastructure/production/.env.production.example:27`)، `RAG_API_AUTHORITY` (`infrastructure/production/.env.production.example:30`)، `RAG_FRAPPE_SITE` (`infrastructure/production/.env.production.example:38`)، `RAG_FRAPPE_BASE_URL` (`infrastructure/production/.env.production.example:39`)، `RAG_FRAPPE_ASSISTANT_USER` (`infrastructure/production/.env.production.example:40`)، `RAG_FRAPPE_TIMEZONE` (`infrastructure/production/.env.production.example:41`)، `RAG_FRAPPE_HOST_ENTRY` (`infrastructure/production/.env.production.example:42`)، `RAG_GATEWAY_KEY_ID` (`infrastructure/production/.env.production.example:47`)، `RAG_NATIVE_FEEDBACK_KEY_ID` (`infrastructure/production/.env.production.example:49`)، `RAG_LMS_SYNC_ENABLED` (`infrastructure/production/.env.production.example:55`)، `RAG_LMS_SYNC_INTERVAL_SECONDS` (`infrastructure/production/.env.production.example:57`)، `RAG_LIBRARY_MANUAL_UPLOAD_ENABLED` (`infrastructure/production/.env.production.example:61`)، `RAG_DB_NAME` (`infrastructure/production/.env.production.example:65`)، `RAG_DB_USER` (`infrastructure/production/.env.production.example:66`)، `RAG_MEDMO_MODEL` (`infrastructure/production/.env.production.example:67`)، `RAG_ASSISTANT_API_ENABLED` (`infrastructure/production/.env.production.example:70`)، `RAG_ASSISTANT_CLIENT_IDS` (`infrastructure/production/.env.production.example:71`)، `RAG_ASSISTANT_CLIENT_IP_HEADER` (`infrastructure/production/.env.production.example:72`)، `RAG_EGRESS_SUBNET` (`infrastructure/production/.env.production.example:75`)، `RAG_BACKEND_SUBNET` (`infrastructure/production/.env.production.example:78`)، `RAG_BGE_TOKENIZER_FILE` (`infrastructure/production/.env.production.example:81`).
- `infrastructure/production/RUNBOOK.md` — مستند؛ بداية المحتوى `infrastructure/production/RUNBOOK.md:145`. إعدادات البيئة: `RAVEN_BRIDGE_CALLBACK_URL` (`infrastructure/production/RUNBOOK.md:647`)، `RAVEN_LIBRARY_QDRANT_API_KEY` (`infrastructure/production/RUNBOOK.md:967`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `README.md:262`، `test/infrastructure/production/test_runbook_safety.py:11`، `test/tools/production/test_runbook_tools_ship.py:14`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `README.md:262`، `infrastructure/production/systemd/rag-log-archive.timer:2`، `infrastructure/production/compose.yml:2`، `infrastructure/production/compose.yml:4`، `infrastructure/production/compose.yml:49`.
- `infrastructure/production/compose.build.yml` — تعريف خدمات Compose (`infrastructure/production/compose.build.yml:15`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:230`، `test/tools/test_chat_jobs.py:240`، `test/tools/production/test_release_scripts.py:126`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/production/compose.yml:72`، `infrastructure/production/compose.yml:631`، `infrastructure/production/RUNBOOK.md:13`، `test/tools/production/test_release_scripts.py:126`، `test/tools/production/test_release_scripts.py:217`.
- `infrastructure/production/compose.yml` — تعريف خدمات Compose (`infrastructure/production/compose.yml:376`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/ci/run_checks.sh:21`، `infrastructure/production/compose.build.yml:1`، `infrastructure/k8s/README.md:4`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/ci/run_checks.sh:21`، `infrastructure/k8s/README.md:4`، `infrastructure/production/compose.build.yml:1`، `infrastructure/raven_isolated/library.activate.compose.yml:60`، `scr/integrations/lms_sync_app.py:54`.
  - عناصر مصرح بها: `rag-assistant` (`infrastructure/production/compose.yml:51`).

### `infrastructure/production/owned-lifecycle/`

- `infrastructure/production/owned-lifecycle/G2_SUPPLEMENT.md` — عنوان المستند: «ملحق G2 — أدوات تشغيل مشاريعنا وحراسة المنفذين» (`infrastructure/production/owned-lifecycle/G2_SUPPLEMENT.md:1`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `tools/production/build_owned_ops.py:12`.
- `infrastructure/production/owned-lifecycle/VM_TEST_RECIPE.md` — عنوان المستند: «اختبار P4 المحلي — root ينفذه لاحقًا فقط» (`infrastructure/production/owned-lifecycle/VM_TEST_RECIPE.md:1`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `tools/production/build_owned_ops.py:12`.
- `infrastructure/production/owned-lifecycle/rag-port-guard.service` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/production/owned-lifecycle/rag-port-guard.service:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/production/owned-lifecycle/rag-stack.service:3`، `infrastructure/production/owned-lifecycle/rag-stack.service:4`، `infrastructure/production/owned-lifecycle/G2_SUPPLEMENT.md:76`، `test/tools/production/test_owned_lifecycle.py:161`، `test/tools/production/test_owned_lifecycle.py:162`.
- `infrastructure/production/owned-lifecycle/rag-stack.service` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/production/owned-lifecycle/rag-stack.service:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/tools/production/test_owned_lifecycle.py:370`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/tools/production/test_owned_lifecycle.py:160`، `test/tools/production/test_owned_lifecycle.py:275`، `test/tools/production/test_owned_lifecycle.py:370`، `tools/production/build_owned_ops.py:12`.
- `infrastructure/production/owned-lifecycle/restart-no.override.yml` — تعريف خدمات Compose (`infrastructure/production/owned-lifecycle/restart-no.override.yml:2`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:244`، `test/tools/production/test_owned_lifecycle.py:513`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/production/owned-lifecycle/G2_SUPPLEMENT.md:32`، `test/inventory/non_rag_inventory.json:244`، `test/tools/production/test_owned_lifecycle.py:112`، `test/tools/production/test_owned_lifecycle.py:383`، `test/tools/production/test_owned_lifecycle.py:411`.

### `infrastructure/production/secrets.example/`

- `infrastructure/production/secrets.example/app.env.example` — محجوب بموجب حظر قراءة `.env*` والأسرار؛ المحتوى والواجهة والإعدادات والأمر غير مؤكد لأن القراءة محظورة.
- `infrastructure/production/secrets.example/gateway.env.example` — محجوب بموجب حظر قراءة `.env*` والأسرار؛ المحتوى والواجهة والإعدادات والأمر غير مؤكد لأن القراءة محظورة.
- `infrastructure/production/secrets.example/langsmith.env.example` — محجوب بموجب حظر قراءة `.env*` والأسرار؛ المحتوى والواجهة والإعدادات والأمر غير مؤكد لأن القراءة محظورة.
- `infrastructure/production/secrets.example/qdrant.env.example` — محجوب بموجب حظر قراءة `.env*` والأسرار؛ المحتوى والواجهة والإعدادات والأمر غير مؤكد لأن القراءة محظورة.

### `infrastructure/production/systemd/`

- `infrastructure/production/systemd/rag-log-archive.service` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/production/systemd/rag-log-archive.service:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/tools/production/test_release_scripts.py:137`، `tools/production/build_release.sh:145`، `tools/production/build_release.sh:354`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/tools/production/test_release_scripts.py:137`، `tools/production/build_release.sh:145`، `tools/production/build_release.sh:354`.
- `infrastructure/production/systemd/rag-log-archive.timer` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/production/systemd/rag-log-archive.timer:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/tools/production/test_release_scripts.py:138`، `tools/production/archive_logs.sh:12`، `tools/production/build_release.sh:146`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/production/RUNBOOK.md:1399`، `test/tools/production/test_release_scripts.py:138`، `tools/production/build_release.sh:146`، `tools/production/build_release.sh:355`، `tools/production/archive_logs.sh:12`.

### `infrastructure/qdrant/`

- `infrastructure/qdrant/README.md` — عنوان المستند: «Project Qdrant service» (`infrastructure/qdrant/README.md:1`). لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
- `infrastructure/qdrant/compose.yaml` — تعريف خدمات Compose (`infrastructure/qdrant/compose.yaml:3`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/qdrant/README.md:20`، `infrastructure/qdrant/README.md:26`، `infrastructure/qdrant/README.md:27`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/qdrant/README.md:20`، `infrastructure/qdrant/README.md:26`، `infrastructure/qdrant/README.md:27`، `infrastructure/qdrant/README.md:28`، `infrastructure/qdrant/README.md:35`.
  - عناصر مصرح بها: `rag-system-mvp-uni-qdrant` (`infrastructure/qdrant/compose.yaml:1`).

### `infrastructure/raven_isolated/`

- `infrastructure/raven_isolated/.gitignore` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/raven_isolated/.gitignore:1`. لم يُعثر على ذكر للمسار أو اسم الوحدة في البحث السابق.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `.gitignore:168`، `.gitignore:169`، `.gitignore:226`، `scr/gpu_modal/prepare2.py:98`، `test/infrastructure/production/test_compose.py:494`.
- `infrastructure/raven_isolated/DEV_CONSOLE.md` — عنوان المستند: «الـdev signing console (للتطوير المحلي بس)» (`infrastructure/raven_isolated/DEV_CONSOLE.md:1`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `tools/dev_console/__init__.py:12`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `tools/dev_console/__init__.py:12`.
- `infrastructure/raven_isolated/LANGSMITH.md` — عنوان المستند: «تتبّع LangSmith بالنص الكامل (M8.1)» (`infrastructure/raven_isolated/LANGSMITH.md:1`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/raven_isolated/api.compose.yml:233`، `tools/dev/local_backend.py:55`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/library.activate.compose.yml:119`، `infrastructure/raven_isolated/api.compose.yml:152`، `infrastructure/raven_isolated/api.compose.yml:233`، `tools/dev/local_backend.py:55`.
- `infrastructure/raven_isolated/api-start.sh` — برنامج shell؛ بداية المحتوى `infrastructure/raven_isolated/api-start.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `scr/gpu_modal/prepare2.py:107`، `test/infrastructure/raven_isolated/test_api_start.py:8`، `test/infrastructure/raven_isolated/test_api_start.py:50`. `api-start.sh up -d` (`infrastructure/raven_isolated/DEV_CONSOLE.md:33`).
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/dev-console.sh:9`، `infrastructure/raven_isolated/dev-console.sh:35`، `infrastructure/raven_isolated/DEV_CONSOLE.md:33`، `infrastructure/raven_isolated/dev-console.compose.yml:4`، `infrastructure/raven_isolated/dev-console.compose.yml:5`.
- `infrastructure/raven_isolated/api.Dockerfile` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/raven_isolated/api.Dockerfile:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `Makefile:51`، `Makefile:121`، `infrastructure/production/compose.build.yml:19`. البناء عبر `make image` (`Makefile:51` و`Makefile:121`).
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `Makefile:51`، `Makefile:121`، `infrastructure/production/compose.build.yml:19`، `infrastructure/raven_isolated/library.activate.compose.yml:39`، `requirements-chat.txt:13`.
- `infrastructure/raven_isolated/api.Dockerfile.dockerignore` — ملف إعداد أو بيانات؛ بداية المحتوى `infrastructure/raven_isolated/api.Dockerfile.dockerignore:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:272`، `test/tools/lms_content/test_image_ships_tools.py:12`، `test/tools/production/test_runbook_tools_ship.py:16`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.py:2531`، `test/tools/production/test_runbook_tools_ship.py:16`، `test/inventory/non_rag_inventory.json:272`، `test/tools/lms_content/test_image_ships_tools.py:12`، `test/tools/test_chat_jobs.py:251`.
- `infrastructure/raven_isolated/api.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/api.compose.yml:113`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `scr/gpu_modal/docker-compose.yml:100`، `scr/gpu_modal/prepare2.py:100`، `scr/gpu_modal/prepare2.py:893`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/monitoring/prometheus.gpu-free.yml:2`، `infrastructure/raven_isolated/api.Dockerfile:31`، `infrastructure/raven_isolated/auth.activate.compose.yml:3`، `scr/gpu_modal/README.md:31`، `infrastructure/raven_isolated/library.activate.compose.yml:1`.
  - عناصر مصرح بها: `raven-isolated-api` (`infrastructure/raven_isolated/api.compose.yml:4`).
- `infrastructure/raven_isolated/auth.activate.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/auth.activate.compose.yml:6`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/raven_isolated/test_auth_activate_compose.py:8`، `test/inventory/non_rag_inventory.json:286`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/library.activate.compose.yml:2`، `infrastructure/raven_isolated/library.activate.compose.yml:101`، `infrastructure/production/compose.yml:11`، `infrastructure/production/compose.yml:894`، `infrastructure/raven_isolated/api-start.sh:30`.
- `infrastructure/raven_isolated/auth.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/auth.compose.yml:3`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:293`، `test/scr/shared/test_service_auth_redis_integration.py:102`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/auth.activate.compose.yml:2`، `infrastructure/raven_isolated/auth.activate.compose.yml:4`، `infrastructure/production/compose.yml:11`، `infrastructure/production/compose.yml:828`، `test/scr/shared/test_service_auth_redis_integration.py:102`.
- `infrastructure/raven_isolated/bootstrap.sh` — برنامج shell؛ بداية المحتوى `infrastructure/raven_isolated/bootstrap.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `scr/shared/pyproject.toml:11`، `test/infrastructure/raven_isolated/test_bootstrap.py:8`، `test/inventory/non_rag_inventory.json:300`. أمر التشغيل: `exec bash /workspace/bootstrap.sh` داخل خدمة Compose (`infrastructure/raven_isolated/compose.yml:61`).
  - الواجهة العامة: `disk_gate` (`infrastructure/raven_isolated/bootstrap.sh:19`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/compose.yml:61`، `infrastructure/raven_isolated/compose.yml:67`، `infrastructure/raven_isolated/compose.yml:70`، `scr/shared/pyproject.toml:11`، `infrastructure/production/RUNBOOK.md:1064`.
- `infrastructure/raven_isolated/compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/compose.yml:3`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/production/compose.yml:760`، `infrastructure/raven_isolated/api.compose.yml:2`، `test/inventory/non_rag_inventory.json:307`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/production/compose.yml:760`، `infrastructure/raven_isolated/api.compose.yml:2`، `test/inventory/non_rag_inventory.json:307`، `test/tools/test_raven_source_tooling.py:4`، `test/tools/test_raven_source_tooling.py:28`.
  - عناصر مصرح بها: `raven-isolated` (`infrastructure/raven_isolated/compose.yml:1`).
- `infrastructure/raven_isolated/dev-console.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/dev-console.compose.yml:21`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:314`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/dev-console.sh:9`، `infrastructure/raven_isolated/dev-console.sh:35`، `test/infrastructure/raven_isolated/test_dev_console_compose.py:20`، `test/infrastructure/raven_isolated/test_dev_console_compose.py:129`، `test/inventory/non_rag_inventory.json:314`.
- `infrastructure/raven_isolated/dev-console.sh` — برنامج shell؛ بداية المحتوى `infrastructure/raven_isolated/dev-console.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/raven_isolated/DEV_CONSOLE.md:43`، `infrastructure/raven_isolated/DEV_CONSOLE.md:56`، `infrastructure/raven_isolated/DEV_CONSOLE.md:57`. أمر التشغيل: `infrastructure/raven_isolated/dev-console.sh up` (`infrastructure/raven_isolated/DEV_CONSOLE.md:43`).
  - الواجهة العامة: `compose` (`infrastructure/raven_isolated/dev-console.sh:34`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/DEV_CONSOLE.md:43`، `infrastructure/raven_isolated/DEV_CONSOLE.md:56`، `infrastructure/raven_isolated/DEV_CONSOLE.md:57`، `infrastructure/raven_isolated/DEV_CONSOLE.md:58`، `infrastructure/raven_isolated/DEV_CONSOLE.md:127`.
- `infrastructure/raven_isolated/evaluation.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/evaluation.compose.yml:3`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/raven_isolated/test_query_evaluation_activate_compose.py:12`، `test/inventory/non_rag_inventory.json:328`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/query.evaluation.activate.compose.yml:3`، `scr/shared/env_flags.py:18`، `test/infrastructure/raven_isolated/test_api_compose.py:35`، `test/infrastructure/raven_isolated/test_query_evaluation_activate_compose.py:12`، `test/infrastructure/raven_isolated/test_evaluation_compose.py:7`.
- `infrastructure/raven_isolated/evaluation.policy.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/evaluation.policy.compose.yml:4`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/raven_isolated/test_evaluation_policy_compose.py:11`، `test/inventory/non_rag_inventory.json:335`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/infrastructure/raven_isolated/test_evaluation_policy_compose.py:11`، `test/inventory/non_rag_inventory.json:335`.
- `infrastructure/raven_isolated/gpu-free.api.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/gpu-free.api.compose.yml:3`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:342`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/monitoring/prometheus.gpu-free.yml:2`، `test/inventory/non_rag_inventory.json:342`.
- `infrastructure/raven_isolated/gpu-free.bench.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/gpu-free.bench.compose.yml:2`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:349`، `test/tools/test_raven_source_tooling.py:106`، `tools/dev/build_raven_offline_wheels.sh:6`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `tools/dev/build_raven_offline_wheels.sh:6`، `test/inventory/non_rag_inventory.json:349`، `test/tools/test_raven_source_tooling.py:106`.
- `infrastructure/raven_isolated/gpu-free.proxy.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/gpu-free.proxy.compose.yml:2`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:356`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `test/inventory/non_rag_inventory.json:356`.
  - عناصر مصرح بها: `raven-isolated-offline-proxy` (`infrastructure/raven_isolated/gpu-free.proxy.compose.yml:1`).
- `infrastructure/raven_isolated/gpu_free_ui_proxy.py` — وصف الوحدة في `infrastructure/raven_isolated/gpu_free_ui_proxy.py:1`: «Fixed TCP forwards for loopback UI access to internal-only acceptance apps.». مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/raven_isolated/test_gpu_free_ui_proxy.py:7`، `tools/dev_console/ingress.py:15`. نقطة تنفيذ مباشرة عند `infrastructure/raven_isolated/gpu_free_ui_proxy.py:58`؛ معاملات التشغيل تحددها الوحدة.
  - الواجهة العامة: `relay` (`infrastructure/raven_isolated/gpu_free_ui_proxy.py:16`)، `forward` (`infrastructure/raven_isolated/gpu_free_ui_proxy.py:21`)، `main` (`infrastructure/raven_isolated/gpu_free_ui_proxy.py:45`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/gpu-free.proxy.compose.yml:5`، `infrastructure/raven_isolated/gpu-free.proxy.compose.yml:12`، `test/infrastructure/raven_isolated/test_gpu_free_ui_proxy.py:7`، `tools/dev_console/ingress.py:15`.
- `infrastructure/raven_isolated/library.activate.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/library.activate.compose.yml:4`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `scr/stores/library/worker.py:1079`، `test/infrastructure/raven_isolated/test_library_activate_compose.py:9`، `test/inventory/non_rag_inventory.json:363`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/LANGSMITH.md:4`، `infrastructure/production/compose.yml:13`، `infrastructure/production/compose.yml:306`، `infrastructure/production/compose.yml:947`، `infrastructure/production/compose.yml:978`.
- `infrastructure/raven_isolated/library.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/library.compose.yml:5`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:370`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/production/compose.yml:12`، `test/inventory/non_rag_inventory.json:370`.
  - عناصر مصرح بها: `raven-isolated-library` (`infrastructure/raven_isolated/library.compose.yml:3`).
- `infrastructure/raven_isolated/library.hybrid.policy.activate.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/library.hybrid.policy.activate.compose.yml:23`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:377`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/production/compose.yml:15`، `infrastructure/production/compose.yml:328`، `infrastructure/raven_isolated/api-start.sh:31`، `infrastructure/production/RUNBOOK.md:1151`، `test/infrastructure/production/test_compose.py:295`.
- `infrastructure/raven_isolated/prepare_service_auth_keyrings.py` — وصف الوحدة في `infrastructure/raven_isolated/prepare_service_auth_keyrings.py:1`: «Provision isolated-only, least-privilege RFC 9421 keyrings safely.». مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/raven_isolated/dev-console.sh:29`، `infrastructure/production/RUNBOOK.md:40`، `infrastructure/raven_isolated/DEV_CONSOLE.md:35`. نقطة تنفيذ مباشرة عند `infrastructure/raven_isolated/prepare_service_auth_keyrings.py:244`؛ معاملات التشغيل تحددها الوحدة.
  - الواجهة العامة: `main` (`infrastructure/raven_isolated/prepare_service_auth_keyrings.py:236`).
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/dev-console.sh:29`، `infrastructure/raven_isolated/DEV_CONSOLE.md:35`، `infrastructure/production/RUNBOOK.md:40`، `infrastructure/production/RUNBOOK.md:394`، `test/infrastructure/raven_isolated/test_dev_console_compose.py:151`.
- `infrastructure/raven_isolated/query.evaluation.activate.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/query.evaluation.activate.compose.yml:6`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/raven_isolated/test_query_evaluation_activate_compose.py:11`، `test/inventory/non_rag_inventory.json:391`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `scr/shared/env_flags.py:20`، `test/infrastructure/raven_isolated/test_query_evaluation_activate_compose.py:11`، `test/inventory/non_rag_inventory.json:391`.
- `infrastructure/raven_isolated/query.gateway.activate.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/query.gateway.activate.compose.yml:8`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/modal/README.md:30`، `test/infrastructure/raven_isolated/test_query_gateway_activate_compose.py:9`، `test/inventory/non_rag_inventory.json:398`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/modal/README.md:30`، `infrastructure/raven_isolated/query.evaluation.activate.compose.yml:4`، `test/scr/gpu_modal/gateway/test_deployment_config.py:20`، `test/infrastructure/raven_isolated/test_query_gateway_activate_compose.py:9`، `test/inventory/non_rag_inventory.json:398`.
- `infrastructure/raven_isolated/query.hybrid.policy.activate.compose.yml` — تعريف خدمات Compose (`infrastructure/raven_isolated/query.hybrid.policy.activate.compose.yml:6`). مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/infrastructure/raven_isolated/test_query_hybrid_policy_activate_compose.py:11`، `test/inventory/non_rag_inventory.json:405`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/library.hybrid.policy.activate.compose.yml:6`، `infrastructure/raven_isolated/library.hybrid.policy.activate.compose.yml:12`، `scr/shared/env_flags.py:19`، `test/infrastructure/raven_isolated/test_query_hybrid_policy_activate_compose.py:11`، `test/inventory/non_rag_inventory.json:405`.
- `infrastructure/raven_isolated/start.sh` — برنامج shell؛ بداية المحتوى `infrastructure/raven_isolated/start.sh:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `test/inventory/non_rag_inventory.json:412`. أمر التشغيل المستقل غير مؤكد: لم تظهر نقطة تنفيذ مباشرة مثبتة في المراجعة الآلية.
  - الواجهة العامة: لا تظهر تعريفات عامة مطابقة لأنماط البحث للغة الملف؛ لا يُستنتج انعدام واجهات أخرى.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/raven_isolated/LANGSMITH.md:64`، `infrastructure/raven_isolated/dev-console.sh:9`، `infrastructure/raven_isolated/dev-console.sh:35`، `infrastructure/raven_isolated/DEV_CONSOLE.md:33`، `infrastructure/raven_isolated/dev-console.compose.yml:4`.

### الجذر

- `pyproject.toml` — إعداد TOML؛ بداية المحتوى `pyproject.toml:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/modal/README.md:68`، `infrastructure/modal/README.md:80`، `scr/pyproject.toml:10`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/modal/README.md:68`، `infrastructure/modal/README.md:80`، `scr/shared/pyproject.toml:16`، `scr/requirements.txt:35`، `scr/requirements.txt:39`.
- `pytest.ini` — إعداد INI؛ بداية المحتوى `pytest.ini:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `Makefile:84`، `pyproject.toml:22`، `requirements-test.txt:90`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `Makefile:84`، `pyproject.toml:22`، `requirements-test.txt:90`، `requirements-test.txt:94`، `test/conftest.py:249`.
- `requirements-api.txt` — ملف نصي؛ بداية المحتوى `requirements-api.txt:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `README.md:158`، `infrastructure/ci/test.Dockerfile:11`، `infrastructure/ci/test.Dockerfile:17`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `README.md:158`، `infrastructure/ci/run_checks.sh:24`، `infrastructure/ci/test.Dockerfile:11`، `infrastructure/ci/test.Dockerfile:17`، `infrastructure/raven_isolated/api.Dockerfile.dockerignore:3`.
- `requirements-chat.txt` — ملف نصي؛ بداية المحتوى `requirements-chat.txt:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/ci/test.Dockerfile:11`، `infrastructure/ci/test.Dockerfile:17`، `infrastructure/ci/run_checks.sh:24`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/ci/run_checks.sh:24`، `infrastructure/ci/test.Dockerfile:11`، `infrastructure/ci/test.Dockerfile:17`، `infrastructure/raven_isolated/api.Dockerfile.dockerignore:4`، `infrastructure/raven_isolated/api.Dockerfile:12`.
- `requirements-test.txt` — ملف نصي؛ بداية المحتوى `requirements-test.txt:1`. مراجع استعمال بالبحث عن المسار أو اسم الوحدة: `infrastructure/ci/test.Dockerfile:4`، `infrastructure/ci/test.Dockerfile:11`، `infrastructure/ci/test.Dockerfile:17`.
  - مراجع نصية إضافية بالبحث عن اسم الملف أو مساره أو الموديول: `infrastructure/ci/run_checks.sh:24`، `infrastructure/ci/test.Dockerfile:4`، `infrastructure/ci/test.Dockerfile:11`، `infrastructure/ci/test.Dockerfile:17`، `scr/DB/alembic_ownership.py:456`.

## الإحصاء النهائي

- ملفات النطاق: 184 من 184 وفق `git ls-files`؛ `tools/` مفصول بإحالة إلى الكتالوج الآخر.
- المدخلات التي بقي فيها «غير مؤكد»: 14؛ ترد أسبابها داخل المدخل، وتشمل ملفات الأسرار المحظورة وعدم ثبوت أمر تشغيل مستقل.
- مراجع البحث النصي لا تثبت وحدها أن المرجع استدعاء تنفيذي.
