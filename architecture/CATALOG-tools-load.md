# كتالوج tools/load

LANE DECISION: الاعتماد على الملفات المتتبعة وواجهاتها المباشرة — لتحديد نطاق الكتالوج وأدلة الاستدعاء.

الأوامر أدناه أمثلة من README وRUNBOOK؛ تشغيلها يتطلب بيئة rig الموصوفة هناك. أسماء env فقط، دون قيم أسرار. «لا يوجد استدعاء بالاسم» يعني أن البحث النصي لم يجد مرجعًا خارج الملف، ولا ينفي الاستدعاء الديناميكي.

## مسؤوليات المجلدات وأوامر التشغيل

- `tools/load`: إرسال burst وجمع العينات وتحليل الانكسار؛ `python -m tools.load.burst report --jobs jobs.jsonl --sent 3500` و`python tools/load/sampler.py --output samples.jsonl --seconds 1500` و`python tools/load/analyze.py samples.jsonl --output BREAKPOINT.ar.md`.
- `tools/load/fakes`: خدمات Frappe وModal محاكاة؛ `python -m uvicorn tools.load.fakes.fake_frappe:app --host 127.0.0.1 --port 18081 --workers 1 --no-access-log`.
- `tools/load/rig`: إعداد TLS والهوية وCompose للمعمل؛ `docker compose -f infrastructure/local_backend/compose.yml -f tools/load/rig/compose.override.yml up -d`.
- `tools/load/k6`: تشغيل k6 والتغطية والملخصات؛ `bash tools/load/k6/run.sh smoke` بعد إعداد `TOKENS_FILE`.
- `tools/load/k6/lib`: الإعداد والمقاييس والمزيج وHTTP؛ `bash tools/load/k6/run.sh load`.
- `tools/load/k6/lib/clients`: عملاء الخدمات والتوقيع؛ `bash tools/load/k6/run.sh contract-all`.
- `tools/load/k6/lib/data`: fixtures للأسئلة والمرفقات؛ `bash tools/load/k6/run.sh contract-all`.
- `tools/load/k6/lib/journeys`: رحلات واجهات الموبايل وRaven والمكتبة والحماية؛ `bash tools/load/k6/run.sh contract-all`.
- `tools/load/k6/lib/schemas`: مخطط OpenAPI والتحقق من الردود؛ `bash tools/load/k6/run.sh contract-all`.
- `tools/load/k6/scenarios`: نقاط دخول السيناريوهات؛ `bash tools/load/k6/run.sh stress`.
- `tools/load/k6/results/2026-11-25-local-rig`: تقرير ونتائج تشغيل محفوظة؛ النتائج مرتبطة بأمر `bash tools/load/k6/run.sh <scenario>` مع إعدادات المعمل المدونة في `RESULTS.ar.md`.
- مجلدات النتائج `contract`, `load`, `smoke`, `stress` وقرائنها ذات اللاحقة `-45893d4` تحت `tools/load/k6/results/2026-11-25-local-rig`: تحفظ `summary.json` و`summary.html` لكل سيناريو وجولة؛ أمر السيناريو الموافق مثل `bash tools/load/k6/run.sh contract` مع `RESULTS_DIR` محدد، واللاحقة تميز صورة الكود.

## الدفعة 1

### `tools/load/.gitignore`

- الغرض: قواعد تجاهل مخرجات وأسرار الاختبارات. النوع: ASCII text؛ الحجم: 44 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: Git يقرأ الأنماط؛ يحدد الملفات غير المتتبعة.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `.gitignore`, `architecture/CATALOG-scr.md`, `architecture/CATALOG-tools-dev.md`, `architecture/CATALOG-tools-infra.md`, `architecture/CATALOG-tools-ops.md`, `scr/gpu_modal/prepare2.py`, `test/boundaries/test_dependency_security_floors.py`, `test/infrastructure/production/test_compose.py`, `test/infrastructure/raven_isolated/test_api_compose.py`, `test/tools/production/test_release_scripts.py`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/REPORT-20261129.ar.md`

- الغرض: تقرير تنفيذ وقيود الإثبات. النوع: Unicode text, UTF-8 text؛ الحجم: 3434 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: يقرأه الإنسان؛ يوثق نتائج البوابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-test.md`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/__init__.py`

- الغرض: تعريف حزمة load. النوع: Python script text executable, ASCII text؛ الحجم: 72 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل عند استيراد `tools.load`.
- المدخلات والمخرجات: Python يستورد الحزمة؛ لا مخرجات مستقلة.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `.env.example`, `architecture/ARCHITECTURE-AND-FLOWS.md`, `architecture/CATALOG-scr.md`, `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-dev.md`, `architecture/CATALOG-tools-infra.md`, `architecture/CATALOG-tools-ops.md`, `architecture/CATALOG-tools.md`, `architecture/MODULAR-MONOLITH-PLAN.md`, `pyproject.toml`, `requirements-test.txt`, `scr/stores/embeddings/batching.py`, `test/boundaries/import_baseline.json`, `test/boundaries/test_dependency_security_floors.py`, `test/boundaries/test_module_boundaries.py`, `test/boundaries/test_no_ml_runtime_in_application.py`, `test/inventory/non_rag_coverage_report-20261006.json`, `test/inventory/non_rag_coverage_report.json`, `test/inventory/non_rag_inventory.json`, `test/inventory/non_rag_inventory.py`, `test/scr/gpu_modal/test_prepare2.py`, `test/scr/integrations/test_lms_contract.py`, `test/scr/routes/test___init__.py`, `test/scr/shared/prompts/test_prompts.py`, `test/scr/test_prompt_budget.py`, `test/tools/answer_evaluation/test___main__.py`, `test/tools/production/test_release_scripts.py`, `tools/production/press_rc2/COMMANDS_REVIEW.ar.md`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/analyze.py`

- الغرض: تحليل مراحل الحمل ونقطة الانكسار. النوع: Python script text executable, Unicode text, UTF-8 text؛ الحجم: 14037 bytes.
- التشغيل: `python tools/load/analyze.py samples.jsonl --k6 k6.jsonl --output BREAKPOINT.ar.md`.
- المدخلات والمخرجات: عينات JSONL وبيانات k6 ومراحل اختيارية ← تقرير Markdown.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم واسم module (قد يشير الاسم المشترك لملف آخر): `.gitignore`, `architecture/ARCHITECTURE-AND-FLOWS.md`, `architecture/CATALOG-test.md`, `infrastructure/production/owned-lifecycle/G2_SUPPLEMENT.md`, `scr/integrations/raven_job_service.py`, `scr/integrations/raven_turn_analysis.py`, `test/inventory/non_rag_inventory.py`, `test/tools/load/test_sampler_analyze.py`, `tools/dev/harness_eval/runner_v1.py`, `tools/dev/harness_eval/score_v1.py`, `tools/load/REPORT-20261129.ar.md`, `tools/load/k6/README.md`.
- الواجهة (`grep -n`): `tools/load/analyze.py:13` def timestamp(value):؛ `tools/load/analyze.py:19` def percentile(values, p):؛ `tools/load/analyze.py:28` def quantiles(values):؛ `tools/load/analyze.py:32` def slope(points):؛ `tools/load/analyze.py:42` def saturated(sample):؛ `tools/load/analyze.py:64` def analyze(samples, events=(), *, phases=None, recovery_required=True):؛ `tools/load/analyze.py:175` def inferred_phases(events):؛ `tools/load/analyze.py:188` def k6_events(lines):؛ `tools/load/analyze.py:212` def markdown(result):؛ `tools/load/analyze.py:224` def main():؛ `tools/load/analyze.py:243` if __name__ == "__main__": .

### `tools/load/burst.py`

- الغرض: إرسال دفعة أسئلة ومراقبتها وتقريرها. النوع: Python script text executable, Unicode text, UTF-8 text؛ الحجم: 17258 bytes.
- التشغيل: `python -m tools.load.burst send --count 3500 --questions questions.json --courses c1,c2 --out sent.jsonl`.
- المدخلات والمخرجات: questions وcourses ← sent JSONL ← jobs JSONL ← تقرير.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم واسم module (قد يشير الاسم المشترك لملف آخر): `README.md`, `architecture/CATALOG-scr.md`, `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-ops.md`, `architecture/MODULAR-MONOLITH-PLAN.md`, `infrastructure/ci/gpu_deploy.sh`, `infrastructure/k8s/README.md`, `infrastructure/k8s/components/observability-stack/stack.yaml`, `infrastructure/production/RUNBOOK.md`, `infrastructure/production/compose.yml`, `infrastructure/raven_isolated/api.Dockerfile`, `infrastructure/raven_isolated/api.Dockerfile.dockerignore`, `scr/DB/crud/jobs.py`, `scr/gpu_modal/account_names.py`, `scr/gpu_modal/gateway/app.py`, `scr/gpu_modal/query_path_inference/config.py`, `scr/gpu_modal/query_path_inference/deployment.py`, `scr/gpu_modal/query_path_inference/profiles.py`, `scr/gpu_modal/query_path_inference/scale_control.py`, `scr/integrations/assistant_mobile/question_images.py`, `scr/integrations/assistant_mobile/routes.py`, `scr/integrations/assistant_mobile/settings.py`, `scr/integrations/assistant_mobile/shared_auth_state.py`, `scr/integrations/gpu_scale.py`, `scr/integrations/load_test_identity.py`, `scr/integrations/raven_chat_app.py`, `scr/integrations/raven_job_capacity.py`, `scr/integrations/raven_job_service.py`, `scr/observability.py`, `scr/shared/thread_budget.py`؛ المعروض 30 من 68.
- الواجهة (`grep -n`): `tools/load/burst.py:53` def synthetic_owner(index: int, label: str = "") -> str:؛ `tools/load/burst.py:61` def build_requests(؛ `tools/load/burst.py:96` class JobTiming:؛ `tools/load/burst.py:127` def summarize(jobs: Iterable[JobTiming], *, sent: int, deadline_seconds: float) -> dict[str, Any]:؛ `tools/load/burst.py:160` def gate(summary: Mapping[str, Any]) -> list[str]:؛ `tools/load/burst.py:175` def split_requests(requests: Sequence[dict[str, Any]], processes: int) -> list[list[dict[str, Any]]]:؛ `tools/load/burst.py:341` def main(argv: Sequence[str] | None = None) -> int:؛ `tools/load/burst.py:375` if __name__ == "__main__":  # pragma: no cover .

### `tools/load/fakes/README.md`

- الغرض: دليل إعداد وتشغيل fakes. النوع: Unicode text, UTF-8 text, with very long lines (420)؛ الحجم: 3923 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: تعليمات بشرية ← خطوات تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `.github/.gitleaksignore`, `README.md`, `architecture/CATALOG-scr.md`, `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-infra.md`, `architecture/CATALOG-tools-ops.md`, `infrastructure/k8s/README.md`, `infrastructure/modal/README.md`, `infrastructure/monitoring/alerts.yml`, `scr/gpu_modal/README.md`, `scr/pyproject.toml`, `scr/requirements.txt`, `test/tools/loadtests/test_locust_scripts.py`, `tools/load/k6/README.md`, `tools/loadtests/locust_gpu_kill.py`, `tools/loadtests/locust_ingestion_burst.py`, `tools/loadtests/locust_spike.py`, `tools/loadtests/locust_steady.py`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/fakes/fake_frappe.py`

- الغرض: محاكاة Frappe وRaven. النوع: Python script text executable, Unicode text, UTF-8 text؛ الحجم: 20235 bytes.
- التشغيل: `python -m uvicorn tools.load.fakes.fake_frappe:app --host 127.0.0.1 --port 18081 --workers 1 --no-access-log`.
- المدخلات والمخرجات: طلبات HTTP وتهيئة fake ← استجابات وبيانات حالة داخل الذاكرة.
- env المباشرة: `FAKE_FRAPPE_429_RATE`, `FAKE_FRAPPE_503_RATE`, `FAKE_FRAPPE_ASSISTANT`, `FAKE_FRAPPE_CLIENT_ID`, `FAKE_FRAPPE_COURSES`, `FAKE_FRAPPE_MAX_RUNNING`, `FAKE_FRAPPE_MS`.
- مراجع البحث النصي بـ `grep -rn` للاسم واسم module (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-scr.md`, `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-infra.md`, `architecture/MODULAR-MONOLITH-PLAN.md`, `infrastructure/k8s/components/local/fake_runner.py`, `infrastructure/k8s/components/local/fakes.yaml`, `infrastructure/k8s/components/local/kustomization.yaml`, `test/api_flow/_fakes.py`, `test/inventory/non_rag_inventory.py`, `test/scr/DB/crud/test_raven_inbox_cursor.py`, `test/scr/integrations/frappe_rest/test_client.py`, `test/scr/integrations/frappe_rest/test_composition.py`, `test/scr/integrations/frappe_rest/test_delivery.py`, `test/scr/integrations/frappe_rest/test_identity.py`, `test/scr/integrations/frappe_rest/test_inbox.py`, `test/scr/integrations/frappe_rest/test_inbox_observability.py`, `test/scr/integrations/frappe_rest/test_inbox_runtime.py`, `test/scr/integrations/frappe_rest/test_lms_changes.py`, `test/scr/integrations/frappe_rest/test_lms_reader.py`, `test/scr/integrations/frappe_rest/test_raven_source.py`, `test/scr/integrations/frappe_rest/test_reply_threads.py`, `test/scr/integrations/frappe_rest/test_rest_delivery.py`, `test/scr/integrations/test_named_ports.py`, `test/scr/test_raven_inbox.py`, `test/tools/cluster/test_orchestration.py`, `test/tools/dev/test_check_mobile_bearer.py`, `test/tools/load/test_fake_raven_contract.py`, `tools/cluster/sync_fakes.py`, `tools/load/REPORT-20261129.ar.md`, `tools/load/analyze.py`؛ المعروض 30 من 33.
- الواجهة (`grep -n`): `tools/load/fakes/fake_frappe.py:30` class Settings:؛ `tools/load/fakes/fake_frappe.py:58` def student_user(student: str) -> str:؛ `tools/load/fakes/fake_frappe.py:67` def match(row, clause):؛ `tools/load/fakes/fake_frappe.py:92` class RavenState:؛ `tools/load/fakes/fake_frappe.py:346` def create_app(settings=None): .

### `tools/load/fakes/fake_modal.py`

- الغرض: محاكاة embeddings وrerank وchat وسعة GPU. النوع: Python script text executable, Unicode text, UTF-8 text, with very long lines (369)؛ الحجم: 13640 bytes.
- التشغيل: `docker compose -f infrastructure/local_backend/compose.yml -f tools/load/rig/compose.override.yml up -d fake-modal`.
- المدخلات والمخرجات: طلبات HTTP وتهيئة fake ← استجابات وحالة سعة محاكاة.
- env المباشرة: `FAKE_COLD_SECONDS`, `FAKE_DECODE_TPS`, `FAKE_INPUT_TOKENS`, `FAKE_LATENCY`, `FAKE_MAX_RUNNING`, `FAKE_OUTPUT_TOKENS`, `FAKE_PREFILL_TPS`, `FAKE_QUEUE_LIMIT`, `FAKE_SEQUENCE_DECODE_TPS`.
- مراجع البحث النصي بـ `grep -rn` للاسم واسم module (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-scr.md`, `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-infra.md`, `infrastructure/k8s/components/local/fake_runner.py`, `infrastructure/k8s/components/local/fakes.yaml`, `infrastructure/k8s/components/local/kustomization.yaml`, `test/inventory/non_rag_inventory.py`, `test/tools/cluster/test_orchestration.py`, `test/tools/load/test_fake_modal.py`, `tools/cluster/sync_fakes.py`, `tools/load/REPORT-20261129.ar.md`, `tools/load/rig/compose.override.yml`.
- الواجهة (`grep -n`): `tools/load/fakes/fake_modal.py:28` class CapacitySettings:؛ `tools/load/fakes/fake_modal.py:52` class Full(Exception):؛ `tools/load/fakes/fake_modal.py:56` class Capacity:؛ `tools/load/fakes/fake_modal.py:171` @app.get("/health")؛ `tools/load/fakes/fake_modal.py:172` async def health():؛ `tools/load/fakes/fake_modal.py:176` @app.get("/readyz")؛ `tools/load/fakes/fake_modal.py:177` async def readyz():؛ `tools/load/fakes/fake_modal.py:182` @app.get("/stats")؛ `tools/load/fakes/fake_modal.py:183` async def stats():؛ `tools/load/fakes/fake_modal.py:187` @app.post("/v1/hybrid/embeddings")؛ `tools/load/fakes/fake_modal.py:188` async def hybrid(request: Request):؛ `tools/load/fakes/fake_modal.py:200` @app.post("/v1/embeddings")؛ `tools/load/fakes/fake_modal.py:201` async def dense(request: Request):؛ `tools/load/fakes/fake_modal.py:219` @app.post("/v1/rerank")؛ `tools/load/fakes/fake_modal.py:220` async def rerank(request: Request):؛ `tools/load/fakes/fake_modal.py:266` @app.post("/v1/chat/completions")؛ `tools/load/fakes/fake_modal.py:267` async def chat(request: Request):؛ `tools/load/fakes/fake_modal.py:314` @app.post("/gpu_scale")؛ `tools/load/fakes/fake_modal.py:315` @app.post("/")؛ `tools/load/fakes/fake_modal.py:316` async def scale(request: Request): .

### `tools/load/k6/README.md`

- الغرض: دليل إعداد وتشغيل k6. النوع: Unicode text, UTF-8 text, with very long lines (543)؛ الحجم: 10426 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: تعليمات بشرية ← خطوات تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `.github/.gitleaksignore`, `README.md`, `architecture/CATALOG-scr.md`, `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-dev.md`, `architecture/CATALOG-tools-infra.md`, `architecture/CATALOG-tools-ops.md`, `infrastructure/k8s/README.md`, `infrastructure/modal/README.md`, `infrastructure/monitoring/alerts.yml`, `scr/gpu_modal/README.md`, `scr/pyproject.toml`, `scr/requirements.txt`, `test/tools/loadtests/test_locust_scripts.py`, `tools/loadtests/locust_gpu_kill.py`, `tools/loadtests/locust_ingestion_burst.py`, `tools/loadtests/locust_spike.py`, `tools/loadtests/locust_steady.py`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/coverage.json`

- الغرض: خريطة عمليات OpenAPI المغطاة والمستبعدة. النوع: JSON data؛ الحجم: 11051 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: سجل JSON لخطة التغطية، وليس نتيجة تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `Makefile`, `infrastructure/mvp_validation/compose.yml`, `test/tools/load/k6/test_route_coverage.py`, `tools/load/REPORT-20261129.ar.md`, `tools/load/k6/README.md`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

## الدفعة 2

### `tools/load/k6/lib/auth.js`

- الغرض: إعداد هوية الاختبار. النوع: Java source, ASCII text؛ الحجم: 831 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: tokens وإعدادات ← بيانات المصادقة.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_polling.py`, `test/tools/production/test_provision_owned_replay_tls.py`, `tools/load/k6/lib/journeys/library.js`, `tools/load/k6/lib/journeys/protections.js`, `tools/load/k6/lib/journeys/raven.js`, `tools/load/k6/lib/mix.js`, `tools/load/k6/lib/workload.js`, `tools/production/owned_replay_health.py`, `tools/production/provision_owned_replay_tls.py`.
- الواجهة (`grep -n`): `tools/load/k6/lib/auth.js:9` export function token(slot=0) {؛ `tools/load/k6/lib/auth.js:15` export function actor(t){if(!/^lt-\d+$/.test(t))throw new Error('Raven journeys require synthetic lt-N tokens');return {student:t.slice(3),owner:'s${t.slice(3)}@load-test.invalid'};} .

### `tools/load/k6/lib/checks.js`

- الغرض: فحوص استجابات الحمل. النوع: Java source, ASCII text؛ الحجم: 994 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: استجابة ← نتائج checks.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/lib/checks.js:3` export function data(r) { try { return r.json().message.data; } catch (_) { return null; } }؛ `tools/load/k6/lib/checks.js:4` export function envelope(r, label, expected=200) {؛ `tools/load/k6/lib/checks.js:9` export function turnSchema(d, id) { return !!d && statuses.includes(d.status) && d.request_id === id && typeof d.message === 'string' && Array.isArray(d.citations) && typeof d.search_truncated === 'boolean' && (d.answer === null || typeof d.answer === 'string'); } .

### `tools/load/k6/lib/client.js`

- الغرض: عميل HTTP مشترك. النوع: Java source, ASCII text؛ الحجم: 1216 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: طلب وإعدادات ← استجابة.
- env المباشرة: `BASE_URL`, `HTTP_TIMEOUT`.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/lib/client.js:6` export const client = { .

### `tools/load/k6/lib/clients/admin.js`

- الغرض: عميل admin لواجهات الخدمة. النوع: Java source, ASCII text؛ الحجم: 824 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: معاملات الرحلة والمصادقة ← طلبات HTTP واستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `infrastructure/production/RUNBOOK.md`, `infrastructure/raven_isolated/DEV_CONSOLE.md`, `infrastructure/raven_isolated/dev-console.compose.yml`, `infrastructure/raven_isolated/prepare_service_auth_keyrings.py`, `test/infrastructure/raven_isolated/test_admin_keyring_provisioning.py`, `test/infrastructure/raven_isolated/test_dev_console_compose.py`, `test/tools/dev_console/test_app.py`, `test/tools/dev_console/test_signing.py`, `tools/dev_console/signing.py`, `tools/load/k6/lib/journeys/library.js`, `tools/production/prepare_secrets.py`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/admin.js:5` export function admin(method,suffix='',body=null,expected=[200]) {؛ `tools/load/k6/lib/clients/admin.js:8` export function adminUpload(file) { .

### `tools/load/k6/lib/clients/chats.js`

- الغرض: عميل chats لواجهات الخدمة. النوع: Java source, ASCII text؛ الحجم: 345 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: معاملات الرحلة والمصادقة ← طلبات HTTP واستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/coverage.json`, `tools/load/k6/lib/journeys/chats.js`, `tools/load/k6/lib/mix.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/chats.js:2` export function chatCall(method,suffix,body,ctx,expected=[200]) { .

### `tools/load/k6/lib/clients/data.js`

- الغرض: تجهيز بيانات الاختبار. النوع: Java source, ASCII text؛ الحجم: 816 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: fixtures وإعدادات ← بيانات الرحلات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/langsmith_verification/test_rehearsal_evidence.py`, `tools/load/k6/lib/clients/admin.js`, `tools/load/k6/lib/clients/signed.js`, `tools/load/k6/lib/journeys/chats.js`, `tools/load/k6/lib/journeys/library.js`, `tools/load/k6/lib/journeys/mobile.js`, `tools/load/k6/lib/journeys/protections.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/data.js:5` export const data={ .

### `tools/load/k6/lib/clients/gateway.js`

- الغرض: عميل gateway لواجهات الخدمة. النوع: Java source, ASCII text؛ الحجم: 630 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: معاملات الرحلة والمصادقة ← طلبات HTTP واستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `infrastructure/raven_isolated/prepare_service_auth_keyrings.py`, `tools/load/k6/coverage.json`, `tools/load/k6/lib/mix.js`, `tools/production/prepare_secrets.py`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/gateway.js:3` export function gateway(){ .

### `tools/load/k6/lib/clients/health.js`

- الغرض: عميل health لواجهات الخدمة. النوع: Java source, ASCII text؛ الحجم: 181 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: معاملات الرحلة والمصادقة ← طلبات HTTP واستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/coverage.json`, `tools/load/k6/lib/mix.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/health.js:2` export function health(){return ['/v1/health/live','/v1/health/ready','/v1/health/chat/live','/v1/health/chat/ready'].map(p=>request('GET',p));} .

### `tools/load/k6/lib/clients/mobile.js`

- الغرض: عميل mobile لواجهات الخدمة. النوع: Java source, ASCII text؛ الحجم: 1772 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: معاملات الرحلة والمصادقة ← طلبات HTTP واستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/coverage.json`, `tools/load/k6/lib/journeys/mobile.js`, `tools/load/k6/lib/journeys/protections.js`, `tools/load/k6/lib/mix.js`, `tools/load/k6/lib/workload.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/mobile.js:8` export const mobile={ .

### `tools/load/k6/lib/clients/processes.js`

- الغرض: عميل processes لواجهات الخدمة. النوع: Java source, ASCII text؛ الحجم: 205 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: معاملات الرحلة والمصادقة ← طلبات HTTP واستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/lib/journeys/library.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/processes.js:2` export function processStatus(owner,id,settings={}){return signed('GET','/v1/processes/'+id,null,'library',owner,null,{...settings,endpoint:'/v1/processes/{job_id}'});} .

## الدفعة 3

### `tools/load/k6/lib/clients/raven.js`

- الغرض: عميل raven لواجهات الخدمة. النوع: Java source, ASCII text؛ الحجم: 985 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: معاملات الرحلة والمصادقة ← طلبات HTTP واستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/coverage.json`, `tools/load/k6/lib/journeys/protections.js`, `tools/load/k6/lib/journeys/raven.js`, `tools/load/k6/lib/mix.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/raven.js:5` export const raven={ .

### `tools/load/k6/lib/clients/signed.js`

- الغرض: عميل signed لواجهات الخدمة. النوع: Java source, ASCII text؛ الحجم: 550 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: معاملات الرحلة والمصادقة ← طلبات HTTP واستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/lib/clients/admin.js`, `tools/load/k6/lib/clients/chats.js`, `tools/load/k6/lib/clients/data.js`, `tools/load/k6/lib/clients/gateway.js`, `tools/load/k6/lib/clients/processes.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/signed.js:5` export function signed(method,path,body,purpose,owner,channel,extra={}) { .

### `tools/load/k6/lib/clients/signer.js`

- الغرض: عميل signer لواجهات الخدمة. النوع: Java source, ASCII text؛ الحجم: 2212 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: معاملات الرحلة والمصادقة ← طلبات HTTP واستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_signer.py`, `tools/load/k6/lib/clients/signed.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/clients/signer.js:7` export function sign(method,url,body,key,owner,channel,nonce,created=Math.floor(Date.now()/1000)) {؛ `tools/load/k6/lib/clients/signer.js:20` export function keyFor(purpose) {؛ `tools/load/k6/lib/clients/signer.js:29` export function headers(method,url,body,purpose,owner,channel,nonce) {return sign(method,url,body,keyFor(purpose),owner,channel,nonce);} .

### `tools/load/k6/lib/config.js`

- الغرض: قراءة إعدادات اختبار k6 والتحقق منها. النوع: ASCII text؛ الحجم: 3597 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: env ← كائن إعدادات.
- env المباشرة: `BASE_URL`, `CAPACITY_RATES`, `CHAPTER_REF`, `CHAT_CHANNEL`, `CHAT_ID`, `CHAT_MESSAGE_ID`, `CHAT_MODEL`, `CHAT_OWNER`, `CHAT_SOURCE_MESSAGE_ID`, `COURSE`, `COURSE_REF`, `DURATION`, `EMBEDDING_MODEL`, `FAKE_LATENCY`, `FRAPPE_URL`, `GATEWAY_URL`, `LESSON`, `MIX`, `OTHER_STUDENT_FILE_ID`, `PROTECTION_QUEUE_FULL`, `RAG_K6_ALLOW_REMOTE`, `RATE`, `RERANK_MODEL`, `SERVICE_KEYS_FILE`, `TOKENS_FILE`, `VUS`.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `.env.chat.example`, `architecture/ARCHITECTURE-AND-FLOWS.md`, `infrastructure/production/RUNBOOK.md`, `infrastructure/raven_isolated/bootstrap.sh`, `scr/gpu_modal/account_names.py`, `scr/gpu_modal/gateway/config.py`, `scr/gpu_modal/prepare2.py`, `scr/gpu_modal/query_path_inference/runtime.py`, `scr/gpu_modal/query_path_inference/vision_contract.py`, `scr/gpu_modal/shared/model_files.py`, `scr/integrations/lms_contract.py`, `scr/integrations/raven_chat_service.py`, `scr/prompt_budget.py`, `test/scr/gpu_modal/query_path_inference/test_runtime.py`, `test/scr/gpu_modal/query_path_inference/test_runtime_observability.py`, `test/scr/gpu_modal/query_path_inference/test_startup_timeline.py`, `test/scr/gpu_modal/query_path_inference/test_vision_contract.py`, `test/scr/gpu_modal/shared/test_model_files.py`, `test/scr/gpu_modal/test_account_names.py`, `test/scr/gpu_modal/test_prepare2.py`, `test/scr/integrations/frappe_rest/test_client.py`, `test/scr/integrations/test_raven_chat_sampling.py`, `test/scr/stores/library/test_medmo_prompt_tokenizer.py`, `test/scr/test_prompt_budget.py`, `test/tools/fastapi_modal_local/test_runtime.py`, `test/tools/production/test_prepare_secrets.py`, `test/tools/production/test_press_rc2_packet.py`, `test/tools/production/test_press_rc2_schema_pins.py`, `tools/fastapi_modal_local/provision_runtime.py`, `tools/load/k6/README.md`؛ المعروض 30 من 49.
- الواجهة (`grep -n`): `tools/load/k6/lib/config.js:6` export function localURL(raw) {؛ `tools/load/k6/lib/config.js:22` export const config={ .

### `tools/load/k6/lib/data.js`

- الغرض: تجهيز بيانات الاختبار. النوع: ASCII text؛ الحجم: 355 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: fixtures وإعدادات ← بيانات الرحلات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/langsmith_verification/test_rehearsal_evidence.py`, `tools/load/k6/lib/clients/admin.js`, `tools/load/k6/lib/clients/data.js`, `tools/load/k6/lib/clients/signed.js`, `tools/load/k6/lib/journeys/chats.js`, `tools/load/k6/lib/journeys/library.js`, `tools/load/k6/lib/journeys/mobile.js`, `tools/load/k6/lib/journeys/protections.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/data.js:39` export function question(i){return rows[i%rows.length];}؛ `tools/load/k6/lib/data.js:40` export function uuid(){return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g,c=>{const r=Math.random()*16|0;return(c==='x'?r:(r&3|8)).toString(16);});} .

### `tools/load/k6/lib/data/assets.js`

- الغرض: تحميل ملفات المرفقات الثابتة. النوع: ASCII text؛ الحجم: 1501 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: ملفات fixtures ← بيانات مرفقات للرحلات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-tools-dev.md`, `tools/dev/harness_eval/build_assets.py`, `tools/load/k6/lib/clients/admin.js`, `tools/load/k6/lib/clients/data.js`, `tools/load/k6/lib/clients/mobile.js`, `tools/load/k6/lib/journeys/library.js`, `tools/load/k6/lib/journeys/mobile.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/data/assets.js:1` export const images=[open('/suite/lib/data/image.png','b'),open('/suite/lib/data/image.jpg','b')];؛ `tools/load/k6/lib/data/assets.js:2` export const documents=[؛ `tools/load/k6/lib/data/assets.js:9` export function multipart(fields,files) { .

### `tools/load/k6/lib/data/image.jpg`

- الغرض: fixture لاختبار الرفع. النوع: JPEG image data, JFIF standard 1.01, aspect ratio, density 1x1, segment length 16, baseline, precision 8, 32x32, components 3؛ الحجم: 645 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: ملف ثابت ← حمولة multipart لرحلات الاختبار.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/fakes/README.md`, `tools/load/k6/lib/clients/mobile.js`, `tools/load/k6/lib/data/assets.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/lib/data/image.png`

- الغرض: fixture لاختبار الرفع. النوع: PNG image data, 32 x 32, 8-bit/color RGB, non-interlaced؛ الحجم: 116 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: ملف ثابت ← حمولة multipart لرحلات الاختبار.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `infrastructure/k8s/components/local/fakes/fake_frappe.py`, `test/scr/gpu_modal/gateway/test_app.py`, `test/scr/stores/documents/test_loader_router.py`, `test/scr/stores/llm/test_medmo_chat_model.py`, `test/tools/load/k6/test_suite.py`, `test/tools/load/test_fake_raven_contract.py`, `tools/load/fakes/README.md`, `tools/load/fakes/fake_frappe.py`, `tools/load/k6/lib/clients/mobile.js`, `tools/load/k6/lib/data/assets.js`, `tools/load/k6/lib/journeys/raven.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/lib/data/questions.json`

- الغرض: أسئلة اصطناعية للاختبار. النوع: JSON data؛ الحجم: 453 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: بيانات JSON ← نصوص الأسئلة للرحلات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-tools-dev.md`, `architecture/CATALOG-tools-infra.md`, `test/inventory/non_rag_inventory.json`, `test/tools/dev/test_assistant_eval.py`, `test/tools/dev/test_turn_analysis_cases.py`, `test/tools/loadtests/test_rag_loadtest_plan.py`, `test/tools/loadtests/test_rag_workload.py`, `tools/dev/answer_replay.py`, `tools/dev/answer_replay_cases.json`, `tools/dev/assistant_eval.py`, `tools/dev/harness_eval/build_cases_v2.py`, `tools/dev/harness_eval/tests/test_corpus_and_score.py`, `tools/dev/turn_analysis_cases.json`, `tools/load/burst.py`, `tools/load/k6/lib/data.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/lib/data/sample.docx`

- الغرض: fixture لاختبار الرفع. النوع: Microsoft OOXML؛ الحجم: 36642 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: ملف ثابت ← حمولة multipart لرحلات الاختبار.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/fakes/README.md`, `tools/load/k6/lib/data/assets.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

## الدفعة 4

### `tools/load/k6/lib/data/sample.pdf`

- الغرض: fixture لاختبار الرفع. النوع: PDF document, version 1.4, 1 pages؛ الحجم: 617 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: ملف ثابت ← حمولة multipart لرحلات الاختبار.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `test/tools/load/test_fake_raven_contract.py`, `tools/load/fakes/README.md`, `tools/load/k6/lib/data/assets.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/lib/data/sample.pptx`

- الغرض: fixture لاختبار الرفع. النوع: Microsoft OOXML؛ الحجم: 28286 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: ملف ثابت ← حمولة multipart لرحلات الاختبار.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/fakes/README.md`, `tools/load/k6/lib/data/assets.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/lib/data/sample.txt`

- الغرض: fixture لاختبار الرفع. النوع: ASCII text, with very long lines (816), with no line terminators؛ الحجم: 816 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: ملف ثابت ← حمولة multipart لرحلات الاختبار.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `infrastructure/k8s/components/local/fakes/fake_frappe.py`, `tools/load/fakes/README.md`, `tools/load/fakes/fake_frappe.py`, `tools/load/k6/lib/data/assets.js`, `tools/load/k6/lib/journeys/raven.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/lib/http.js`

- الغرض: غلاف طلبات HTTP والتحقق. النوع: Java source, ASCII text؛ الحجم: 4796 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: طلب وheaders ← استجابة وفحوص.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/fastapi_modal_validation/rc2_image_canary.py`, `tools/load/k6/lib/clients/health.js`, `tools/load/k6/lib/clients/mobile.js`, `tools/load/k6/lib/clients/raven.js`, `tools/load/k6/lib/clients/signed.js`, `tools/load/k6/lib/journeys/library.js`, `tools/load/k6/lib/journeys/mobile.js`, `tools/load/k6/lib/journeys/protections.js`, `tools/load/k6/lib/journeys/raven.js`, `tools/load/k6/lib/mix.js`, `tools/load/k6/lib/polling.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/http.js:8` export function currentJourney(){return activeJourney;}؛ `tools/load/k6/lib/http.js:9` export function setJourney(name){const previous=activeJourney;activeJourney=name;return previous;}؛ `tools/load/k6/lib/http.js:10` export function isBackoff(response){return !!response && response.status===503 && retryAfter(response,-1)>=0;}؛ `tools/load/k6/lib/http.js:18` export function phase() {؛ `tools/load/k6/lib/http.js:26` export function retryAfter(response, fallback=1) {؛ `tools/load/k6/lib/http.js:33` export function classify(r) {؛ `tools/load/k6/lib/http.js:44` export function request(method,path,body=null,settings={}) {؛ `tools/load/k6/lib/http.js:59` export function json(method,path,body,settings={}) {؛ `tools/load/k6/lib/http.js:62` export function phaseBounds(){ .

### `tools/load/k6/lib/journeys/chats.js`

- الغرض: رحلة chats الوظيفية تحت الحمل. النوع: Java source, ASCII text؛ الحجم: 1153 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: بيانات الاختبار والعملاء ← طلبات وchecks ومقاييس.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/coverage.json`, `tools/load/k6/lib/mix.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/journeys/chats.js:6` export function chats(){ .

### `tools/load/k6/lib/journeys/library.js`

- الغرض: رحلة library الوظيفية تحت الحمل. النوع: Java source, ASCII text, with very long lines (496)؛ الحجم: 2385 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: بيانات الاختبار والعملاء ← طلبات وchecks ومقاييس.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-tools-infra.md`, `infrastructure/raven_isolated/DEV_CONSOLE.md`, `infrastructure/raven_isolated/dev-console.compose.yml`, `infrastructure/raven_isolated/prepare_service_auth_keyrings.py`, `test/end_to_end/test_library_six_cohort_live.py`, `test/infrastructure/raven_isolated/test_admin_keyring_provisioning.py`, `test/infrastructure/raven_isolated/test_dev_console_compose.py`, `test/infrastructure/raven_isolated/test_prepare_service_auth_keyrings.py`, `test/inventory/non_rag_inventory.json`, `test/tools/dev_console/test_signing.py`, `tools/dev_console/signing.py`, `tools/load/k6/coverage.json`, `tools/load/k6/lib/mix.js`, `tools/production/prepare_secrets.py`.
- الواجهة (`grep -n`): `tools/load/k6/lib/journeys/library.js:12` export function waitJob(owner,id){؛ `tools/load/k6/lib/journeys/library.js:25` export function ingestion(t){؛ `tools/load/k6/lib/journeys/library.js:29` export function administration(){ .

### `tools/load/k6/lib/journeys/mobile.js`

- الغرض: رحلة mobile الوظيفية تحت الحمل. النوع: Java source, Unicode text, UTF-8 text؛ الحجم: 3349 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: بيانات الاختبار والعملاء ← طلبات وchecks ومقاييس.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/coverage.json`, `tools/load/k6/lib/journeys/protections.js`, `tools/load/k6/lib/mix.js`, `tools/load/k6/lib/workload.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/journeys/mobile.js:11` export function ask(t,extra={},imageCount=0,name=null) {؛ `tools/load/k6/lib/journeys/mobile.js:43` export function browse(t){؛ `tools/load/k6/lib/journeys/mobile.js:47` export function fileJourney(t,index=0){؛ `tools/load/k6/lib/journeys/mobile.js:66` export function followup(t){const id=uuid();ask(t,{conversation_id:id});ask(t,{conversation_id:id,question:'اشرحلي النقطة دي بالتفصيل'},0,'mobile_followup');} .

### `tools/load/k6/lib/journeys/protections.js`

- الغرض: رحلة protections الوظيفية تحت الحمل. النوع: Java source, Unicode text, UTF-8 text؛ الحجم: 2540 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: بيانات الاختبار والعملاء ← طلبات وchecks ومقاييس.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/lib/mix.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/journeys/protections.js:13` export function mixed(t){const {student}=actor(t);ask(t);raven.send(student,{text:'/عام'});raven.send(student,{text:'Explain cornea'});}؛ `tools/load/k6/lib/journeys/protections.js:14` export function protections(t){؛ `tools/load/k6/lib/journeys/protections.js:22` export function sharedLimit(t){؛ `tools/load/k6/lib/journeys/protections.js:42` export function queueProtection(t){ .

### `tools/load/k6/lib/journeys/raven.js`

- الغرض: رحلة raven الوظيفية تحت الحمل. النوع: Java source, Unicode text, UTF-8 text؛ الحجم: 3447 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: بيانات الاختبار والعملاء ← طلبات وchecks ومقاييس.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/coverage.json`, `tools/load/k6/lib/journeys/protections.js`, `tools/load/k6/lib/mix.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/journeys/raven.js:12` export function commandJourney(t){for(const text of commands){if(!sendAndWait(t,{text},false))break;}}؛ `tools/load/k6/lib/journeys/raven.js:12` export function sendAndWait(t,body={text:'اشرح وظيفة القرنية'},answer=true){؛ `tools/load/k6/lib/journeys/raven.js:49` export function ravenImage(t){return sendAndWait(t,{batch:[{text:'اشرح الصورة'},{message_type:'Image',filename:'image.png'}]});}؛ `tools/load/k6/lib/journeys/raven.js:50` export function ravenFile(t){if(!sendAndWait(t,{text:'/مادة 1'},false))return null;sendAndWait(t,{message_type:'File',filename:'sample.txt'},false);}؛ `tools/load/k6/lib/journeys/raven.js:51` export function ravenThread(t){return sendAndWait(t,{text:'Explain refraction in this thread',thread:true});}؛ `tools/load/k6/lib/journeys/raven.js:52` export function ravenEdited(t){return sendAndWait(t,{text:'Explain retina',edit:'Explain cornea instead'});}؛ `tools/load/k6/lib/journeys/raven.js:53` export function ravenBurst(t){for(let i=0;i<3;i++){if(!sendAndWait(t,{text:'Explain cornea ${i}'}))break;}}؛ `tools/load/k6/lib/journeys/raven.js:53` export function ravenQuestion(t){if(!sendAndWait(t,{text:'/مادة 1'},false))return null;return sendAndWait(t);} .

### `tools/load/k6/lib/journeys/raven_reply.js`

- الغرض: رحلة raven_reply الوظيفية تحت الحمل. النوع: Unicode text, UTF-8 text؛ الحجم: 1556 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: بيانات الاختبار والعملاء ← طلبات وchecks ومقاييس.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/lib/journeys/raven.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/journeys/raven_reply.js:2` export class ReplyTracker { .

## الدفعة 5

### `tools/load/k6/lib/metrics.js`

- الغرض: تعريف مقاييس الحمل المخصصة. النوع: Java source, ASCII text؛ الحجم: 948 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: أحداث الاختبار ← مقاييس k6.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/lib/http.js`, `tools/load/k6/lib/journeys/library.js`, `tools/load/k6/lib/journeys/mobile.js`, `tools/load/k6/lib/journeys/protections.js`, `tools/load/k6/lib/journeys/raven.js`, `tools/load/k6/lib/mix.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/metrics.js:2` export const journeyTime=new Trend('journey_client_ms',true);؛ `tools/load/k6/lib/metrics.js:3` export const serverTime=new Trend('journey_server_ms',true);؛ `tools/load/k6/lib/metrics.js:4` export const errors=new Counter('load_errors');؛ `tools/load/k6/lib/metrics.js:5` export const serverErrors=new Rate('load_server_errors');؛ `tools/load/k6/lib/metrics.js:6` export const offered=new Counter('questions_offered');؛ `tools/load/k6/lib/metrics.js:7` export const completed=new Counter('questions_completed');؛ `tools/load/k6/lib/metrics.js:8` export const protection=new Counter('protection_responses');؛ `tools/load/k6/lib/metrics.js:9` export const timedOut=new Counter('journey_timeouts');؛ `tools/load/k6/lib/metrics.js:10` export const placeholders=new Counter('raven_placeholders');؛ `tools/load/k6/lib/metrics.js:11` export const coverage=new Counter('route_exercised');؛ `tools/load/k6/lib/metrics.js:12` export function serverTiming(d,tags) {؛ `tools/load/k6/lib/metrics.js:19` export const phaseClock=new Trend('phase_clock_ms');؛ `tools/load/k6/lib/metrics.js:20` export const journeyTotal=new Trend('journey_total_ms',true); .

### `tools/load/k6/lib/mix.js`

- الغرض: تحديد مزيج الرحلات وأوزانها. النوع: Java source, ASCII text؛ الحجم: 2847 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: إعداد MIX ← اختيار رحلة.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/README.md`, `tools/load/k6/scenarios/breakpoint.js`, `tools/load/k6/scenarios/burst-3500.js`, `tools/load/k6/scenarios/burst.js`, `tools/load/k6/scenarios/capacity-steps.js`, `tools/load/k6/scenarios/chaos.js`, `tools/load/k6/scenarios/cold-start.js`, `tools/load/k6/scenarios/contract-all.js`, `tools/load/k6/scenarios/contract.js`, `tools/load/k6/scenarios/gateway.js`, `tools/load/k6/scenarios/ingestion-under-load.js`, `tools/load/k6/scenarios/load.js`, `tools/load/k6/scenarios/mixed-channels.js`, `tools/load/k6/scenarios/protections.js`, `tools/load/k6/scenarios/raven-load.js`, `tools/load/k6/scenarios/recovery.js`, `tools/load/k6/scenarios/smoke.js`, `tools/load/k6/scenarios/soak.js`, `tools/load/k6/scenarios/spike.js`, `tools/load/k6/scenarios/stress.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/mix.js:26` export const journeys={؛ `tools/load/k6/lib/mix.js:40` export function mix(){let p=Math.random()*total;for(const [name,w] of entries){p-=w;if(p<=0)return execute(name,token());}}؛ `tools/load/k6/lib/mix.js:42` export function run(profile){ .

### `tools/load/k6/lib/options.js`

- الغرض: بناء خيارات سيناريوهات k6. النوع: Java source, ASCII text؛ الحجم: 2251 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: config والعتبات ← options.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/scenarios/breakpoint.js`, `tools/load/k6/scenarios/burst-3500.js`, `tools/load/k6/scenarios/burst.js`, `tools/load/k6/scenarios/capacity-steps.js`, `tools/load/k6/scenarios/chaos.js`, `tools/load/k6/scenarios/cold-start.js`, `tools/load/k6/scenarios/contract-all.js`, `tools/load/k6/scenarios/contract.js`, `tools/load/k6/scenarios/gateway.js`, `tools/load/k6/scenarios/ingestion-under-load.js`, `tools/load/k6/scenarios/load.js`, `tools/load/k6/scenarios/mixed-channels.js`, `tools/load/k6/scenarios/protections.js`, `tools/load/k6/scenarios/raven-load.js`, `tools/load/k6/scenarios/recovery.js`, `tools/load/k6/scenarios/smoke.js`, `tools/load/k6/scenarios/soak.js`, `tools/load/k6/scenarios/spike.js`, `tools/load/k6/scenarios/stress.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/options.js:3` export function options(kind){ .

### `tools/load/k6/lib/polling.js`

- الغرض: تنظيم polling ومهلة الانتظار. النوع: Java source, ASCII text؛ الحجم: 743 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: حالة العملية ومهلة ← نتيجة أو timeout.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/README.md`, `tools/load/k6/lib/journeys/library.js`, `tools/load/k6/lib/journeys/mobile.js`, `tools/load/k6/lib/journeys/protections.js`, `tools/load/k6/lib/journeys/raven.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/polling.js:6` export class Poller { .

### `tools/load/k6/lib/schemas/index.js`

- الغرض: الوصول إلى مخططات الاستجابة. النوع: Java source, ASCII text؛ الحجم: 4052 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: مخطط OpenAPI ← تحقق الاستجابات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `scr/gpu_modal/shared/model_files.py`, `test/scr/gpu_modal/shared/test_model_files.py`, `test/tools/answer_evaluation/test___main__.py`, `test/tools/answer_evaluation/test_runs.py`, `test/tools/production/fake_docker.py`, `tools/answer_evaluation/__main__.py`, `tools/answer_evaluation/evalset.py`, `tools/answer_evaluation/export.py`, `tools/answer_evaluation/sets/citation-v7.seed.yaml`, `tools/load/k6/lib/http.js`, `tools/load/k6/lib/journeys/chats.js`, `tools/load/k6/lib/journeys/library.js`, `tools/load/k6/lib/journeys/mobile.js`, `tools/load/k6/lib/journeys/protections.js`, `tools/load/k6/lib/journeys/raven.js`, `tools/production/build_release.sh`, `tools/production/install_release.sh`.
- الواجهة (`grep -n`): `tools/load/k6/lib/schemas/index.js:2` export const schemas={؛ `tools/load/k6/lib/schemas/index.js:12` export function parse(r,kind='object',envelope=false,expected=[200]) {؛ `tools/load/k6/lib/schemas/index.js:20` export function validate(value,schema,depth=0){؛ `tools/load/k6/lib/schemas/index.js:41` export function operationSchema(method,template,status){return (api.operations[method+' '+template]||{})[String(status)];}؛ `tools/load/k6/lib/schemas/index.js:42` export function validateOperation(method,path,response){ .

### `tools/load/k6/lib/schemas/openapi.json`

- الغرض: مخطط الاستجابات OpenAPI. النوع: JSON data؛ الحجم: 28596 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: JSON ← مخططات التحقق.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `.env.chat.example`, `.env.example`, `architecture/ARCHITECTURE-AND-FLOWS.md`, `infrastructure/k8s/schemas/README.md`, `scr/integrations/service_auth.py`, `test/api_flow/_schema.py`, `test/api_flow/test_00_coverage.py`, `test/api_flow/test_01_security_gate.py`, `test/api_flow/test_02_validation.py`, `test/api_flow/test_10_journey.py`, `test/api_flow/test_90_known_defects.py`, `test/inventory/non_rag_inventory.json`, `test/scr/integrations/test_api_documentation.py`, `test/scr/integrations/test_service_auth.py`, `test/scr/test_main.py`, `test/tools/dev_console/test_app.py`, `tools/dev_console/app.py`, `tools/load/k6/lib/schemas/index.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/lib/summary.js`

- الغرض: إنتاج ملخص تشغيل k6. النوع: HTML document text, ASCII text, with very long lines (315)؛ الحجم: 1285 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: metrics ونتائج k6 ← ملخصات JSON وHTML وJUnit.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/workload.js`, `tools/load/k6/scenarios/breakpoint.js`, `tools/load/k6/scenarios/burst-3500.js`, `tools/load/k6/scenarios/burst.js`, `tools/load/k6/scenarios/capacity-steps.js`, `tools/load/k6/scenarios/chaos.js`, `tools/load/k6/scenarios/cold-start.js`, `tools/load/k6/scenarios/contract-all.js`, `tools/load/k6/scenarios/contract.js`, `tools/load/k6/scenarios/gateway.js`, `tools/load/k6/scenarios/ingestion-under-load.js`, `tools/load/k6/scenarios/load.js`, `tools/load/k6/scenarios/mixed-channels.js`, `tools/load/k6/scenarios/protections.js`, `tools/load/k6/scenarios/raven-load.js`, `tools/load/k6/scenarios/recovery.js`, `tools/load/k6/scenarios/smoke.js`, `tools/load/k6/scenarios/soak.js`, `tools/load/k6/scenarios/spike.js`, `tools/load/k6/scenarios/stress.js`, `tools/production/restore.sh`.
- الواجهة (`grep -n`): `tools/load/k6/lib/summary.js:3` export function summary(data){ .

### `tools/load/k6/lib/thresholds.js`

- الغرض: تعريف عتبات مقاييس الاختبار. النوع: ASCII text؛ الحجم: 483 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: إعدادات ← thresholds.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/lib/options.js`.
- الواجهة (`grep -n`): `tools/load/k6/lib/thresholds.js:1` export function thresholds(profile) { .

### `tools/load/k6/lib/workload.js`

- الغرض: تشغيل رحلة من مزيج الحمل. النوع: Java source, ASCII text؛ الحجم: 161 bytes.
- التشغيل: لا أمر مستقل؛ يُحمّل ضمن سيناريو يستخدمه مثل `bash tools/load/k6/run.sh contract-all`.
- المدخلات والمخرجات: config ووزن الرحلات ← طلبات وقياسات.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/lib/workload.js:3` export function askFlow(){return ask(token());}؛ `tools/load/k6/lib/workload.js:4` export {summary} from './summary.js'; .

### `tools/load/k6/make_tokens.py`

- الغرض: توليد هويات اختبار محلية. النوع: Python script text executable, ASCII text؛ الحجم: 2376 bytes.
- التشغيل: `python tools/load/k6/make_tokens.py --count 500 --output tools/load/rig/students.tokens`.
- المدخلات والمخرجات: خيارات CLI ← ملف tokens محلي.
- env المباشرة: `BASE_URL`.
- مراجع البحث النصي بـ `grep -rn` للاسم واسم module (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-dev.md`, `test/inventory/non_rag_inventory.py`, `test/tools/load/k6/test_suite.py`, `tools/load/REPORT-20261129.ar.md`, `tools/load/k6/README.md`, `tools/load/rig/README.md`.
- الواجهة (`grep -n`): `tools/load/k6/make_tokens.py:14` def main():؛ `tools/load/k6/make_tokens.py:50` if __name__ == '__main__': .

## الدفعة 6

### `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`

- الغرض: نتيجة محفوظة لتشغيل 2026-11-25-local-rig. النوع: Unicode text, UTF-8 text؛ الحجم: 3303 bytes.
- التشغيل: لا أمر مستقل؛ ناتج محفوظ من التشغيل السابق كما يوضح `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `README.md`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/contract-45893d4/summary.html`

- الغرض: نتيجة محفوظة لتشغيل contract-45893d4. النوع: HTML document text, ASCII text؛ الحجم: 10348 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/lib/summary.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/contract-45893d4/summary.json`

- الغرض: نتيجة محفوظة لتشغيل contract-45893d4. النوع: JSON data؛ الحجم: 10205 bytes.
- التشغيل: لا أمر مستقل؛ ناتج محفوظ من التشغيل السابق كما يوضح `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/summary.js`, `tools/production/restore.sh`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/contract/summary.html`

- الغرض: نتيجة محفوظة لتشغيل contract. النوع: HTML document text, ASCII text؛ الحجم: 10346 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/lib/summary.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/contract/summary.json`

- الغرض: نتيجة محفوظة لتشغيل contract. النوع: JSON data؛ الحجم: 10203 bytes.
- التشغيل: لا أمر مستقل؛ ناتج محفوظ من التشغيل السابق كما يوضح `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/summary.js`, `tools/production/restore.sh`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/load-45893d4/summary.html`

- الغرض: نتيجة محفوظة لتشغيل load-45893d4. النوع: HTML document text, ASCII text؛ الحجم: 6285 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/lib/summary.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/load-45893d4/summary.json`

- الغرض: نتيجة محفوظة لتشغيل load-45893d4. النوع: JSON data؛ الحجم: 6142 bytes.
- التشغيل: لا أمر مستقل؛ ناتج محفوظ من التشغيل السابق كما يوضح `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/summary.js`, `tools/production/restore.sh`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/load/summary.html`

- الغرض: نتيجة محفوظة لتشغيل load. النوع: HTML document text, ASCII text؛ الحجم: 6334 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/lib/summary.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/load/summary.json`

- الغرض: نتيجة محفوظة لتشغيل load. النوع: JSON data؛ الحجم: 6191 bytes.
- التشغيل: لا أمر مستقل؛ ناتج محفوظ من التشغيل السابق كما يوضح `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/summary.js`, `tools/production/restore.sh`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/smoke-45893d4/summary.html`

- الغرض: نتيجة محفوظة لتشغيل smoke-45893d4. النوع: HTML document text, ASCII text؛ الحجم: 6082 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/lib/summary.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

## الدفعة 7

### `tools/load/k6/results/2026-11-25-local-rig/smoke-45893d4/summary.json`

- الغرض: نتيجة محفوظة لتشغيل smoke-45893d4. النوع: JSON data؛ الحجم: 5939 bytes.
- التشغيل: لا أمر مستقل؛ ناتج محفوظ من التشغيل السابق كما يوضح `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/summary.js`, `tools/production/restore.sh`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/smoke/summary.html`

- الغرض: نتيجة محفوظة لتشغيل smoke. النوع: HTML document text, ASCII text؛ الحجم: 6077 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/lib/summary.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/smoke/summary.json`

- الغرض: نتيجة محفوظة لتشغيل smoke. النوع: JSON data؛ الحجم: 5934 bytes.
- التشغيل: لا أمر مستقل؛ ناتج محفوظ من التشغيل السابق كما يوضح `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/summary.js`, `tools/production/restore.sh`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/stress-45893d4/summary.html`

- الغرض: نتيجة محفوظة لتشغيل stress-45893d4. النوع: HTML document text, ASCII text؛ الحجم: 6221 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/lib/summary.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/stress-45893d4/summary.json`

- الغرض: نتيجة محفوظة لتشغيل stress-45893d4. النوع: JSON data؛ الحجم: 6078 bytes.
- التشغيل: لا أمر مستقل؛ ناتج محفوظ من التشغيل السابق كما يوضح `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/summary.js`, `tools/production/restore.sh`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/stress/summary.html`

- الغرض: نتيجة محفوظة لتشغيل stress. النوع: HTML document text, ASCII text؛ الحجم: 6335 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/lib/summary.js`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/results/2026-11-25-local-rig/stress/summary.json`

- الغرض: نتيجة محفوظة لتشغيل stress. النوع: JSON data؛ الحجم: 6192 bytes.
- التشغيل: لا أمر مستقل؛ ناتج محفوظ من التشغيل السابق كما يوضح `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- المدخلات والمخرجات: مخرجات تشغيل سابقة ← مراجعة النتائج.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `test/tools/load/k6/test_suite.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/summary.js`, `tools/production/restore.sh`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/run.sh`

- الغرض: تشغيل سيناريو k6 داخل container. النوع: Bourne-Again shell script text executable, ASCII text, with very long lines (444)؛ الحجم: 2491 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke`.
- المدخلات والمخرجات: اسم scenario وenv وملفات هوية ← نتائج k6.
- env المباشرة والممررة: `BASE_URL`, `TOKENS_FILE`, `RESULTS_DIR`, `SERVICE_KEYS_FILE`, `RATE`, `DURATION`, `VUS`, `COURSE`, `LESSON`, `COURSE_REF`, `CHAPTER_REF`, `MIX`, `FRAPPE_URL`, `GATEWAY_URL`, `FAKE_LATENCY`, `CAPACITY_RATES`, `STEP_SECONDS`, `POLL_TIMEOUT_SECONDS`, `POLL_INTERVAL_SECONDS`, `HTTP_TIMEOUT`, `CHAT_ID`, `CHAT_OWNER`, `CHAT_CHANNEL`, `CHAT_MESSAGE_ID`, `CHAT_SOURCE_MESSAGE_ID`, `OTHER_STUDENT_FILE_ID`, `PROTECTION_QUEUE_FULL`, `PROTECTION_MAX_BODY_BYTES`, `AUTH_FAILURE_ATTEMPTS`, `RAG_K6_ALLOW_REMOTE`, `CHAT_MODEL`, `EMBEDDING_MODEL`, `RERANK_MODEL`, `K6_INSECURE_SKIP_TLS_VERIFY`.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `architecture/ARCHITECTURE-AND-FLOWS.md`, `test/inventory/non_rag_coverage_report-20261006.json`, `test/inventory/non_rag_inventory.json`, `test/tools/load/k6/test_suite.py`, `tools/dev/harness_eval/runner_v1.py`, `tools/load/REPORT-20261129.ar.md`, `tools/load/k6/README.md`, `tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/k6/scenarios/breakpoint.js`

- الغرض: سيناريو breakpoint لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 268 bytes.
- التشغيل: `bash tools/load/k6/run.sh breakpoint` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/breakpoint.js:4` export const options=makeOptions('breakpoint');؛ `tools/load/k6/scenarios/breakpoint.js:5` export default function () {run('breakpoint');}؛ `tools/load/k6/scenarios/breakpoint.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/burst-3500.js`

- الغرض: سيناريو burst-3500 لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 268 bytes.
- التشغيل: `bash tools/load/k6/run.sh burst-3500` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/burst-3500.js:4` export const options=makeOptions('burst-3500');؛ `tools/load/k6/scenarios/burst-3500.js:5` export default function () {run('burst-3500');}؛ `tools/load/k6/scenarios/burst-3500.js:6` export const handleSummary=summary; .

## الدفعة 8

### `tools/load/k6/scenarios/burst.js`

- الغرض: سيناريو burst لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 258 bytes.
- التشغيل: `bash tools/load/k6/run.sh burst` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/burst.js:4` export const options=makeOptions('burst');؛ `tools/load/k6/scenarios/burst.js:5` export default function () {run('burst');}؛ `tools/load/k6/scenarios/burst.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/capacity-steps.js`

- الغرض: سيناريو capacity-steps لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 276 bytes.
- التشغيل: `bash tools/load/k6/run.sh capacity-steps` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/capacity-steps.js:4` export const options=makeOptions('capacity-steps');؛ `tools/load/k6/scenarios/capacity-steps.js:5` export default function () {run('capacity-steps');}؛ `tools/load/k6/scenarios/capacity-steps.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/chaos.js`

- الغرض: سيناريو chaos لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 258 bytes.
- التشغيل: `bash tools/load/k6/run.sh chaos` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/chaos.js:4` export const options=makeOptions('chaos');؛ `tools/load/k6/scenarios/chaos.js:5` export default function () {run('chaos');}؛ `tools/load/k6/scenarios/chaos.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/cold-start.js`

- الغرض: سيناريو cold-start لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 268 bytes.
- التشغيل: `bash tools/load/k6/run.sh cold-start` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/cold-start.js:4` export const options=makeOptions('cold-start');؛ `tools/load/k6/scenarios/cold-start.js:5` export default function () {run('cold-start');}؛ `tools/load/k6/scenarios/cold-start.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/contract-all.js`

- الغرض: سيناريو contract-all لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 272 bytes.
- التشغيل: `bash tools/load/k6/run.sh contract-all` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/contract-all.js:4` export const options=makeOptions('contract-all');؛ `tools/load/k6/scenarios/contract-all.js:5` export default function () {run('contract-all');}؛ `tools/load/k6/scenarios/contract-all.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/contract.js`

- الغرض: سيناريو contract لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 264 bytes.
- التشغيل: `bash tools/load/k6/run.sh contract` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-scr.md`, `infrastructure/k8s/README.md`, `infrastructure/modal/README.md`, `scr/gpu_modal/query_path_inference/README.md`, `scr/gpu_modal/query_path_inference/deployment.py`, `scr/gpu_modal/query_path_inference/runtime.py`, `test/scr/gpu_modal/query_path_inference/test_capacity_measurement.py`, `test/scr/gpu_modal/query_path_inference/test_runtime.py`, `test/scr/gpu_modal/query_path_inference/test_runtime_observability.py`, `test/scr/gpu_modal/query_path_inference/test_startup_timeline.py`.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/contract.js:4` export const options=makeOptions('contract');؛ `tools/load/k6/scenarios/contract.js:5` export default function () {run('contract');}؛ `tools/load/k6/scenarios/contract.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/gateway.js`

- الغرض: سيناريو gateway لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 262 bytes.
- التشغيل: `bash tools/load/k6/run.sh gateway` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `infrastructure/raven_isolated/prepare_service_auth_keyrings.py`, `tools/load/k6/coverage.json`, `tools/load/k6/lib/mix.js`, `tools/production/prepare_secrets.py`.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/gateway.js:4` export const options=makeOptions('gateway');؛ `tools/load/k6/scenarios/gateway.js:5` export default function () {run('gateway');}؛ `tools/load/k6/scenarios/gateway.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/ingestion-under-load.js`

- الغرض: سيناريو ingestion-under-load لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 288 bytes.
- التشغيل: `bash tools/load/k6/run.sh ingestion-under-load` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/ingestion-under-load.js:4` export const options=makeOptions('ingestion-under-load');؛ `tools/load/k6/scenarios/ingestion-under-load.js:5` export default function () {run('ingestion-under-load');}؛ `tools/load/k6/scenarios/ingestion-under-load.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/load.js`

- الغرض: سيناريو load لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 256 bytes.
- التشغيل: `bash tools/load/k6/run.sh load` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/load.js:4` export const options=makeOptions('load');؛ `tools/load/k6/scenarios/load.js:5` export default function () {run('load');}؛ `tools/load/k6/scenarios/load.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/mixed-channels.js`

- الغرض: سيناريو mixed-channels لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 276 bytes.
- التشغيل: `bash tools/load/k6/run.sh mixed-channels` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/mixed-channels.js:4` export const options=makeOptions('mixed-channels');؛ `tools/load/k6/scenarios/mixed-channels.js:5` export default function () {run('mixed-channels');}؛ `tools/load/k6/scenarios/mixed-channels.js:6` export const handleSummary=summary; .

## الدفعة 9

### `tools/load/k6/scenarios/protections.js`

- الغرض: سيناريو protections لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 270 bytes.
- التشغيل: `bash tools/load/k6/run.sh protections` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/k6/lib/mix.js`.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/protections.js:4` export const options=makeOptions('protections');؛ `tools/load/k6/scenarios/protections.js:5` export default function () {run('protections');}؛ `tools/load/k6/scenarios/protections.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/raven-load.js`

- الغرض: سيناريو raven-load لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 268 bytes.
- التشغيل: `bash tools/load/k6/run.sh raven-load` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/raven-load.js:4` export const options=makeOptions('raven-load');؛ `tools/load/k6/scenarios/raven-load.js:5` export default function () {run('raven-load');}؛ `tools/load/k6/scenarios/raven-load.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/recovery.js`

- الغرض: سيناريو recovery لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 264 bytes.
- التشغيل: `bash tools/load/k6/run.sh recovery` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/recovery.js:4` export const options=makeOptions('recovery');؛ `tools/load/k6/scenarios/recovery.js:5` export default function () {run('recovery');}؛ `tools/load/k6/scenarios/recovery.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/smoke.js`

- الغرض: سيناريو smoke لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 258 bytes.
- التشغيل: `bash tools/load/k6/run.sh smoke` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/smoke.js:4` export const options=makeOptions('smoke');؛ `tools/load/k6/scenarios/smoke.js:5` export default function () {run('smoke');}؛ `tools/load/k6/scenarios/smoke.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/soak.js`

- الغرض: سيناريو soak لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 256 bytes.
- التشغيل: `bash tools/load/k6/run.sh soak` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/soak.js:4` export const options=makeOptions('soak');؛ `tools/load/k6/scenarios/soak.js:5` export default function () {run('soak');}؛ `tools/load/k6/scenarios/soak.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/spike.js`

- الغرض: سيناريو spike لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 258 bytes.
- التشغيل: `bash tools/load/k6/run.sh spike` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/spike.js:4` export const options=makeOptions('spike');؛ `tools/load/k6/scenarios/spike.js:5` export default function () {run('spike');}؛ `tools/load/k6/scenarios/spike.js:6` export const handleSummary=summary; .

### `tools/load/k6/scenarios/stress.js`

- الغرض: سيناريو stress لإنتاج حمل k6. النوع: Java source, ASCII text؛ الحجم: 260 bytes.
- التشغيل: `bash tools/load/k6/run.sh stress` (عبر المستورد؛ الملف ليس أمرًا مستقلًا).
- المدخلات والمخرجات: config ورحلات k6 ← طلبات ومقاييس وملخص تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): لم توجد مراجع خارج الملف.
- الواجهة (`grep -n`): `tools/load/k6/scenarios/stress.js:4` export const options=makeOptions('stress');؛ `tools/load/k6/scenarios/stress.js:5` export default function () {run('stress');}؛ `tools/load/k6/scenarios/stress.js:6` export const handleSummary=summary; .

### `tools/load/rig/README.md`

- الغرض: دليل إعداد وتشغيل rig. النوع: Unicode text, UTF-8 text؛ الحجم: 3260 bytes.
- التشغيل: لا أمر مستقل؛ يُقرأ كبيانات أو إعداد أو توثيق.
- المدخلات والمخرجات: تعليمات بشرية ← خطوات تشغيل.
- env المباشرة: لا توجد أسماء مقروءة مباشرة في الملف.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `.github/.gitleaksignore`, `README.md`, `architecture/CATALOG-scr.md`, `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-dev.md`, `architecture/CATALOG-tools-infra.md`, `architecture/CATALOG-tools-ops.md`, `infrastructure/k8s/README.md`, `infrastructure/modal/README.md`, `infrastructure/monitoring/alerts.yml`, `scr/gpu_modal/README.md`, `scr/pyproject.toml`, `scr/requirements.txt`, `test/tools/loadtests/test_locust_scripts.py`, `tools/load/k6/README.md`, `tools/loadtests/locust_gpu_kill.py`, `tools/loadtests/locust_ingestion_burst.py`, `tools/loadtests/locust_spike.py`, `tools/loadtests/locust_steady.py`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/rig/compose.override.yml`

- الغرض: تكوين خدمات وبدائل rig. النوع: ASCII text؛ الحجم: 3508 bytes.
- التشغيل: `docker compose -f infrastructure/local_backend/compose.yml -f tools/load/rig/compose.override.yml up -d`.
- المدخلات والمخرجات: Compose يدمج الإعداد مع التكوين الأساسي ← خدمات محلية.
- env المباشرة: `COURSE`, `FAKE_COLD_SECONDS`, `FAKE_DECODE_TPS`, `FAKE_FRAPPE_429_RATE`, `FAKE_FRAPPE_503_RATE`, `FAKE_FRAPPE_MAX_RUNNING`, `FAKE_FRAPPE_MS`, `FAKE_INPUT_TOKENS`, `FAKE_LATENCY`, `FAKE_MAX_RUNNING`, `FAKE_OUTPUT_TOKENS`, `FAKE_PREFILL_TPS`, `FAKE_QUEUE_LIMIT`, `FAKE_SEQUENCE_DECODE_TPS`, `GATEWAY_POOL_MAX_INFLIGHT`, `GATEWAY_POOL_QUEUE_MAX_WAITERS`, `LOAD_APP_IMAGE`, `LOAD_GATEWAY_AUTHORITY`, `LOAD_GATEWAY_KEYRING`, `LOAD_PROXY_TOKEN`, `LOAD_REPO_ROOT`, `LOAD_SITE`, `LOAD_TLS_DIR`.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-tools-infra.md`, `test/tools/load/test_rig.py`, `tools/load/REPORT-20261129.ar.md`, `tools/load/rig/README.md`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/rig/make_tokens.py`

- الغرض: توليد هويات اختبار محلية. النوع: Python script text executable, ASCII text؛ الحجم: 1591 bytes.
- التشغيل: `python tools/load/rig/make_tokens.py --count 20000 --output tools/load/rig/students.tokens`.
- المدخلات والمخرجات: خيارات CLI ← ملف tokens محلي.
- env المباشرة: `BASE_URL`.
- مراجع البحث النصي بـ `grep -rn` للاسم واسم module (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-dev.md`, `test/inventory/non_rag_inventory.py`, `test/tools/load/k6/test_suite.py`, `tools/load/REPORT-20261129.ar.md`, `tools/load/k6/README.md`, `tools/load/k6/make_tokens.py`, `tools/load/rig/README.md`.
- الواجهة (`grep -n`): `tools/load/rig/make_tokens.py:11` def generate(output: Path, count: int = 20000, start: int = 1, base_url: str = "http://127.0.0.1:18080") -> int:؛ `tools/load/rig/make_tokens.py:24` def main():؛ `tools/load/rig/make_tokens.py:37` if __name__ == "__main__": .

## الدفعة 10

### `tools/load/rig/prepare_tls.sh`

- الغرض: إعداد TLS محلي للمعمل. النوع: Bourne-Again shell script text executable, ASCII text؛ الحجم: 501 bytes.
- التشغيل: `bash tools/load/rig/prepare_tls.sh`.
- المدخلات والمخرجات: إعداد مسار الشهادات ← ملفات شهادة ومفتاح محلية.
- env المباشرة: `LOAD_TLS_DIR`.
- مراجع البحث النصي بـ `grep -rn` للاسم (قد يشير الاسم المشترك لملف آخر): `tools/load/REPORT-20261129.ar.md`, `tools/load/rig/README.md`.
- الواجهة: لا تعريف public مطابق لـ `grep -n`؛ الملف بيانات أو توثيق أو تهيئة أو يعتمد تصديرًا غير مطابق للنمط.

### `tools/load/sampler.py`

- الغرض: جمع قياسات موارد وخدمات rig. النوع: Python script text executable, ASCII text؛ الحجم: 11725 bytes.
- التشغيل: `python tools/load/sampler.py --output samples.jsonl --seconds 1500`.
- المدخلات والمخرجات: إعدادات المصادر والمدة ← عينات JSONL.
- env المباشرة: `LOAD_DATABASE_URL`, `LOAD_REDIS_URL`.
- مراجع البحث النصي بـ `grep -rn` للاسم واسم module (قد يشير الاسم المشترك لملف آخر): `architecture/CATALOG-test.md`, `architecture/CATALOG-tools-ops.md`, `scr/telemetry/otel.py`, `test/api_flow/test_90_capacity_bench.py`, `test/inventory/non_rag_inventory.json`, `test/inventory/non_rag_inventory.py`, `test/tools/load/test_sampler_analyze.py`, `test/tools/loadtests/test_rag_workload.py`, `tools/load/REPORT-20261129.ar.md`, `tools/load/analyze.py`, `tools/load/k6/README.md`, `tools/load/k6/lib/summary.js`, `tools/load/rig/README.md`, `tools/loadtests/rag_locust_common.py`, `tools/loadtests/rag_workload.py`.
- الواجهة (`grep -n`): `tools/load/sampler.py:23` def local_url(url):؛ `tools/load/sampler.py:30` def fetch(url, *, token=None):؛ `tools/load/sampler.py:39` def metrics(text):؛ `tools/load/sampler.py:60` def command(args):؛ `tools/load/sampler.py:65` def resources(mode="docker", runner=command):؛ `tools/load/sampler.py:95` def quantity(raw):؛ `tools/load/sampler.py:104` def database_snapshot(url, since, previous, engine_factory=None):؛ `tools/load/sampler.py:139` def redis_snapshot(url):؛ `tools/load/sampler.py:153` def collect(sources, *, resource_mode="docker", database_url=None, redis_url=None, since=None, previous=None, fetcher=fetch, resource_reader=resources, db_reader=database_snapshot):؛ `tools/load/sampler.py:172` def main():؛ `tools/load/sampler.py:209` if __name__ == "__main__": .
