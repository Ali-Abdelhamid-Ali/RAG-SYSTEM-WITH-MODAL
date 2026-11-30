# الخطة الحالية: كل اللي فاضل لحد الريليز (2026-11-30)

> **الخطة كاملة في الريبو، على `dev`:** `design/claude-docs-20261130/RELEASE-PLAN-REMAINING-20261130.ar.md`.
> - **الإنتاج:** `27d9a1c` (السيرفر وModal). و`main` ماترفعش، لأن هدف 3500 بارد في 8 دقايق ماتحققش (39%).
> - **الـcontainers الـ2 اللي على Modal طلعوا CPU، مش GPU.** وفرضية Prometheus اترفضت، وPrometheus رجع اشتغل.
> - **الترتيب:**
>   1. الـCPU containers، ومعاها cAdvisor/node-exporter؛
>   2. OTel sampling والـ5 switches، ومعاهم 3500؛
>   3. D1؛
>   4. snapshot، أو سيرفر CPU (قرار المالك)؛
>   5. خطة التأكيد §6؛
>   6. تذكير PR #118، وبعدين `main`.

---

# الماستر بلان: 2026-11-29 (كل طلبات النهارده، ومفيش كود قبل موافقتك)

> **قرار المالك (2026-11-29):** «متبداش في الكود، اجمع كل الكومنتات بس واعمل كومبلكس بلان».
> - مفيش ولا سطر كود اتكتب.
> - **الحاجة الوحيدة اللي اتعملت:** worktree فاضي على الفرع الجديد `orchestration-on-aws` (من `43d19ee`)، في `~/Developer/rag-lanes/AWS`. ومفيش فيه commit.
> - الماستر بلان بتاع 2026-11-23 اللي تحت ده **مكانه زي ما هو وماتمسحش**، بس مش داخل في شغل النهارده.

## طلباتك النهارده (بالنص)
1. **اختبار الحمل:** «عايز الكود يكون كومبلكس وادفانسد من ناحية الاستراكشر ومن ناحية التغطية: كل اللود وكل النواحي وكل الإند بوينتس في السيرفر، Raven والموبايل، ويتست إيه آخر نقطة فيلير ممكنة، وإيه آخر قدرة استيعابه».
2. **AWS:** «الـk8s والـllm-d عايزهم ادفانسد جدًا، ومغطيين كل الأحمال، ومجهزين يروحوا AWS كامل مش Modal بس. التعديل ده يكون في برانش لوحده اسمها اوركسترين أون AWS».
3. **الكلاستر:** «في الـk8s اعمل كلاستر وأوركسترشن كامل، ويكون على السيرفر عادي، ويكون مطبّق Prometheus للـk8s، والأوبسيرفبيليتي كاملة للسستم لكل خطوة صغيرة».
   - **إجاباتك:** الماك الأول وبعدين السيرفر، والكلاستر جنب الـCompose من غير طلاب، والتوزيعة k3s.
4. «متبداش في الكود».

## حقايق اتقاست النهارده من الكود والمنصة (الأساس اللي الخطة مبنية عليه)
**اختبار الحمل الحالي:**
- **الحجم والتغطية:** حوالي 274 سطر بس. بيلمس 9 endpoints من 35 مسار في `app.openapi()`.
- **اللي مش متغطي خالص:**
  - `/v1/assistant/conversations`؛
  - `/v1/chats/*` (11 مسار)؛
  - `/v1/data/*` (5)؛
  - `/v1/admin/*` (10)؛
  - `/v1/processes/{id}`؛
  - الصحة (4)؛
  - ومسارات الـgateway الداخلية.
- **`askFlow` بيبعت `material:'none'` بس.** يعني البحث (embedding وQdrant وrerank) **عمره ما اتحمّل** في الـstress اللي فات.
- **زمن الإجابة ثابت** (p50 5.9 ثانية) من 2 لـ12 سؤال/ثانية. ده معناه إن زمن الـpolling هو اللي غالب (`Retry-After` = 3 ومعاه jitter من 0 لـ5)، مش السيرفر. **فالأرقام اللي فاتت مابتكشفش نقطة الانكسار.**

**حدود المنصة المحلية** (اتقرت بالاسم من جوه الـcontainers):

| الحد | القيمة |
|---|---|
| الطالب الواحد | 10 أسئلة كل 300 ثانية |
| الطلبات المفتوحة للطالب | 8 |
| الطابور الكلي | 4000 |
| التزامن في الـdispatcher | 32 لكل process، و3 processes |
| الـgateway | 320 chat و400 pool، و6000 طلب/دقيقة |
| الـAPI | DB pool 5+10، و40 thread |

**Frappe الوهمي:**
- Raven فيه **فاضي**: `get_all_channels` بيرجّع `[]`، فالـinbox بيفشل.
- ملفاته في `.cache` (مش في git) ومركّبة على image قديمة `d4b713f`.

**الـGPU الوهمي:**
- مالوش حد سعة (بيقبل أي عدد).
- فيه وضعين: `zero` و`prod`. المنصة شغالة على `prod`.

**ماكينة Docker:** 8 GB و10 CPU.

**الـk8s الحالي:**
- 8 overlays، ومكوّن llm-d جاهز: Envoy وEPP standalone، وSGLang مع BGE-M3 والـreranker في pod واحد، وKEDA من 0 لـ4.
- **نقط الارتباط بـModal:**
  - روابط الـgateway: `MEDMO/BGE/RERANKER/HYBRID_*_URL` و`GPU_SCALE_URL`؛
  - `MODAL_PROXY_TOKEN`؛
  - `RAVEN_GPU_SCALE_*` (تلميح التوسع لـModal)؛
  - `prepare2` (تجهيز الأوزان على Modal)؛
  - NetworkPolicy خاصة بـModal؛
  - مرحلة `gpu` في `deploy.yml`.
- **المكوّن llm-d بيبدّل الروابط لـ`medmo-epp` وبيقفل التلميح.** يعني **مسار التشغيل نفسه مش محتاج أي تعديل في كود التطبيق.** الناقص: البنية بتاعة AWS، وتجهيز الأوزان من غير Modal، وإضافات الكلاستر، والاتصال بالجامعة، والـCI/CD بتاع AWS.
- `prepare2.prepare_artifact_at` و`build_artifacts` و`_requantize_medmo` **مابيعملوش import لـmodal في أول الملف**، فينفع نستعملهم من Job على k8s.

**المراقبة الحالية:**
- كل خطوة بتسجّل JSON، وفيه `rag_stage_events` و`rag_stage_duration_seconds` (histogram لكل stage).
- **بس `RAG_METRICS_ENABLED=false` في الإنتاج.**
- OTel `TracerProvider` شغال **من غير exporter**: الـ`traceparent` بيتنقل بس مابيتخزنش.
- مفيش تجميع للـlogs، ومفيش dashboards.
- فيه 15 ServiceMonitor/PodMonitor/PrometheusRule، و13 alert مكتوبين ومش مطبّقين.

**الأدوات على الماك:**
- `kubectl` (v1.33.9، وKustomize 5.6) و`helm` 4.2 موجودين.
- **OrbStack فيه Kubernetes بس مقفول.**
- `k3d` وTerraform **مش متسطّبين**.

## الجزء A: اختبار حمل متقدم بيغطي كل حاجة، ويوصل لنقطة الانكسار
### A1. الهيكل الجديد (`tools/load/k6/`)
```text
lib/config.js        كل الإعدادات من env في مكان واحد، بتحقق ونطاقات (زي §11)
lib/http.js          غلاف واحد: tags لكل endpoint، وtimeout، وقراية Retry-After، وتصنيف الخطأ
                     (5xx، timeout، 429، 503 queue، 401، 413/417، اتصال)
lib/clients/         mobile.js (الـ10 endpoints، ومنها ask multipart بـ4 صور)، raven.js (التحكم في Raven الوهمي)،
                     chats.js (/v1/chats، بتوقيع خدمة بـk6/crypto)، data.js، admin.js، processes.js، health.js، gateway.js
lib/journeys/        رحلة طالب كاملة لكل حالة (تحت)
lib/mix.js           خليط بأوزان من env (MIX='{"mobile_course":40,"raven_question":25,...}')
lib/metrics.js       Trend لكل رحلة (العميل)، وTrend لزمن السيرفر (accepted→completed)، وعدّادات الحماية والأخطاء حسب السبب
lib/schemas/         شكل كل رد (JSON schema) والتحقق منه
lib/data/            أسئلة عربي وإنجليزي وعامية، وأسئلة مقرر ودرس وملف، وصور 1–4 (PNG/JPEG حقيقية صغيرة)، وملفات PDF/DOCX/PPTX/TXT
lib/thresholds.js    الـSLO لكل profile
lib/summary.js       json وhtml وjunit، وجدول لكل مرحلة
scenarios/           تحت
coverage.json        كل مسار في openapi: السيناريو اللي بيغطيه، أو «مستبعد» وسببه
```

### A2. الرحلات (كل واحدة بتتحقق من الرد والشكل والزمن)
- **الموبايل:**
  - سؤال من غير مادة؛
  - سؤال على المقرر (البحث كامل)؛
  - سؤال على اختيار محدد (دروس أو ملفات)؛
  - سؤال بصورة من 1 لـ4؛
  - صورة من غير نص؛
  - رفع ملف، وبعدين سؤال عليه، وبعدين حذفه؛
  - تصفح: `status` و`courses` و`lessons` و`turns` و`conversations`؛
  - محادثة بأكتر من دور (متابعة) بـ`conversation_id`.
- **Raven** (عن طريق Raven الوهمي، زي طالب حقيقي بالظبط):
  - رسالة في الـDM، وبعدين «⏳»، وبعدين الإجابة؛
  - الأوامر: `/مواد` و`/مادة` و`/دروس` و`/درس` و`/ملفاتي` و`/ملف` و`/امسح` و`/عام` و`/مساعدة`؛
  - thread؛
  - صورة في رسالة؛
  - ملف في Raven؛
  - رسالة اتعدّلت؛
  - كذا سؤال ورا بعض من نفس الطالب.
- **القناتين مع بعض:** نفس الطالب بيسأل من الموبايل ومن Raven، فبنتأكد إن الحد المشترك (10 كل 5 دقايق) بيتطبّق صح.
- **الأدمن والبيانات:** شجرة المكتبة، وقايمة الموارد، وversions وpreview، ورفع `/v1/data/documents` وبعدين متابعته بـ`/v1/processes/{id}`. وده بحساب moderator وهمي، بنضيفه في `LoadTestIdentity` (`*.invalid` بس).
- **`/v1/chats/*`:** بتوقيع الخدمة الحقيقي، والـsigner مكتوب في k6 بنفس مواصفة `scr/shared/service_auth.py`. **ولو المواصفة طلعت مستحيلة في k6:** بيتعلّم «مستبعد» ومعاه السبب، ويتختبر بأداة Python بدله.
- **الـgateway الداخلي** (`/v1/chat/completions` و`/v1/hybrid/embeddings` و`/v1/rerank` و`/readyz`): بيتحمّل لوحده بالتوقيع، علشان نعرف سقف مسار الـGPU لوحده.

### A3. السيناريوهات
| السيناريو | الغرض |
|---|---|
| `smoke` | سؤال واحد |
| `contract-all` | كل مسار في `coverage.json` مرة واحدة على الأقل، بكل أشكال الرد |
| `load` | الخليط الطبيعي بحمل ثابت |
| `stress` | الخليط بيزيد على مراحل |
| `capacity-steps` | مراحل ثابتة كل واحدة 3 دقايق (2، ثم 4، ثم 8، ثم 16، ثم 24، ثم 32، ثم 48، ثم 64…) علشان نلاقي الركبة |
| `breakpoint` | `ramping-arrival-rate` بيزيد لحد ما حاجة تنكسر، و`abortOnFail` مع `delayAbortEval` |
| `spike` | ×10 في ثانية واحدة |
| `burst-3500` | 3500 سؤال في نفس الثانية |
| `soak` | ساعات بحمل متوسط (تسريب ذاكرة أو اتصالات) |
| `protections` | الحماية بترد صح: 429 مع `Retry-After`، و503 للطابور، و401، وحد المحاولات الغلط، و413/417، وملف طالب تاني يرجّع 404 |
| `raven-load` | Raven لوحده بحمل متزايد (سعة الـinbox وتسليم الردود) |
| `mixed-channels` | Raven والموبايل مع بعض |
| `ingestion-under-load` | رفع وفهرسة ملفات وقت ضغط الأسئلة (S6) |
| `cold-start` | الـGPU الوهمي نايم (`FAKE_COLD_SECONDS`) وبعدين دفعة |
| `chaos` | أثناء الحمل: قتل dispatcher، وrestart لـRedis، وrestart لـMariaDB، وdeploy. أداة الأوركسترا هي اللي بتعمله، مش k6 |
| `recovery` | بعد الانكسار: الطابور بيفضى، ومفيش job متعلّق أو `uncertain` |

### A4. Raven الوهمي والـGPU الوهمي يدخلوا الريبو (`tools/load/fakes/`)
- **`fake_frappe.py` بحالة كاملة:**
  - المستخدمين والتسجيل والمقررات والدروس؛
  - DM لكل طالب، والرسايل، والـthreads، والملفات والصور؛
  - `send_message` و`edit_message` و`create_thread` و`get_messages` و`get_older_messages` و`get_all_threads` و`get_thread_details`، **بنفس شكل Raven 3 بالظبط**.
  - **API تحكم لـk6:** `POST /_load/raven/dm/{student}/messages`، و`GET /_load/raven/dm/{student}/messages?after=`، وإحصاءات لكل method.
  - **التأخير والفشل قابلين للضبط:** نسبة 503 و429، وزمن Frappe، علشان نقلّد الجامعة وهي بطيئة.
- **`fake_modal.py` بنموذج سعة L40S متعاير على قياس 11-24:**
  - حوالي 45 طلب شغال (حد الـKV)، وطابور حدّه 400؛
  - prefill حوالي 10 آلاف token/ثانية، وdecode حسب الطول؛
  - صحيان بارد، و503 لما الطابور يتملى.
  - **وضعين:** `zero` (سقف كودنا إحنا) و`modelled` (GPU متقلَّد). والتقرير بيقول ده بوضوح.
- **`tools/load/rig/`:** ملف compose override للمنصة بدل `.cache`، وصورة الكود الحالي.
- **اختبار عقد** `test/tools/load/test_fake_raven_contract.py`: بيشغّل `FrappeRestClient` والـinbox الحقيقيين على Raven الوهمي في نفس الـprocess. الغلطة اللي فاتت (`[]`) كانت من النوع ده بالظبط.

### A5. نقطة الانكسار: تعريفها وطريقة قياسها
**الحقيقة هي زمن السيرفر، مش زمن العميل.** بيتسجّل لكل سؤال `accepted_at` و`completed_at` من قاعدة المنصة (قراية بس، وقاعدتنا المحلية)، ويتقارن بزمن k6.

**الانكسار = أول مرحلة يحصل فيها أي واحدة من دول:**
- 5xx أكتر من 0.1%، أو timeouts؛
- p95 زمن السيرفر أكتر من 10 ثواني (الـSLO)؛
- الوصول أكبر من التفريغ لمدة 60 ثانية متواصلة (الطابور بيكبر)؛
- سؤال عدّى مهلة الـ8 دقايق؛
- أي job `uncertain` أو متعلّق؛
- الـrecovery فشل.

**المرحلة بتتلغى (مش بتتحسب انكسار)** لو المشكلة من مولّد الحمل نفسه: `dropped_iterations` أكبر من صفر، أو CPU الـk6 فوق 80%، أو Frappe الوهمي متشبّع.

**sampler كل 5 ثواني** (`tools/load/sampler.py`) بيجمع:
- `docker stats` (أو `kubectl top`)؛
- `/stats` من الـfakes، و`/metrics` من الـgateway؛
- MariaDB: `SHOW GLOBAL STATUS` (connections وthreads_running والـlocks)؛
- Redis: `INFO`؛
- Qdrant: metrics؛
- عمق الطابور وعمر أقدم job.

**analyzer** (`tools/load/analyze.py`) بيطلّع لكل مرحلة:
- المعروض قدام المتجاوب في الثانية؛
- p50 وp95 وp99 للسيرفر والعميل؛
- بداية الأخطاء؛
- ميل نمو الطابور؛
- **أول مكوّن اتشبّع** (CPU، أو pool، أو lock، أو gateway، أو GPU متقلَّد).

**التوكنز:** 20 ألف طالب وهمي، علشان حد الطالب مايبقاش هو اللي بيتقاس في سيناريو السعة. أما سيناريو الحماية فبيتأكد من الحد نفسه.

**الناتج:**
- `tools/load/k6/results/<date>-<target>/`؛
- و`design/review/load/BREAKPOINT-<date>.ar.md`، وفيه: آخر حمل نجح، ونقطة الانكسار، والسبب، وأول مكوّن وقع، وقبل وبعد.

**بأمانة:**
- **على الماك:** ده سقف طبقة التطبيق على الماك، ومعاه GPU متقلَّد.
- **الرقم الحقيقي محتاج:** الكلاستر على السيرفر (الجزء D) أو AWS، ومعاه GPU حقيقي. وده مدفوع وبأمرك.

### A6. الاختبارات والبوابات
- **`test/tools/load/k6/test_route_coverage.py`:** أي مسار في `app.openapi()` مش في `coverage.json` (متغطي، أو مستبعد وسببه مكتوب) بيفشّل الاختبار. والعكس كمان: أي مسار في الملف ومش في الـAPI بيفشّل.
- **اختبارات بنية الـsuite:** كل سيناريو ليه thresholds، والمسار البعيد مرفوض من غير `RAG_K6_ALLOW_REMOTE`، ومفيش أسرار في الملفات.
- **الحزمة على MariaDB:** 0 فشل، والـratchet مايعلاش، والملفات الجديدة في الـinventory.

## الجزء B: فرع `orchestration-on-aws`، والسستم كله يتنقل لـAWS (مش Modal بس)
> كله في الـworktree `~/Developer/rag-lanes/AWS` على فرع `orchestration-on-aws`. **مفيش حاجة منه بتدخل `mvp-0.0.2` ولا `dev`.**

### B1. البنية (Terraform في `infrastructure/aws/terraform/`)
```text
stack/                   الجذر: versions.tf، providers، backend.hcl.example، envs/{staging,prod}.tfvars
modules/network          VPC 10.40.0.0/16 على 3 AZ
modules/eks              EKS 1.33
modules/karpenter        IAM وSQS للمقاطعات وقواعد EventBridge
modules/data             RDS MariaDB وElastiCache
modules/storage          S3 وEFS وECR وKMS
modules/identity         EKS Pod Identity وحاويات Secrets Manager
modules/connectivity     الاتصال بالجامعة وRoute53 الخاص
modules/observability    AMP وlog groups وSNS
```

**الشبكة:**

| النوع | الشبكات | ملاحظة |
|---|---|---|
| تطبيق (nodes وpods) | 10.40.0.0/19، و32.0/19، و64.0/19 | |
| بيانات (معزولة، من غير NAT) | 10.40.96.0/24 لحد 98 | |
| control plane بتاع EKS | 10.40.100.0/28 × 3 | |
| عامة | 10.40.104.0/24 × 3 | لـNAT بس |

- NAT لكل AZ.
- **VPC endpoints:** S3 (gateway)، وECR api وdkr، وSTS، وSecrets Manager، وKMS، وCloudWatch Logs، وEC2، وELB، وSSM.
- Flow logs مشفّرة بـKMS.

**EKS:**
- endpoint خاص بس، وأسرار k8s مشفّرة بـKMS، وaccess entries (وضع API)، وكل الـcontrol plane logs.
- **system node group:** Bottlerocket، وm7i.large × 3، وعليه taint `CriticalAddonsOnly`.
- **الـadd-ons، بـPod Identity:**
  - vpc-cni بـ`enableNetworkPolicy=true`؛
  - coredns وkube-proxy؛
  - ebs-csi وefs-csi؛
  - pod-identity-agent وsnapshot-controller؛
  - mountpoint-s3 (اختياري).

**البيانات:**
- **RDS MariaDB 10.11** (نفس المحرك اللي بنستعمله بالظبط):
  - Multi-AZ، وgp3، وKMS؛
  - `require_secure_transport=ON`؛
  - Performance Insights، ونسخ احتياطي 14 يوم، وحماية من المسح.
- **ElastiCache Valkey** لـRedis الشات: TLS وAUTH، وMulti-AZ مع failover، و`noeviction`.
- **auth-replay:** Redis جوه الكلاستر على EBS، وAOF `everysec`.
  - **السبب:** فحص الإقلاع الموجود بيقرا `CONFIG`، وده مش متاح في MemoryDB ولا ElastiCache. فـMemoryDB محتاج تعديل كود (قرار A-4).
- **Qdrant:** جوه الكلاستر على EBS gp3، وsnapshots لـS3.

**التخزين:**
- **S3 (KMS، وversioning، وTLS بس، ومقفول للعام):** `models` و`backups` و`artifacts`.
- **EFS:** لـ`rag-rwx` (الأصول، وصور الموبايل، والتقارير، والـtokenizer)، بـaccess point على uid/gid 10001.
- **ECR:** tags ثابتة ماتتغيرش، وفحص عند الرفع، وKMS.

**الهوية:**
- **أدوار Pod Identity:**
  - ESO يقرا `rag/*` بس؛
  - قراية الأوزان؛
  - كتابة الأوزان (لـJob التجهيز)؛
  - كتابة النسخ الاحتياطية؛
  - LBC وKarpenter والـCSI؛
  - كتابة الـmetrics في AMP.
- **Secrets Manager:** حاويات للـ11 مجموعة اللي موجودة في `ExternalSecret`، أسماء بس ومن غير قيم. والمجموعات: `rag-app-env` و`rag-gateway-env` و`rag-app-files` و`rag-api-tls` و`rag-gateway-files` و`rag-ingress-ca` و`rag-database` و`rag-qdrant` و`rag-scaler` و`llmd-client` و`router-tls`.

**الاتصال بالجامعة (السيرفر `erp`):**
- **الافتراضي:** Tailscale subnet router (ASG بـinstance واحدة في subnet خاصة، من غير SSH، وبـSSM، والـauth key من Secrets Manager).
- route في الـVPC لـ`100.114.37.110/32`، وعكسه بيعلن CIDR الـVPC.
- **البديل:** Site-to-Site VPN، وبيتفعّل بمتغير.

**الـGPU:**
- data source `aws_ec2_instance_type_offerings` بيختار بس الـAZs اللي فيها `g6e`.
- **المنطقة قرارك (A-2).**

### B2. طبقة الكلاستر (`infrastructure/aws/platform/` وArgo CD)
- **Karpenter NodePools:**

  | الـpool | النوع | ملاحظات |
  |---|---|---|
  | `cpu-ondemand` | m7i/c7i/m7a، amd64 | الـimage بتاعتنا amd64 |
  | `cpu-spot` | spot | للـlibrary-worker بس، بنفس label وtaint بتوع `rag.bdc/capacity-type=spot` اللي في مكوّن `cost` |
  | `gpu-l40s` | g6e.2xlarge وg6e.4xlarge، on-demand | taint `nvidia.com/gpu`، وحد 4 GPUs، و`consolidationPolicy WhenEmpty` بعد 10 دقايق، وdisruption budgets، و`expireAfter` |
  | `gpu-l40s-spot` | spot | **حده صفر افتراضيًا**، لأن التوليد اللي اتقطع مابيتعادش، فالسؤال هيفشل عند الطالب |

- **EC2NodeClass للـGPU:**
  - Bottlerocket NVIDIA (الـdriver والـdevice plugin جاهزين)؛
  - `instanceStorePolicy: RAID0`، يعني الـNVMe للـimages والأوزان؛
  - IMDSv2 مع hop 1، علشان الـpods ماتوصلش للـIMDS، والهوية بـPod Identity؛
  - gp3 مشفّر؛
  - و**snapshot اختياري فيه الـimage متحمّلة مسبقًا**، علشان نقصّر الصحيان.
- **StorageClasses:** gp3 افتراضي (`WaitForFirstConsumer` وKMS)، و`rag-rwx` على EFS.
- **`ClusterSecretStore/rag-secrets`:** Secrets Manager بـPod Identity.
- **الإضافات:**
  - KEDA وESO وAWS Load Balancer Controller؛
  - kube-prometheus-stack، ومعاه remote write لـAMP (اختياري)؛
  - Loki وTempo وAlloy (الجزء E)؛
  - DCGM exporter؛
  - CRDs بتاعة GAIE v1.6.2 والـllm-d router v1.0.0؛
  - Argo CD app-of-apps بـsync waves.
- **كل نسخة chart بتتثبّت وتتكتب في `versions.lock.md`.** النسخ هتتأكد من مصادرها الرسمية قبل ما تتكتب، ومفيش نسخة من الذاكرة.

### B3. الـoverlay `infrastructure/k8s/overlays/aws-prod` ومكوّن `components/aws`
**التركيب:** base، ومعاه `security` و`gateway-capacity` و`autoscaling` و`cost` و`stateful-data` و`external-secrets` و`observability` و`llm-d` و`aws`.

**التعديلات (patches):**
- **mariadb-rag وredis:** بيتحولوا لـExternalName على RDS وElastiCache، والـStatefulSets بتاعتهم بتتشال. **qdrant وauth-replay بيفضلوا StatefulSets** جوه الكلاستر.
- **NetworkPolicies:**
  - البيانات: 10.40.96.0/22 على 3306 و6379؛
  - Kubernetes API: الـcontrol-plane subnets؛
  - Frappe: `100.114.37.110/32:443` عن طريق الـtailnet؛
  - الـNP بتاعة Modal بتتشال.
- **الـAPI:**
  - **internal NLB بـTLS passthrough** (Service LoadBalancer، وtarget-type ip، وSecurity Group مصدره CIDR الاتصال بس)، بدل Ingress الـnginx.
  - **ليه:** TLS من الآخر للآخر، والشهادة بتتحقق عند بروكسي الجامعة نفسه. وكمان ingress-nginx اتوقف تطويره.
- **medmo:**
  - nodeSelector `karpenter.k8s.aws/instance-gpu-name: l40s`، ومعاه tolerations؛
  - requests: CPU 6 وذاكرة 48Gi، علشان يدخل g6e.2xlarge (CPU p99 المقاس 2.95 core)؛
  - **الأوزان:** initContainer `s5cmd` بيسحبها من S3 للـNVMe (emptyDir)، بدل الـPVC الـRWX. والسيرفر نفسه بيرفض يقوم من غير `.prepare2.json`.
- **مفيش `GPU_SCALE`** (KEDA هو اللي بيوسّع)، ومفيش `HTTPS_PROXY`.
- **الـimages:** من ECR بـdigest بس، ومعاها سياسة Kyverno (`prod-policy`).

### B4. تجهيز الأوزان على AWS من غير Modal
- **CLI جديد** (`scr/gpu_modal/prepare_weights.py`، من غير import لـmodal): بيستعمل `build_artifacts` و`prepare_artifact_at` و`downloader_for` و`_requantize_medmo` زي ما هم.
- **بيشتغل كـJob على GPU:** initContainer بيجهّز الأوزان، وبعده container بيعمل `s3 sync`، وبعدين بيتأكد من الـmanifest والـsha256.
- **بديل للتطابق الحرفي:** ننقل نفس الأوزان من Modal (`modal volume get`، وبعدين `s3 sync`)، فـ`answer_replay` يطلع نفس النتايج.
- **التحقق:** `model_contract.json` والـreceipt بتاع `.prepare2.json`.

### B5. llm-d على AWS (متقدم، ومغطي كل الأحمال)
- **الصحيان من صفر:**
  - KEDA بيسحب من صفر لـ4 بـtrigger SQL (موجود) ومعاه `llm_d_epp_inflight_requests`.
  - **الوقت المتوقع:** Karpenter يطلع node (حوالي 60–90 ثانية)، وسحب الـimage (حوالي 15 GB، بالـsnapshot أو SOCI)، والأوزان بـs5cmd (حوالي 15 ثانية)، وSGLang (حوالي 100 ثانية).
  - **الهدف:** أقل من 4 دقايق، والمهلة بتاعة الطابور بتغطّيها.
- **التوزيع:** على AZs مختلفة، وPDB، وPriorityClass، و`maxSurge: 0` (الـGPU غالي).
- **السيناريوهات S1–S13 بتاعة الجزء 6** (الأسئلة الطويلة، والصور، والفهرسة وقت الضغط، والعاصفة بعد الصحيان…) بتتقاس هنا على GPU حقيقي، **بأمرك**.
- **مش داخل دلوقتي، وسببه مكتوب:** فصل الـprefill عن الـdecode (P/D) وLWS، لأن موديل 8B بيدخل على L40S واحد. وprefix-aware routing بعد ما الـprefix cache يتحسّن (A1 في الجزء 6).

### B6. CI/CD والأمان والتكلفة
- **CI/CD:**
  - GitHub OIDC، ومفيش مفاتيح AWS ثابتة؛
  - build، وpush لـECR بـdigest، وتوقيع cosign؛
  - Argo CD بيسحب من الفرع. **مفيش deploy تلقائي** غير بأمرك.
- **الأمان:**
  - بنود CIS EKS؛
  - GuardDuty EKS Runtime؛
  - KMS في كل حتة، ومفيش أي endpoint عام؛
  - IMDSv2، وPSA restricted (موجود)، وKyverno.
- **التكلفة:**
  - بنكتب المعادلة بس. والأسعار بتتأخد من صفحة AWS قبل قرارك، **ومفيش رقم من الذاكرة**.
  - **ثابت كل شهر:** EKS، وNAT × 3، وRDS Multi-AZ، وElastiCache، والـsystem nodes.
  - **متغير:** g6e بالساعة، والـGPU بيوصل لصفر لما مفيش أسئلة.

### B7. التحقق (من غير ولا apply)
- **Terraform:** `fmt` و`validate` وtflint وcheckov، جوه Docker. **محتاج إذنك بالتنزيل**، شوف تحت.
- **k8s:** kustomize وkubeconform وkube-linter على `aws-prod` وعلى `platform`.
- **pytest على الشروط الثابتة:**
  - مفيش أي رابط Modal في الـrender؛
  - مفيش LB عام؛
  - IMDSv2 مطلوب، والتشفير موجود؛
  - taints الـGPU موجودة؛
  - الـCIDRs كلها جوه الـVPC؛
  - مفيش `latest`.
- **`terraform plan`:** بس بحساب AWS بتاعك وبإذنك. **ومفيش `apply`.**

## الجزء C: كلاستر وأوركسترا كاملة على الماك (k3s)
- **الأداة:** **k3d** (هي نفسها k3s اللي هتروح السيرفر)، بـserver واحد وagent اتنين، والـNetworkPolicy مطبّقة.
  - **البديل:** Kubernetes بتاع OrbStack، وده node واحدة، وإنت اللي بتشغّله من الإعدادات.
  - **الموارد:** ماكينة Docker فيها 8 GB، والحاجة الكاملة حوالي 10–12 GB. فلازم ترفع ذاكرة OrbStack لـ12 GB، أو نشغّل نسخة أخف من المراقبة.
- **overlay جديد `local-k3s`:**
  - base، ومعاه `security` و`stateful-data` و`autoscaling` (KEDA) و`gateway-capacity` و`observability` و`external-secrets` (بـstore محلي) و`local`.
  - **`local` فيه:**
    - Frappe وModal الوهميين (من الجزء A) كـDeployments؛
    - NFS جوه الكلاستر لـ`rag-rwx`؛
    - الـimages محلية (`k3d image import`)؛
    - الأسرار بتتعمل بسكربت من أسرار المنصة، ومن غير ما تتطبع.
- **الأوركسترا الكاملة** (`tools/cluster/` و`make cluster-*`):
  - **ترتيب ثابت وقابل للتكرار:** CRDs، ثم الـoperators، ثم البيانات، ثم Job الـmigration (بوابة)، ثم qdrant-init، ثم التطبيق، ثم المراقبة.
  - **السلوك:** probes، وPDB، وHPA/KEDA، وPriorityClasses، وPSA restricted، وrolling update، و**rollback**.
  - **النسخ الاحتياطية:** CronJobs لـMariaDB وQdrant.
- **اختبارات الكلاستر:**
  - كل `rollout status`؛
  - k6 (`smoke` و`contract-all` و`raven-load` و`breakpoint`) على الكلاستر؛
  - chaos: مسح pods، وdrain لـagent، وقتل Redis؛
  - التوسع: KEDA يكبّر الـdispatchers مع الطابور، ويرجّع يصغّر؛
  - upgrade وrollback بـimage جديدة ومعاها migration.
- **llm-d محليًا:** محتاج GPU حقيقي (الـEPP بيقرا metrics من SGLang)، فبيتختبر على AWS. والكلاستر المحلي بيكلّم الـGPU الوهمي من الـgateway.

## الجزء D: الكلاستر على السيرفر (k3s جنب الـCompose، من غير طلاب)
**قبلها (لازم):**
- قياس موارد `db-server`: قبل كده الـload وصل 22 على 8 cores، والسيرفر مشترك مع MariaDB بتاعة الجامعة.
- **لو مفيش مساحة:** الكلاستر هيأذي الإنتاج، وساعتها التوصية **VM أو سيرفر لوحده**. وده قرارك بعد الأرقام.

**التثبيت:**
- k3s بنسخة مثبّتة، و`--disable traefik,servicelb`.
- الـAPI على `127.0.0.1` والـtailnet بس.
- `system-reserved` و`kube-reserved` وResourceQuota لكل namespace، وحدود CPU وذاكرة.
- **التأكد من عدم التعارض:**
  - شبكات flannel (10.42 و10.43) مابتتقاطعش مع Docker (172.x) ولا Tailscale (100.x)؛
  - قواعد `DOCKER-USER` و`rag-firewall.service` بتفضل شغالة.

**اللي بيتنشر:**
- overlay `server-shadow`: namespace لوحده، وقاعدة MariaDB وQdrant لوحدهم (**مفيش لمس لبيانات الإنتاج**)، وطلاب وهميين بس، وFrappe وGPU وهميين.
- **أي تجربة بـModal الحقيقي أو بالطالب التجريبي** بأمرك.

**الإجراءات:**
- backup، وإبلاغ إبراهيم، وميعاد صيانة.
- **الرجوع:** `k3s-uninstall.sh`، وبعدين نتأكد إن الـCompose healthy، وe2e 39/39، وقواعد الفايرول زي ما هي.

## الجزء E: المراقبة الكاملة لكل خطوة صغيرة (مشتركة بين C وD وAWS)
1. **جرد:** كتالوج بكل stage كل رحلة بتطلّعها (من رحلات `api_flow`)، ومعاه اختبار: كل رحلة لازم تطلّع **كل** خطواتها المتوقعة بنفس الـids.
2. **Metrics:**
   - `RAG_METRICS_ENABLED=true` في الكلاستر.
   - **الموجود:** `rag_stage_events` و`rag_stage_duration_seconds`.
   - **الإضافات:**
     - RED لكل route؛
     - عمق الطابور وعمر أقدم job؛
     - عدّاد انتقالات الحالة؛
     - نداءات Frappe حسب الـmethod والحالة؛
     - زمن كل استعلام DB باسمه، وQdrant، وRedis؛
     - الـgateway لكل pool؛
     - exemplars فيها `trace_id`.
   - **الـlabels قليلة:** مفيش `request_id` ولا طالب في الـlabels.
3. **Traces:**
   - exporter OTLP، وبعدين OTel Collector، وبعدين Tempo.
   - **tail sampling:** الأخطاء والبطيء 100%، والطلاب الوهميين 10%.
   - span لكل `SafeStageTimer`، من الـAPI للـjob للـdispatcher للـgateway للـGPU.
4. **Logs:**
   - Grafana Alloy (DaemonSet)، وبعدين Loki، والـJSON بيتفك.
   - الـlabels: `service` و`event` و`stage` و`outcome`.
   - `request_id` و`job_id` و`trace_id` بيتحطوا structured metadata، مش labels.
   - مدة الاحتفاظ.
5. **الكلاستر نفسه:**
   - kube-prometheus-stack (node-exporter وkube-state-metrics وkubelet/cAdvisor)؛
   - KEDA وKarpenter وDCGM؛
   - الـexporters اللي موجودة لـMariaDB وRedis وQdrant.
6. **Dashboards كود (ConfigMaps):**
   - نظرة عامة وSLO؛
   - رحلة الموبايل ورحلة Raven: waterfall لكل خطوة؛
   - الطابور والـdispatcher؛
   - الـGPU والـllm-d؛
   - مخازن البيانات؛
   - سعة الكلاستر؛
   - **لوحة اختبار الحمل:** k6 بيعمل remote write لـPrometheus، فالحمل والسستم يبقوا على نفس الخط الزمني.
7. **Alerts وSLOs:**
   - burn-rate على نافذتين للتوفر وp95؛
   - عمر الطابور، والـjobs المتعلّقة، وتجاوز المهلة؛
   - موجة محاولات auth غلط؛
   - انتهاء الشهادات؛
   - عمر آخر backup.
8. **الخصوصية:** مفيش نص طالب في أي metric أو log أو trace (الـallowlist موجودة)، ومعاه اختبار.
9. **إثبات «كل خطوة»:** طلب k6 واحد بيطلّع trace فيه كل الـspans، وlogs بنفس الـ`trace_id`، وعدّادات اتزوّدت. وده بيبقى اختبار آلي.

## الجزء F: الـrelease على الأوركستريتور، وبعده main (طلب المالك 2026-11-29)
> **قرار المالك:**
> - الإنتاج ينتقل لـk3s على السيرفر **على مراحل**. الـCompose بيفضل واقف على السيرفر كرجوع فوري لمدة أسبوع.
> - Prometheus وGrafana يتشافوا عن طريق **لينك Tailscale خاص**.
> - **الـpush على `dev` وبعده `main`** بس لما كل حاجة تبقى مظبوطة 100%، بعد load test حقيقي على السيرفر وعلى الـGPU.
> - **الأسئلة كلها مختلفة** ومن **الـ3 مقررات** (Geometrical Optics، وHuman Anatomy and Physiology، وMicrobiology).
> - أي نقص يطلع: نحلّل سببه الجذري، ونعمله خطة، ونصلّحه، ونعيد الاختبار وload test، وبعدين نكمّل.

> **تعديل المالك (نفس اليوم):** k3s على السيرفر وقواعد الفايرول بتاعته **اتلغوا دلوقتي، والكود بيفضل**. يعني F2 وF5 وجزء k3s في F6 متوقفين.
> - **الـrelease:** على الـCompose زي العادة، بالكود الجديد.
> - **المراقبة:** Prometheus وGrafana وLoki وTempo وAlloy وOTel Collector، كخدمات Compose جنب التطبيق، بحدود موارد، وGrafana على Tailscale بس (`tailscale serve`).
> - **الـload test الحقيقي** (F4) بيفضل، على الـCompose وعلى Modal الحقيقي.

**السيرفر** (اتقاس 2026-11-29، قراية بس):
- 8 cores و31 GB (21 فاضيين) و220 GB قرص حر، والـload حوالي 1.
- الـrelease الحالي `40e4d37`.
- مفيش k3s، ومفيش runner مسجّل.
- **الماك تنزيله بطيء** (0.4 MB/s)، فالـimages بتتبني **على السيرفر نفسه** من git bundle، مش بتتنقل من الماك.

**F1. البوابات المحلية:**
- الحزمة 0 فشل، والـratchet مايعلاش.
- k6 `contract-all` على المنصة المحلية بالـfakes الجديدة.
- Terraform validate.
- مراجعة المراحل.
- بعدها دمج `integration/orch-20261129` في `mvp-0.0.2`، وpush على `dev` (fast-forward).

**F2. k3s على السيرفر، جنب الـCompose:**
- **قبل التثبيت (preflight):** شبكات 10.42 و10.43 مقابل Docker وTailscale، وقواعد DOCKER-USER وrag-firewall، والموارد.
- **التثبيت:** k3s v1.33.6+k3s1، و`--disable traefik,servicelb`، والـAPI على 127.0.0.1.
- **حجز موارد:** system-reserved وkube-reserved، وحدود لكل namespace، علشان MariaDB بتاعة الجامعة.
- **قبلها:** backup كامل، وإبلاغ إبراهيم.

**F3. الـshadow (من غير طلاب):**
- **البيانات:** dump من MariaDB بتاعتنا (`mariadb-rag`)، وsnapshot من Qdrant، يتنقلوا لـStatefulSets جوه الكلاستر.
- **التشغيل:**
  - الـGPU الحقيقي (Modal) عن طريق نفس الـgateway؛
  - Frappe وهمي للهوية بتاعة الطلاب الوهميين؛
  - **raven-inbox متوقف (replicas=0)**، علشان البوت مايردّش مرتين على نفس الرسالة.
- **المراقبة:** Prometheus وGrafana وLoki وTempo، والـOTel مفتوح.
- **الوصول لـGrafana:** على IP الـTailscale بتاع السيرفر بس، وبـlogin.

**F4. load test حقيقي:**
- **الأسئلة:** 3 آلاف سؤال أو أكتر، **كلهم مختلفين**، متولّدين من مقاطع ملفات الـ3 مقررات (`content-import`): نوع وصياغة ولغة مختلفين لكل مقطع، ومن غير تكرار نص.
- **التشغيل:**
  - بالليل بتوقيت الخرطوم؛
  - على الكلاستر وعلى Modal الحقيقي (مدفوع، بأمر المالك)؛
  - k6 بـ`capacity-steps` و`breakpoint` و`burst`؛
  - الـsampler والـanalyzer شغالين معاه.
- **وقف تلقائي:** لو أي سؤال طالب حقيقي ظهر، أو لو الـload على السيرفر عدّى الحد.
- **التقرير:** نقطة الانكسار وأول مكوّن وقع.
- **أي عيب يطلع:** يرجع لـF1.

**F5. نقل الطلاب (cutover):**
1. backup.
2. وقف اللي بيكتبوا في الـCompose.
3. مزامنة أخيرة للبيانات.
4. الـAPI في الكلاستر بيمسك `100.84.70.7:8443`، بنفس قاعدة الفايرول (`100.114.37.110` بس).
5. raven-inbox يشتغل في الكلاستر.
6. e2e 39/39 بالطالب التجريبي.

**الرجوع:** نوقف الـworkloads في الكلاستر ونشغّل الـCompose، في دقايق.

**F6. الـpipeline:**
- `deploy.yml` يتحدّث ينشر على k3s (`kubectl apply` بالـoverlay بتاع السيرفر، ومعاه الـmigration Job كبوابة).
- **قبل `main`:** تذكير المالك بقرار PR #118.
- **بعدها:** push على `main` (fast-forward).

## الترتيب
1. موافقتك على الخطة والقرارات اللي تحت.
2. **E1 وA4** (الجرد، والـfakes في الريبو): الأساس المشترك. محلي ومجاني.
3. **A** كاملًا على المنصة الحالية، والتقرير الأول لنقطة الانكسار. يعني سقف التطبيق على الماك، مرة بـ`zero` ومرة بـ`modelled`.
4. **C ومعاه E:** الكلاستر المحلي، والمراقبة كاملة، وk6 على الكلاستر. والتقرير التاني.
5. **B بالتوازي** في الـworktree بتاعه: Terraform والـoverlay والتحقق، وcommits محلية على الفرع.
6. **D** بأمرك بعد قياس السيرفر.
7. **الأرقام الحقيقية:** على AWS أو السيرفر بـGPU حقيقي، وده مدفوع وبأمرك.

## قرارات محتاجاك (الافتراضي بين قوسين)
| # | القرار | الافتراضي |
|---|---|---|
| A-1 | k3d (تنزيل) ولا Kubernetes بتاع OrbStack (إنت بتشغّله) | **k3d** |
| A-2 | منطقة AWS وحساب AWS | مستني منك. فيه حساب؟ |
| A-3 | الاتصال بالجامعة على AWS | **Tailscale subnet router** |
| A-4 | auth-replay على AWS | **جوه الكلاستر** (MemoryDB محتاج تعديل كود) |
| A-5 | GPU spot على AWS | **مقفول** |
| A-6 | السيرفر: جنب الـCompose ولا VM لوحده | بعد قياس الموارد |
| A-7 | التنفيذ بوكلاء Codex لـB وA بالتوازي، وأنا المراجع (BDC) | **أيوه** |
| A-8 | commit محلي على `orchestration-on-aws`، وعلى `mvp-0.0.2` لـA وE | **محلي بس، ومفيش push** |
| A-9 | ذاكرة OrbStack تبقى 12 GB | **أيوه** (إنت اللي بتغيّرها) |

## تنزيلات محتاجة إذنك (كلها من مصادرها الرسمية، ونسخ مثبّتة)
- **أدوات Kubernetes:** `k3d` (GitHub الرسمي لـk3d-io).
- **صور الكلاستر:** صور k3s (`rancher/k3s`) جواها.
- **Helm charts وصورها:** kube-prometheus-stack، وLoki، وTempo، وAlloy، وOTel Collector، وKEDA، وExternal Secrets، وNFS provisioner.
- **أدوات الـIaC:** صورة `hashicorp/terraform` ومعاها provider `hashicorp/aws`، وtflint، وcheckov.
- **الحجم:** الأحجام بالظبط بتتقال قبل كل تنزيل. والتقدير الكلي حوالي 3–5 GB صور.

---

# الماستر بلان: خطط النهارده بس (2026-11-23)

> **قرار المالك (2026-11-23):** «انا عايز كل البلانات اللي بتاعه اليوم فقط لا غير».
> - **القسم ده فيه خطط 2026-11-23 بس،** وهو المرجع الوحيد للشغل اللي جاي.
> - البنود المتأجلة من أيام تانية (الـrelease بتاع 11-19، والمفتوح من الخطط القديمة) **اتنقلت برّه الماستر بلان** لقسم «برّه الماستر بلان» تحته. **ماتمسحتش، ومش داخلة في التنفيذ.**
> - أي خطة جديدة النهارده بتتضاف هنا كجزء جديد.

## فهرس الماستر بلان
| الجزء | الموضوع | الحالة |
|---|---|---|
| 1 | Celery لكل الـworkers، وانتظار الـGPU في Redis، ومهلة 10 دقايق، وقياس قبل وبعد | مكتوب |
| ب | الفشل ظاهر (`model_wait_expired`)، والـlog، وأداة `replay` | مكتوب |
| 2 | الـGPU: إقلاع أسرع، وsnapshot، وتعبئة الـcontainers، والصور | مكتوب، وفيه بنود مدفوعة |
| 3 | طلبات أقل، وCPU أقل، وتزامن أعلى، والحالات E14–E28 | **✅ موافَق عليه (2026-11-23)، وبدأ 2026-11-24:** تثبيت الاتصال في 5 مقاطع (checkouts 49.1 ← 43.0)، محلي من غير commit |
| 4 | Redis التوقيع: 5 ث، ومحاولتين زيادة، و`not-dispatched`، و`everysec` | **✅ موافَق عليه، واتقاس (0 فشل في تجميد 7 و12 ث)، و✅ commit `748b560` (2026-11-24)** |
| 5 | التحقق النهائي والتسليم للماستر بلان كله | مكتوب |
| **6** | **الـGPU الواحد بأقصى حمل: كل الطرق، وكل ظروف الحمل الشديد** (طلب المالك 2026-11-24، وليه الأولوية دلوقتي) | **مكتوب، مستني موافقتك** |

**القاعدة:** كل جزء بيتعلّم موافَق عليه لوحده بكلامك، والتنفيذ بيبدأ بأمرك بالترتيب اللي في «الترتيب».

# الجزء 6: الـGPU الواحد يشيل أكبر عدد ممكن (2026-11-24)

## Context
- **طلب المالك:** «خليك دلوقتي مركز علي مانجمنت ال gpu … الـgpu الواحد يشيل اكبر عدد ممكن»، وبعدها «اعمل البلان لعمل ماكس اوبتميز لكل الطرق و كل الظروف المحتمله للحمل الشديد علي الgpu». التحسينات التانية (DB وCPU التطبيق) **مش أولوية دلوقتي**.
- **فيه 4 حقايق بتحدد شكل الخطة:**
  1. **كل أرقام الـcontainer الواحد قديمة.** اتقاست قبل `d4b713f` (موديل Next، وإجابات لحد 8000 token). وقياس 11-11 بالليل (12.35/ث عند 96، و16.3/ث عند 192) **مالوش ملفات خام** ومالوش p95. يعني «السعة» نفسها مش معرّفة كويس، و`target_inputs=86` اتحسب من نقطة مش واضحة.
  2. **الحمل كان prefill تقيل:** حوالي 2,200 token prompt قدام حوالي 90 token إجابة، والـGPU p90 = 100%، والـKV ≤ 12%. يعني **الحد هو الحساب، مش الذاكرة**. فالمكسب الأكبر من **تقليل شغل الـGPU لكل سؤال** (tokens أقل، وprefix cache أعلى، ونداءات أقل)، مش من flags الجدولة.
  3. **مفيش app تجريبي.** `APP_NAME = "rag-query-path-inference"` ثابت في `deployment.py:23`، و`prepare2` بيرفع app واحد. يعني أي تجربة على Modal النهارده **بتستبدل الـapp اللي الطلاب بيستعملوه**.
  4. **`ModelLane` مالوش أولوية** (`providers.py:347`). فدفعة فهرسة كبيرة (restage أو LMS sync) بتقف قدام embedding أسئلة الطلاب على نفس الـGPU.
- **الهدف:** السعة تتعرّف كـ«أعلى سؤال/ثانية على container L40S واحد عند **p95 ≤ 10 ث** للسؤال الكامل، وصفر أخطاء»، ونرفعها لأقصى حد من غير ما الجودة تنزل، ونعرف السلوك في كل سيناريو حمل شديد.

## 6.0 أول خطوة في التنفيذ
- CLAUDE.md يتسجّل فيه قرار المالك (أولوية الـGPU) والتعريف الجديد للسعة، قبل أي كود.

## 6.1 قياس من جديد على الإصدار الحالي (Step 0، مدفوع، بأمرك)
- **من غير ده مفيش ترتيب صحيح للبنود.**
- **الأداة:** `design/review/load/LOAD-TEST-RUNNER.py` بـ**3 processes تحميل** (`dc exec --index N`)، و≥ 1000 prompt متنوع من `cases_v2` ومن أسئلة الإنتاج (علشان الـprefix cache مايجمّلش الأرقام)، بأطوال p50/p90/max حقيقية، ومعاها حوالي 10% صور.
- **التدرّج:** 16، 32، 64، 96، 128، 192، 256 متزامن، و3 دقايق لكل خطوة. نوقف عند أخطاء ≥ 2% أو p95 > 30 ث.
- **لكل خطوة، والملفات الخام تتحفظ في `design/review/load/raw/`:**
  - سؤال/ث، وp50/p95/p99 للسؤال ولكل نداء (تحليل، ومرفق، وembedding، وrerank، وتوليد)؛
  - من SGLang: `#running` و`#queue-req` والـKV و**`#cached-token`** (نسبة الـprefix hit) وprefill وdecode token/ث؛
  - من الـlanes: الـbatch والانتظار والانشغال؛
  - CPU الـcontainer وGPU util (مصدرهم يتسجّل بوضوح).
- **إضافة صغيرة قبل القياس (من غير تغيير سلوك):** `gpu_request` يسجّل `prompt_tokens` و`completion_tokens` و`cached_tokens` لكل نداء `chat`، و`capacity_report.py` يجمعهم. ده بيدّينا **GPU-seconds لكل route** (`http_server.py` 394–410).
- **الناتج:** `design/review/load/GPU-BASELINE-NEXT-<date>.ar.md`: منحنى السعة، ونقطة الركبة عند p95 ≤ 10 ث، وتوزيع وقت الـGPU على الـroutes. **ده اللي بيرتّب 6.3.**

## 6.2 app تجريبي منفصل (كود، شرط لأي تجربة)
- `APP_NAME` ييجي من الـprofile (`app_name`، والافتراضي الاسم الحالي)، ومعاه `prepare2 --profile <exp>` يرفع app اسمه `rag-query-path-inference-exp`، بـ`max_containers=1` و`min_containers=0`.
- الـgateway مابيتغيّرش. التجارب بتكلّم الـapp التجريبي مباشرة من container مؤقت على السيرفر بنفس التوقيع (زي اختبار 11-11).
- **الإنتاج مايتلمسش** طول التجارب. والـvolumes مشتركة (قراية بس).
- **الاختبارات:** `test_config.py` و`test_prepare2*`: الاسم من الـprofile، ورفض أي اسم غير الاتنين دول.

## 6.3 الطرق، بالترتيب حسب «GPU-seconds اتوفرت لكل سؤال»
> **كل بند ليه بوابة واحدة من 3:**
> - **(N) مابيغيّرش الأرقام:** قياس سعة بس.
> - **(R) بيلمس البحث:** `oracle_compare.py` = 100% نفس المقاطع.
> - **(G) بيلمس التوليد:** `answer_replay` + الحكم الأعمى على dev وheld-out (greedy مش batch-invariant). وأي تغيير في ترتيب الـprompt محتاج Harness² كمان.
>
> **والترتيب النهائي بيتحدد من 6.1**، والجدول ده ترتيب مبدئي.

| # | الطريقة | ليه | البوابة | فين |
|---|---|---|---|---|
| A1 | **الـprefix cache:** في إجابة المادة الثابت **5–10% بس** من الـprompt، لأن ملخص الذاكرة وحقائق الطالب (لحد 3000 بايت) متحطين **في آخر الـsystem** (`retrieval_context.py:2010-2024`)، فبيكسروا الـprefix بعد ~600 token. **التعديل:** الملخص ينزل لأول رسالة المستخدم، فيفضل الـsystem كله ثابت (نسختين بس: عربي وإنجليزي). تحليل الرسالة ثابته ~1000 token (كويس، نتأكد إن hit عالي). الصورة مالهاش prefix (مقبول) | الـprefill هو أغلب الشغل. كل token متخزّن في RadixAttention مابيتحسبش تاني. بنقيس `#cached-token` قبل وبعد | **G** + Harness² (مكان الذاكرة اتقاس قبل كده إنه بيأثر على MedMO) | `retrieval_context.py` (`build_source_grounded_prompt`)، `scr/shared/prompts/*` |
| A2 | **tokens أقل في الـprompt:** نقيس توزيع طول المقاطع والتاريخ لكل سؤال، ونشيل المكرر (الجيران المتداخلة، وheaders متكررة) | كل token أقل = prefill أقل | **G** (ولو بيلمس اختيار المقاطع **R**) | `retrieval_context.py`، `neighbors.py` |
| A3 | **`max_tokens` صريح للنداءات المنظمة** (التحليل 384، والمرفق 1، والملخص بإعداده). ونتأكد إن مفيش نداء بيوصل للافتراضي 8000 غير الإجابة | نداء من غير سقف ممكن يمسك خانة decode طويلة | **N** | `raven_chat_service.py`، `http_server.py` (الافتراضي) |
| A4 | **نداءات أقل لكل سؤال:** النهارده سؤال المادة = تحليل + مرفق + **لحد 4 embedding و4 rerank ورا بعض** (التقسيم مفعّل، و`BATCHED_RETRIEVAL=false`) + إجابة + إعادة أحيانًا. نعدّها فعليًا من 6.1 لكل route، ونقرر بالأرقام (التجميع نفسه مقفول بقرارك، فبنعرض المكسب المقاس عليك) | كل نداء = prefill وheader وطابور lane | حسب النداء | `retrieval_context.py:1800-1829`، `raven_job_service.py:1892-1902` |
| A5 | **حسم `RAVEN_LIBRARY_RERANK_KEEP` الفعلي على الإنتاج** (الكود 8، و`.env.chat.example` 3، والـRUNBOOK بيقول 5) بقراية أسماء وقيم مش سرية من env الـcontainer | كل مصدر = ~700 token prefill (مع الجارين) | **N** (قراية) | `.env.production` (الاسم بس)، `RUNBOOK.md:1153` |
| B1 | **حجز CPU صريح** (`cpu=` و`memory=` في `server_options`) | CPU p99 = 2.95 core والـGPU p90 = 100%: الـtokenization والـlanes والـHTTP ممكن يكونوا بيجوّعوا الـGPU | **N** | `deployment.py:117`، `profiles.py` |
| B2 | **أولوية في `ModelLane`:** طلبات الأسئلة قبل دفعات الفهرسة، وحد لحجم دفعة الفهرسة في الـbatch الواحد | الفهرسة ماتأخّرش أسئلة الطلاب | **N** (نفس الـbatches، الترتيب بس) | `providers.py:347` |
| B3 | **نافذة الـlane** (`RAG_QUERY_MODEL_LANE_WINDOW_MS` 0 ← 2–5) | batches أكبر للـembedding والـrerank تحت الضغط | **R** (padding ثابت، 100%) | `providers.py` |
| B4 | **حدود الاتصال جوه الـcontainer:** httpx للـSGLang = `max_inputs`، والطابور الداخلي على قد `max_inputs` | سقف مخفي فوق 100 | **N** | `http_server.py:322` |
| C1 | **إعدادات SGLang بالـprofile** (كلها عند الإقلاع، فكل مجموعة = إقلاع بارد واحد، فبنجمّعها في 2–3 profiles تجريبية): `max_running_requests` (128 ← 192/256)، و`chunked_prefill_size` (4096 ← 8192)، و`max_prefill_tokens`، و`schedule_policy` (`lpm` قدام `fcfs`)، و`cuda_graph_bs` لحد `max_running_requests` | الـKV فاضي 88%، فممكن نشغّل أكتر مع بعض لو الحساب يسمح | **G** | `runtime.py:184-222`، `profiles.py` |
| C2 | **`mem_fraction_static`** (0.75): بس لو 6.1 أثبت إن الـKV بقى حد بعد C1 | — | **N** + فحص OOM | `profiles.py` |
| C3 | **FP8 KV** (`fp8_e5m2`): بس لسيناريوهات الإجابة الطويلة والصور (6.4: S4 وS5)، مش للحالة العادية | الـKV مش حد في الحمل العادي | **G** | `profiles.py` |
| C4 | **تجارب «ممكن تطلع بالسالب»** (بنقيسها، ومش بنفترض مكسب): speculative decoding بـn-gram (بيقايض حساب بسرعة؛ تحت GPU مشبّع غالبًا بيخسر)، و`attention_backend`، و`torch.compile` (بيطوّل الإقلاع البارد 137–161 ث) | — | **G** + الإقلاع البارد | `runtime.py` |
| D1 | **Modal مابيفتحش container تاني (د1 من الجزء 2):** نعيد ضبط `target_inputs` = 0.9 × الركبة الجديدة من 6.1، ونتأكد بقياس بـ3 processes إن التاني بيتفتح | الـcontainer الواحد لما يتملى، الزيادة لازم تروح لتاني | **N** | `profiles.py`، `deployment.py` |

**ممنوع (اتقرر قبل كده، ومش هيرجع):** `--enable-mixed-chunk`، وCUDA graphs بسقف 64، وتحميل BGE على الـGPU بالتوازي مع SGLang، و`rerank_batch_size` 128 على المسار القديم.
**مقفول بقرار سابق (مش جزء من الخطة دي غير بقرارك):** embedding وQdrant وrerank مجمّعين (مستني قرارك)، وسؤال المرفق بالتوازي، وتأجيل الملخص.
**قرارك وبيفضل زي ما هو:** سقف الإجابة 8000 token.

## 6.4 كل ظروف الحمل الشديد: إيه اللي بيحصل، وإيه الحل
| # | السيناريو | الخطر | الحل في الخطة | بيتقاس بإيه |
|---|---|---|---|---|
| S1 | **حمل مستمر عالي** (30 سؤال/ث) | container واحد بيتشبّع | 6.3 كله، وD1 للتاني | 6.1 بعد كل دفعة |
| S2 | **دفعة 3500 والـGPU دافي** | طابور طويل | السعة من 6.3، والطابور المنظّم الموجود (8 دقايق) | `tools/load/burst.py` على الـapp التجريبي |
| S3 | **دفعة 3500 والـGPU بارد** | الإقلاع 137–161 ث + انتظار Modal | ج3 (snapshot) وج4 (imports) من الجزء 2، والتوسع حسب الطابور الموجود | دفعة باردة بالليل |
| S4 | **إجابات طويلة** (8000 token) | خانة decode محجوزة دقايق؛ E21 مااتقاسش | قياس E21 (زمن 8000 token على L40S)، وضبط مهلة النداء والـlease بالأرقام، وC3 لو الـKV اتملى | probe بإجابات طويلة |
| S5 | **صور كتير** (4 صور في السؤال) | prefill كبير، وذاكرة | `max_running_requests` المناسب للصور، وC3 لو لزم | 6.1 بنسبة صور 30% |
| S6 | **فهرسة أو restage أو LMS sync وقت الأسئلة** | الفهرسة بتاخد الـlanes | B2 (الأولوية) | فهرسة 34 ملف + حمل أسئلة مع بعض |
| S7 | **عاصفة إعادة توليد** (degenerate أو template echo) | النداءات بتتضاعف | عدّاد نسبة الإعادة في 6.1، وسقف إعادة واحدة (موجود)، ولو النسبة عالية نعالج السبب | `answer_regenerated_*` في السجلات |
| S8 | **توليد مالوش نهاية** | خانة محجوزة لحد 8000 | `truncate_loop` موجود + `RAVEN_ANSWER_LOOP_*`، ونتأكد إن الـguard بيوقف التوليد مش بس بيقص بعده | probe بسؤال بيعمل loop |
| S9 | **التقسيم (decomposition) بيضاعف الـrerank** | rerank × عدد الأجزاء | B3، وقياس rerank لكل سؤال مركّب | 6.1 بأسئلة مركّبة |
| S10 | **كل الطابور ينزل على container لسه صاحي** | thundering herd: أول دقيقة كلها prefill | admission موجود (`max_inputs`)، وD1، وقياس أول 60 ث بعد ready | دفعة باردة |
| S11 | **Modal مايفتحش التاني** | الحمل كله على واحد | D1 | 3 processes فوق الركبة |
| S12 | **ندرة L40S** (اتشاف 14 دقيقة) | السؤال بيعدّي المهلة | **مش هيتحل من غير D-2 (قايمة GPUs) أو D-3 (container صاحي)، واتنين اتقالهم لأ النهارده.** الموجود: المهلة 10 دقايق (الجزء 1) والفشل الظاهر وإعادة السؤال (D-1) | سجلات Modal |
| S13 | **OOM تحت أسوأ batch** | الـcontainer يقع | فحص الذاكرة في أسوأ batch (rerank 8192 × 32 + الصور) قبل أي رفع لـ`mem_fraction` | probe |

## 6.5 الترتيب
1. 6.0 (CLAUDE.md)، و6.2 (app تجريبي) والإضافة في `gpu_request`. **محلي ومجاني.**
2. 6.1 خط أساس على الـapp التجريبي. **مدفوع.**
3. البنود **N** (A3، B1، B2، B4) في profile واحد، وقياس.
4. البنود **R** (B3)، وoracle.
5. البنود **G** (A1، A2، C1، وبعدين C3 وC4)، كل مجموعة في profile، وanswer_replay والحكم.
6. D1، والسيناريوهات S2–S13 اللي مااتقاستش في اللي فات.
7. **تقرير** `design/review/load/GPU-MAX-<date>.ar.md`: قبل وبعد لكل بند، واللي اتقفل وليه، والقيم المقترحة للإنتاج.
8. **رفع الـprofile الكسبان على الإنتاج: بأمرك بس.**

## 6.6 التكلفة والإذن
- **كل خطوة مدفوعة بأمرك**، وبعدها `check_modal_runtime_cost.py` بـ`MODAL_PROFILE=ali-abdelhamid-ali`.
- **التقدير:** L40S حوالي $1.95/ساعة. 6.1 حوالي ساعة، وكل profile تجريبي حوالي 40 دقيقة (إقلاع وقياس)، وحوالي 5–6 profiles، وanswer_replay والحكم. **الإجمالي حوالي 6–9 ساعات GPU، يعني حوالي $12–18.** الحكم الأعمى بوكلاء Claude من غير API.

## 6.7 الملفات الأساسية
- **الـGPU:** `scr/gpu_modal/query_path_inference/{deployment.py (APP_NAME، server_options), profiles.py, config.py, runtime.py (أمر SGLang), providers.py (ModelLane), http_server.py (gpu_request، httpx، الافتراضي 8000)}`، و`scr/gpu_modal/prepare2.py`.
- **الـprompts والنداءات:** `scr/shared/prompts/*`، و`scr/stores/library/retrieval_context.py`، و`scr/integrations/raven_chat_service.py`، و`raven_job_service.py`.
- **الأدوات الموجودة (هنستعملها):** `tools/dev/capacity_report.py`، و`design/review/load/LOAD-TEST-RUNNER.py`، و`tools/load/burst.py`، و`tools/dev/answer_replay.py`، و`tools/dev/harness_eval/oracle_compare.py`.

## 6.8 التحقق
- **محليًا لكل تعديل كود:** اختبارات جنب الكود، والحزمة على MariaDB بـ0 فشل، و`make lint-ratchet`، والـinventory.
- **على الـapp التجريبي:** منحنى السعة قبل وبعد بنفس الأداة ونفس الـprompts، وكل بند بيعدّي بوابته (N أو R أو G).
- **النجاح:** السعة عند p95 ≤ 10 ث أعلى من خط الأساس، ومفيش بند جودة نزل (الحكم على held-out)، وكل سيناريو من S1–S13 ليه نتيجة مكتوبة أو سبب مكتوب إنه مستني قرار.

## كل اللي اتكلمنا فيه النهارده، وفين في الخطة
| الموضوع | النتيجة أو الإجابة | فين |
|---|---|---|
| `dev` و`main` بعد PR #120 | نفس الـtree (`69d75d4`)، و`main` زيادة عنه 3 commits بس: #118، والـrevert بتاعه، والـmerge | اتسجّل في CLAUDE.md |
| الـGPU لو اتأخر عن 8 دقايق | المهلة 10 دقايق، والانتظار في Redis، والـDB مرة واحدة، والفشل ظاهر ومعاه إعادة | الجزء 1 (1.4، 1.5)، والجزء ب |
| الانتظار في الكاش ولا الـDB | هجين: الـDB هو المرجع، والانتظار والإشارات في Redis | الجزء 1 |
| شكل الـworkers | DB polling النهارده، وCelery بعد كده | الجزء 1 (1.2، ر5، ر6) |
| Celery | كله يتنقل، بقياس قبل وبعد، وكل الـedges بتتصلح | الجزء 1، المراحل 0–3 |
| تجهيز الـcontainer على Modal | snapshot، وimports، وتعبئة | الجزء 2 |
| «9000 request» = 2–30 سؤال في الثانية | الطلبات الداخلية لكل سؤال بتتعدّ وتقل | الجزء 3، ور13 |
| إحنا متصلين بكام DB، والشات بيتخزن فين | MariaDB بتاعتنا (`mariadb-rag`) فيها الـjobs والموبايل والذاكرة والمكتبة. وRaven والـLMS بنقراهم REST بس | مرجع، من غير تعديل |
| رد البوت بيتكتب فين | في Raven عن طريق REST (Frappe بيكتبه)، ونسخة منه في الـDB بتاعتنا. والموبايل في الـDB بتاعتنا بس | مرجع |
| Raven يقرا ردود البوت من الـDB بتاعتنا | مايتعملش من غير تعديل Raven أو الـbench، وده ممنوع بقرار 10-29 | **مش في التنفيذ** |
| ليه 35 و325 request في السؤال | 325 أمر SQL، منهم 115 ROLLBACK من checkout لكل خطوة، وحوالي 16 Frappe | الجزء 3 (أ، ب) ور2 |
| أقل CPU، وتجميع الطلبات من غير تأخير | الجزء 3 (ز، ج2)، و3.2 | الجزء 3 |
| Redis التوقيع: 5 ث، ومحاولتين، و`everysec` | | الجزء 4 ور4 |

## قياس «قبل» (اتعمل 2026-11-23، `design/review/load/BASELINE-BEFORE-20261123.ar.md`)
**المقاس محليًا** على صورة الإنتاج `d4b713f`. وأي رقم هنا **بيحل محل أي تقدير قديم في الخطة**:

| المقياس | المقاس | الهدف |
|---|---|---|
| SQL والسستم فاضي | **155 أمر/ث + 47 ping/ث** (الـ3 dispatchers بيعملوا polling) | ≤ 1/ث |
| SQL لكل سؤال على مادة | **207 + 48 ping** (79 منهم ROLLBACK) | ≤ 60 |
| سؤال مستني GPU بارد 4 دقايق | **847 + 245 ping، و27 UPDATE، و100 Redis** | ≤ 220، و≤ 10 UPDATE |
| polling الموبايل وهو مستني | **46 طلب للسؤال** | حوالي 1 (`job_done`) |
| Frappe لكل سؤال Raven | **17 للـjob + 4 poll** (9 قرايات مكررة) | ≤ 7 |
| Redis التطبيق لكل سؤال | 16 (عادي)، و100 (بارد) | ≤ 10 |
| Redis التوقيع لكل سؤال | 5 `SET` | 5 (ثابت) |
| Qdrant لكل سؤال | 2 query + 7.6 scroll (محليًا من غير تجميع) | ≤ 3 |
| CPU كودنا لكل سؤال | 155 ms (عند 10/ث)، و300 ms (عند 2/ث، بسبب الـpolling) | ≤ 60 ms |
| الزمن عند 30/ث | p50 33 ث، وp95 55 ث (سقف 96 خانة) | p95 < 10 ث (مع GPU كفاية) |

## المراجعة التقنية العميقة (2026-11-23، طلب المالك «deep technical thinking in all details»)
> كل نقطة هنا اتراجعت قدام الكود نفسه. ولما تختلف مع حاجة مكتوبة تحت في الأجزاء، **النقطة هنا هي اللي بتتطبّق**، واتعدّل مكانها كمان.

**ر1. ترتيب أذكى (بيحل محل اللي كان مكتوب «الجزء 3 مع الجزء 1»):** القياس، ثم الجزء 4، ثم الجزء 3 على الـdispatcher الحالي، ثم قياس، ثم Celery، ثم قياس.
- **السبب:** لو عملنا Celery و3 مع بعض، مش هنعرف المكسب جه من أنهي تغيير.
- **وكمان:** 3 لوحده بيدّينا مكسب الـDB والـFrappe في release أصغر وأقل خطر.
- **والـunit of work** بيتنقل زي ما هو لمهام Celery بعد كده، لأن المهمة بتنادي نفس الـhandler.

**ر2. MariaDB: مش هنشيل `pool_pre_ping` ولا ROLLBACK الرجوع كأول خطوة** (بيعدّل 3.1 (أ)1 و(أ)4):
- **السبب:** الـping والـrollback بيتعملوا **مرة لكل checkout**. والـunit of work بينزّل الـcheckouts من حوالي 115 لحوالي 12، فهما بيقلّوا حوالي 90% لوحدهم ومن غير أي خطر.
- **ليه شيلهم فيه خطر:** فيه استعمال مباشر للاتصال (`jobs.py:2718` للـ`GET_LOCK`، و`native_checkpoint.py:64` بـAUTOCOMMIT). ولو شلنا الـping، أي اتصال مقطوع هيفشّل transaction كتابة.
- **شيلهم بيفضل تجربة اختيارية** بعد قياس، ومعاها اختبار للاتنين دول.
- **العدّ:** بعدّادات الـSQL الموجودة (الـmetrics بتشوف كل statement حتى في وضع `slow`). ومش محتاجين `performance_schema`، لأنه محتاج restart لـMariaDB.

**ر3. تصحيح غلطة:** poll الـinbox اللي بيتكيّف مع الحمل (3.1 (ب)8) **كان هيأخّر أول رسالة بعد الهدوء لحد 8 ث**، وده ضد شرطك «مايأخرش». **فاتشال.**
- **بدله:** الـpoll بيفضل كل 2 ث، وتكلفته هي اللي بتقل: قراية واحدة للقنوات اللي فيها نشاط جديد (`last_message_timestamp`)، وتخطي القنوات اللي مافيهاش جديد.

**ر4. الجزء 4: المحاولات كلها ممكن توصل 15.4 ث، وده أطول من مهلة العميل في 3 أماكن:**
- سؤال المرفق 10 ث، والملخص 12 ث، وتحليل الرسالة 20 ث.
- **يعني** العميل هيقطع الأول، ويشوف «مش عارف اتبعت ولا لأ» بدل الـ503 الواضح.
- **الحل:**
  - العميل بيبعت مهلته الباقية في header (`X-RAG-Client-Deadline-Ms`)؛
  - والـgateway مابيبدأش محاولة لو الباقي أقل من مهلة المحاولة + 0.5 ث، وبيرجّع `503 not-dispatched` على طول؛
  - ومن غير الـheader، الافتراضي 3 محاولات.
- **فحص عند الإقلاع:** مهلة المحاولة لازم تبقى أقل من أصغر مهلة عميل.
- **التوقيع قبل حجز مكان في الـpool:** اتأكد (`require_api_key` قبل `throttle` و`_acquire`، `app.py:1068-1112`)، فانتظار Redis مابيمسكش مكان GPU.

**ر5. Celery: السؤال اللي الـcontainer بتاعه اتقتل بيستنى `visibility_timeout` (1800 ث)، وده أطول من مهلة الـ10 دقايق:**
- **الحل:** **الـDB هو اللي بيقرر الاسترجاع، مش الـbroker.** الـjob ليه lease قصير في الـDB بيتجدد (heartbeat). ومهمة `beat` كل 30 ث بتعيد إرسال أي job الـlease بتاعه خلص، والـfence بيمنع التكرار.
- **Celery 5.5 soft shutdown (اتأكد من الـchangelog والتوثيق الرسمي 2026-11-23):**
  - `worker_soft_shutdown_timeout` (مقفول افتراضيًا) بيدّي المهام الشغالة مهلة تخلص فيها، وبعدها cold shutdown.
  - **وقبل ما الـworker يخرج،** بيصفّر الـvisibility timeout للرسايل اللي ماخلصتش، فبترجع الطابور فورًا.
  - **التشغيل:** `REMAP_SIGTERM=SIGQUIT` علشان `docker stop` يشغّله، والمهلة أقل شوية من `stop_grace_period`.
  - **و`worker_enable_soft_shutdown_on_idle=true`.**
  - **القتل المفاجئ وانقطاع الكهربا** بيفضلوا مستنيين الـvisibility، **فالـlease بتاع الـDB بيفضل لازم.**
- **ممنوع `countdown` و`eta`:** مع Redis broker بيتكرروا لو عدّوا الـvisibility. الانتظار كله بيبقى عن طريق المنسّق (1.4).

**ر6. Celery مع الكود الـasync** (تفاصيل التنفيذ):
- **بعد الـfork** (`worker_process_init`): الـevent loop، وعملاء httpx، و`engine.dispose()` للـDB. **مش وقت الـimport.**
- **الحساب:** الـthreads × الـprocesses × الـpool ≤ `max_connections`، بالأداة الموجودة `tools/ops/db_connection_budget.py`.
- `worker_prefetch_multiplier=1` مع `acks_late`.

**ر7. Single-flight:** جوه الـprocess بس، للـtokens والصلاحيات، ومعاه الذاكرة المؤقتة للـjob. **مفيش قفل موزّع** (تعقيد من غير مكسب)، لأن حالة الـauth مشتركة أصلًا في Redis (`ASSISTANT_MOBILE_AUTH_STATE=redis`).

**ر8. شرط آمن لتخطي الـtokenizer** (بيحل محل «80%» في (ز)3): كل token نصي ≥ 1 byte، فعدد tokens النص ≤ عدد البايتات UTF-8.
- **الشرط:** لو البايتات + tokens القالب الثابتة + tokens الصور (محسوبة بالظبط من الـgrid) + `max_new_tokens` ≤ نافذة الموديل، يبقى مستحيل الـprompt يعدّي. فبنتخطى الحساب الدقيق **بإثبات رياضي، مش بتقدير**.
- **غير كده:** الحساب الدقيق زي النهارده.

**ر9. `orjson` للـlogs والردود بس.** وممنوع في `canonical_json` وأي digest (digest العقد، والـtrace، والـturn)، لأن البايتات لازم تفضل ثابتة. ومعاه اختبار بيثبّت ده.

**ر10. `compress_level` للـPNG:** نتأكد الأول إن مفيش digest محسوب على بايتات الـPNG المجهّزة (الـdedupe أو digest السؤال). لو فيه، الـjobs اللي شغالة وقت الـrelease هتختلف. **الاختبار:** البكسلات مطابقة بالظبط.

**ر11. `assert_held`:** بيفضل **قبل كل أثر مايترجعش**: النشر على Raven، وإيصال التسليم، وcommit الإجابة. وبيتشال بس بين القرايات.

**ر12. إعادة السؤال (ب3، `replay`):** مايصحّيش turn موبايل كان `failed`. ده هيغيّر عقد الموبايل (حالة نهائية ترجع تتغير).
- **بدله:** turn جديد مربوط بالقديم (`replayed_from`)، وبيظهر في المحادثة كرد جديد.
- **في Raven:** رد جديد بعد إشعار الفشل.
- **ونبلّغ مطوّر الموبايل** قبل ما نعتمد عليه.

**ر13. الحساب بصراحة:**
- **عندنا:** الجزء 3 بيشيل الاختناق، والهدف 30 سؤال/ثانية من غير ما المضيف يتشبّع.
- **الـGPU:** 30 سؤال/ثانية مستمرين محتاجين **≥ 3 containers L40S دافيين** (المقاس 12.35 سؤال/ثانية للواحد). ومع إقلاع بارد، دفعة 30 سؤال/ثانية لمدة دقيقة = 1800 سؤال في الطابور.
- **يعني** الـ30 من أول السؤال للإجابة **مربوطة بالجزء 2** (التوسع، والـsnapshot)، مش بالجزء 3 لوحده.

**ر14. Redis للـbroker ولـ`auth-replay`:** الاتنين بـ`everysec`.
- **لو الـbroker وقع:** ممكن يضيع لحد ثانية من الإرسال، والـoutbox بيرجّعها في أقل من 30 ث.
- **حدود الذاكرة والـCPU** في compose، لأن المضيف مشترك.

# الجزء 1: Celery لكل الـworkers، وانتظار الـGPU، والفشل الظاهر، وإقلاع أسرع

## Context
- **طلب المالك:**
  - السؤال مايستناش أكتر من **10 دقايق**.
  - الانتظار نفسه مايتعملش على الـDB (بيستهلك موارد على الفاضي)، بل في **Redis**.
  - الفشل يكون **ظاهر** (في الـlog وفي الـDB)، علشان الصيانة تعرف إيه اللي محتاج يتعاد، ومانبقاش فاكرين إن الدنيا تمام.
  - تحسين تجهيز الـcontainer على Modal.
- **قرار المالك (السؤال اللي فات): التصميم الهجين.**
  - السؤال بيتسجّل في الـDB **مرة واحدة**.
  - الانتظار والإشارات في Redis.
  - الـDB هو المرجع، فمفيش سؤال بيضيع لو Redis وقع.
- **اللي اتقاس في الكود النهارده (وكيلين قراية):**
  - **الـdispatcher وهو فاضي** بيعمل **16–20 `SELECT … FOR UPDATE SKIP LOCKED` في الثانية**، لأن الـpoll كل 0.25 ث (`raven_job_service.py:4597`، و`compose.yml:242`).
  - **السؤال المستني الـGPU** بياخد حوالي **20 جولة** خلال 480 ث: يتعمله claim، وبعدين readiness probe، وبعدين `reschedule_pre_dispatch`. الحصيلة حوالي **120 أمر SQL، منهم حوالي 40 UPDATE على نفس الصف** (`answer_queue_wait.py:175`، و`jobs.py:2139`).
  - **أسئلة المادة أتقل:** كل جولة فيها قراءات الذاكرة والتاريخ، وlease في Redis، وFrappe، وبعدين بتفشل عند الـembedding.
  - **موجة 3500 سؤال:** حد نظري حوالي 875 أمر SQL في الثانية.
  - **الإعدادات اللي اتبنت للحماية مقفولة في الإنتاج:** `ColdStartClaimPause` (`RAVEN_JOB_COLD_START_PAUSE_MARGIN_SECONDS=0`، و`compose.yml:263`) وcache حالة «جاهز» (`RAVEN_MODEL_READINESS_READY_CACHE_SECONDS=0`).
  - **سؤال الموبايل وهو مستني** حوالي 260 قراءة PK بسبب الـlong-poll (`assistant_mobile/service.py:448`)، مع إن إشارة `job_done` موجودة في Redis.
  - **الفشل عند المهلة:** `failure_kind=model_cold_start`، وده هو نفس اسم «لسه مستني»، فالحالتين مش متفرقين. والسطر في الـlog `LOGGER.warning` بس. **ومفيش أي أداة تعيد سؤال `failed`** (`tools/chat_jobs` فيها `uncertain` بس).
  - **مهلة الـ480 ث محبوسة** لأن إجابة المادة ليها مهلة كاملة 600 ث من القبول (`answer_queue_wait.py:68`، و`jobs.py:1633`).
  - **الـGPU:**
    - الإقلاع جوه الـcontainer: حوالي 98–135 ث.
    - تفاصيل قياس قديم على L4: imports بتاعة SGLang حوالي 66 ث، وtokenizer حوالي 30 ث، وCUDA graphs حوالي 45 ث.
    - انتظار Modal علشان يدّي L40S: حوالي 3.5 دقيقة، ومرة وصل 14 دقيقة.
    - `modal` 1.6.1 بيدعم `enable_memory_snapshot`، و`experimental_options`، و`gpu=[...]`. لكن `modal_gpu` عندنا `Literal` نوع واحد (`config.py:101`)، و`enable_memory_snapshot` موجود بس **مش متوصّل** (`config.py:129`، و`deployment.py:117`).
    - الموبايل `status` مابيصحّيش الـGPU. صحيان «فتح المحادثة» موجود للويب بس (`raven_chat_app.py:391`).

## قرار المالك (2026-11-23): كل الـworkers على Celery
- **النص:** «يتعدل كله للـcelery، وتعمل الأول قياسات قبل وبعد لحد ما توصل لأحسن من اللي قبل كده، وكل الـedges اللي كانت معاقة تتصلح كاملة».
- **التصميم الهجين بيفضل** (قرار المالك اللي فات):
  - **الـDB هو السجل والمرجع:** `rag_chat_jobs` و`rag_library_jobs`، ومعاهم الـfence والـjob id الثابت.
  - **Celery هو اللي بيوزّع الشغل.** الـworker بيستلم المهمة من الـbroker، ومفيش polling على الـDB.
- **ممنوع ننقل حاجة للإنتاج** غير لما «بعد» يكسب «قبل» في **كل** مقياس من مقاييس المرحلة 0. ولو بند ماكسبش، بنحسّنه ونعيد القياس.

## المرحلة 0: قياس «قبل» (محلي، ومجاني، ومن غير أي تعديل في السلوك)
- **أداة جديدة** `tools/load/worker_bench.py`، مبنية على `test/scr/DB/crud/test_jobs_acceptance_capacity_3500.py` و`test/api_flow/test_90_capacity_bench.py`. بتشغّل على MariaDB محلي وRedis ومعاهم GPU وهمي (الزمن المقاس لكل خطوة، وإقلاع بارد 5 دقايق).
- **المقاييس (كل واحد ليه رقم «قبل»):**
  1. **أوامر SQL في الثانية والنظام فاضي** (من `performance_schema` / `SHOW GLOBAL STATUS`).
  2. **أوامر SQL لكل سؤال:** سؤال عادي، وسؤال مستني GPU بارد، وسؤال مادة مستني.
  3. **CPU لكل سؤال** لكل process (`docker stats` / `py-spy`).
  4. **القبول:** عدد الأسئلة في الثانية لـ3500 مع بعض.
  5. **التفريغ:** إجابات في الثانية على GPU وهمي بسعة 12 سؤال/ثانية لكل container.
  6. **الزمن:** p50 وp95 من القبول للتسليم، في حالتين: GPU دافي، وGPU بارد 5 دقايق.
  7. **دفعة باردة:** نسبة الأسئلة اللي اتجاوبت جوه المهلة من 3500.
  8. **فهرسة الملفات:** ملفات في الدقيقة، والملف الكبير بيأخّر اللي بعده قد إيه.
  9. **(إضافة المالك 2026-11-23) الطلبات الداخلية لكل سؤال حسب نوعها:** MariaDB (استعلامات ورحلات)، والـgateway/GPU، وQdrant، وRedis، وFrappe. بتتقاس عند **2 و10 و30 سؤال في الثانية مستمرين**.
     - **المرجع:** حوالي 200–240 طلب لكل سؤال، منهم حوالي 170 رحلة DB. يعني حوالي 9,000 طلب في الثانية عند حوالي 40 سؤال.
     - **الهدف:** 30 سؤال في الثانية مستمرين من غير أخطاء، والـload على المضيف أقل من عدد الأنوية، و**رحلات الـDB لكل سؤال ≤ 60**.
- **اختبارات الأعطال (chaos)**، وبنعدّ في كل واحد: أسئلة ضاعت، أسئلة اتجاوبت مرتين، أسئلة اتعلّقت:
  - قتل worker في نص الإجابة؛
  - restart لـRedis؛
  - restart لـMariaDB؛
  - deploy (SIGTERM).
- **الحد الأدنى للقبول:** «بعد» لازم يبقى أحسن أو مساوي في **كل** بند، و**صفر** ضايع، و**صفر** متكرر، و**صفر** متعلّق.

## المرحلة 1: البنية على Celery
**1.1 الـbroker:**
- **Redis مخصوص** `celery-broker`، فيه `appendonly yes` و`appendfsync everysec`، و`maxmemory` بحد، و`noeviction`.
- **منفصل** عن Redis الشات اللي من غير حفظ على الديسك.
- **`visibility_timeout`** = أطول مهمة (10 دقايق انتظار + 10 دقايق إجابة) + هامش، يعني 1800 ث. ومعاه `task_acks_late=true` و`task_reject_on_worker_lost=true`.
- **(D-4)** البديل: RabbitMQ.

**1.2 الـqueues والـworkers** (module جديد `scr/workers/`):

| الـqueue | المهام | الـpool | ليه |
|---|---|---|---|
| `answers` | `answer_job(job_id)` | `threads`، بعدد = سعة الـGPU المقاسة | الشغل I/O على الـGPU والـDB |
| `delivery` | `deliver_job`، و`failure_notice`، و`summary_job` | `threads` | — |
| `library` | `index`، و`reindex`، و`cleanup` | `prefork`، بعدد = الأنوية المسموحة | استخراج وOCR بياكلوا CPU |
| `maintenance` | `lms_sync`، والـreconcile، والتوسع، وتصدير الـtraces، ومنسّق الانتظار (1.4) | `solo` | — |

- **الكود الـasync يفضل زي ما هو:**
  - **event loop واحد دايم** في كل worker process (thread مخصوص)؛
  - المهمة بتبعت الـcoroutine بـ`asyncio.run_coroutine_threadsafe` وبتستنى نتيجتها؛
  - كده الـhttpx clients والـlimiters اللي اتقاسوا النهارده بيفضلوا مشتركين.
  - المهمة نفسها بتنادي نفس الـhandler (`RavenJobHandler._generate_answer`)، بعد claim **للـjob id ده بالذات** (`FOR UPDATE SKIP LOCKED WHERE id=…`، والـfence).
- **`beat`:** بيحل محل كل الحلقات الدورية: مزامنة الـLMS كل يوم، والـreconcile، والتوسع، والتنضيف.
- **الـraven-inbox** بيفضل poller لوحده، لأن قراية Raven مش طابور. بس بيبعت المهمة لـCelery بعد القبول.

**1.3 مفيش سؤال بيضيع** (outbox):
- **وقت القبول:** الصف بيتكتب، وبعد الـcommit المهمة بتتبعت.
- **مهمة `beat` كل 30 ث** بتدوّر على أي صف `pending` جاهز ومالوش مهمة شغالة (`dispatched_at` أقدم من حد)، وبتبعته تاني.
- **التكرار مابيضرّش:** الـclaim بالـfence بيخلّي المهمة التانية تخرج من غير ما تعمل حاجة.

**1.4 انتظار الـGPU من غير لف:**
- **السؤال اللي لاقى الموديل بارد بيتركن بـUPDATE واحد:** `pending`، و`failure_kind=model_cold_start`، **ومن غير ما نبعت مهمة جديدة**.
- **منسّق واحد** (مهمة `maintenance`، بقائد بـlease في Redis، `scr/workers/model_wait.py`):
  - probe واحد للجاهزية كل 5 ث؛
  - **لما الموديل يجهز:** UPDATE بالجملة، وبعدين بيبعت مهمة لكل سؤال متركن، بالترتيب؛
  - **عند المهلة:** UPDATE بالجملة بـ`model_wait_expired` (ب1)، ومعاه إشعار الفشل.

**1.5 المهلة 10 دقايق:**
- **`RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS`:** السقف 600.
- **المهلة الكاملة لإجابة المادة** بتتحسب من أول شغل فعلي (`RAVEN_LIBRARY_ANSWER_DEADLINE_SECONDS`، 600)، مش من القبول.

**1.6 الموبايل:**
- **الـlong-poll بيستنى إشارة `job_done`.**
- **قراية الـDB** في أول الطلب وآخره، ومعاها قراية احتياطية كل 5 ث.

**1.7 النقل خطوة بخطوة، والرجوع في ثانية:**
- **الإعدادات:** `RAVEN_JOB_BACKEND=db_poll|celery` و`RAVEN_LIBRARY_JOB_BACKEND=db_poll|celery`.
- **الطريقة القديمة بتفضل شغالة** لحد ما Celery يعدّي المرحلة 3. وبعدها بتتشال في تعديل لوحده.

## المرحلة 2: الحالات الحدّية المفتوحة (كلها بتتصلح)
| # | الحالة | الحل |
|---|---|---|
| E1 | السؤال بيفشل لو الـGPU اتأخر عن 8 دقايق | 1.4 و1.5 والجزء ب |
| E2 | الـdispatcher بيسأل الـDB 18 مرة في الثانية وهو فاضي | 1.2 (الـbroker) |
| E3 | سؤال المادة بيعمل الشغل التقيل في كل جولة انتظار | 1.4 (الفحص قبل الشغل التقيل) |
| E4 | مهلة إجابة المادة بتتحسب من القبول | 1.5 |
| E5 | الموبايل بيقرا الـDB حوالي 260 مرة لكل سؤال مستني | 1.6 |
| E6 | الـlibrary-worker process واحدة متسلسلة، والملف الكبير بيعطّل الباقي | `library` بـprefork وأكتر من worker |
| E7 | الـdeploy: الـdispatcher بيعطّل الـapi 9 دقايق (grace 660 ث) | warm shutdown في Celery، والمهام بترجع للطابور بـacks_late |
| E8 | الـleases في Redis من غير حفظ | الـbroker محفوظ على الديسك؛ والـlease بتاع القناة يفضل، وبيتعمله إثبات بالـfence |
| E9 | مفيش إعادة لسؤال `failed` | ب3 |
| E10 | `ColdStartClaimPause` وcache الجاهزية مقفولين في الإنتاج | بيتشالوا، والمنسّق (1.4) بياخد مكانهم |
| E11 | تكرار المهمة بعد الـvisibility timeout | الـfence والـjob id الثابت، ومعاهم اختبار chaos |
| E12 | التوسع والـreconcile حلقات جوه process | `beat` بقائد واحد |
| E13 | حوالي 170 رحلة DB لكل سؤال عادي، وده عنق الزجاجة عند 30 سؤال في الثانية على مضيف مشترك مع MariaDB بتاعة الجامعة | **D1 (unit of work):** session واحدة لكل مرحلة في المهمة، وقراءات بالجملة، ومن غير ping وrollback على كل checkout. والهدف ≤ 60 رحلة |

## المرحلة 3: قياس «بعد»، والتكرار لحد ما يكسب
- **نفس الأداة ونفس السيناريوهات** بتاعة المرحلة 0، و`RAVEN_JOB_BACKEND=celery`.
- **أي بند مكسبش:** بنحلّل السبب (`py-spy`، وسجلات Celery، والـSQL)، ونصلّحه، ونعيد. ونسجّل كل جولة في التقرير.
- **حد التوقف:** 4 جولات من غير تحسّن في بند معيّن. ساعتها بنكتب السبب بالأرقام، والقرار ليك.
- **التقرير:** `design/review/load/CELERY-MIGRATION-<date>.ar.md`، وفيه قبل وبعد لكل بند.

## الجزء ب: الفشل ظاهر، والإعادة ممكنة
**ب1. اسم واضح للفشل:**
- **`failure_kind=model_wait_expired`** (جديد) بدل `model_cold_start`، فتبقى الحالتين مختلفتين: «مستني» شيء و«انتهت مهلته» شيء تاني.
- **بيتضاف** للـallowlists (`jobs.py:70`، و`trace_redaction.py`، و`observability.py`)، وبياخد نفس `FAILURE_NOTICE_GENERAL`.

**ب2. Log واضح:**
- **`log_metric("queue_wait_expired", level=error)`** لكل سؤال، وفيه: `job_id`، والقناة (Raven أو موبايل)، والمدة اللي استناها، وحالة الموديل وقتها.
- **سطر تجميعي كل دقيقة** طول ما فيه أسئلة بتنتهي مهلتها (`queue_wait_expired_total`). ده مكان التنبيه.

**ب3. أداة صيانة وإعادة** (`tools/chat_jobs`):
- **`list-expired --since 24h`:** بيطلّع العدد، ومين الطلاب (hash)، والوقت، والقناة.
- **`replay --since … | --ids … --yes`:**
  - بيرجّع السؤال لـ`pending` بمهلة جديدة؛
  - **لو** الطالب ماسألش سؤال أحدث في نفس القناة، **و**السؤال ماتعدّلش (`source_revision`)، **و**الاختيار هو هو؛
  - والإجابة بتوصل كرد جديد بعد إشعار الفشل.
  - **ده كتابة على الإنتاج**، فبيتعمل بأمرك وبعد backup، زي `resolve-uncertain`.
- **(D-1)** **إعادة تلقائية** لما الـGPU يرجع خلال X دقيقة بعد الفشل: إعداد مقفول افتراضيًا، لحد ما تقرر.

# الجزء 2: الـGPU (الإقلاع، والجدولة، والسعة، والصور)
> **الهدف:**
> - صحيان الـGPU ياخد **أقل من دقيقتين** في اليوم العادي، ومايوصلش لمهلة الـ10 دقايق حتى لو Modal اتأخر؛
> - الـcontainers تتملى صح؛
> - قراية الصور ترجع تشتغل.
>
> **قاعدة:** كل تغيير بقياس قبل وبعد على Modal، وبإذنك لأنه مدفوع، وبعدها `check_modal_runtime_cost.py` على `ali-abdelhamid-ali`.

## الجزء ج: تجهيز الـcontainer أسرع
- **ج0. القياس الأول:**
  - نضيف marker `container_started`: الوقت من بداية الـcontainer لحد `@modal.enter`، ونسجّل انتظار الجدولة من سجلات Modal.
  - نعمل 3 إقلاعات باردة. **مدفوع وصغير.**
  - **الهدف:** جدول لكل مرحلة: الجدولة، وسحب الـimage، والـimports، والـtokenizer، والأوزان، والـgraphs.
- **ج1. إعدادات اتبنت قبل كده:**
  - `RAVEN_JOB_COLD_START_PAUSE_MARGIN_SECONDS=30`، و`RAVEN_MODEL_READINESS_READY_CACHE_SECONDS=5`.
  - **اللي محتاج يتعمل:** نراجع `.env.production` (أسماء المتغيرات بس) ونفعّلهم، **أو** نستغنى عنهم بالمنسّق (أ2). **الاختيار يتحسم بعد ما أ2 يتبني.**
- **ج2. صحيان بدري:**
  - **في الموبايل:** `GET /v1/assistant/status` و`courses` بيصحّوا الـGPU بنفس `ModelGatewayWarmer` (`model_gateway_readiness.py:307`)، بنفس الـcooldown، وكمان singleflight.
  - **أول سؤال يتقبل** بيبعت صحيان فورًا، من غير ما يستنى الـclaim.
- **ج3. GPU memory snapshot:**
  - **التوصيل:** `enable_memory_snapshot` و`experimental_options={"enable_gpu_snapshot": "true"}` في `server_options` (`deployment.py:117`)، عن طريق profile تجريبي `burst-3500-snap`.
  - **المطلوب يتأكد الأول:**
    - إن `app.server` (subprocess) بيتعمله snapshot صح؛
    - **ولو لأ،** الإقلاع بيتنقل لـ`@modal.enter(snap=True)` بنفس نمط مثال Modal لـSGLang.
  - **الاعتماد بس لو:**
    - الإقلاع جوه الـcontainer ≤ 40 ث؛
    - و`answer_replay` طلّع نفس الإجابات؛
    - ومفيش أعطال في 3 إقلاعات.
- **ج4. imports بتاعة SGLang** (حوالي 66 ث):
  - **compileall** للـsite-packages وقت بناء الـimage؛
  - **وقياس** `--skip-server-warmup`؛
  - **وكل واحد** بيتعمل بقياس قبل وبعد.
- **ج5. (D-2) قايمة GPUs** (مثلًا L40S ثم A100-40GB): `modal_gpu` بيبقى tuple، وبيتجرّب على كل نوع. **قرار تكلفة.**
- **ج6. (D-3) container صاحي بجدول** (امتحانات ومحاضرات): `update_autoscaler(min_containers=1)` بمواعيد. **قرار تكلفة.**

## الجزء د: السعة والتعبئة (بنود مفتوحة من تقرير الكفاءة 11-11)
- **د1. Modal مابيفتحش container تاني:**
  - **المقاس:** 3 processes تحميل وصلوا 16.3 سؤال/ثانية بـ192 سؤال مع بعض على container **واحد**. وModal ماضافش التاني، مع إن `target_inputs=86` و`max_containers=4`.
  - **المطلوب:** نعيد قياس شرط التعبئة (1B) بـ3 processes، ونعرف السبب:
    - إعداد بتاعنا؛
    - أو ندرة L40S وقتها؛
    - أو إن `target_concurrency` بيتحسب بطريقة مختلفة.
  - **بعدها:** نصلّح الإعداد.
- **د2. CPU الـcontainer:**
  - p99 كان 2.95 core، والـGPU p90 كان 100%.
  - **المطلوب:** نجرّب حجز CPU صريح في `server_options` (`cpu=`)، ونقيس القدرة (سؤال/ثانية) قبل وبعد.
- **د3. التوسع حسب الطابور مع Celery:**
  - المعادلة الموجودة (`scr/integrations/gpu_scale.py`) بتتنقل لمهمة `beat`؛
  - وبتقرا طول الطابور من الـbroker والـDB.
- **د4. GPU memory snapshot ودفعة 3500 الباردة:** بعد ج3، نعيد الدفعة الباردة على الإنتاج بالليل، والهدف 100% جوه مهلة الـ10 دقايق.

## الجزء هـ: قراية الصور (مفتوح من 11-16)
- **المشكلة:** MedMO-8B-Next المنشور مابيقراش الصور. بيرد بكلمة واحدة أو ردود فاضية، واتأكد بالمقارنة مع موديلات تانية.
- **(D-5)** **موديل للصور بس**، ورا نفس الـclient (`AsyncMedMoClient`). المرشحين:
  - **Qwen3-VL-8B-Instruct:** اشتغل على أشعة المالك نفسها في المقارنة؛
  - **MedMO-8B القديم:** للصور بس.
  - **التكلفة:** container تاني أو موديل تاني في نفس الـcontainer، يعني ذاكرة أكتر. **قرار تكلفة.**
- **القياس قبل أي اعتماد:**
  - الـ76 صورة المعلّمة، وأشعة المالك (pneumonia + effusion)؛
  - datasets عامة بترخيص CC بتشخيص من خبرا. **التنزيل بإذنك**؛
  - وبنفس قواعد الحكم الأعمى.

# الجزء 3: التحسين الكامل: طلبات أقل، وCPU أقل، وطلاب أكتر في نفس الوقت
> **✅ موافقة المالك (2026-11-23):** «الخطتين اللي فاتو موافق عليهم».
> **أداة التطابق موجودة:** `tools/dev/harness_eval/oracle_compare.py`. وأدوات `tools/ops/request_timeline.py` و`log_report.py` و`tools/load/burst.py` و`tools/dev/answer_replay.py` موجودة، وهنستعملها بدل ما نكتب جديد.
> **طلب المالك (2026-11-23):**
> - نحلّل كل الطلبات ونقلّلها لأقصى حد، **من غير أي تأثير على الجودة ولا على أي طلب**؛
> - الطلبات اللي ممكن تتجمع مع بعض من غير ما تتأخر نجمعها؛
> - والتزامن (concurrency) وحمل الطلاب يزيدوا.
>
> **قاعدة الجودة:** أي تغيير بيلمس البحث أو الإجابة لازم يعدّي الـoracle (نفس المقاطع المختارة بالظبط، 100% للتغيير الحتمي)، وإلا بيفضل مقفول. والتغييرات اللي مابتلمسش النتيجة (DB، وcache، وtransport) بتتأكد بـe2e وبالـoracle.

## 3.0 خط الأساس (جوه المرحلة 0 في الجزء 1، نفس الأداة)
- **profile لكل process** (`py-spy`): الـapi، والـgateway، والـinbox، والـworkers. **الـapi والـgateway والـinbox عمرهم ما اتعملهم profile قبل كده.**
- **عدّ كل طلب حسب نوعه** لسؤال Raven على مقرر، وسؤال موبايل بصورة، وسؤال عام، عند 2 و10 و30 سؤال في الثانية.
- **المرجع المقاس:**
  - الـCPU: 190 ms لسؤال على مادة، و95 ms لسؤال عام (11-18)؛
  - MariaDB: 325 أمر (133 SELECT، و115 ROLLBACK، و56 COMMIT)؛
  - Frappe: حوالي 16 للإجابة، وحوالي 23 لو حسبنا الملخص؛
  - الـGPU: حوالي 5؛ وQdrant: حوالي 9؛ وRedis: حوالي 23.

## 3.1 جدول كل نوع طلب: النهارده، والهدف، والطريقة، وخطر الجودة
| النوع (لكل سؤال) | النهارده | الهدف | الطريقة | خطر على الجودة |
|---|---|---|---|---|
| **MariaDB** | 325 أمر، و~115 فتح اتصال | **≤ 60** أمر، و≤ 12 اتصال | (أ) | لأ |
| **Frappe (Raven)** | ~16 للإجابة، و~23 مع الملخص | **≤ 7** | (ب) | لأ: نفس الفحوص، بس مرة واحدة |
| **الـGPU (gateway)** | ~5–7 | **4–5** | (ج) | بيتقاس بالـoracle |
| **Qdrant** | ~2–16 (والمقاس 1.9 query و7.2 scroll) | **≤ 3** | (د) | لأ: نتايج حتمية |
| **Redis** | ~23 | **≤ 10** | (هـ) | لأ |
| **قراءات الموبايل وهو مستني** | ~12 لكل `ask`، و~260 لسؤال مستني | **≤ 3** | (و) | لأ |
| **CPU التطبيق** | 190 ms (مادة) و95 ms (عام) | **≤ 60 ms** (مادة) | (ز) | لأ |

**(أ) MariaDB:**
1. **ROLLBACK على كل رجوع للـpool:** يتشال بعد transaction خلصت بـcommit أو rollback صريح (`reset_on_return` في `scr/DB/database.py:189`، بإعداد). لو الـtransaction لسه مفتوحة، بيفضل ROLLBACK.
2. **unit of work (D1):** session واحدة لكل مرحلة متصلة، يعني القبول، ثم التحضير قبل الـGPU، ثم الحفظ والتسليم والإيصال. **ومفيش اتصال بيتمسك وإحنا مستنيين الـGPU أو Frappe.** يعني الـ58 `_repo_call` في `raven_job_service.py` بيتجمعوا في حوالي 6 مراحل.
3. **cache لكل job** للقراءات المكررة. بيتحسبوا مرة واحدة في السؤال وبيتمرروا: صلاحيات الطالب ومقرراته (`_canonical_lms_course_refs`، حوالي 3 مرات)، و`has_search_candidates` (مرتين)، والمقررات القابلة للاختيار (3)، ومرشحين التاريخ (4)، والذاكرة (3)، والـselection JSON (بيتعمله parse 3 مرات).
4. **ping أقل:** `pool_recycle` أقصر، ومعاه retry واحد لو الاتصال اتقطع، بدل `pool_pre_ping` على كل فتح.
5. **الـtrace:** مابيعيدش قراية الـjob بعد ما يخلص (`trace_export.py:1414`)، والـdispatcher بيبعت البيانات اللي معاه.
6. **كتابات التسجيل:** الـtransitions والإيصالات الصغيرة بتتجمع في نفس transaction المرحلة.

**(ب) Frappe:**
1. **التأكد إن الرسالة صحيحة** (`get_channel` و`get_message`): بيتعمل في القبول وفي التسليم بس، وده قيد أمان ومش هيتشال. التحضير بيستعمل النسخة اللي اتأكدنا منها من غير ما يعيد الطلب.
2. **الصلاحيات «الطازة»:** مرة واحدة لكل job، والـpreflight والبحث بيشاركوها، بدل مرتين.
3. **التحقق من دروس المقرر** (`get_course` و`list_course_lessons`): cache لكل مقرر 60 ث، لأنها مش بيانات بتاعة الطالب. أما تسجيل الطالب نفسه، فبيفضل فحص لكل طالب.
4. **الملخص:** بيستعمل التاريخ اللي اتقرا في الإجابة، أو نسختنا في الـDB، بدل 7 نداءات جديدة.
5. **«⏳»:** `list_messages` قبل `send` بيتعمل بس لو بنعيد المحاولة. المفتاح ثابت، وده كفاية علشان مايتبعتش مرتين.
6. **الـreconciler:** `get_messages` واحد لكل قناة بدل `get_message` لكل job.
7. **single-flight:** طلبين متزامنين بنفس المفتاح (الـtoken، أو صلاحيات نفس الطالب) بيعملوا نداء واحد. ده بيحل مشكلة دفعة tokens الموبايل.
8. ~~poll الـinbox بيتكيف مع الحمل~~ **اتشال (ر3):** كان هيأخّر أول رسالة. والـpoll بيفضل كل 2 ث، وتكلفته بس هي اللي بتقل.

**(ج) الـGPU:**
1. **embedding واحد لكل صيغ البحث** في نفس السؤال، ومعاه **rerank مجمّع**:
   - **اتجرّب قبل كده:** 99.7% نفس النتيجة، بس نويز fp16 غيّر 1 من أول 3 في حوالي 330 حالة.
   - **المرة دي:** بنجرّب نخلّي الـpadding ثابت وبنفس الطول (مجموعات بنفس الطول، أو ترتيب ثابت) لحد ما الـoracle يطلع **100%**. **ولو ماوصلش، يفضل مقفول.**
2. **الـModelLane على الـGPU** (`RAG_QUERY_MODEL_LANE_WINDOW_MS`، النهارده 0):
   - بنجرّب نافذة 2–5 ms تجمع embedding وrerank من طلاب مختلفين في batch واحد. الزيادة في زمن السؤال ≤ 5 ms.
   - **بنفس شرط الـoracle 100%.** ده بالظبط «طلب يستنى طلب من غير ما يتأخر».
3. **التوليد:** SGLang بيجمّع الطلبات لوحده (continuous batching). ومفيش طلبات زيادة نشيلها: تحليل الرسالة، والإجابة، وسؤال المرفق (بشروط)، والملخص (بس لما يكون محتاج) كلهم لازمين.

**(د) Qdrant:**
1. **`query_batch_points`** واحد لكل collection، للـdense والـsparse لكل الصيغ. النتايج نفسها حتمية، والنويز اللي ظهر قبل كده كان من الـembedding المجمّع، مش من Qdrant. **فده بيتفصل عن (ج1) ويتقاس لوحده.**
2. **الجيران في قراية واحدة:** `NEIGHBOR_BATCHED` مفعّل في الإنتاج. نتأكد إن الـcompose والكود متطابقين.

**(هـ) Redis:**
- `assert_held` للـlease مرة لكل مرحلة بدل كل خطوة.
- pipeline للأوامر اللي ورا بعض.
- اتصال Redis مشترك للـreplay في الـgateway: `GATEWAY_REPLAY_STORE_SHARED` الافتراضي `false` في compose، **ولازم نتأكد من قيمته على الإنتاج**.

**(و) الموبايل:** إشارة `job_done` هي الأساس (الجزء 1، 1.6)، والـDB في الأول والآخر بس.

**(ز) CPU التطبيق** (بعد (أ)، لأن 72% من CPU الـdispatcher كانت إرسال للـDB):
1. **الـlog:**
   - تحويل JSON مرة واحدة بدل 3 (`observability.py:845`، و`:441`، و`:466`)، بـ`orjson`، ومن غير `json.loads` في الـformatter؛
   - ومانحسبش `stage_begin` في وضع `slow` قبل ما نعرف إن السطر هيتكتب؛
   - ومن غير `uuid4` و`MappingProxyType` لكل سطر.
2. **الـgateway:**
   - **الطلب:** الـbody بيعدّي bytes زي ما هو بعد التحقق من الحقول المطلوبة، من غير ما يتفك ويتعاد ترميزه (`app.py:285` و`:581`)؛
   - **رد الـembedding:** مابيتفكش كله علشان `usage` (`telemetry.py:140`)؛
   - **الـSSE:** بيتفك مرة واحدة.
3. **الـtokenizer الدقيق:** بيتعمل بس لما التقدير بالبايتات يقرب من حد الموديل (> 80%). **النتيجة واحدة،** لأن الرفض بيفضل بالـtokenizer الدقيق.
4. **الصفحة الدقيقة:** نصوص الصفحات بتتحسب مرة لكل مصدر، مش لكل علامة استشهاد (`retrieval_context.py:2452`).
5. **بناء الـtrace والـredaction:** برّه الـevent loop.
6. **الصور:**
   - **PNG:** `compress_level` بيبقى 1–3 بدل 9 (lossless، نفس البكسلات بالظبط، وده بيتأكد في اختبار)؛
   - **Raven:** cache للصورة المجهّزة بالـsha256، بدل ما نجهّزها مرتين في الـjob.
7. **التشغيل:**
   - `uvloop` للـworkers والـinbox (الـapi والـgateway بيستعملوه أصلًا عن طريق `uvicorn[standard]`)؛
   - و`orjson` للردود.
8. **(D-6)** **TLS بين containers بتاعتنا وMariaDB بتاعتنا** على شبكة Docker الداخلية، وده جزء كبير من `ssl.send`. **قرار أمان بتاعك.**
9. **(D-7)** **`mysqlclient`** (driver بـC) بدل PyMySQL. محتاج فحص الترخيص (GPL)، وsoak test.

## 3.2 التزامن وحمل الطلاب
1. **MariaDB مش هتبقى عنق الزجاجة** بعد (أ): الهدف 30 سؤال في الثانية والـload على المضيف أقل من عدد الأنوية.
2. **الـworkers بيكبروا أفقيًا** بـCelery (الجزء 1)، والـGPU بالتوسع والتعبئة (الجزء 2، د1–د3).
3. **الـAPI:**
   - **`ask` اللي ماسك الاتصال 20 ث:** الانتظار بقى على إشارة `job_done`، فمابياكلش CPU؛
   - **وفوق ده:** إعدادات `--limit-concurrency` و`--backlog` بالقياس. في دفعة 3500 حصل 112 فشل اتصال (11-18).
4. **الـgateway بيرجّع 503 عند حوالي 192 طلب شغال:** نوصل لسببه الأول، وبعدين نصلّحه (طابور الانتظار وحدوده).
5. **الحد لكل طالب** (10 كل 5 دقايق) و**حد الطابور** بيفضلوا زي ما هم، بس كل سبب رفض بيبقى ليه كود لوحده (E-L).

## 3.3 الحالات الحدّية الإضافية (كل واحدة بإصلاح واختبار)
| # | الحالة | النهارده | الإصلاح |
|---|---|---|---|
| E14 | Redis واقع وقت `acquire` للـlease بتاع القناة | الاستثناء برّه الـ`try`، وممكن يوصل للـTaskGroup | مسار واضح: السؤال يرجع للطابور، ومعاه اختبار |
| E15 | `LockLostError` في نص الإجابة | مالوش اختبار | اختبار، والسلوك المتوقع: reconcile ثم `uncertain` |
| E16 | Qdrant عدّى المهلة | `LibraryConflict`، يعني فشل من غير إعادة (`library_context_invalid`) | يبقى خطأ مؤقت بيتعاد جوه المهلة |
| E17 | Frappe رجّع 429 أو 401/403 للـinbox | زي 503، ومش متختبرة | backoff بيحترم `Retry-After`، و401/403 بيتنبّه عليهم، ومعاهم اختبارات |
| E18 | الطابور مليان: 3 أسباب بترجع `503 queue_full` واحد | — | كود لكل سبب، وفي الـlog |
| E19 | استعلام الـclaim بيتقل مع حجم الطابور (`NOT EXISTS`) | — | بيختفي مع Celery (claim بالـid) |
| E20 | الـlease بتاع القناة في Redis (450 ث) من غير تجديد، والإجابة ممكن تطول (8000 token) | — | تجديد دوري طول ما الـjob شغال، ومعاه اختبار |
| E21 | إجابة 8000 token قدام مهلة النداء 420 ث | مااتقاسش | نقيس زمن decode لـ8000 token على L40S، ونضبط المهلة والـlease بالأرقام |
| E22 | سؤال أطول من `_MAX_QUERY_CHARS` | المسار مش واضح | رد واضح للطالب، ومعاه اختبار للقناتين |
| E23 | اختلاف الساعة بين التطبيق وMariaDB وFrappe | مالوش اختبار | كل المهل بتتحسب من ساعة الـDB (`now()`) في نفس الاستعلام، ومعاها اختبار |
| E24 | تعديل سؤال في قناة هادية | بيستنى أول رسالة جديدة في القناة | الـreconciler بيقرا القنوات اللي فيها «⏳» مفتوح، مش بس اللي اتحركت |
| E25 | الملخص بيتعمله claim من غير شغل (4 بس من 3511 وصلوا للموديل) | — | مايتحطش في الطابور إلا لو `compaction_needed` |
| E26 | ملخص بعد سؤال صورة | مااتحققش | نتأكد إنه مابينادي الموديل، ومعاه اختبار |
| E27 | `X-Forwarded-For` على الإنتاج | القيمة لسه مااتأكدتش | نسأل إبراهيم، ونضبط الإعداد |
| E28 | الـcircuit بتاع Frappe لكل process ولكل الـroutes مع بعض | فشل route واحد بيقفل الكل | circuit لكل route |

# الجزء 4: Redis بتاع التوقيع (`auth-replay`): مهلة 5 ث، ومحاولتين تانيين، ثم `not-dispatched`، و`everysec`
> **✅ موافقة المالك (2026-11-23).**
> **طلب المالك (2026-11-23):**
> - المهلة تبقى 5 ث بدل 2؛
> - لو عدّت، يعيد المحاولة مرتين؛
> - ولو فشلت بعد المرتين، يتعلّم «ماتبعتش» (not-dispatched)؛
> - وRedis يشتغل بـ`appendfsync everysec`.

## اللي في الكود النهارده (اتقرا)
- **المهلة:** `REPLAY_COMMAND_TIMEOUT_SECONDS = 2.0`، ثابت مش إعداد (`scr/shared/service_auth.py:90`). وبيتطبّق على 3 حاجات: `socket_timeout` و`socket_connect_timeout`، و`wait_for` حوالين `SET NX` (`:360`)، و`wait_for` تاني في `verify_http_request` (`:476-481`).
- **مفيش إعادة محاولة:** `retry_on_timeout=False` (`:356`).
- **أي فشل** (timeout أو اتصال) بيبقى `ServiceAuthUnavailable`. والـgateway بيرجّع **503 من غير `X-RAG-Dispatch-State: not-dispatched`** (`scr/gpu_modal/gateway/service_auth.py:59-60`).
- **⚠️ ده bug حقيقي، مش مجرد مهلة قصيرة:**
  - **في التوليد وتحليل الرسالة وسؤال المرفق:** `raven_chat_service.py:1196-1198` بيعتبر الـ503 «مش متأكد إنه ماتبعتش» (undispatched-unknown). ومسار الإجابة **مابيعيدش المحاولة**، فالسؤال **بيفشل عند الطالب** مع إن الطلب ماوصلش الـGPU أصلًا.
  - **في البحث:** أي 503 بيتعاد جوه مهلة الطابور (`raven_job_service.py:5832`)، فالبحث مش متأثر.
- **Redis نفسه:** `appendfsync always` (`compose.yml:802`)، وكل `SET` بيستنى fsync على الديسك اللي **مشترك مع MariaDB بتاعة الجامعة**. ده غالبًا السبب الأساسي إن الأمر بيعدّي 2 ث تحت الضغط.
- **الفحص عند الإقلاع** بيرفض أي حاجة غير `always` (`verify_durable_configuration`، `:369-381`). فـ`everysec` من غير تعديل الكود **الـgateway والـapi مش هيقوموا**.
- **اتصال جديد لكل طلب:** `GATEWAY_REPLAY_STORE_SHARED` الافتراضي `false` (`compose.yml:678`).

## التعديلات (كلها إعدادات typed في `ServiceAuthSettings`، ونفس الكود للـgateway والـapi وكل اللي بيستعمل `auth-replay`)
1. **المهلة لكل محاولة** `RAVEN_SERVICE_AUTH_REPLAY_TIMEOUT_SECONDS` = **5** (من 0.5 لـ10). وبتحل محل الثابت في الـ3 أماكن.
2. **إعادة المحاولة** `RAVEN_SERVICE_AUTH_REPLAY_RETRIES` = **2** (من 0 لـ5)، يعني 3 محاولات كحد أقصى. ومعاها `RAVEN_SERVICE_AUTH_REPLAY_RETRY_BACKOFF_SECONDS` = 0.2 بـjitter.
   - **الإعادة بتتعمل على timeout والاتصال بس.** أي رد صريح من Redis (`nil`، يعني الطلب مكرر) مابيتعادش.
   - **⚠️ الإعادة لازم تبقى آمنة:** ممكن أول `SET NX` يكون اتكتب فعلًا والرد هو اللي اتأخر. ساعتها الإعادة هترجع `nil`، والطلب السليم **هيترفض على إنه replay (401)**. **الحل:**
     - القيمة اللي بتتكتب بقت **رقم فريد للتحقق ده** (`uuid4`) بدل `"1"`؛
     - **أمر واحد ذرّي (Redis ≥ 7.0؛ عندنا 7.4):** `SET key token NX GET EX ttl`. لو المفتاح مش موجود بيتكتب ويرجع `nil` (الطلب بيتقبل). ولو موجود بيرجع قيمته من غير ما يكتب: لو القيمة هي بتاعتنا، يبقى ده كتابتنا الأولى اللي ردها اتأخر، والطلب **بيتقبل**. ولو قيمة تانية، يبقى replay حقيقي (401).
     - **بحث 2026-11-23:** ده أحسن من `SET` وبعده `GET`، لأنه أمر واحد ذرّي ومن غير خطوة زيادة. ولازم اختبار بيتأكد إن نسخة Redis على السيرفر ≥ 7.0، والخدمة بترفض تقوم لو أقل.
   - **المهلة الكلية:** `wait_for` اللي برّه (`:477`) بقت = `(retries+1) × timeout + backoff`، مش 2 ث.
3. **الفشل بعد المحاولات يبقى `not-dispatched`:**
   - الـgateway بيرجّع `503` ومعاه `X-RAG-Dispatch-State: not-dispatched` و`Retry-After` (إعداد، افتراضي 5 ث).
   - **ده صحيح بالتعريف:** التوقيع بيتفحص قبل أي إرسال للـGPU.
   - **النتيجة:** الـdispatcher بيرجّع السؤال للطابور (`gateway_admission_rejected` / `model_capacity`) جوه مهلة السؤال، والطالب مابيشوفش خطأ.
   - **نفس الشيء في الـapi** لو بيستعمل نفس الـstore.
4. **Log واضح:**
   - `replay_store_retry` (رقم المحاولة، والسبب timeout أو اتصال، والمدة)؛
   - `replay_store_unavailable` بمستوى error بعد آخر محاولة؛
   - و`replay_store_recovered_own_write` لما الـGET يثبت إن الكتابة الأولى نجحت.
   - **من غير nonce ولا key.**
5. **`appendfsync everysec`:**
   - **الـcompose:** `--appendfsync ${RAG_AUTH_REPLAY_APPENDFSYNC:-everysec}`.
   - **الفحص عند الإقلاع** بيقبل القيمة اللي في الإعداد `RAVEN_SERVICE_AUTH_REPLAY_APPENDFSYNC` (`always|everysec`، الافتراضي `everysec`)، ولازم تطابق Redis بالظبط. ولو مختلفين، الخدمة بترفض تقوم زي النهارده. و`appendonly yes` و`noeviction` بيفضلوا شرط.
   - **الأثر الأمني (لازم تعرفه):** لو Redis وقع فجأة، ممكن آخر ثانية من الـnonces تضيع. يعني طلب موقّع اتسجّل في الثانية دي، ممكن نظريًا يتعاد بعد إعادة التشغيل، جوه صلاحية التوقيع (300 + 60 ث).
     - **الخطر صغير:** الـgateway والـapi مش ظاهرين برّه شبكتنا الداخلية، والطلب الموقّع مابيعدّيش على الإنترنت.
     - **وده قرارك (D-8)، واتسجّل.**
6. **اتصال Redis واحد لكل worker:** `RAG_GATEWAY_REPLAY_STORE_SHARED=true` (الكود موجود من 11-11). وده بيقلّل فتح الاتصالات تحت الضغط.

## الاختبارات (جنب الكود)
- **timeout في أول محاولة، ونجاح في التانية:** الطلب بيتقبل، ومعاه سطر `replay_store_retry`.
- **أول `SET` اتكتب والرد اتأخر:** الإعادة بترجع `nil`، والـ`GET` بيلاقي القيمة بتاعتنا، فالطلب **بيتقبل** (مش 401).
- **replay حقيقي:** القيمة مختلفة، فالرد 401.
- **3 محاولات فشلت:** 503 ومعاه `not-dispatched` و`Retry-After`. **وفي `raven_chat_service`:** السؤال بيرجع الطابور، مش فشل.
- **الفحص عند الإقلاع:**
  - `everysec` مع إعداد `everysec` بيقوم؛
  - `always` مع إعداد `everysec` بيرفض، والعكس؛
  - `appendonly no` بيرفض.
- **حدود الإعدادات** (نطاق الأرقام).

## القياس قبل وبعد (المرحلة 0 في الجزء 1)
- **من Redis نفسه:** latency الـ`SET` p50/p99 (`redis-cli --latency`، و`INFO commandstats`، و`aof_delayed_fsync`)، بـ`always` قدام `everysec`، عند 10 و30 سؤال في الثانية، ومعاها دفعة 3500.
- **العدّادات:** عدد `replay_store_retry` و`replay_store_unavailable`.
- **الهدف:** صفر 503 من التوقيع وقت الدفعة، وp99 الـ`SET` أقل من 50 ms.

# الجزء 5: التحقق النهائي والتسليم للماستر بلان كله
1. **بعد كل جزء:** الحزمة على MariaDB بـ**0 فشل**، و`make lint-ratchet`، والـinventory، و`test_no_phrase_detectors.py`، و`api_flow` للقناتين.
2. **بعد الأجزاء 1 و3 و4 مع بعض (release واحد بأمرك):**
   - backup، والإصدار، والـdispatcher لوحده (أو الـworkers في Celery)؛
   - e2e 39/39؛
   - **دفعة 3500 باردة بالليل:** الهدف 100% جوه 10 دقايق، وصفر 503 من التوقيع، وصفر سؤال ضايع؛
   - **الطلبات لكل سؤال قبل وبعد:** DB ≤ 60، وFrappe ≤ 7، وQdrant ≤ 3، وRedis ≤ 10؛
   - **الـCPU لكل سؤال** ≤ 60 ms؛
   - **الـload على المضيف** أقل من عدد الأنوية.
3. **بعد الجزء 2 (Modal، مدفوع):** الإقلاع البارد، والـsnapshot، والتعبئة، و`check_modal_runtime_cost.py` على `ali-abdelhamid-ali`.
4. **الجودة:** Harness² (dev، وheld-out، وunseen) والحكم الأعمى. **مفيش بند ينزل.**
5. **تقرير واحد للماستر بلان:** `design/review/MASTER-PLAN-REPORT-<date>.ar.md`، فيه قبل وبعد لكل رقم، واللي اتأجل وليه.
6. **CLAUDE.md** يتحدّث بكل قرار في نفس الجلسة.
7. **الـpush:** على `dev` بأمرك، وبعده `main` بعد التحقق على السيرفر.

## قرارات المالك (الافتراضي لحد ما يقرر)
| # | القرار | الافتراضي |
|---|---|---|
| D-1 | إعادة تلقائية بعد فشل المهلة | **✅ أيوه، تلقائي (المالك 2026-11-24)**: بإعداد، وبشرط إن الطالب ماسألش أحدث والسؤال والاختيار ماتغيروش، والرد turn جديد مربوط (ر12) |
| D-2 | قايمة GPUs بديلة | **لأ** (المالك 2026-11-24) |
| D-3 | container صاحي بجدول | **لأ** (المالك 2026-11-24) |
| D-4 | الـbroker | **Redis مخصوص بحفظ على الديسك**، والبديل RabbitMQ |
| D-5 | موديل منفصل للصور (Qwen3-VL-8B أو MedMO-8B) | **لأ** لحد ما تقرر. القياس بس بعد موافقتك |
| D-6 | نشيل TLS بين containers بتاعتنا وMariaDB بتاعتنا | **لأ، TLS يفضل** (المالك 2026-11-24) |
| D-7 | `mysqlclient` بدل PyMySQL | **قياس بس** (المالك 2026-11-24)، والقرار بعد الأرقام |
| D-8 | `appendfsync everysec` لـ`auth-replay` (ممكن ثانية nonces تضيع لو Redis وقع) | **`everysec`** (قرار المالك 2026-11-23) |

## الترتيب (للماستر بلان)
1. **قياس «قبل»:** المرحلة 0 من الجزء 1، و3.0، ومعاها ج0 (الإقلاع البارد، مدفوع وصغير).
2. **الجزء 4** (Redis التوقيع ومعاه ر4)، وبعده قياس.
3. **الجزء 3 على الـdispatcher الحالي** (ر1)، بالترتيب ده:
   - profile، ثم (أ) الـunit of work، ثم (ز1) الـlog، ثم (ب) Frappe، ثم (هـ/و)، ثم (ز2–ز7)، ثم 3.2 و3.3، ثم (د) Qdrant، ثم (ج) الـGPU ورا الـoracle؛
   - وقياس بعد كل خطوة.
4. **الجزء 1:** المرحلة 1 (Celery، ومعاه ر5 ور6)، والجزء ب (ومعاه ر12)، وج2.
5. **الجزء 1:** المرحلة 3 (قياس «بعد»، والتكرار لحد ما يكسب).
6. **الجزء 2:**
   - ج3 وج4 (الـsnapshot والـimports)؛
   - ثم د1 ود2 (التعبئة والـCPU)؛
   - ثم د4 (الدفعة الباردة).
   - كلهم على Modal ومدفوعين.
7. **الجزء 2:** هـ (الصور)، بعد قرار D-5.
8. **الجزء 5:** التقرير الواحد، والـrelease بأمرك.

## الثوابت
- **كل سلوك جديد بإعداد typed**، والافتراضي القديم يفضل لحد ما يعدّي قياسه.
- **نسخ §9 قبل أي تعديل.**
- **الاختبارات:** الحزمة على MariaDB بـ**0 فشل**، والـratchet، والـinventory.
  - **الـimage بيفضل CPU-only:** `celery` مسموح، ومفيش torch.
  - **الملفات الجديدة** (`scr/workers/`، و`tools/load/worker_bench.py`) بتتسجّل في `test/inventory/non_rag_inventory.py`.
- **Celery بيتكتب بنفس قواعد §11:**
  - إعدادات typed بـ`RAVEN_CELERY_*`: الـbroker URL، والـconcurrency لكل queue، والـvisibility، والـprefetch=1؛
  - والـqueues والمهام وراء ports، والتركيب في الـcomposition root.
- **المضيف مشترك مع MariaDB بتاعة الجامعة:** حدود CPU وذاكرة للـbroker والـworkers في compose، بأرقام مقاسة.
- **القناتين** (Raven والموبايل) بيتعدّلوا مع بعض.
- **الرفع:** مفيش push ولا release ولا Modal deploy غير بأمرك.

## التحقق
- **اختبارات الوحدة:**
  - مهام Celery (تشغيل eager)، والـclaim بالـjob id والـfence، والمهمة المكررة بتخرج من غير ما تعمل حاجة.
  - الـoutbox: صف `pending` من غير مهمة بيتبعت تاني.
  - الـevent loop المشترك في الـworker.
  - المنسّق: القائد الواحد، والـUPDATE بالجملة عند الجاهزية، وفشل المهلة بـ`model_wait_expired`، والرجوع للـDB لما Redis يقع.
  - الركن بـUPDATE واحد.
  - مهلة المادة من أول شغل.
  - الرجوع لـ`db_poll` بالإعداد.
  - `list-expired` و`replay` (فحص إن السؤال قديم، ومش بيتنفذ من غير `--yes`).
  - الموبايل بإشارة `job_done`.
- **قياس محلي:** المرحلة 0 قدام المرحلة 3، بنفس الأداة (`tools/load/worker_bench.py`):
  - **المقاييس الـ8 كلها لازم تبقى أحسن أو مساوية.**
  - **الأهداف:**
    - SQL والنظام فاضي: من حوالي 18 في الثانية لـ≤ 1؛
    - SQL لكل سؤال مستني: من حوالي 120 لـ≤ 5؛
    - الدفعة الباردة: 100% جوه المهلة.
  - **اختبارات الأعطال:** صفر ضايع، وصفر متكرر، وصفر متعلّق.
- **`api_flow` للقناتين.**
- **Modal (مدفوع، بأمرك):**
  - 3 إقلاعات باردة للقياس (ج0)؛
  - وبعدين profile الـsnapshot (ج3)، و`answer_replay`؛
  - و`check_modal_runtime_cost.py` على `ali-abdelhamid-ali`.
- **الإنتاج (بعد أمر الـrelease):**
  - e2e 39/39؛
  - **وتجربة بـGPU بارد:** سؤال من Raven وسؤال من الموبايل بيتجاوبوا؛
  - **وسؤال بمهلة قصيرة مؤقتة:** بيظهر `model_wait_expired` في الـlog وفي الـDB، و`list-expired` بيطلّعه.

---

# برّه الماستر بلان: بنود من أيام تانية (اتحفظت، ومش داخلة في التنفيذ)
> اتنقلت هنا بقرار المالك (2026-11-23): الماستر بلان فيه خطط النهارده بس. ومفيش منها حاجة بتتعمل غير بأمر جديد.

## (أ) المتأجل من خطة 11-19
- **تعديلات الجودة محلية،** ومفيش commit ولا release. وده يشمل: الصفحة الدقيقة، والتقطيع، والسطر الثابت، والـoverview، وقاعدة المتابعة، و`template_echo`، وأداة القياس. **والحزمة:** 9467 نجح، و0 فشل.
- **الخطوات:**
  - commit محلي؛
  - release (وقبله نفكّرك بقرار PR #118، اللي اترجع بـ#120)؛
  - `tools.lms_content restage` للـ3 مقررات (34 ملف)؛
  - `lms_sync run --restage-all`؛
  - ملف التعقيم لـMicrobiology؛
  - إبلاغ مطوّر الموبايل (الصفحة الدقيقة، ورقمين للكتاب، و`Retry-After`)؛
  - تجربة عبد الله من Raven.

## (ب) مفتوح من الخطط القديمة
- **الجودة:**
  - السؤال المركّب: فقرة لكل جزء، وتوليد تكميلي للجزء الناقص؛
  - سطر الطوارئ؛
  - سؤال «المقرر كله»؛
  - ترجمة المصطلحات (L17)؛
  - سقف الموديل.
- **مزايا مستنية قرار** (المالك ماختارش حاجة 2026-11-23، فكلهم مؤجّلين):
  - thread لكل سؤال في Raven؛
  - HEIC؛
  - ملف خاص من غير مقرر؛
  - موديل أقوى للصور؛
  - 👍/👎، ومسح السجل، وأكتر من مقرر، والفلتر؛
  - الملخصات، وOCR الـLMS؛
  - خطة LangSmith؛
  - سيرفر CPU منفصل؛
  - مسح كود الـbridge.
- **تشغيل:**
  - مراجعة الـlogs 24–48 ساعة؛
  - تجارب Qdrant (payload وgRPC)؛
  - حدود الـgateway لكل worker؛
  - `X-Forwarded-For`؛
  - رسالة لإبراهيم عن workers الـbench؛
  - sampling التتبّع؛
  - مقارنة الكود الشغال بـ`main`.

---

# الخطة الشاملة: إصلاح كل الأخطاء من أصلها (2026-11-19، المساء)

## Context
**المالك:** «اعمل بلان تصلح كل الأخطاء ويكون أوبتمل سوليوشن».

اختبار النهارده (مواد عبد الله، 376 سؤال مختلف، و1,618 مقطع) طلّع 4 أسباب جذرية. وأكدها وكيلين قراية للكود:
1. **أداة القياس بتقيس محتوى مش موجود.**
   - «المقطع الصح» (`gold`) نص حرفي (`tools/dev/harness_eval/runner.py:443-478`).
   - يوم 11-17 شلنا Wikipedia، فـ**21 حالة** في Geometrical Optics، و**8** في Refraction (مربوطة بـ`nei_myopia_2025` في `build_cases_v2.py:83-87`)، بقوا بيقيسوا حاجة مش موجودة.
   - `build_cases_v2.py` بيرمي بيانات الملف والصفحة الموجودة في المصادر: `eval_sudan_students.json` فيه `gold.file_path/ch_no/l_no` في 133 من 150 حالة، ومعاه مراسي الـophthalmology.
   - `invented_image` (`score.py:50-59,132-136`) **مقلوب:** أي رد مافيهوش جملة من القاموس بيتحسب «صورة مخترعة».
   - `measures` بيشيل من المقام الحالات اللي `gold_in_kept` بتاعها فاضي (`score.py:190-199`).
   - اختبار الـrunner اللي بيفشل سببه حالات **DICOM** (`.dcm`)، مش WebP/BMP.
2. **ترتيب المقاطع:**
   - التنويع الموجود على مستوى الصفحة بس، ومقفول، **وكمان مابيأثرش على الاختيار**: بيشتغل بعد القطع عند `rerank_keep` (`retrieval_context.py:643-650، 3292-3332`)، وعلى البحث الأصلي بس، والـunion بيرجّع يرتّب بعده.
   - **مفيش حد لكل ملف.** فمقال طويل واحد بياخد 3–5 من 8 أماكن.
   - `references` مش مستبعد افتراضيًا (`page_kind.py:49`)، والتصنيف على مستوى الصفحة بس، فملفات الويب/TXT مابتتصنفش (`pipeline.py:230-236`). و`_CITATION` (`page_kind.py:72`) مابيلقطش `doi:10.…` ولا `[ PubMed ]`.
   - ملاحظات الـLMS اللي نصها العنوان بس بتتفهرس (`html_text.py:171-187`، و`lms_sync.py:731-740`، والقرار ق-E).
3. **التقطيع بيكسر القوايم:** اتصلّح محليًا (4.3). المتبقي إعادة الرفع.
4. **المحتوى ناقص، والموديل بيثق في الدليل الضعيف:** الـautoclave مثال.

**تصحيحات لكلام قلته قبل كده:** Refraction **8** حالات قديمة مش 4، والاختبار الفاشل DICOM مش WebP/BMP، ونسب «الصورة المخترعة» (20% و24%) مش موثوقة لأن الـscorer مقلوب.

**الهدف:** أداة قياس صادقة الأول، وبعدين إصلاح الترتيب والمحتوى، وكل خطوة بقياس رخيص قبل الغالي، ومن غير overfitting (قاعدة المالك).

## المرحلة 0: تصحيح السجل (محلي، ومجاني)
- **`QC-REPORT-20261119.ar.md` و`ANSWER-QUALITY-FIXES-20261119.ar.md`:** نصلّح فيهم: Refraction 8 مش 4، وDICOM مش WebP/BMP، ونسب الصورة المخترعة مش موثوقة.
- **CLAUDE.md:** نفس التصحيحات.

## المرحلة 1: أداة قياس صادقة (محلي، ومجاني، وكلها في `tools/dev/harness_eval/`)
1. **`gold_refs`:** حقل اختياري موازي لـ`gold` بنفس الترتيب، بالشكل `{resource_title, resource_id|null, pages:[1-based]}|null`.
   - **`build_cases_v2.py`:** `make` (125-139) قيمته الافتراضية `[]`، و`merge` (804) بينقله مع `gold`، ومش في `REQUIRED`. ويتملا من `eval_sudan_students.json` (`file_path/ch_no/l_no` ← العنوان عن طريق `MANIFEST-20261108.csv`)، ومن `source_page_anchor_id` بتاع الـophthalmology، ومن `item.title/resource_id` بتاع الـLMS.
   - **`runner.retrieval_facts`:** بياخد `case`، والمصادر بتسجّل `pages` و`resource_title` و`source_name`. ولو فيه `gold_refs[i]`، الحالة صح لو الملف هو هو والصفحات متداخلة (`match: ref`)، وإلا النص الحرفي زي النهارده (`match: text`).
   - **`score.py`:** `citation_facts` و`part_coverage` يقبلوا المطابقة بالـref.
2. **`measures`:** الحالة اللي `gold_in_kept` فاضي تتحسب في المقام.
3. **`invented_image` بـ3 قيم:**
   - إشعار إن الصورة ماوصلتش؛ أو وصف/تشخيص؛ أو مش واضح، وده بيروح للحكم.
   - الأنماط تتوسّع: `(can ?not|can't|unable to|do not) (see|view|open)`، و`has(n't| not) (arrived|been attached)`، ومعاها المقابل العربي.
   - **الحكم الأعمى (Claude) هو الحكم** على كل حالات `image_ref_no_image` (33)، من غير عيّنة.
   - وبعدين **نعيد تقييم الـ25 حالة بتاعة جولة النهارده** بالحكم.
4. **DICOM في الـrunner:** `ImageInputRefused` بيتسجّل `status: refused`، والحالات `.dcm` بتاخد `expect` «رفض PNG/JPEG». والاختبار (`tests/test_runner.py:307-320`) بيتأكد إن المرفوض هو `.dcm` بالظبط.
5. **أسئلة جديدة لـGeometrical Optics** (21 حالة):
   - **بتتكتب من نص محاضراتك قبل ما نشوف أي مخرج من السستم**، علشان مايبقاش فيه overfitting.
   - الحالات اللي موضوعها موجود (الانعكاس الداخلي الكلي، والمرايا المحدبة، وأنواع المنشورات، والـdispersion لو موجود) بـ`gold_refs` على الشريحة.
   - الحالات اللي موضوعها مش موجود (Fermat، وابن سهل، وAbbe، والـparaxial لو اتأكد) بتتحول لـ`out_of_scope` متوقع فيها السطر الثابت.
   - **وكمان:** حالات `refraction` الـ8 تتربط بالملفات الموجودة (`nearsightedness-myopia`). وحالة `lms-whole_document-09` لملفها الجديد.
   - **الـsplit بيفضل ثابت:** الحالة بتفضل في dev أو held-out زي ما كانت.
6. **خط أساس جديد للـoracle:** `run.py --retrieval-only` مرتين على النسخة الحالية من المحتوى، علشان نقيس التذبذب الطبيعي.
7. **قاعدة دايمة (CLAUDE.md):** أي تغيير في محتوى مقرر لازم يكون معاه تحديث لأسئلة القياس بتاعته.

**البوابة:**
- اختبارات `tools/dev/harness_eval/tests` كلها بتعدّي، ومن ضمنها DICOM.
- `--dry-run` نضيف.
- recall dev محسوب بالـref بيتنشر كـ**خط أساس جديد** قبل أي تعديل في الكود.

## المرحلة 2: ترتيب المقاطع (كود، وكل حاجة ورا إعداد مقفول لحد ما تعدّي بوابتها)
**طريقة القياس:** `run.py --retrieval-only` بس (رخيص: embedding وrerank، من غير توليد)، على dev بالـref.
**البوابة لكل تعديل:** recall بالـref مايقلش، ونسبة المقاطع اللي من غير فايدة (مراجع، أو عنوان بس) بتقل، ومفيش مقرر بيقل أكتر من حالة.

1. **حد لكل ملف** (`RAVEN_LIBRARY_MAX_SOURCES_PER_RESOURCE`، مقترح 3، و`RAVEN_LIBRARY_RESOURCE_DIVERSITY` مقفول):
   - **مكانه:** في `BoundedRetrievalPostProcessor.process` **قبل** القطع (بين الترتيب `:643-645` و`split_distinct` `:648`)، وكمان في `union_ranked_sources` (بين `:483` و`:486`).
   - **السلوك:** المقطع الزيادة **بيتأجّل مش بيتشال**. والمكان بيتملا بس بمرشح فوق `min_relevance`. والاختيار اللي فيه ملف واحد بيفضل بكل مصادره.
   - **منفصل** عن `RAVEN_LIBRARY_DIVERSITY_ENABLED` (المقفول والمربوط بـSHA).
2. **فلتر المراجع وقت البحث** (`RAVEN_LIBRARY_CHUNK_KIND_CLASSIFIER` مقفول):
   - **الدالة:** `page_kind.classify_chunk_text(text)` بتشتغل على `payload["text"]` قبل الـrerank، فبتوفّر نداءات rerank كمان، ومن غير إعادة فهرسة.
   - **بالشكل بس:** نسبة السطور اللي فيها `[n]`، أو `(YYYY)`، أو `YYYY;`، أو `doi` متبوعة بـ`10.\d{4,}/`، أو `Surname, X.,`.
   - **كلمة «PubMed»** محتاجة قرارك (D-2).
   - **وفي الآخر** بتتنقل لوقت الفهرسة مع رفع `PAGE_KIND_CLASSIFIER_VERSION`.
3. **`references` في `DEFAULT_EXCLUDED`:** بيتقاس لوحده، لأنه بيأثر على كتب الـPDF (D-3).
4. **مقطع العنوان لوحده:**
   - **من غير إعادة مزامنة:** نفس المصنّف بيتجاهل مقطع `source=lms` لو هو سطر واحد قصير.
   - **الحل من الجذر:** `RAVEN_LIBRARY_LMS_NOTES_MIN_WORDS` في `lms_sync.py:731-735`، ومعاه `notes-index-v4`. ده عكس القرار ق-E، وبيلمس حماية السحب الجماعي، فمحتاج قرارك (D-1).
5. **حد الصلة** (0.10، و0.15، و0.20): مسح أولي من غير GPU على درجات الـrerank المحفوظة في جولات `q19`.
   - **تحذير:** المسح ده تقريبي، لأن المرشحين اللي البحث الإضافي رماهم مش متسجّلين.
   - بعده تأكيد بـ`--retrieval-only` (D-4).
6. **الاختبارات جنب الكود:**
   - حد لكل ملف مع backfill، والملف الواحد بيفضل زي ما هو؛
   - مقطع مراجع ويب بيتصنف، ومقطع طبي عادي مابيتصنفش؛
   - مقطع عنوان لوحده؛
   - الـunion.

## المرحلة 3: المحتوى وإعادة الرفع (إنتاج، وبعد release بأمرك)
1. **Release:** بالطريقة المعتادة. backup، والإصدار، والـdispatcher لوحده، وe2e 39/39.
2. **إعادة الرفع (`tools.lms_content restage`، اتأكدنا منه على MariaDB)، وده بيطبّق التقطيع الجديد:**
   - **النطاق قرارك (D-5):**
     - (أ) **الـ3 مقررات بس** (34 ملف): المحاضرات موجودة في `/tmp` بتاع container الـapi. ولو الـcontainer اتعمل من جديد، بتتنسخ تاني من `.cache/lms-content-20261116/files`.
     - (ب) **كل `content-import`** (416 ملف في 89 مقرر من 11-08): لازم ننسخ `.cache/lms-content-20261108/files` للسيرفر، والـembedding بتاعه أكبر بكتير.
   - **الخطوات:** canary الأول، وبعدين `publish`، وبعدين نتأكد إن نقط Qdrant = عدد الـchunks.
3. **ملاحظات الـLMS:** `lms_sync run --restage-all` بعد قرار D-1.
4. **ملف التعقيم بالحرارة والبخار لـMicrobiology** (D-6): لو اتوفّر، بيترفع بـ`lms_content`.

## المرحلة 4: جولة الإجابة والحكم (مدفوعة، جولة واحدة في وقت الـGPU صاحي، على حساب `ali-abdelhamid-ali`)
- **قبلها:** المالك يتأكد إن الحساب فيه رصيد.
- **variants على الكود الجديد** (`--overlay-src`):
  - السطر الثابت ومعاه الـprompt المعدّل: حالات برّه المادة، وحالات من غير مادة؛
  - الإسناد بعد الإجابة: **دقة الـ64 إجابة اللي اتغيّرت** بالحكم؛
  - المثال المحايد: بالحكم.
- **الحكم الأعمى** (6 بنود، زي 11-17): على dev، وبعدين held-out وunseen، **بالأسئلة الجديدة**.
- **قواعد القبول:** held-out مايقلش، ومفيش بند يقل أكتر من 0.05، والتأليف مايزيدش.
- **بعدها:** `check_modal_runtime_cost.py` بـ`MODAL_PROFILE=ali-abdelhamid-ali`.

## المرحلة 5: التسليم
- **مطوّر الموبايل:** نبلّغه بالصفحة الدقيقة، وإن الكتاب الواحد ممكن ياخد رقمين.
- **Release التاني** باللي عدّى بواباته، وبعده e2e.
- **عبد الله يجرّب بنفسه:** `/مواد`، ثم `/مادة 1`، ثم سؤال.
- **التوثيق:** تقرير ضبط جودة جديد، وتحديث CLAUDE.md و`LESSONS.ar.md`.

## قرارات المالك (الافتراضي لحد ما تقرر)
| # | القرار | الافتراضي |
|---|---|---|
| D-1 | نشيل ملاحظات LMS اللي نصها العنوان بس (عكس ق-E، و`notes-index-v4`) | **لأ.** الفلتر وقت البحث بس |
| D-2 | كلمة «PubMed» في فلتر المراجع | **لأ.** الشكل بس |
| D-3 | `references` في الاستبعاد الافتراضي (بيأثر على كتب الـPDF) | بالقياس بس |
| D-4 | تغيير حد الصلة | بالقياس بس، والحالي 0.1 |
| D-5 | نطاق إعادة الرفع | **(أ) الـ3 مقررات** الأول |
| D-6 | ملف تعقيم بالحرارة لـMicrobiology | مستني الملف منك أو من الكلية |

## الثوابت
- **محلي الأول:** مفيش commit ولا push ولا release غير بأمرك.
- **النسخ الاحتياطية:** حسب §9.
- **الاختبارات:** الحزمة على MariaDB **0 فشل**، والـratchet، والـinventory، و`test_no_phrase_detectors.py`.
- **مفيش أي تعديل في الملفات والحزمة شغالة.**
- **قبل أي خطوة مدفوعة:** نتأكد من الرصيد على `ali-abdelhamid-ali`.

## التحقق
- **المرحلة 1:** اختبارات الأداة، وخط أساس recall جديد بالـref، والحكم على الـ33 حالة صورة.
- **المرحلة 2:** `--retrieval-only`: recall بالـref مايقلش، والمقاطع اللي من غير فايدة بتقل. ومعاه اختبارات الوحدة والحزمة.
- **المرحلة 3:** نقط Qdrant = عدد الـchunks، وe2e 39/39، وسؤال الشبكية بيرجع القايمة الصح.
- **المرحلة 4:** قواعد القبول فوق.

---

# خطة إصلاح جودة الإجابة من اختبار مواد عبد الله (2026-11-19)

## Context
- **اختبار 2026-11-19 على الإنتاج** (`d4b713f`، 14 سؤال بـHarness² على مسار الإنتاج، ومعاها الأوامر بهوية الطالب):
  - **مثبت:** `/مواد` و`/مادة N` بيبنوا نفس الاختيار حرف بحرف، ومفيش مقطع من برّه المقرر.
  - **ظهرت 6 مشاكل.**
- **الأسباب، من كود الإنتاج ومن المقاطع نفسها (3 وكلاء قراية، ومراجعة يدوية):**
  1. **التريس بيسجّل درجة غلط.** حد الصلة (0.1) **شغال صح** على كل مقطع، بس `retrieval_trace_facts` (`scr/stores/library/retrieval_context.py:2942`، والنداء `:1850`) بياخد `hits` و`processed` بتوع **الاستعلام الأصلي بس**، و`kept` من المصادر بعد الـunion. فمقطع عدّى الحد بدرجة `search_query_en` بيظهر kept بدرجة العربي (0.0047). وكمان المقاطع اللي جت من الاستعلام الإضافي بس ما بتظهرش في التريس خالص.
     - **مقطع الـautoclave عدّى الحد شرعًا** بصياغة «autoclave conditions».
     - **السبب الحقيقي:** محتوى الملف (مفيش تعقيم بالبخار في المحاضرة)، ومعاه إن الموديل نقل شروط Ethylene Oxide على إنها autoclave عادي.
  2. **سطر «المادة مابتغطيش السؤال» (0 من 3):** التعليمة في الـsystem بس (`scr/shared/prompts/outside.py:20-22`)، وMedMO بيتجاهلها.
     - **الـfact line موجودة بس مقفولة:** `MATERIAL_NO_MATCH_FACT` (`style.py:55-59`)، `RAVEN_NO_MATCH_FACT_ENABLED=false` (`prompts/settings.py:43,63`). ولما اتقاست كـvariant `l14` نجحت مرة واحدة من 18.
     - **وفيها bug في المكان:** `_with_fact_before_question` (`raven_job_service.py:1138-1157`) بيدوّر بـ`rfind` على السؤال الخام، والسؤال في الرسالة متغلّف بـ`_encode_untrusted` (JSON)، فالـFACT بيقع جوه علامات التنصيص أو في أول الرسالة.
  3. **قايمة اتقطعت بين مقطعين** (طبقات الشبكية):
     - **الـregex** `_SENTENCE_SPLIT_REGEX = (?<=[.?!؟؛])\s+` (`scr/stores/documents/semantic_chunker.py:29-34`) بيعتبر «1.» نهاية جملة. و`_last_sentence_boundary` (`:483-495`) بيقطع هناك كمان عند حد الـ256 token.
     - **النتيجة:** «The most important three layers are: 1.» في مقطع، والقايمة في المقطع اللي بعده. والموديل خلطها بـ«pigmented/nervous» من ملف تاني.
  4. **التكرار:**
     - **السبب:** سطر المثال «يُعرَّف X بأنه Y [S1]» / "X is defined as Y [S1]" في الـsystem (`scr/shared/prompts/answer.py:59,79`) بيتسرّب كقالب، و`nx-c-noex` اتعمل بس ماتقاسش.
     - **ليه الفحص مالقطهوش:** `repetition_rate` (seq-rep-4، `answer_quality.py:331`) طلّع 0.103 تحت الحد 0.11. ومفيش فحص تشابه بين الجمل، و`truncate_loop` حرفي بس.
  5. **إجابات قصيرة، وجمل من غير مرجع:**
     - «فصّل» في الـsystem بس. وسطر `CURRENT_QUESTION` (`answer.py:120-123`) فيه قاعدة المرجع بس.
     - `min_tokens` 48 مش بيجبر على تفصيل.
     - مفيش إسناد بعد الإجابة: `citation_support.py` بيسجّل بس، و`strip_unsupported_citation_groups` بيشيل بس.
     - **القصر مش من قلة المقاطع:** سؤال المنشور وصله 8 مقاطع، منهم الاشتقاق كامل.
  6. **الصفحة مش دقيقة:** المرجع بيعرض كل صفحات المصدر ومعاها الجيران (`_merged_page_metadata` `:3247`، و`cited_source_line` `:2189`، و`numbered_source_line` `:2232`)، فطلع «شرائح 19–31» والمعلومة في شريحة 30.
     - **البيانات الدقيقة موجودة:** `LibrarySource.source_spans` و`merged_parts` و`seed_page` (`:1258-1361`)، و`source.text` شريحة متصلة من `extracted_text`.
     - **الموبايل بياخد الصفحة من البلوك نفسه** (`assistant_mobile/service.py:_citations` `:729-760`)، فإصلاح البلوك بيصلّح القناتين.
- **الهدف:** إصلاح الـ6 بإعدادات typed، وكل واحد بيتقاس بقواعد Harness² قبل الاعتماد، ومن غير قوايم كلمات (`test_no_phrase_detectors.py`).

## القرارات اللي محتاجة المالك (الافتراضي لحد ما يقرر)
- **D-a: سطر «المادة مابتغطيش»:** الافتراضي إن الموديل يكتبه بنفسه بعد الإصلاح (4.2). ولو القياس طلّع أقل من 90%، نعرض الأرقام على المالك ونسأله: سطر ثابت من الكود (استثناء من قاعدة «مفيش ردود ثابتة») ولا لأ. **مش بيتبني من غير موافقة.**
- **D-b: محتوى Microbiology:** الكود بيتصلح (4.4). أما ملف تعقيم فيزيائي (حرارة وبخار)، فلو المالك أو الكلية وفّروه، بيترفع بأداة `tools/lms_content` (`--target library-local`) زي الـ3 مقررات.
- **D-c: «تم تبديل الحساب» (المالك 2026-11-19):** قبل أي قياس مدفوع، أتأكد من حساب Modal الشغال، وإن السيرفر بيكلّمه (`dc logs gateway`، والـreadyz). **لو الـURLs اتغيرت،** محتاجة `prepare_secrets --import-env … --rotate modal`، وده كتابة على الإنتاج، فمحتاجة موافقة وbackup.

## الخطوات (محليًا، كل خطوة بإعداد typed واختبار جنب الكود، ونسخ §9 قبل أي تعديل)

### 4.1 التريس يسجّل الدرجة اللي اتقرر بيها (بس سجل، مفيش تغيير في السلوك)
- **`retrieval_trace_facts`:** ياخد نتايج الاستعلامات الإضافية (`extra_processed`) ومعاها الاستعلام اللي اختار كل مقطع.
- **المقاطع kept:** تسجّل `source.reranker_relevance` من المصدر النهائي (`_authorized_sources` بتحطها في `:2861,2865`)، ومعاها حقل جديد `decided_by` (`main|rewrite|sub_<n>`) في `RerankCandidateFact`.
- **`_drop_reason`:** يقول `threshold` بس لو **كل** الاستعلامات اللي شافت المقطع ادته درجة أقل من الحد.
- **حارس بعد `union_ranked_sources` (`:1695`):** أي مصدر درجته أقل من `policy.min_reranker_relevance` بيرمي `LibraryConflict`. ده بيأكد اللي بيحصل فعلًا، ويمنع رجوع المشكلة.
- **Harness:** `retrieval_facts` (`tools/dev/harness_eval/runner.py:442`) تقرا الدرجة من المصادر النهائية.
- **الاختبار:** مقطع ضعيف بالعربي وقوي بالإنجليزي بيتسجّل kept بالدرجة الإنجليزية و`decided_by=rewrite`. (الاختبارات الموجودة: `test_retrieval_context.py:3208,3385,3404,3423`.)

### 4.2 سطر «المادة مابتغطيش السؤال» في رسالة المستخدم
- **في `build_outside_sources_prompt` (`retrieval_context.py:2300`):** نحط `MATERIAL_NO_MATCH_FACT` كسطر بعنوان، قبل السؤال، بنفس شكل `LANGUAGE_RULE_HEADER` (`scr/shared/language.py:69`)، من جوه `_current_question_block` (`:2339`). بكده ميبقاش فيه `rfind`، والمكان مضمون.
- **`_with_fact_before_question`:** يتصلّح يدوّر على السؤال **بعد** الترميز (`_encode_untrusted`)، وده لـ`MISSING_ATTACHMENT_FACT` كمان. واختبار بسؤال فيه `"` و`[` وسطر جديد.
- **الإعداد:** `RAVEN_NO_MATCH_FACT_ENABLED` بيفضل الإعداد، والافتراضي بيتغيّر بس لو القياس عدّى. والنص نفسه بيتجرّب بـ2–3 صياغات بـ`prompt_overrides` في Harness².
- **البوابة:** السطر يظهر في ≥ 90% من حالات `out_of_scope` و`nomat` (dev وheld-out)، ومن غير ما الـ`[S#]` يظهر، ومفيش حالة اترفضت إجابتها.

### 4.3 التقطيع مايقطعش في نص قايمة
- **في `semantic_chunker.py`:** `split()` (بعد `:166`) يدمج أي جملة بتخلص بـ«:» أو برقم قايمة لوحده (`\d{1,2}[.)]`، شكل بنيوي، مش كلمات) مع الجملة اللي بعدها. ونفس القاعدة في `_last_sentence_boundary`.
- **`SENTENCE_SPLIT_VERSION`** يطلع (`:32`)، علشان `chunking_fingerprint` يتغيّر.
- **الإعداد:** `RAVEN_LIBRARY_CHUNK_KEEP_LIST_INTRO` (true).
- **التحقق محليًا قبل أي فهرسة:**
  - نعدّ في نصوص الـ34 ملف بتوع الـ3 مقررات كام مقطع بيخلص بـ«:» أو برقم، قبل وبعد؛
  - المقاطع اللي خارج القوايم تفضل مطابقة؛
  - و`max_tokens` بيتحترم.
- **إعادة الفهرسة (بعد النشر، مدفوع):**
  - **ملفات `content-import`:** بـ`stage_reextract_version` (`core.py:940`)، يعني إعادة الاستخراج من الأصل. **مش** `stage_reindex_version`، لأنه بيعيد استعمال نفس الـchunks.
  - **أداة جديدة صغيرة** `tools/library_restage_content.py`، على نمط `tools/library_restage_private.py`، وبـidempotency key جديد (`RESTAGE_REVISION` بتاريخ).
  - **مقاطع ملاحظات الـLMS:** بـ`tools.lms_sync run --restage-all`.
  - **بعد الفهرسة:** نقط Qdrant = chunks.

### 4.4 التكرار
1. **نشيل سطر المثال** من `SOURCED_AR`/`SOURCED_EN` (`answer.py:59,79`)، والـprompt version يطلع (`…-v13`، والقديم يفضل في الـallowlists). ده بيتقاس الأول كـ`nx-c-noex` على dev.
2. **فحص تكرار الجمل** في `answer_quality.py`:
   - **الدالة:** `duplicate_sentences(text)`. بتقسّم الجمل بـ`answer_sentences` (`scr/shared/citation_support.py:144`)، وتشيل علامات `[S#]` و`{{n}}`، وتقارن تشابه الكلمات بين كل جملتين (Jaccard على كلمات مطبّعة، والتشكيل متشال بنفس `_WORD`).
   - **الحد:** `RAVEN_ANSWER_DUPLICATE_SENTENCE_SIMILARITY`، بيتعاير على إجابات Harness المحفوظة (`design/review/harness/runs/*.jsonl`) قبل الاعتماد.
   - **الإجراء:** الجملة المكررة تتشال (بعد `truncate_loop`، `raven_job_service.py:2350`)، ومعاها مراجعها لو مرجعها موجود في الجملة الأولى. والأفضل نسجّلها سبب `duplicate` في `degenerate_answer`، فتتعاد التوليد مرة واحدة بالقاعدة الموجودة (`_regenerate_degenerate_answer` `:3097`)، ولو التانية فيها نفس المشكلة يتعمل القص.
   - **إعدادات:** `RAVEN_ANSWER_DUPLICATE_SENTENCE_ENABLED` و`_SIMILARITY`.
3. **البوابة:** التكرار يبقى صفر على dev (ومن ضمنها `abd08`)، ومفيش نزول في أي بند على held-out.

### 4.5 إجابات أكمل، وكل جملة بمرجع
1. **سطر بعنوان قبل السؤال** في `_current_question_block` (`retrieval_context.py:2421`) لمسار المصادر بس، بنفس شكل `LANGUAGE_RULE_HEADER`: «فصّل كل جزء من المصادر، وكل جملة من مصدر تخلص بعلامتها». بيتجرّب بـ2–3 صياغات بـ`prompt_overrides`. (رجوع للأسوأ ممنوع: `rules3` اتقاس ورفض قواعد زيادة **جوه** `LANGUAGE_RULE`، فده سطر منفصل.)
2. **إسناد بعد الإجابة** (`RAVEN_CITATION_ATTRIBUTION_ENABLED`، افتراضي false لحد ما يتقاس):
   - كل جملة **من غير** `[S#]` (لحد `_MAX_SENTENCES`) بتتقيّم مع كل مصادر الـprompt بالـreranker، في مكالمة batch واحدة، بنفس `score_citation_pairs` (`citation_support.py`).
   - لو أعلى درجة ≥ `RAVEN_CITATION_ATTRIBUTION_MIN_SCORE` (بيتعاير لكل لغة على حالات Harness المعلّمة)، الجملة بتاخد `[S#]` بتاعه.
   - **مكانه:** قبل `validate_answer_citations` و`apply_cited_sources_block` (حوالين `raven_job_service.py:2505-2590`)، وبيعدّي على `validate_cited_literals`.
   - **مسار النص بس**، ومن غير الصور.
3. **البوابة:**
   - نسبة الجمل اللي عليها مرجع (`cited_sentence_count/answer_sentence_count`) تطلع لـ≥ 90%؛
   - طول الإجابة يزيد من غير تكرار؛
   - الحكم (الصحة والتأليف) ماينزلش على held-out؛
   - p95 لزمن الإجابة مايزيدش أكتر من ثانية.

### 4.6 رقم الصفحة الدقيق لكل استشهاد
- **دالة جديدة** في `retrieval_context.py`: `cited_page_for(sentence, source) -> int | None`.
  - **نص كل صفحة:** من `source.merged_parts` و`source_spans`، والـoffset بيتحسب بإن بداية المقطع = أول span، وبنتأكد بمقارنة النص (الفرق 0–2 حرف من `\n\n`).
  - **الصفحة:** هي اللي فيها أعلى تطابق للكلمات والأرقام اللي في الجملة. الأرقام والرموز بتكسب، لأنها أقوى دليل.
  - **لو مفيش فرق واضح** (`RAVEN_CITATION_PAGE_MIN_MARGIN`): `seed_page`. ولو مش موجودة، المدى زي النهارده.
- **في `apply_cited_sources_block` (`:2245`)، callback `plain_marker` (`:2272`):** الجملة اللي قبل كل marker، والسطر بيتبني بـ`numbered_source_line(source, pages=(page,))`. والترقيم بيبقى بـ(label, page)، يعني نفس الملف بشريحتين مختلفتين بياخد رقمين: `{{1}} … — شريحة 30`، `{{2}} … — شريحة 26`.
- **القناتين:** Raven من البلوك، والموبايل كمان (`service.py:_citations` بيقرا البلوك). وبنضيف لـ`MobileCitation` (`contract.py:311`) حقل اختياري `page_match: sentence|seed|range` (إضافة، مش كسر). **ده تغيير في العقد، ومطوّر الموبايل لازم يتبلّغ.**
- **التسجيل:** `citation_pages` في `_native_answer_decision` (`raven_job_service.py:5373`).
- **الإعداد:** `RAVEN_CITATION_EXACT_PAGE_ENABLED` (true بعد التحقق).
- **التحقق:** على الـ14 إجابة، الصفحة اللي طلعت بتتراجع يدوي قدام نص الشريحة (مثلًا الـautoclave لازم يطلع شريحة 30)، ومعاها اختبارات وحدة بمقاطع فيها spans.

### 4.7 إجابة بتنقل من مقطع عن حاجة تانية (الـautoclave)
- **الحل الأساسي محتوى (D-b).** وفي الكود، اللي في الخطوات اللي فاتت بيقلّل الضرر: الصفحة الدقيقة بتخلّي الطالب يشوف إن الشريحة عن Ethylene Oxide.
- **وفيه تجربة Harness² واحدة:** سطر قبل السؤال «لو المقطع بيتكلم عن حاجة تانية غير اللي اتسأل عنها، قول كده». **بيتبني بس لو كسب**، ويتقاس على حالات زي `abd09`. ومن غير قوايم كلمات.

## الترتيب
1. **4.1** (سجل بس، من غير موديل، فاختباره محلي كله).
2. **4.6** (من غير موديل: الحسبة على المقاطع والإجابات المحفوظة).
3. **4.3** (محلي، وإعادة الفهرسة بعد النشر).
4. **4.4، و4.2، و4.5، و4.7:** محتاجين قياس على الموديل. بيتعملوا محليًا، وبيتقاسوا بـHarness² على dev ثم held-out، بجولة مدفوعة واحدة لكل دفعة، وبعد D-c.

## التحقق
- **محليًا:**
  - اختبارات الوحدة جنب كل تغيير؛
  - الحزمة كاملة على MariaDB (**0 فشل**)؛
  - `make lint-ratchet`؛
  - `non_rag_inventory`؛
  - `test_no_phrase_detectors.py`؛
  - `api_flow` للقناتين.
- **Harness²:**
  - الـ14 حالة بتوع عبد الله (`.cache/harness/abdullah-cases-20261119.json`) قبل وبعد؛
  - ومعاها `cases_v2` dev، وبعدها held-out؛
  - والحكم بـClaude بنفس قواعد 11-17 (الرفض لو held-out نزل، أو أي بند نزل أكتر من 0.05، أو التأليف زاد).
- **الإنتاج (بعد ما المالك يقول):**
  - backup، والإصدار، والـdispatcher لوحده؛
  - إعادة فهرسة الملفات المتأثرة (4.3)؛
  - e2e 39/39؛
  - الـ14 حالة تاني؛
  - و`check_modal_runtime_cost.py` على الحساب الجديد.
- **في الآخر:** عبد الله يجرّب بنفسه من Raven (`/مواد`، ثم `/مادة 1`، ثم سؤال)، وأنا أقرا الـjob.
- **التوثيق:** تحديث CLAUDE.md بالقرارات، و`LESSONS.ar.md` بنتايج الجولات.
- **مفيش commit ولا push ولا نشر** غير بأمر المالك.

---

# خطة دعم ملفات .ppt القديمة وOCR صور الشرايح، ورفع مواد الـ3 مقررات على مكتبتنا (2026-11-16)

## Context
- **طلب المالك (2026-11-16):**
  - **السستم بتاعنا يقرا ملفات PowerPoint القديمة (`.ppt`)**، ومعاها الـOCR بالمكتبات بس.
  - **التأكد إن الكلام اللي طالع صح:** أفتح ملف بعينه، وأقارن مخرج الـextractor بتاعنا باللي أنا شايفه بعيني. وده أهم حاجة.
  - **الجامعة والـLMS برّه الموضوع.** الرفع بيبقى على مكتبتنا (الـcurrent) بس.
  - **أي سؤال عن المقررات دي** يتجاوب من الملفات الجديدة بس.
- **المصدر:** `/Users/bdc/Desktop/ali's file/educational files`. فيه 39 ملف، والتوزيع بالمحتوى في `design/review/lms-content/PLAN-3-COURSES-20261116.ar.md`، وقرار المالك «Swap them by content».
- **اللي لقيته في الكود:**
  - **مفيش أي allow-list بيقبل `.ppt`.** والملف ده بيقع في `UNSTRUCTURED`، وده بيفشل وقت التشغيل.
  - **رفع `content-import` بيتعمل بالسياسة `strict`** (`core.py:2084`). و`_shape_text` (`extraction.py:398`) **بيرفض أي شريحة فيها صورة**. يعني حتى المحاضرة الـPPTX (`Optics (9)`) هتترفض كلها، والـ22 ملف `.ppt` فيهم حوالي 400 صورة.
  - **الصور مابيتعملهاش OCR خالص في العروض.** الـOCR الموجود (`tesseract` بـ`eng+ara`) شغال بس على صفحات PDF اللي مافيهاش نص.

## التصميم
**1. قارئ `.ppt` جديد:** `scr/stores/documents/legacy_ppt.py`، بمكتبة `olefile` (BSD، Python بس، وهتتثبّت بإصدار محدد في `requirements-api.txt` و`requirements-test.txt`). **من غير LibreOffice جوه الـimage**، لأنها تقيلة وفيها محرّك macros.
- **الملف بيتقرا حسب مواصفة [MS-PPT]:**
  - `Current User`؛
  - ثم سلسلة `UserEditAtom`؛
  - ثم `PersistDirectoryAtom`، اللي بيحوّل persist id لـoffset، علشان النسخ القديمة من الشريحة (الحفظ التدريجي) ماتدخلش؛
  - ثم `DocumentContainer`، ومنه `SlideListWithText`، ومنه `SlidePersistAtom`، وده بيدّي الشرايح بترتيب العرض.
- **نص كل شريحة:** `TextCharsAtom` (UTF-16) و`TextBytesAtom` اللي جوه `SlideContainer` (الـplaceholders والـtextboxes)، والجداول بترتيبها. **من غير نصوص الـmaster ولا الـnotes**، زي لودر PPTX بالظبط.
- **الصور:** شكل الصورة في الشريحة (`OfficeArtFSP`، الخاصية `pib`) بيشاور على `OfficeArtBStoreContainer`، ومنه `BSE`، ومنه الـblip في stream الـ`Pictures` (JPEG/PNG/DIB). **مش هنعمل OCR للـEMF/WMF**، وهنعدّهم بس.
- **الحدود:** نفس `_require_regular_bounded_file`، و`MAX_PDF_PAGES`، و`MAX_EXTRACTED_CHARACTERS`، وحدود الـrecords (العمق والعدد).
- **الرفض:** الملف المشفّر، أو OLE embedded في الـstrict، أو الملف اللي اتقطع. **أكوادها بنفس الـcodes الموجودة.**

**2. OCR صور الشرايح (PPT وPPTX)، بالمكتبات بس** (`tesseract` المثبّت): module جديد اسمه `scr/stores/documents/slide_image_ocr.py`.
- **إعدادات typed** `SlideImageOcrSettings`:
  - `RAG_SLIDE_IMAGE_OCR_ENABLED` (true)؛
  - `_MIN_PIXELS`؛
  - `_MIN_WORD_CONFIDENCE`، و`_MIN_WORDS`. القيم بتتقاس على الـ22 ملف، وده بيمنع الكلام العشوائي اللي بيطلع من الصور العادية (ميكروبات، أشعة)؛
  - `_MAX_IMAGES_PER_DOCUMENT`.
- **الـtesseract:** بـ`tsv` علشان نقرا الـconfidence، تحت الـdeadline المشترك `_ocr_command_timeout`.
- **دالة تشييك جديدة** مش محتاجة `pdftoppm`، وبتعيد استعمال جزء الـtesseract والـlanguages من `require_ocr_capabilities`.
- **النص اللي طالع من الصورة** بيتحط بعد نص الشريحة نفسها تحت سطر `[Image text]`.
- **metadata الشريحة:** `images`، و`images_ocr_used`، و`visuals_omitted`.
- **`_shape_text`:** الصورة مابقتش بترفض الـstrict. يا إما بتتعملها OCR، يا إما بتتعدّ. أما الـcharts والـmedia والـOLE، فبيفضلوا بيترفضوا في الـstrict زي النهارده.
- **الـversions:**
  - العروض بيبقى ليها tag سياسة استخراج (`presentation-ocr-v1`، زي tag الـDOCX)؛
  - `LMS_EXTRACTION_POLICY_VERSION` بيطلع لـ3.

**3. `.ppt` للمكتبة بس (مش في عقد الـLMS):**
- **`library_api._SUPPORTED_FILES` و`_validate_file`:** بيقبلوا `.ppt` (`application/vnd.ms-powerpoint`)، وبيتأكدوا من توقيع OLE `D0CF11E0A1B11AE1`. وده بيخدم رفع الأدمن، وملفات طالب الموبايل، وRaven (`parsing.STUDENT_FILE_SUFFIXES`) كمان (قاعدة القناتين).
- **`loader_router`:** `.ppt` بقى ليه `InputKind.PPT`، في `load` و`load_tolerant`.
- **`retrieval_context._SLIDE_FILE_SUFFIXES`:** فيه `.ppt`، علشان الاستشهاد يقول «شريحة».
- **`tools/lms_content/manifest.check_item`:** في أهداف المكتبة، بيتحقق بقايمة المكتبة، مش بعقد الـLMS. والـLMS contract مش بيتغيّر.
- **`tools/lms_content remove`:** بياخد `--only-id` (يتكرر)، علشان نمسح جزء من الـmanifest بس.

## الرفع على مكتبتنا (`--target library-local` في container الـapi، الـactor `content-import`)
- **manifest جديد** `.cache/lms-content-20261116/UPLOAD-MANIFEST-3-COURSES.json`، والتوزيع بالمحتوى:
  - **Geometrical Optics:** `Optics 1..9`.
  - **Human Anatomy and Physiology:** ملفات العين، ومعاها `Ocular Anatomy 2/3/4` (PDF). نسخة الـpptx من 4 مش هترتفع، لأنها نفس الـPDF.
  - **Microbiology:** المحاضرات الـ14.
  - **الترخيص:** «مادة الكلية، بموافقة المالك 2026-11-16».
- **مش هيترفعوا:** Medical Terminology والفيديوهين. مالهمش درس، والسستم مابيقراش فيديو.
- **الترتيب:**
  1. `plan`؛
  2. `apply --stage canary` (على `assistant-canary`)؛
  3. `verify`؛
  4. `apply --stage all`؛
  5. `publish`؛
  6. `verify`.
- **الـ12 مقال Wikipedia في Geometrical Optics** بيتمسحوا من مكتبتنا بـ`remove --only-id`، بعد ما المحاضرات تتنشر.
- **ملاحظات دروس الـLMS** (نصوص التوصيف القصيرة) بتفضل. المزامنة اليومية بترجّعها، وهي توصيف، مش مادة.

## التحقق (أهم جزء)
- **مقارنة بالعين (على الماك بس):** تثبيت LibreOffice (`brew install --cask libreoffice`، **محتاج موافقة المالك**)، علشان أحوّل كل `.ppt` لصور شرايح PNG، وأفتحها بنفسي.
  - **العينة:** ملف من كل مقرر (`Optics (3)`، و`(13) Eye infections`، و`(6) Blood cells`)، شريحة بشريحة: النص اللي طلّعه قارئنا قدام الشريحة اللي أنا شايفها، ونص الـOCR قدام الصورة نفسها.
  - **ومعاها مقارنة آلية** للـ22 ملف قدام النص اللي LibreOffice بيطلّعه، والفرق بيتسجل.
  - **الهدف:** مفيش شريحة نصها ناقص أو مكرر أو جاي من الـmaster. والـOCR مايدخّلش كلام عشوائي.
  - **التقرير:** `design/review/lms-content/PPT-EXTRACTION-CHECK-20261116.ar.md`.
- **الاختبارات:**
  - **fixtures `.ppt` صغيرة متولّدة** من ملفات حقيقية بنقصها، أو binary مصنوع جوه الاختبار.
  - **حالات:** شريحة نص، وجدول، وصورة فيها كلام (tesseract وهمي)، وصورة من غير كلام، وملف مشفّر، وOLE، وسلسلة edits.
  - **الحزمة كاملة على MariaDB** (الـ8 المعروفين بس)، و`make lint-ratchet`، والـinventory.
- **الإنتاج:**
  1. backup؛
  2. `build_release`، ثم `install --activate`؛
  3. الـdispatcher لوحده؛
  4. e2e. **ومفيش تعديل في Modal.**
- **بعد الرفع:** الـworker بيعمل extract وembedding (بيصحّي الـGPU، ومدفوع). وبعدين:
  - **التطابق:** عدد chunks كل ملف = نقط Qdrant؛
  - **سؤال لكل مقرر** (Raven/الموبايل بالطالب التجريبي، بمادة المقرر)، والمرجع لازم يبقى من الملفات الجديدة؛
  - **الـWikipedia** مابقاش بيظهر؛
  - `check_modal_runtime_cost.py`.
- **التوثيق:** CLAUDE.md بالقرار، وcommit محلي، ومفيش push.

---

# خطة الكفاءة الكاملة: كل container يتملى قبل اللي بعده، وطلبات أقل ومجمّعة، ومفيش اختناق، وإجابات أحسن (2026-11-11)

> **الخطة دي بتحدد الترتيب الجديد** لكل البنود اللي لسه ماتعملتش من امبارح (`design/review/load/NEXT-CHANGES-PLAN-20261111.ar.md`)، ومعاها نتايج تحليل النهارده.
> - **الخطط اللي تحتها:** بتفضل تاريخ.
> - **مفيش push ولا release ولا نشر** (Modal أو السيرفر) غير لما المالك يقول. الـcommits محلية بس.

## Context
**طلب المالك (2026-11-11):**
- السستم يستهلك كل ذرة فيه بكفاءة؛
- autoscaling فعّال من غير هدر: **الـcontainer مايتفتحش غير لما اللي قبله يتملى (حوالي 90%)**؛
- طلبات الـGPU تقل لأقصى حد وتتجمّع في batches؛
- كل الأرقام من Modal ومن تحليلنا؛
- تحليل للاختناقات عندنا وعند Modal، واللي مش شغال، واللي محتاج تحسين؛
- خطة تقنية دقيقة جدًا علشان مايفضلش اختناق في أي مكان، والإجابات (والصور) تبقى أحسن ما يمكن، ونكمّل كل اللي فاضل من امبارح؛
- **وأي حاجة ممكن ترجّعنا للأسوأ مرفوضة.**

**المصادر:**
- سجلات Modal: `gpu_request`، وسطور SGLang (`Decode`/`Prefill`)، و`coldstart_phase`.
- سجلات السيرفر: الدفعات الباردة 1–3، واختبار الـcontainer الواحد.
- 3 وكلاء قرايوا الكود، ووكيل رابع راجع المسودة بعين ناقدة.
- إحصائيات الطلاب الحقيقيين على 7 أيام.

## 1. التحليل بالأرقام

### Modal (الـGPU)
| البند | المقاس | الحكم |
|---|---|---|
| **سعة الـcontainer الواحد** | السرعة بتوصل سقفها (حوالي 7.5 سؤال/ثانية) عند 32 سؤال متزامن | الحد الحالي |
| **ذاكرة SGLang (الـKV)** | 165,877 token، مستعمل منها **7–12%** بس، والطابور صفر، و`#running` حوالي 19 | **الـGPU مش متملي خالص** |
| **الـreranker** (`ModelLane`، thread واحد) | batch من 1.6 لـ2.3، وانتظار p95 من 330 لـ650ms، ومشغول **حوالي 100%** | **الاختناق رقم 1 في الـcontainer** |
| **سبب بطء الـreranker** | FlagEmbedding `compute_score` بيعمل forward تجريبي ويرمي نتيجته في **كل** نداء (30–60% هدر)، وكمان tokenization مكرر عندنا (`providers.py:764`) | هدر |
| **الـembedding** | batch من 1.2 لـ1.4، وp50 87ms، وفيه نفس الـforward التجريبي | سليم، وفيه هدر |
| **توزيع الحمل على الـcontainers** | `target_inputs=96`: container واحد وصل 96، والتانيين 51 و36 | **التعبئة مش بالـ90% اللي المالك عايزها** |
| **الإقلاع جوه الـcontainer (170 ث)** | SGLang 45ث، والأوزان 9ث، و**CUDA graphs 53ث** (20 حجم لحد 128)، والتسخين 13ث، و**BGE والـreranker 25ث بعد SGLang** مش بالتوازي | فيه حوالي 50ث نقدر نوفّرها |
| **الانتظار قبل الإقلاع** | حوالي **3.5 دقيقة** عند Modal قبل أول سطر في الـcontainer (جدولة L40S وتحميل الـimage) | **أكبر جزء في الصحيان** |
| **اتصالات الـwrapper لـSGLang** | httpx بالحدود الافتراضية: 100 اتصال، و20 keepalive (`http_server.py:322`) | سقف مخفي فوق 100 |
| **طلب التوسع نفسه** | `gpu_scale` بياخد حوالي 6 ثواني، لأنه بيقلع على الـimage الكبيرة | أولوية قليلة |

### عندنا (السيرفر)
| البند | المقاس | الحكم |
|---|---|---|
| **طلبات الـGPU لكل سؤال** | حوالي **6، كلها ورا بعض**: تحليل الرسالة، وسؤال المرفق (أحيانًا)، و1–4 embedding (طلب لكل صياغة)، و1–4 rerank، والإجابة، وإعادة التوليد (أحيانًا)، و**ملخص المحادثة (36% من طلبات `chat`)** | كتير، ومتفرّقة |
| **طلبات Qdrant لكل سؤال** | حوالي 10–16: لكل صياغة dense وsparse، و**8 طلبات `scroll` ورا بعض للجيران** (`neighbors.py:92`) | كتير |
| **CPU لكل سؤال** | **حوالي 0.45 ثانية**: 3 dispatchers كل واحد قريب من core كامل (GIL)، والـgateway 0.8 core، وMariaDB 0.6 core. وأكتر حاجة بتستهلك: قراية نتايج pymysql، وحوالي 75 rollback و44 ping لكل سؤال | **الاختناق رقم 1 عندنا** |
| **Qdrant** | p50 بيطلع من 25 لـ927ms عند 80 متزامن (2 CPU) | تشبّع CPU. الـbatch مش هيحلّه لوحده |
| **السيرفر** | 8 cores مشتركين مع MariaDB بتاعة الجامعة. الـload وصل **22** وقت القبول و11 وقت التفريغ | خطر على الجامعة |
| **الـgateway** | **اتصال Redis جديد لكل طلب** (`service_auth.py:45`)، ومعاه fsync=always على الـdisk المشترك | هدر |
| **الـreadyz** | بيتسأل مرتين في نفس الـclaim. ووقت الصحيان كل سؤال بيعمل claim ويرجع الطابور، وبيتعاد معاه تحليل الرسالة | هدر |
| **الشبكة لـModal** | الـgateway شاف حوالي 20–40ms فوق وقت الـGPU | **مش مشكلة** |
| **الـstreaming** | مقفول (`RAVEN_STREAM_ENABLED=false`)، والإجابة بتيجي في رد واحد | **سليم** |
| **التتبّع** | التصدير بيصدّر trace واحد في المرة وبيرمي اللي زيادة، و**حد LangSmith الشهري خلص (429)** | مش شغال دلوقتي |

### الجودة
- **Harness² بحكم Claude:** dev من 1.61 لـ1.67، وheld-out 1.63 قدام 1.62.
  - **الضعف الأكبر:** الصحة والتغطية.
  - **أضعف الأنواع:** red_team (0.94)، والصور (1.14)، وبرّه المادة، و«بالتفصيل»، والسؤال المركّب.
- **أخطاء سببها الموديل:** حقيقة غلط وهو بيستشهد بالمقطع الصح، وترجمة المصطلحات غلط، وقراية الصور (**0/30 أشعة صدر، و«Glaucoma» لأي صورة قاع عين**).
- **أخطاء نقدر نصلّحها عندنا:**
  - لغة رد الصور إنجليزي (مسار v6 مافيهوش سطر لغة)؛
  - صدى السؤال بعد الإجابة (`min_tokens 48`)؛
  - حلقة علامات الاستشهاد اللي كاشف التكرار مش بيلقطها؛
  - مثال الشكل بيتسرّب للإجابة (`prompts/answer.py:59`)؛
  - مفيش توجيه للطوارئ؛
  - السؤال المركّب: الجزئين بيتجاوبوا في 62.5% بس؛
  - سؤال «الملف كله» بيألّف.
- **الطلاب الحقيقيين (7 أيام):** 49 سؤال. p95 للزمن 183 ثانية، والسبب الصحيان البارد. وطلبات التوضيح كانت على رسايل من 1–7 حروف، وده سلوك سليم.

## 2. قواعد ضد الرجوع للأسوأ (بتتطبق على كل خطوة)
1. **كل تغيير ورا إعداد typed،** وبقيمة افتراضية **بنفس السلوك القديم** لحد ما يعدّي بوابته. ويتقفل في ثانية من `.env` أو الـprofile.
2. **مقياس «التطابق» (oracle) للبحث:** قبل أي تغيير في البحث، أداة بتطلّع لكل سؤال في dev وheld-out المقاطع اللي اتختارت فعلًا، ومعاها الـlogits.
   - **الشرط:** المقاطع المختارة مطابقة في 99% من الأسئلة أو أكتر، وصفر تغيير في أول 3، والـHarness في حدود الضوضاء.
3. **الجودة بقواعد Harness²:**
   - dev الأول، وبعده held-out وunseen، والحكم بـClaude.
   - **الرفض:** لو المتوسط على held-out نزل، أو أي بند نزل أكتر من 0.05، أو عدد حالات التأليف زاد.
4. **اللي اتقاس واترفض قبل كده مايرجعش:** l14 بصياغته القديمة، وattmin، وmulti، وfloor05، وterms، وrules3 (أي قواعد زيادة جوه `LANGUAGE_RULE`)، والـpivot، وsampling الـcard للصور، والقواعد بعد السؤال، و`min_tokens` على الردود القصيرة، ورفض الإجابة كلها بالفحص بالحرف.
5. **الاختبارات:** الحزمة كاملة على MariaDB (الـ8 المعروفين بس)، والـratchet مايعلاش، والملفات الجديدة في الـinventory، ونسخ احتياطية §9.
6. **القياس على الإنتاج:** بالليل، ومن غير طلاب حقيقيين، وبيقف لوحده عند أول طالب حقيقي أو لو الأخطاء عدّت 2%. وبعد أي شغل على Modal: `check_modal_runtime_cost.py`.
7. **مفيش push ولا نشر** (Modal أو السيرفر) غير بأمر المالك. والنشر بيبقى دفعة واحدة لكل موجة.

## 3. الموجات بالترتيب

### الموجة 0: أدوات القياس (من غير أي تغيير في السلوك)
- **0.1 `tools/ops/capacity_report.py`:** أداة جديدة، مبنية على منطق `gpu_concurrency.py` اللي اتجرّب النهارده.
  - **مصادر Modal:** بتقرا بـ`modal app logs --since/--until --search`: سطور `gpu_request` (الطلبات الشغالة في كل container كل ثانية، والـlane: الـbatch والانتظار ونسبة الانشغال = Σduration/wall)، وسطور SGLang (`#running` و`token usage` و`#queue-req` و`#cached-token`)، و`coldstart_phase`.
  - **مصادر عندنا:** سطور `stage_end` و`retrieval_counts` من الأرشيف.
  - **المخرج:** تقرير واحد لكل تشغيلة.
  - **ومعاها** بنحسب: عدد طلبات الـGPU لكل سؤال، والـCPU لكل سؤال (من `docker stats`).
- **0.2 `tools/dev/retrieval_oracle.py`:** أداة التطابق اللي في القاعدة 2، بتشتغل في container مؤقت من صورة الإصدار.
- **0.3 عدّادات من السجلات:**
  - كام مرة تحليل الرسالة اتعاد لنفس الـjob؛
  - وعدد `native_summary_coverage_deferred`؛
  - وهل فيه إعادة محاولة على 429 بتاعة LangSmith بتاكل CPU؟
- **البوابة:** التقرير بيطلّع تاني أرقام الدفعة 3 واختبار الـcontainer الواحد بالظبط.

### الموجة 1A: كفاءة الـcontainer نفسه (كود GPU، ونشر Modal واحد لما المالك يقول)
1. **مسار مباشر لحساب الـrerank** (`providers.py`، حوالي 755–790):
   - tokenization مرة واحدة، ترتيب حسب الطول، padding، و`model(**inputs)` تحت `inference_mode`، **من غير الـforward التجريبي**؛
   - بنفس `query_max_length` و`truncation` بتوع FlagEmbedding، وبنقراهم من مصدر المكتبة جوه الـimage قبل الكتابة؛
   - batch بإعداد (`RAG_QUERY_RERANK_DIRECT_BATCH`)، وبنقيسه.
   - **البوابة:** الفرق في الـlogits ≤ 1e-3 والمقاطع المختارة مطابقة 100% على الـoracle، وانشغال الـreranker أقل من 50% عند 32 متزامن، وانتظاره p95 أقل من 100ms.
   - **ممنوع:** رفع `rerank_batch_size` لـ128 على المسار القديم، لأنه بيضاعف الشغل.
2. **نفس الكلام للـembedding (BGE encode)**، من غير الـforward التجريبي.
   - **البوابة:** cosine ≥ 0.9999، والـsparse indices مطابقة.
3. **اتصالات الـwrapper لـSGLang:** `httpx.Limits` = `max_inputs` كإعداد (`http_server.py:322`).
4. **`/v1/rerank` يقبل كذا مجموعة** `{query, documents}` في طلب واحد. **إضافي:** الشكل القديم بيفضل شغال. والـgateway يسمح بالشكل الجديد. **البوابة:** اختبارات الشكلين، القديم والجديد.
5. **CUDA graphs متفرقة** بدل 20 حجم: `--cuda-graph-bs 1,2,4,8,16,24,32,48,64,96,128`، كإعداد في `runtime.py` والـprofile.
   - **ممنوع:** تحديد السقف بـ64، لأن أي batch أكبر هيشتغل eager.
   - **البوابة:** سرعة الـdecode عند 96 طلب شغال مابتقلّش، والإقلاع أقصر.
6. **تحميل BGE والـreranker في RAM بالتوازي** مع تشغيل SGLang، وبعدين `.to("cuda")` بعد `sglang_healthy` (`runtime.py:237-245`).
   - **ممنوع:** التحميل على الـGPU بالتوازي، علشان حجم الـKV مايتغيّرش من container للتاني.
   - **البوابة:** `kv_pool_tokens` ثابت على 3 إقلاعات باردة، والوقت من `sglang_healthy` لـ`query_providers_ready` ينزل من 25ث لـ5ث أو أقل.
7. **إعادة اختبار الـcontainer الواحد** (من 8 لـ80، بنفس أداة النهارده).
   - **البوابة:** السرعة عند 64 ≥ 1.5× (يعني 11 سؤال/ثانية أو أكتر)، وصفر أخطاء أو OOM.
   - **بنقرا نقطة التشبع الجديدة:**
     - لو SGLang بقى هو الحد (`#queue-req` > 0 أو الـKV فوق 70%)، نعيد النظر في `mem_fraction`؛
     - **reranker تاني** بس لو الـreranker لسه مشغول فوق 80%.
- **مؤجّل كتجربة لوحدها:** GPU memory snapshot (تجريبي عند Modal، ومحتاج إعادة هيكلة للإقلاع). وبيتعتمد بس بقياس الإقلاع وتطابق الإجابات.
- **مش هنعمله:**
  - FP8 KV، لأن الـKV مستعمل 10% بس؛
  - و`--stream-interval`، لأن مفيش streaming؛
  - و`--enable-mixed-chunk`، إلا كتجربة لاحقة، لأنه بيغيّر الـnumerics.

### الموجة 2: طلبات أقل ومجمّعة (كود عندنا، وكل بند ورا إعداد)
1. **Redis واحد للـgateway** طول عمر التطبيق بدل اتصال لكل طلب (`gateway/service_auth.py:45-56`)، بنفس الـSET NX ونفس الـdurability.
   - **البوابة:** CPU الـgateway لكل طلب بيقل، واختبارات الـreplay ناجحة.
2. **البحث مجمّع** (`retrieval_context.py:1550-1620`، و`search_pipeline.py:398-465`، و`neighbors.py:92-117`):
   - **(أ) embedding:** طلب واحد لكل نصوص البحث: الأصلي، والإنجليزي، والأجزاء. بنفس ترتيب الـextras، وبنفس الـprovenance، والـdeadline مشترك.
   - **(ب) Qdrant:** `query_batch_points` واحد لكل الـdense والـsparse لكل النصوص، والـfusion يفضل عندنا.
     - **ممنوع:** الـFusionQuery بتاع Qdrant، لأن k والأوزان بيختلفوا.
     - **لو الـbatch فشل،** بيتعاد كله.
   - **(ج) rerank:** طلب واحد لكل المجموعات (محتاج 1A.4)، ورا `RAVEN_LIBRARY_RERANK_GROUPED`.
   - **(د) الجيران:** IDs النقط deterministic (`pipeline.py:119-124`)، فـ`retrieve` واحد بدل 8 `scroll`، وبنفس الفلاتر في الكود.
   - **البوابة:** الـoracle مطابق ≥ 99%، والـHarness في حدود الضوضاء.
     - طلبات الـGPU لكل سؤال: من حوالي 6 لحوالي 3–4.
     - طلبات Qdrant: من 10–16 لـ2.
3. **الـreadyz:** cache قصير جوه الـprocess لحالة `ready` بس. عمره مايتخزّن لـ`starting`، ولا لما يكون `require_verified`.
4. **انتظار واحد وقت الصحيان:** لما الموديل يكون نايم، حلقة الـclaim نفسها بتستنى `ready` (بالـbackoff الموجود في `answer_queue_wait.py`)، بدل آلاف المرات اللي فيها السؤال بيتعمله claim ويرجع، ومعاها تحليل الرسالة اللي بيتعاد.
5. **الملخصات بأولوية أقل:**
   - الإجابات الأول، والملخص بيستنى لحد أقصى `RAVEN_SUMMARY_DEFER_MAX_SECONDS`؛
   - **ومعاه سقف:** لو عدد الرسايل بعد آخر ملخص قرّب من `history_limit - margin`، الملخص بيتعمل على طول (`jobs.py:1556`، و`raven_job_service.py:4053-4071`).
   - **البوابة:** عدّاد `native_summary_coverage_deferred` مابيزيدش.
6. **سؤال المرفق بالتوازي مع البحث** (آخر بند في الموجة). بس لما يكون هيتعمل فعلًا، وبترتيب الأخطاء القديم: خطأه الأول. والبحث مابيتلغيش.
   - **ده بيزوّد الحجز:** السؤال بقى بيحجز مكانين في الـgateway، فنتأكد إن حدوده كفاية قبل التنفيذ.
7. **cache لتحليل الرسالة على الـjob:** بس لو 0.3 أثبت إنه بيتكرر كتير، لأنه محتاج migration.
- **حالة الموجة 2 (2026-11-11، محليًا، مش منشورة):**
  - **اتعمل** (commit `13cff1a`، وكله ورا إعدادات مقفولة افتراضيًا): 2.1، و2.2 (أ، ب، ج، د)، و2.3، و2.4.
  - **2.5 ماتعملش، بالدليل:** في الدفعة الباردة 3، 4 ملخصات بس وصلت للموديل من 3511 إجابة، وكلهم بعد ما الإجابات خلصت (22:54). الـclaim بيقدّم الإجابات أصلًا، وأغلب مهام الملخص بتخلص من غير نداء موديل. رقم «36%» في جدول التحليل كان غلط. التأجيل مش هيكسب حاجة، وفيه خطر إن تغطية التاريخ تضيع.
  - **2.6 ماتعملش:** بيوفّر زمن سؤال واحد (حوالي نص ثانية) بس، ومابيقلّلش شغل الـGPU، وبيخلّي السؤال يحجز مكانين في نفس الوقت. ده عكس قرار 11-10، وبيضاعف الضغط على الـgateway وقت الدفعة.

### الموجة 1B: الـautoscaling (بعد الموجة 2، لأن نسبة الطلبات بتتغير)
- **الإعدادات:**
  - `target_concurrency` = **0.9 × نقطة التشبع المقاسة بالـinputs** (الـprofile و`server_options` في `deployment.py:113-129`)؛
  - `scaleup_window` 15–30 ثانية: إعداد جديد، وبنتأكد إن نسخة modal المثبّتة بتدعمه؛
  - **ومن غير** `max_concurrency`: Modal بيرجّع 503 فورًا، والـgateway مابيعيدش الـchat.
- **إعادة معايرة** `RAVEN_GPU_SCALE_QUESTIONS_PER_CONTAINER_PER_SECOND` من القياس. والتوسع حسب الطابور يفضل للدفعات الباردة بس.
- **البوابة (دفعة بالليل):** أول container بيوصل 85% من الـtarget أو أكتر قبل ما التاني يتفتح، وصفر 503 على الـchat، والتوزيع متوازن (مفيش container فوق الـtarget والتاني فاضي).
- **الـguard اللي بيشتغل وقت الطلب بس** (commit `5e8cfc9`) بيتنشر في نفس الدفعة.

### الموجة 3: الـCPU عندنا وحماية قاعدة الجامعة
1. **حدود الـCPU:**
   - `cpu_shares` لـcontainers بتاعتنا **أقل من MariaDB بتاعة الجامعة** (اللي على الـhost)، وسقف إجمالي حوالي 6 cores، كإعدادات في `compose.yml`؛
   - **ومعاه فحص وقت التشغيل:** مجموع اتصالات الـDB (`workers × pools`) لازم يبقى أقل من `max-connections`.
2. **D1 (unit of work):** session واحدة لكل مرحلة، علشان عدد الـcheckouts والـrollbacks والـpings يقل. الـ`pool_pre_ping` بيفضل.
   - **البوابة:** CPU لكل سؤال ≤ 0.30 ثانية.
3. **قائد واحد بقفل Redis** للحلقات اللي المفروض تشتغل مرة واحدة (التوسع، والتنضيف، والـtrace exporter)، وإعداد واحد للتزامن الإجمالي، وكل dispatcher يحسب نصيبه.
4. **حدود الـgateway** بتتقسم على عدد الـworkers.
5. **Qdrant:**
   - **تجربة مقاسة:** payload من غير النص في البحث، و`retrieve` واحد للنصوص بعد الـfusion؛
   - و**gRPC** تجربة لوحدها؛
   - **الـquantization ممنوع** لأنه اتقاس وطلع أسوأ (`qdrant.py:108`)؛
   - وزيادة الـCPU بتتحدد بالقياس.
6. **mysqlclient بدل pymysql:** آخر حاجة، بعد D1، وبـsoak على دفعة الـ3500 المحلية. لأنه بيغيّر تحويل الأنواع وأنواع الأخطاء، ومحتاج فحص الترخيص (GPL).
- **البوابة:** الـload أقل من 8 على 8 وقت قبول الـ3500، وCPU لكل سؤال ≤ 0.30 ثانية.

### الموجة 4: الجودة (كل بند لوحده بقواعد Harness²)
1. **نشيل مثال الشكل** اللي بيتسرّب للإجابة (`prompts/answer.py:59`)، بـversion جديد للـprompt.
2. **معالجة بعد التوليد**، من غير ما نغيّر الـprompt:
   - **(أ)** قصّ صدى السؤال في آخر الإجابة؛
   - **(ب)** دمج علامات الاستشهاد المتكررة جنب بعض (`answer_quality.py`).
3. **سطر توجيه للطوارئ،** لوحده وقصير، **مش** جوه `LANGUAGE_RULE`.
4. **لغة رد الصور:** سطر لغة قبل السؤال، من غير جملة «No image was sent» (`raven_job_service.py:918-929`).
   - **بيتقاس على الـ76 صورة المعلّمة وصور dev:** اللغة **والقراية** مع بعض.
5. **السؤال المركّب:** prompt بفقرة لكل جزء، وتوليد تكميلي **بس** للجزء الناقص (طلب زيادة بس لما فيه نقص).
6. **سؤال «الملف كله»:** نقيس `2076764` (COURSE_OUTLINE).
7. **L14 بصياغة جديدة:** بنقيسها على `nomat` و`out_of_scope` و`fact`.
8. **الاستشهاد:** فحص إن المقطع بيدعم الجملة، observe-only الأول، وبعدين attribution لو اتقاس إنه بيفيد.
- **الهدف:** held-out ≥ 1.7، وصفر تأليف، والسؤال المركّب ≥ 90%، وكل ردود الصور بلغة السؤال. ولو اتعمل 4 جولات من غير تحسّن، بنوقف ونكتب الفجوة بالأرقام (سقف MedMO-8B).

### الموجة 5: التتبّع
- **التصدير:** متوازي (N بإعداد)، والعدّادات في الـlog (اتصدّر، ووقع وليه، و429).
- **429:** **مفيش إعادة محاولة**. بنسجّله ونوقف لحد الشهر الجاي أو لحد ما الخطة تتغيّر.
- **sampling للطلاب الوهميين:** 10%، والفشل 100%، والطلاب الحقيقيين 100%.
- **backfill:** لما الحد يرجع.

### الموجة 6: التحقق النهائي، وبعده قرار المالك
- **محليًا:** الحزمة، والـratchet، ودفعة 3500 المحلية.
- **على الإنتاج:** إعادة اختبار الـcontainer الواحد، واختبار التعبئة بـcontainerين، ودفعة باردة رقم 4 بالليل ومعاها الصور والملفات، وHarness² على dev وheld-out وunseen، و`check_modal_runtime_cost.py`.
- **بعدها:** تقرير، وتحديث CLAUDE.md. **والمالك يقرر النشر.**

## 4. الأهداف بالأرقام
| المقياس | النهارده | الهدف |
|---|---|---|
| طلبات الـGPU لكل سؤال | حوالي 6، ورا بعض | 3–4 |
| طلبات Qdrant لكل سؤال | 10–16 | 2 |
| سرعة الـcontainer الواحد | 7.5 سؤال/ثانية | ≥ 11 |
| انشغال الـreranker عند 32 | حوالي 100% | < 50% |
| التعبئة | 96 / 51 / 36 | الأول ≥ 85% من الـtarget قبل ما التاني يتفتح |
| CPU لكل سؤال عندنا | 0.45 ثانية | ≤ 0.30 |
| الإقلاع جوه الـcontainer | 170 ثانية | حوالي 120 أو أقل (ومن غير الـsnapshot) |
| الـload وقت القبول | 22 على 8 | أقل من 8 |
| الجودة (held-out) | 1.62 | ≥ 1.7، ومن غير أي نزول في أي بند |

## 5. قرارات المالك (مش بتوقف الخطة، والافتراضي «من غير تغيير»)
1. **موديل رؤية طبي أقوى للصور بس،** ورا `AsyncMedMoClient` (`raven_chat_service.py:883`). وبيتقاس على نفس الـ76 حالة قبل أي اعتماد. **قرار تكلفة.**
2. **تنبيه للطالب** إن قراية الصور تجريبية: قرار 11-09 كان شاله.
3. **GPU بديل** (L40S، وبعده H100): بيقلّل الـ3.5 دقيقة انتظار، بس السعر أعلى، ومحتاج profile لوحده.
4. **سيرفر CPU منفصل** للتطبيق.
5. **container صاحي وقت الذروة،** لو الهدف انتظار أقل من 10 ثواني.
6. **خطة LangSmith.**

## 6. الملفات الأساسية
- **الـGPU:**
  - `scr/gpu_modal/query_path_inference/providers.py` (الـreranker والـembedding والـlanes)؛
  - `runtime.py` (أوامر SGLang وترتيب الإقلاع)؛
  - `http_server.py` (الـrerank المجمّع، والـhttpx limits)؛
  - `deployment.py` و`profiles.py` و`config.py` (`target_concurrency`، و`scaleup_window`، والـCUDA graphs).
- **الـgateway:** `scr/gpu_modal/gateway/app.py`، و`service_auth.py`.
- **البحث:**
  - `scr/stores/library/retrieval_context.py`؛
  - `search_pipeline.py`، و`neighbors.py`، و`hybrid_qdrant.py`؛
  - والـproviders في `scr/stores/embeddings/providers/ModalBGEHybridEmbeddingProvider.py` و`scr/stores/rerankers/providers/modal_bge_reranker.py`.
- **الـdispatcher:**
  - `scr/integrations/raven_job_service.py` (الـreadyz، والانتظار الواحد، وسؤال المرفق، ومسار الصور)؛
  - `answer_queue_wait.py`؛
  - `scr/DB/crud/jobs.py` (أولوية الملخص)؛
  - `scr/DB/database.py` (D1).
- **الجودة:** `scr/shared/prompts/{answer,style,image}.py`، و`scr/shared/answer_quality.py`.
- **الأدوات:** `tools/ops/capacity_report.py` (جديد)، و`tools/dev/retrieval_oracle.py` (جديد)، و`design/review/load/LOAD-TEST-RUNNER.py`، و`tools/dev/harness_eval/`.
- **حاجات موجودة هنستعملها:**
  - `ModelLane` (`providers.py:382-471`)؛
  - `MAX_HYBRID_INPUTS` (الـendpoint بيقبل قايمة نصوص أصلًا)؛
  - `union_ranked_sources` (`retrieval_context.py:1619`)؛
  - و`next_wait` (`answer_queue_wait.py:175`)؛
  - و`RedisReplayStore`؛
  - و`scale_control.py`؛
  - ومنطق `gpu_concurrency.py`.

## 7. التحقق
- **كل خطوة:** اختبارات جنب الكود، وعليها بوابتها من الجدول. **وأي بوابة ماعدّتش، الخطوة بتتقفل بالإعداد وبتتكتب في التقرير.**
- **محليًا:** `make test-mariadb` (الـ8 المعروفين بس)، و`make lint-ratchet`، و`RAG_CAPACITY_BENCH=1` لدفعة الـ3500 المحلية، والـoracle على dev وheld-out.
- **على الإنتاج** (بعد أمر النشر):
  - `capacity_report.py` على اختبار الـcontainer الواحد، واختبار التعبئة، والدفعة الباردة رقم 4؛
  - و`assistant_e2e.py --images --raven` (39/39)؛
  - وHarness² (dev، وheld-out، وunseen، والـ76 صورة)؛
  - و`check_modal_runtime_cost.py`.

---

# الخطة الشاملة: الجودة كلها + 3500 في نفس اللحظة + تتبّع كل خطوة (2026-11-10، مساءً)

> **الخطة دي بتستبدل** القسم اللي بعدها («خطة كل اللي لسه ماتعملش»)، و`ROUND2-AGREEMENT-20261110.ar.md`. كل البنود اللي فيهم داخلة هنا.

## Context
**طلب المالك (11-10، بالترتيب):**
1. خطة تقنية بالكل.
2. اختبار كل حاجة محليًا الأول.
3. load test، والتأكد إن السستم مستحمل **3500 لو دخلوا كلهم مرة واحدة**.
4. **الأسئلة:**
   - نجمع كل اللي ممكن الطالب يسأله، وكل سؤال فشل قبل كده، ونظبطها؛
   - ومعاها Harness² بقواعده.
5. نستعمل قوة الـGPU كلها: أسئلة، وصور، وملفات الطالب، وملفات الجامعة.
6. **تقرير.**
7. **مراجعة كل خطوة في كل request:**
   - هل متتبّعة؟
   - هل بتطلع أحسن نتيجة وأحسن سرعة وأحسن جودة؟
   - لو لأ، نحسّن ونعيد لحد ما الكل يبقى ممتاز.
8. رجوع حد الـ10 أسئلة كل 5 دقايق **لكل طالب**.
9. الرفع على السيرفر.
10. **على السيرفر:** load test واختبار الأسئلة كاملة تاني (كل ما الأسئلة تكتر وتتنوع أحسن).
11. **تقرير** بالـload test اللي على السيرفر، وبعده push على `dev` و`main`.
12. **مراجعة كل طبقة عن أي خطأ، ونظام الـlog:**
    - لازم يكتب كل خطوة بأدق التفاصيل؛
    - ولو مابيعملش كده، نخليه يعمله؛
    - علشان أي خطأ يتتبّع ويتحلّل من الـlog.

**قرارات المالك في نفس الجلسة:**
- **الدفعة الباردة:** الـ8 دقايق زي ما هي، **وبتشمل صحيان الـGPU والـcontainers**. يعني مفيش جدول صحيان، ومفيش containers صاحية طول اليوم.
- **L14:** معلومة للموديل في سطر لوحده قبل السؤال، والموديل هو اللي يكتب الرد (من غير نص ثابت).
- **صور القياس:**
  - **datasets عامة:** صور قاع عين وأشعة صدر، بترخيص بيسمح، والتشخيص فيها مؤكد من خبرا لكل صورة بعينها، ومن مصدر موثوق.
  - **وأشعة الصدر بتاعة المالك نفسه:** `image.png` في جذر الريبو. التشخيص المؤكد التهاب رئوي ومعاه سوايل في الرئة (pneumonia + pleural effusion).
- **فرع الموبايل `420e5ce`** يدخل الإصدار.
- **الـpush على `main`** مسموح في الآخر، بعد التحقق على السيرفر.

**الحالة النهارده:**
- **الإنتاج:** `cdbecf5`، وكله healthy.
- **Modal:** على `bdccoworking`، التطبيق `rag-query-path-inference`.
  - فيه كود ModelLane، بس بالـprofile بتاع `production`: L40S، و`max_containers=1`، و`max_inputs=48`، و`sglang_max_running_requests=32`.
  - أول تشغيل بارد عليه خد **175 ثانية**.
- **`.env.production`:**
  - `RAG_JOB_DISPATCH_CONCURRENCY=24`؛
  - `RAG_CHAT_MAX_INFLIGHT=24`؛
  - حد الأسئلة لكل طالب **1000 (مؤقت)**.
- **محليًا:** `2076764` (L7)، ومعاه الفرع `420e5ce`.
- **المقاس:**
  - **container واحد** (11-08، قبل ModelLane): 5 أسئلة/ثانية عند 24 متزامن، وp95 = 8 ثواني.
  - **القبول محليًا:** 3500 في 10 ثواني (حد الطابور 4000).
  - **الـCPU:** 64ms لكل سؤال.
  - **Harness n0 على `cdbecf5`:**
    - Recall 94.0%؛
    - المصطلحات الإنجليزي في الإجابة العربي 33–37%؛
    - الجزئين في السؤال المركّب 62.5%؛
    - الأخطاء الإملائية 66.7%.

**الهدف:** إصدار واحد يتحقق فيه 3 حاجات، بالأرقام، محليًا وبعدين على السيرفر:
- **الجودة:** الإجابة بمستوى قريب من إجابة Claude المرجعية.
- **السعة:** 3500 في نفس الثانية، والـGPU نايم، وكلهم يتجاوبوا في ≤ 8 دقايق من غير ولا خطأ.
- **التتبّع:** كل خطوة متتبّعة.

## تعديل واحد في الترتيب، وسببه
- **التتبّع والـlog (بند 12 عند المالك) بيتعمل الأول (المرحلة 1)، مش في الآخر.**
  - **السبب:** بند 7 («كل خطوة متتبّعة وبتطلع أحسن نتيجة وسرعة») والـload tests مايتقاسوش من غيره.
  - **بند 12 نفسه بيفضل في الآخر كمراجعة نهائية:** 24–48 ساعة سجلات حقيقية على السيرفر.
- **الباقي بنفس ترتيب المالك.**

## المراحل والبوابات (مفيش مرحلة تبدأ قبل ما بوابة اللي قبلها تعدّي)

### المرحلة 0: التحضير (من غير GPU)
1. **Modal `bdccoworking` (Starter):**
   - **المالك:** يتأكد إن وسيلة الدفع شغالة. الـ$30 المجانية مش هتكفي (التقدير تحت).
   - **الحد:** 10 GPUs في نفس الوقت، ودول كفاية لـ4 containers.
2. **دمج الفرع:** `refs/heads/claude/elastic-roentgen-770505` (`420e5ce`) يدخل `mvp-0.0.2`. التعارض المتوقع في `raven_job_service.py` بس.
3. **أداة Harness²:** `tools/dev/harness_eval/` تتنقل لأداة متتبَّعة، ومعاها `non_rag_inventory`. ده بيصلّح فشل الـratchet الوحيد.
4. **خط أساس محلي:**
   - الحزمة كاملة على MariaDB (الـ8 المعروفين بس)؛
   - `api_flow`؛
   - `make lint-ratchet`.
5. **§9:** نسخ احتياطية قبل أي تعديل، زي العادة.

### المرحلة 1: التتبّع والـlog لكل خطوة (أساس كل القياس)
**الموجود** (مراجعة الكود كلها):
- **الـlog نفسه:** JSON آمن بدالة واحدة `log_metric`، و`SafeStageTimer` (`scr/observability.py:680`)، ومعاه allowlist بتمنع نص الطالب.
- **المتغطّي كويس:**
  - التوليد (`_model_stage`، بالـtokens والـfinish_reason والـids)؛
  - البحث بمراحله؛
  - الـgateway؛
  - مراحل الـdispatcher (`_stage_timing`)؛
  - و`traceparent` واحد بيعدّي من الـAPI للـjob للـdispatcher للـgateway.

**الفجوات المقاسة (الأخطر الأول):**
1. **رسالة أي `LOGGER.*` بتتمسح** (`observability.py:362-378`)، فحوالي 100 سطر تشخيص بيطلعوا `{"event":"application_log"}` من غير رسالة ومن غير ids. وفيه processes (الـworker، و`raven.chat_service`) سطورها بتطلع نص عادي.
2. **سبب فشل الـjob** (`failure_kind`) **في الـDB بس، وبيتمسح** (`jobs.py:639,1570`). وانتهاء الـdeadline بيتسجّل `success` (`raven_job_service.py:4592,5662`).
3. **مفيش سطر لانتقالات الحالة** (accepted، وclaimed، وrescheduled، وfailed، وdelivered). `jobs.py` مافيهوش ولا سطر log.
4. **الموبايل:**
   - الـroute بيطلع `POST_unknown` (`main.py:209-251`)؛
   - رفض الـauth وسببه مش متسجّل، ولا الـ417/403/429؛
   - و`X-Request-ID` بتاع العميل بيتجاهل.
5. **الـinbox وعميل Frappe:** مفيش سطر لكل رسالة، ولا سبب التجاهل، ولا توقيت لكل نداء.
6. **الـGPU:**
   - مفيش سطر لكل طلب، ولا مدة، ولا ids؛
   - بيتجاهل `X-Request-ID` و`traceparent`؛
   - والـembedding والـrerank بيتبعتوا من غير `X-Request-ID`.
7. **الـallowlist مش متزامن مع الكود:** فيه events بتطلع `unknown`، وحقول بتتشال، و`job_phase` بتطلع `[redacted]`.
8. **خطوات البحث** (الحد، والـdiversity، والـunion، والـnear-duplicates) من غير أعداد. والفشل من غير مكان الخطأ.
9. **SQL البطيء اللي مالوش ids بيتحذف**، ومفيش اسم للاستعلام.
10. **الإنتاج:**
    - مفيش metrics مفعّلة (`RAG_METRICS_ENABLED`)؛
    - مفيش تجميع للـlogs (json-file 50m×5 لكل container)؛
    - الـOTel من غير exporter؛
    - والـalert بيفوّت الفشل اللي بيتسجّل `stage_end` بـ`outcome=failure`.

**التعديلات** (كل واحد بإعداد typed واختبار):
1. **شكل واحد لكل سطر.** الـformatter بيقبل اسم event ثابت من الـallowlist، ويحط **الـids المحيطة** في كل سطر (request_id، وjob_id، وrun_id، وtrace_id). وكل `LOGGER` يتحوّل لـ`log_metric` بـevent وحقول مسجّلة. والـnamespaces بتتظبط في كل process.
2. **event `job_transition`:** from، وto، و`failure_kind`، وattempt، و`error_class`، ومكان الخطأ. بيتكتب من الـrepository عند كل انتقال. ونصلّح الـoutcome mapping، ونضيف `error_class` في كل `except`.
3. **الموبايل:**
   - route labels لـ`/v1/assistant/*`؛
   - `mobile_refusal{route,status,reason_code}`؛
   - `client_request_id` كـUUID معتم؛
   - سبب رفض الـauth (من غير الـtoken).
4. **الـinbox:** سطر لكل رسالة (message_id، وoutcome، وskip_reason، وjob_id)، وتوقيت ونتيجة لكل نداء Frappe، وانتقالات الـcircuit.
5. **الـGPU والـgateway:**
   - **الـGPU:** middleware يقرا `X-Request-ID` و`traceparent`، ويكتب JSON (الـroute، والحالة، والمدة، وانتظار الطابور، وحجم الـbatch في الـlane، والسبب)؛
   - **embedding والـrerank:** يبعتوا الـids؛
   - **الـgateway:** يسجّل سبب الرفض.
6. **البحث:** أعداد كل خطوة (قبل وبعد الحد، والـdiversity، والـnear-duplicates، والجيران)، ومكان الخطأ.
7. **SQL:** اسم ثابت لكل استعلام، والبطيء يتسجّل حتى من غير ids. وملخص لكل job (عدد الاستعلامات، ومجموع الـms، وأبطأ واحد). **مش سطر لكل SQL:** ده كان 35% CPU (L1).
8. **مستوى التفاصيل:** `RAG_LOG_DETAIL=standard|full`. `full` بيضيف تفاصيل كل SQL وكل batch، للتشخيص من غير deploy. وباقي الوقت `standard`.
9. **السيرفر:**
   - تفعيل الـmetrics وscrape داخلي؛
   - أرشيف يومي مضغوط للـlogs في `/opt/rag-assistant/logs/` بحد حجم وأيام (يحترم أرضية الـ50 GiB، لأن الـdisk مشترك مع قاعدة الجامعة)؛
   - عرض عدادات الـtraces اللي وقعت.
10. **أدوات:**
    - **`tools/ops/request_timeline.py <request_id|job_id>`:** بيجمع timeline واحدة من صف الـDB، وسجلات كل الـservices، وسجلات Modal، ورابط LangSmith.
    - **`tools/ops/log_report.py --since 24h`:** الأخطاء حسب الخطوة والكود، وp50/p95 لكل خطوة، وأبطأ الطلبات.
    - **وsection في الـRUNBOOK.**
11. **اختبارات بتثبت القاعدة:**
    - **اختبار تعاقدي:** كل event وstage وphase وحقل في الكود موجود في الـallowlist؛
    - **ورحلات `api_flow`:** الموبايل، وRaven، والملف، والصورة، والفشل. وكل رحلة **لازم يطلع فيها كل الخطوات المتوقعة بنفس الـids**.

**البوابة:**
- كل الرحلات بتطلع timeline كاملة، وأي خطأ ليه سطر فيه الكود والخطوة ومكانه؛
- مفيش `application_log` فاضي، ولا `unknown`؛
- الـCPU لكل سؤال مازادش أكتر من 10% عن قبل.

### المرحلة 2: مجموعة الأسئلة الشاملة، وHarness² بقواعده
**2.1 المجموعة v2** (`tools/dev/harness_eval/cases_v2.json`، والنصوص الحقيقية في `.cache/harness/` برّه git). بتتجمّع من:
- **الملفات الموجودة:**
  - `cases.json` (201)؛
  - `eval_questions.json` (43 دور: 16 حقيقي و27 محجوز)؛
  - `turn_analysis_cases.json` (59)؛
  - `answer_replay_cases.json` (8، ومنها الـhistory المسموم `2304dd01`)؛
  - `ATTACHMENT-CLASSIFIER-CASES-20261110.json` (91)؛
  - WHO probe (30)؛
  - `test/evaluation/ophthalmology_*` (30 + 30 مجمّدة، ومعاها rubric بـ10 أبعاد)؛
  - `answer-eval-v0` (100، فيها `reference_answer`).
- **وبنشيل المكرر.**
- **كل أسئلة الطلاب الحقيقية من الإنتاج:**
  - قراية بس من `rag_chat_jobs` و`rag_mobile_assistant_turns`؛
  - وبالذات أي سؤال فشل، أو اتعاد توليده، أو اتعلّم `uncertain`، أو جاله رد اتشكى منه.
- **كل أنماط الفشل القديمة اللي مش في `cases.json`:**
  - loop، والوقف بعد المقدمة، والصدى، و«ok» بعد إجابة مقطوعة؛
  - الصورة المخترعة، و«الملف اللي بعته»؛
  - تأليف محتوى ملف، والنسخ الغلط للأكواد والأرقام؛
  - «عدّد كل…»، و«بالتفصيل»؛
  - العامية اللي بتقع في الـrerank؛
  - المتابعة اللي بتضيّع الموضوع؛
  - لغة الرد الغلط.
- **أنواع جديدة لحد ≥ 25 حالة لكل نوع:**
  - **المحتوى:** السؤال المركّب (2–4 أجزاء)، والأخطاء الإملائية، وكل لهجة (سوداني، ومصري، وفصحى، وإنجليزي، وخليط)؛
  - **الحوار:** المتابعة بإجابة سابقة من المساعد، وسؤال الملف أو المقرر كله، واسم الكتاب، وبرّه المادة، والتحيات، والكلام الغامض؛
  - **في Raven:** الأوامر، والـthreads؛
  - **الصور:** صورة ومعاها نص، وصورة من غير نص، وDICOM؛
  - **الملفات:** ملفات الطالب (PDF وDOCX وPPTX وTXT، عربي وإنجليزي، وممسوح ضوئيًا)، وأسئلة على دروس LMS في مقررات كتير (من الـ89 مقرر والـ406 ملف بتوعنا).
- **الصور:**
  - **أشعة المالك:** بعد ما **نخبّي الاسم والرقم** اللي عليها، وماتدخلش git.
  - **قاع العين وأشعة الصدر:** من datasets عامة. **الشروط:**
    - الترخيص CC BY أو CC0 أو public domain؛
    - التشخيص من خبرا لكل صورة، مش مستخرج آليًا من التقارير؛
    - المصدر NIH أو NLM، أو dataset منشور في ورقة علمية.
  - **التنزيل بإذن المالك** بالاسم والمصدر والحجم، وحوالي 40 صورة.

**2.2 التقسيم:**
- **dev:** للتطوير.
- **held-out:** حوالي 30%، ومجمّد.
- **unseen:** حوالي 60 سؤال جديد، بتتكتب **بعد** أول جولة، علشان مانكونش شفناها.

**2.3 أداة Harness² بقواعده** (الفجوات الحرفية من مراجعة `runner.py`):
- **H1: الـrunner يمشي في مسار الإنتاج نفسه.** يستدعي دالة الإنتاج بـjob synthetic في الذاكرة بدل ما يركّب المسار من جديد.
  - **الناقص النهارده:**
    - الـregeneration، و`truncate_loop`، و`foreign_script`؛
    - الـliteral guard الجديد؛
    - `_attachment_referenced` (الـlogprobs)؛
    - `COURSE_OUTLINE` و`include_page_kinds`؛
    - الـhistory والملخص؛
    - `files_attached`؛
    - الـpreflight.
  - **الـvariants:** تتطبّق بـenv overrides متحقق منها بدل الـmonkeypatch.
- **H2:** Propose، ثم Probe، ثم Compose، **قبل** أي كود.
- **H3:** الـsplits زي 2.2.
- **H4: الحكم.**
  - **الإجابة المرجعية:** Claude بيكتبها من نفس المقاطع، بوكلاء Claude في دفعات، ومن غير API مدفوع.
  - **الدرجات:** من 0 لـ2 على 6 بنود: الصحة، والتغطية، والاستشهاد، واللغة والمصطلحات، ومفيش تأليف، ومفيش تكرار. ونعيد استعمال الـrubric بتاع `ophthalmology_validation`.
  - **عينة بشرية للمالك.**
  - **مقاييس جديدة:** لغة الرد، والوقف بعد المقدمة، والصدى، والصورة المخترعة، وتغطية كل جزء، وصحة الاستشهاد.
- **H5 (L18):**
  - التشغيلة ماتبدأش من غير `ready`؛
  - وتقف وتتعلّم إنها مش صالحة لو أكتر من 2% من 10 حالات متتالية فشلت بسبب الـprovider؛
  - الـ503 يتسجّل `error` مش إجابة فاضية؛
  - ولكل حالة `started_at` والـcommit.
- **H6:** `--repeat 3` للمقاييس اللي ممكن تتهز (greedy مش batch-invariant).
- **H7:** `LESSONS.ar.md` يتحدّث بعد كل جولة، بالدليل والقياس.

**2.4 الجولات** (Propose، ثم Probe على dev، ثم Compose، وبعدها التحقق إن held-out ماتأذتش، وبعدها الكود)، على:
- **الدروس:**
  - L7/L16 (`2076764` يتقاس)؛
  - L14 (المعلومة قبل السؤال)؛
  - L15 (توضيح معنى السؤال جوه سطر التعليمات)؛
  - L17 (المصطلحات الإنجليزي من غير اسم عربي مخترع)؛
  - L10 في المسار الحقيقي؛
  - النسخ بالحرف للأكواد والأرقام.
- **السؤال المركّب:** حصة مقاطع لكل جزء، وفقرة لكل جزء، وتوليد تكميلي للجزء الناقص.
- **تحليل الرسالة v7:**
  - **حقول جديدة:** `search_query_ar`، و`medical_terms_en`، و`follow_up_topic`؛
  - **البحث:** بالأصلي والفصحى والإنجليزي، ومعاهم RRF؛
  - **«مش واضح»:** يجاوب بأرجح فهم ويسأل.
- **الاستشهاد بعد الإجابة** (بالـreranker).

**الهدف على held-out:**
- متوسط الحكم ≥ 1.7 من 2؛
- صفر تأليف، وصفر رفض ثابت؛
- Recall@5 ≥ 95%، ومفيش لهجة أقل من 92%؛
- السؤال المركّب ≥ 90%؛
- الأخطاء الإملائية ≥ 85%؛
- المصطلحات الإنجليزي ≥ 70%.

**قاعدة الوقف:** 4 جولات من غير تحسّن على held-out، فبنوقف ونكتب الفجوة بالأرقام (MedMO-8B ليه سقف).

### المرحلة 3: التعديلات (كود)
**3.1 الجودة:** اللي كسب في 2.4 بس، كل واحد بإعداد typed واختبار جنب الكود.

**3.2 السعة لـ3500 والـGPU نايم** (الحساب: الإقلاع البارد المقاس 175 ثانية، فالتفريغ لازم يخلص في حوالي 270 ثانية، يعني ≥ 13 سؤال/ثانية):
1. **أكتر من container:**
   - **فك القفل:** القفل في الكود، مش في الإعداد: `deployment.py:92-103`، و`prepare2.py:782-788,811-813`، ومعاهم التوثيق (`config.py:514-515`، و`query_path_inference/README.md:47`). القفل بيتشال، ويتحط مكانه حد أعلى بإعداد `RAG_QUERY_MAX_CONTAINERS_CEILING`، بالاختبارات.
   - **profile جديد `burst-3500`:** `max_containers` 4، و`min` 0، و`buffer` 0. وقيم SGLang والـlanes بتاعة `capacity-300` بعد القياس. **و`target_inputs`/`max_inputs` بالقياس**، علشان Modal يوزّع الطلبات على الـcontainers وماتتكدّسش على واحد.
2. **التوسع حسب الطابور (حاجة جديدة):**
   - **المشكلة:** النهارده الصحيان بيصحّي container واحد. والـautoscaler مش هيزوّد غير بعد ما الأول يصحى، وده 3 دقايق كمان تضيع.
   - **الحل:** الـdispatcher بيحسب `N = ceil(backlog / (μ × الوقت الباقي))`، ومحصور بين 1 والحد الأعلى. وبيبعت **تلميح توسّع** للـgateway، والـgateway بيوصّله لـfunction صغيرة CPU جوه نفس الـapp على Modal. الـfunction دي بتنادي `modal.Server.from_name(...).update_autoscaler(min_containers=N)` (اتأكدت من توثيق Modal). فالـN containers **بيصحوا مع بعض من أول ثانية.**
   - **لما الطابور يخلص:** `min=0`. ولو الإشارة دي ماوصلتش، **cron على Modal بيرجّعه لـ0 بعد انتهاء صلاحية التلميح**، فمفيش GPU يفضل شغّال بالغلط.
   - **الأمان:** مفيش Modal token على السيرفر. التلميح بنفس توقيع الـgateway، والـN محصور على السيرفر.
   - **الإعدادات:** `RAVEN_GPU_SCALE_ENABLED`، و`_MAX_CONTAINERS`، و`_QUESTIONS_PER_CONTAINER_PER_SECOND` (μ المقاس)، و`_DEADLINE_MARGIN_SECONDS`، و`_HINT_TTL_SECONDS`.
3. **تقليل الإقلاع البارد:**
   - **الوسيلة:** GPU memory snapshot. فيه مثال رسمي من Modal لـSGLang على Qwen3-8B FP8، ونموذجنا قريب منه.
   - **التشغيل:** ورا `RAG_QUERY_GPU_SNAPSHOT_ENABLED` (مقفول).
   - **الاعتماد:** بس لو الإقلاع نزل، والإجابات مطابقة في `answer_replay`، ومفيش أعطال.
4. **الـdispatcher:**
   - `RAG_JOB_DISPATCH_CONCURRENCY` و`RAG_CHAT_MAX_INFLIGHT`: من 24 لـ(N × سعة الـcontainer المقاسة)، حوالي 96–128. الـ24 لوحدها = 5 سؤال/ثانية = 700 ثانية للـ3500.
   - **D1 (unit of work):** من 90 استعلام و40 connection للسؤال، لأقل من 30 round trip. ده علشان مانحمّلش سيرفر قاعدة الجامعة بحوالي 2000 round trip في الثانية.
   - **cache لصلاحيات Frappe** في السؤال (6–9 نداءات live للسؤال النهارده): بمدة قصيرة بإعداد، وبنفس نمط cache التسجيل الموجود.
   - **replica تانية** لو الـCPU عدّى 70%. وCPU الـcontainer والـDB pool بالقياس.
5. **الـgateway:**
   - حد الدقيقة ≥ 6000؛
   - **الـbreaker:** ماعادش يعدّ رفض `max_inputs` (503 الطابور المليان) على إنه فشل في الـupstream، لأن النهارده 5 منهم بيقفلوه 30 ثانية؛
   - والميزانيات تتحسب لـN containers.
6. **الموبايل:** فرع `420e5ce` (long-poll وإشعار «خلص»)، والـRetry-After، وحالة الـauth في Redis (موجودين).
7. **أداة الحمل (P0، مش موجودة):**
   - **`tools/load/burst.py`:**
     - بيبني `AssistantMobileService` الحقيقي جوه container مؤقت؛
     - لـ3500 owner في نطاق `*.invalid`، في قنوات `mobile:`. والتسليم فيها `MobileStoredDelivery`، يعني من غير أي شبكة ولا Raven؛
     - كلهم يبدأوا في نفس اللحظة.
   - **أسئلة متنوعة فعلًا:** ≥ 1000 prompt مختلف (مقررات وصياغات وhistory)، بأطوال p50 وp90 وmax، علشان الـprefix cache مايحسّنش الأرقام بالغلط.
   - **وفيها:** حوالي 10% صور بأحجام حقيقية، وملفات طلاب مفهرسة قبلها، وأسئلة على الـ15 مقرر وملفات الجامعة.
   - **وجنبها:**
     - **تقرير زمن لكل job** من أعمدة الـDB (`accepted_at`، و`first_pre_dispatch_at`، و`generation_started_at`، و`completed_at`) ومن سطور `stage_end`؛
     - **قراية دورية لـ`/metrics`:** الـGPU (`sglang:num_running_reqs` و`num_queue_reqs` و`token_usage` والـlanes) من جوه الـgateway، والـgateway نفسه، و`check_modal_runtime_cost.py --json`، و`docker stats`، وMariaDB، وRedis؛
     - **زرار إيقاف:** بيفشّل الـjobs الوهمية المستنية؛
     - **مراقبة الطلاب الحقيقيين.**
   - **التنضيف بعد backup:** الـjobs، والـturns، والصور، والملفات، ونقط Qdrant الوهمية.
   - **LangSmith:** sampling للتست بإعداد، علشان الـ3500 مايتسجّلوش كلهم.
8. **صلاحيات الـowners الوهميين في الـdispatcher (تعديل أمني محدود):**
   - **actor للتقييم:** بيقبل owners في نطاق `*.invalid` بس، **ومقفول افتراضيًا** (`RAVEN_LOAD_TEST_ACTORS_ENABLED=false`)، **وبيتفتح وقت التست بس**، وبيتقفل ويتأكد إنه اتقفل بعده.
   - **ده آمن:** owner بنطاق `.invalid` عمره ما يطلع من الـauth الحقيقي (Frappe أو Raven).
   - **نداءات Frappe اللي التست بيعدّيها** (6–9 للسؤال): بتتقاس بالطالب التجريبي، وبتتحسب في التقرير.

### المرحلة 4: الاختبار المحلي الكامل (من غير GPU)
- الحزمة كاملة على MariaDB (الـ8 المعروفين بس)، و`api_flow`، والـratchet، و`test_no_phrase_detectors.py`.
- **دفعة 3500 محليًا بـGPU وهمي.** الوهمي بيقلّد زمن كل خطوة المقاس، والتشغيل البارد 175 ثانية، وN containers. والدفعة بتعدّي على:
  - القبول؛
  - الـdispatcher؛
  - الـlong-poll في الموبايل؛
  - الـinbox بـFrappe وهمي فيه 3500 قناة؛
  - الصور على disk؛
  - فهرسة ملفات بالتوازي.

  ومعاها `py-spy` لكل process.
- **البوابة:**
  - الـ3500 كلهم اتقبلوا؛
  - كلهم اتجاوبوا في الزمن المحسوب؛
  - صفر أخطاء؛
  - **100% من الـjobs ليها timeline كاملة بكل خطواتها** (المرحلة 1)؛
  - الـCPU لكل process تحت 70%.

### المرحلة 5: الـGPU قبل الرفع (مدفوع، بالليل بتوقيت الخرطوم)
**الطريقة:**
- **الكود الجديد بيتختبر من container مؤقت** من صورة الإصدار الجديد على السيرفر (`install_release` من غير activate، و`dcr <release>`). ده بيسمح نختبر على GPU الإنتاج وQdrant وبياناتنا قبل التفعيل.
- **ونشر Modal الجديد** (الـprofile وكود الـscale) **لازم يفضل متوافق مع `cdbecf5`** اللي شغال.

**الاختبارات:**
1. **قياس لكل موديل لوحده:** تحليل الرسالة، وسؤال المرفق، والـembedding، والـrerank، والتوليد، والصور. بحمولات حقيقية، ونقيس الـp50/p95 والـthroughput ومستوى الـlanes.
2. **container واحد:** open-loop من 2 لـ12 سؤال/ثانية، بالسؤال كامل. **الناتج:** μ الحقيقي بعد ModelLane.
3. **دفعة باردة:** الـGPU عند صفر، و3500 سؤال حقيقي متنوع. **بنقيس:**
   - زمن أول إجابة؛
   - زمن صحيان كل container؛
   - زمن التفريغ؛
   - الأخطاء؛
   - الذاكرة و`#queue-req`.
4. **حمل مخلوط على كل قوة الـGPU:**
   - أسئلة نص ومادة؛
   - صور (حوالي 10%)؛
   - رفع وفهرسة ملفات طلاب؛
   - إعادة embedding لملفات الجامعة؛

   كلهم في نفس الوقت.
5. **جولات Harness²** (المرحلة 2.4) على dev، وبعدين held-out وunseen.

**مراجعة كل خطوة:** جدول لكل خطوة فيه:
- الزمن (p50/p95)؛
- الأخطاء؛
- الجودة (recall، ودقة التحليل، والحكم)؛
- الهدف.

وأي خطوة أقل من هدفها بتتحسّن، وبنعيد القياس (حلقة، بنفس قاعدة الوقف).

**الأهداف المبدئية (warm، حمل عادي)** بتتراجع على خط الأساس بتاع 5.1:

| الخطوة | p95 |
|---|---|
| تحليل الرسالة | ≤ 1.5s |
| سؤال المرفق | ≤ 0.6s |
| embedding السؤال | ≤ 0.3s |
| Qdrant | ≤ 0.3s |
| الـrerank | ≤ 1.2s |
| التوليد | p50 ≤ 6s، وp95 ≤ 15s |
| التسليم | ≤ 1s |
| السؤال كله | p50 ≤ 8s، وp95 ≤ 20s |

**التقرير 1:** `design/review/load/PRE-RELEASE-REPORT-<date>.ar.md`.

### المرحلة 6: رجوع الحد لكل طالب
- `RAG_STUDENT_RATE_LIMIT_PER_WINDOW` يتشال من `.env.production`، فيرجع لـ10 كل 300 ثانية لكل طالب. ده بيتعمل مع الرفع.

### المرحلة 7: الرفع
- **الخطوات:**
  1. backup؛
  2. `build_release`، ثم rsync والـSHA256، ثم `install_release`؛
  3. وقف الـdispatcher، وبعدين اللي بيكتبوا؛
  4. `backup.sh --stop-writers`؛
  5. `--activate --semantic-tokenizer`؛
  6. الخدمات؛
  7. **الـdispatcher لوحده.**
- **Modal:** `prepare2 --profile <burst>` على `bdccoworking` (لو مااترفعش في المرحلة 5).
- **e2e كامل بالـpacer.**

### المرحلة 8: التحقق على السيرفر (end-to-end، بالليل)
1. **الدفعة:** 3500 طالب synthetic (`*.invalid`) بأداة `tools/load/burst.py` (3.2-7)، بكود القبول الحقيقي والـdispatcher الحقيقي. **ومن غير نشر على Raven.** والـGPU نايم في الأول. والـactor الوهمي بيتفتح وقت التست بس.
   - **بتتكرر 3 مرات:** باردة، وباردة تاني، ومخلوطة بصور وملفات.
   - **البوابة:** 3500 اتقبلوا، و100% اتجاوبوا في ≤ 480 ثانية من القبول، وصفر 5xx وOOM.
2. **الأسئلة كلها:** dev، وheld-out، وunseen، والصور، والملفات.
   - موزّعة على طلاب synthetic كتير، علشان كل واحد مايعدّيش 10 كل 5 دقايق.
   - **ومعاها اختبار الحد نفسه:** طالب بيبعت 11، فالـ11 بيترفض، وطالب تاني في نفس اللحظة بيتقبل.
3. **e2e بالطالب التجريبي:** الموبايل وRaven والصور والملفات.
4. **الحماية:**
   - **أي سؤال طالب حقيقي:** بيتسجّل زمنه، والدفعة بتقف لو استنى أكتر من 8 دقايق.
   - **سيرفر قاعدة الجامعة:** بنراقب الـCPU والـIO بتوعه (قراية بس)، والدفعة بتقف لو عدّوا حد بيتحدد من خط الأساس.
   - **بعد الدفعة:** صفوف الـsynthetic بتتمسح بعد backup.
5. **التقرير 2:** `design/review/load/SERVER-LOAD-REPORT-<date>.ar.md`.

### المرحلة 9: push
- `dev` و`main` على `https://github.com/bdcbiz/RAG-SYSTEM-MVP-UNI.git` صراحة، fast-forward، **من غير force**.
- المرآة الشخصية مابتتعملهاش push.
- **بعدها:** مقارنة الكود الشغال بـ`main`.

### المرحلة 10: المراجعة النهائية لكل طبقة، والـlogs
- **من 24 لـ48 ساعة سجلات حقيقية:** أداة تقرير الأخطاء (المرحلة 1) بتطلّع كل خطأ حسب الخطوة والكود والوقت، وأبطأ الطلبات.
- **كل خطأ:**
  - **السبب الجذري:** بروتوكول R؛
  - **الإصلاح والاختبار؛**
  - **الرفع:** بنفس الإجراءات، وبعده push تاني.
- **تقرير التحليل النهائي**، ومعاه تحديث CLAUDE.md.

## حدود اللي نقدر نثبته (بأمانة)
- **Frappe الجامعة** (الـauth بتاع الموبايل، وRaven) **مانقدرش نعمله load test.**
  - **بيتقاس:** بقراية واحدة، وبعدين بالحساب.
  - **الدفعة على السيرفر بتدخل من القبول، مش من الـHTTP بتاع الموبايل.** الـHTTP بيتختبر بالطالب التجريبي بس.
  - **خطاب لإبراهيم:** نسأله عن عدد الـworkers وأي `limit_req`.
- **GPU memory snapshot في Modal لسه alpha.** مابيتعتمدش غير بقياس ثابت وجودة مطابقة.
- **قراية الصور الطبية:** لو MedMO قراها غلط، ده سقف الموديل. بيتكتب بالأرقام، ومش بيتخبّى.

## التكلفة (تقدير، وبيتأكد من صفحة أسعار Modal)
- **السعر:** L40S حوالي $1.95 في الساعة لكل container.
- **التقدير:** Harness² (6–10 ساعة GPU)، والـload tests (8–12)، والتحقق على السيرفر (4–6). يعني **حوالي 20–30 ساعة GPU، أو $40–60**، والدفعات على 4 containers.
- `check_modal_runtime_cost.py` بـ`MODAL_PROFILE=bdccoworking` بعد كل جلسة.

## القرارات اللي بتتحدّث في CLAUDE.md
1. الـ8 دقايق بتشمل الإقلاع البارد.
2. L14: معلومة للموديل.
3. صور القياس.
4. دمج `420e5ce`.
5. الـpush على `main` بعد التحقق.
6. الـlog والتتبّع كقاعدة.

---

# خطة كل اللي لسه ماتعملش (2026-11-10)

## Context
- **طلب المالك:** خطة لكل حاجة اتأجلت أو ماخلصتش من إصدار 11-09، ومن شغل النهارده.
- **الوضع النهارده:**
  - **الإنتاج:** `843f604` على حساب Modal `bdccoworking`. الـe2e طلع 38/39، والحالة الوحيدة اللي فشلت هي حد الأسئلة.
  - **commits محلية مارفعناهاش:** `c549492` (سؤال المرفق المنفصل).
  - **شغل جاهز مالوش commit:** إصلاح عدّ الـ`uncertain` (`scr/DB/crud/jobs.py` ومعاه `test_jobs_queue_capacity.py`).
  - **رد مطوّر الموبايل:** اتكتب في `design/review/MOBILE-DEVELOPER-REPLY-FILES-20261110.ar.md`، ولسه ماتبعتش.
- **الهدف:** إصدار واحد نضيف يقفل النواقص الصغيرة، والعيوب اللي ظهرت، وبعده الشغل الأكبر على مراحل، وكل مرحلة بقياس.

## الترتيب اللي المالك حدده (2026-11-10)
1. **الموجة 0:** نشيل حد الـ10 أسئلة كل 5 دقايق **مؤقتًا**، طول ما بنشتغل ونختبر.
2. **أحسن أداء وأحسن features:** الموجة 1، والموجة 3، وبعدين مراجعة لكل اللي المالك طلبه (الموجة 4).
3. **Harness²:** نطوّر لحد ما الإجابة تبقى زي إجابة Claude اللي بنقارن بيها (الموجة 5).
4. **load test حقيقي على الـGPU** (الموجة 2، وبتيجي بعد الجودة).
5. **الموجة 6:** نرجّع الحد **لكل طالب لوحده** (10 كل 5 دقايق)، مش للسستم كله.

## الموجة 0: حد الأسئلة مؤقتًا
- **الحقيقة في الكود:**
  - الحد بيتعدّ **لكل طالب** (`count_student_questions_since` في `scr/DB/crud/jobs.py:1884`، بـ`owner_user_id`، للقناتين مع بعض، والأوامر مش بتتحسب).
  - مفيش حد للسستم كله في الـfeature دي.
  - الإعداد `RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW` (من 1 لـ1000)، و`RAVEN_STUDENT_RATE_WINDOW_SECONDS` (`scr/shared/question_rate_limit.py`).
  - **compose الإنتاج مابيعدّيش الإعداد ده**، فالـ10 الافتراضية هي اللي شغالة.
- **التعديل:** compose بيعدّي `RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW: ${RAG_STUDENT_RATE_LIMIT_PER_WINDOW:-10}` و`RAVEN_STUDENT_RATE_WINDOW_SECONDS: ${RAG_STUDENT_RATE_WINDOW_SECONDS:-300}` للـapi والـdispatcher والـraven-inbox.
  - ده بيدخل مع أول رفع (الموجة 1).
- **أثناء الشغل:** `RAG_STUDENT_RATE_LIMIT_PER_WINDOW=1000` في `.env.production`، ومعاه نسخة احتياطية. 1000 هو الحد الأقصى المسموح، يعني الحد عمليًا مقفول.
- **تنبيه:** طول المدة دي الطلاب الحقيقيين كمان من غير حد.

## المبادئ (زي كل مرة)
- **في كل تعديل:** إعدادات typed، واختبار جنب الكود، ومن غير قوايم كلمات، ومن غير ردود ثابتة في مسار الإجابة.
- **النسخ الاحتياطية:** حسب §9 قبل أي تعديل.
- **محليًا قبل أي رفع:** الحزمة على MariaDB (الـ8 المعروفين بس)، والـratchet.
- **الإنتاج:** backup قبل كل رفع، والـdispatcher لوحده. Modal بـ`prepare2 --profile production` على `bdccoworking`.

## الموجة 1: الإصدار الجاي (محلي، وبعدين رفع واحد)
**1.1 commit لإصلاح الـ`uncertain`** (المالك وافق على الإصلاح، والـcommit بموافقة الخطة دي).

**1.2 حذف الملف يبقى آمن لو اتكرر** (`composition.py` و`core.py`):
- **الأول:** نتأكد إن الطالب صاحب الملف، **قبل** حالة المسح. يعني `_require_resource_writer` في `core.py:1984` يفحص الملكية الأول.
  - **السبب:** النهارده طالب تاني ممكن ياخد إجابة مختلفة لملف بيتمسح، وده بيكشف إن الملف موجود.
- **بعد كده:** في `RequestStudentFiles.delete` (`composition.py:312`) نلقط `LibraryConflict` بكود `resource_being_deleted` قبل التحويل العام.
  - ملف بيتمسح بيرجّع `202 deleting`؛
  - ملف اتمسح خلاص بيرجّع `404`.
- **الاختبارات:**
  - حذف تاني بيرجّع 202؛
  - بعد ما المسح يكمل بيرجّع 404؛
  - طالب تاني بيرجّع 404 في كل حالة؛
  - وتحديث حالة `LibraryConflict("x")` في `test_composition.py:367`.

**1.3 رفع الدفعة يا كلها يا مفيش** (`routes.py:385`، و`files.py`، و`composition.py`):
- **دالة جديدة** في `StudentFileGateway`: `validate(filename, content_type, content)`. بيطبّقها `RequestStudentFiles` عن طريق `library_api._validate_file`، فمفيش نسخة تانية من القواعد.
- **في الـroute:** نقرا كل الملفات ونفحصها (`_read_file`، و`validate`)، **وبعدين** نعمل `stage` لكل واحد.
- **انقطاع في نص الدفعة** (عطل في المكتبة) بيفضل ممكن، وبيتحل بإعادة نفس `request_id`.
- **الاختبار:** ملف صالح ومعاه ملف مرفوض، فبيرجع 417 و`staged == []`.

**1.4 رسالة صح لتعارض `request_id`:** لو `LibraryConflict` جه من مفتاح مربوط بحمولة تانية، الرد يفضل 417، بس برسالة «request_id was already used with different files». بنميّزه بكود في `create_resource`، بنفس نمط `code=` الموجود.

**1.5 أمر `/عام`:** مفتاح `"عام": "clear"` في `_WORDS` (`assistant_commands.py:153`)، وتحديث جدول التوثيق أول الملف، وحالة في `test_every_spelling_of_a_command_parses`.

**1.6 C1: عدد الملفات الحقيقي في `TurnFacts`:**
- **المشكلة:** `_await_pending_files` (`raven_job_service.py:3248`) بيصفّر `pending_file_keys_json` قبل `_turn_facts` (السطر 1696).
- **الحل:** نحفظ `len(decode_pending_file_keys(...))` قبل استدعاء الانتظار (السطر 1534)، ونبعته لـ`_turn_facts(selection_json, files_attached=n)`.
- **الأثر:** حساب `missing_attachment` (السطر 2073) و`_attachment_referenced` مايدّوش معلومة «مفيش مرفق» لو فيه ملف اتبعت مع السؤال. بنعدّ الصور والملفات الاتنين.
- **الاختبار:** سؤال جاي مع ملف، فـ`files_attached=1`، ومفيش `MISSING_ATTACHMENT_FACT`.

**1.7 صورة من غير نص في Raven (B1):**
- **النهارده:** الرسالة بتتجاهل من غير ما الطالب يعرف (`inbox.py:877`، سبب `attachment`).
- **الحل:** رسالة `Image` (أو DICOM) لوحدها، **ومفيش رسالة نص في نفس `message_batch_id`**، بتبقى سؤال: الصورة، **ونص السؤال فاضي**.
  - **المسار:** `InboxQuestion` بيبقى `question_message_id` بتاعه = رسالة الصورة. ومعاه دالة `image_question_candidate` في `raven_source.py` بتثبت إن الصورة بتاعة الطالب (`_student_image_file`) من غير ما تطلب نوع Text.
  - **الشروط اللي هتتعدّل علشان تقبل نص فاضي لسؤال الصورة بس:**
    - `raven_job_contract.py:95`؛
    - `jobs.py:486`؛
    - `raven_native_source.py:268`؛
    - `raven_job_service.py:4097`.
- **لغة الرد:** لو مفيش نص، اللغة بتيجي من آخر رسالة نص للطالب في القناة، ولو مفيش يبقى عربي. ده إعداد `RAVEN_IMAGE_ONLY_DEFAULT_LANGUAGE=ar`.
- **الرسالة للموديل:** الصورة بس، زي الـmodel card (المسار الموجود `NativeLibrarySelection.for_images`).
- **الاختبارات:** صورة لوحدها بتبقى سؤال؛ وصورة ومعاها نص في نفس الـbatch مابتتكررش؛ ونحدّث `test_inbox.py:163`.

**1.8 الـe2e يمشي على قد حد الأسئلة:**
- ننقل `_Pacer` من `assistant_eval.py:179` لـ`assistant_e2e.py`، ونعيد تصديره من eval علشان مايبقاش فيه import دايري.
- **pacer واحد مشترك** بين `run_mobile` و`run_raven`، بيتعمل في `main`، وبيستنى قبل كل سؤال بيتحسب (حوالي 13).
- **كشف الـ429 / إشعار الحد:** بيتسجّل `RATE_LIMITED`، مش FAIL مبهم.
- **الاختبارات:** نحدّث `test/tools/dev/test_assistant_eval.py:103`.

**1.9 الرفع:**
- **السيرفر:** backup، و`build_release`، و`install_release`، ووقف اللي بيكتبوا، و`--activate --semantic-tokenizer`، والخدمات، وبعدين الـdispatcher لوحده.
- **مفيش Modal** (مفيش تعديل في كود الـGPU)، ومفيش migration.
- **بعد الرفع:**
  - e2e كامل؛
  - قراية إجابة سؤال الصورة اللي ماتبعتتش؛
  - قيمة `attachment_probability_permille` في السجلات لـ10 أسئلة عادية و4 صور ماتبعتتش (تجربة على الموديل).

**1.10 رد المطوّر:** نحدّث ملف الرد على السلوك الجديد (الدفعة كلها أو مفيش، و`DELETE` الآمن، والرسالة الجديدة)، وبمرجع الإصدار الجديد. **المالك هو اللي بيبعته.**

**1.11 push لـ`dev`** (bdcbiz)، بعد ما الإنتاج يتأكد.

## الموجة 2: سعة الـGPU (مدفوعة، بالليل، والمالك بيحدد المرحلة)
- **الرفع:** ModelLane والـprofiles `capacity-300` (موجودين محليًا) على `bdccoworking`.
- **القياس على مراحل:** 24، ثم 48، ثم 96، ثم 192، ثم 300، والـFP8 بـ`answer_replay`.
- **التقرير، وبعدين** نرفع `RAG_JOB_DISPATCH_CONCURRENCY` و`RAG_CHAT_MAX_INFLIGHT` من 24.
- **تنبيه Starter:** الرصيد المجاني قليل؛ المالك يتأكد من وسيلة الدفع قبل القياس.

## الموجة 3: المراحل 5–8 من خطة 11-09 (كل واحدة بقياس على حالات Harness²)
- **5:** تحليل الرسالة v7.
  - **حقول جديدة:** `search_query_ar`، و`medical_terms_en`، و`follow_up_topic`.
  - **البحث** بالأصلي والفصحى والإنجليزي، والتجميع بـRRF.
  - **«مش واضح»:** يجاوب بأرجح فهم، ويسأل سؤال توضيح قصير.
  - فحص الحروف الغريبة (L10)، والمقاطع المتكررة (L9).
- **6:** التقسيم لكل جزء.
  - بحث متوازي، وحصة مقاطع لكل جزء.
  - prompt بفقرة لكل جزء.
  - توليد تكميلي للجزء الناقص.
- **7:** آخر إجابة كاملة في الذاكرة، ومرساة المتابعة.
- **8:**
  - إشعار «خلص» (Redis pub/sub) بدل الـpolling؛
  - unit of work في الـdispatcher؛
  - `course` اختياري في الموبايل؛
  - الاستشهاد بعد الإجابة (1.2 القديمة)؛
  - L7: سؤال «الملف كله» يتجاوب من الفهرس.
- **محتاج قرار المالك قبلها:**
  - صور أشعة تشخيصها معروف (D10)؛
  - HEIC؛
  - ملف خاص من غير مقرر.

## الموجة 4: مراجعة كل اللي المالك طلبه
بنمشي على كل طلبات المالك من 11-05 لـ11-10، اللي في CLAUDE.md، وفي `REQUIREMENTS-RAG-NEXT-20261109.ar.md`، وفي `ALL-PROBLEMS-AND-UX-AUDIT-20261109.ar.md`.

**جدول:** الطلب، وحالته، والدليل من الإنتاج (job أو سجل)، واللي ناقص.

**الطلبات الأساسية:**
- الأوضاع التلاتة؛
- مفيش ردود ثابتة؛
- الصور زي الـcard؛
- الاختيار الحصري؛
- أي لهجة؛
- أكتر من سؤال في رسالة؛
- الإجابة مفصّلة بمراجعها؛
- مفيش «مش متاح».

**وأي نقص يدخل الموجات اللي قبل كده.**

## الموجة 5: Harness² لحد مستوى إجابة Claude
- **المرجع:** لكل حالة من حالات `tools/dev/harness_eval/cases.json` (201)، ومعاها مجموعة محجوزة جديدة (حوالي 60 بالعامية والفصحى والإنجليزي، وسؤال مركّب، ومادة، ومن غير مادة، وصورة)، **Claude في جلسة Harness² بيكتب إجابة مرجعية** من نفس المقاطع اللي MedMO بيشوفها.
- **الحكم:** Claude بيقارن إجابة MedMO بالمرجع حالة حالة، بمقياس ثابت من 0 لـ2 لكل بند:
  - الصحة العلمية؛
  - التغطية (كل الأجزاء)؛
  - الاستشهاد الصح؛
  - اللغة والمصطلحات؛
  - مفيش تأليف؛
  - مفيش تكرار.

  والأحكام بتتحفظ في JSONL، والمالك بيراجع عينة بشرية.
- **الحلقة:** Propose–Probe–Compose على الـharness (الـprompts، وتحليل الرسالة، والبحث، والـrerank، والـdecoding، والفحوص). كل تعديل بيتقاس على مجموعة التطوير، **ومابيتعتمدش غير لو المجموعة المحجوزة ماتأذتش**.
- **الهدف:** متوسط ≥ 1.7 من 2 على المحجوزة، وصفر تأليف، وصفر «مش متاح».
- **الحد:** 4 جولات من غير تحسّن، فنوقف ونكتب الفجوة بأمانة. ده لأن MedMO-8B ليه سقف، وده بيتقال للمالك بالأرقام.
- **التطبيق:** كل درس بيدخل الكود كتعديل typed بقياسه (نفس نمط L2 وL3 وL4)، ويترفع مع الموجة اللي بعدها.

## الموجة 6: نرجّع الحد لكل طالب
- `RAG_STUDENT_RATE_LIMIT_PER_WINDOW` يتشال من `.env.production`، فيرجع للـ10 الافتراضية (لكل طالب)، و300 ثانية.
- **إعادة تشغيل:** الـapi والـraven-inbox، وبعدين الـdispatcher لوحده.
- **اختبار:** 11 سؤال من الطالب التجريبي في 5 دقايق، فالـ11 بياخد 429 على الموبايل والإشعار على Raven. **وفي نفس الوقت** طالب تاني (حساب synthetic جوه الـdispatcher) بيتقبل، علشان نثبت إن الحد لكل طالب.

## التحقق (الموجة 1)
- **محليًا:** الحزمة على MariaDB (الـ8 المعروفين بس)، والـratchet (من غير `runner.py` بتاع Harness²، أو بعد ما ننقله لمكانه)، و`test_no_phrase_detectors.py`.
- **على الإنتاج:**
  - e2e بالـpacer 39/39؛
  - سؤال الصورة اللي ماتبعتتش من غير تشخيص ومن غير تكرار للسؤال؛
  - صورة من غير نص في Raven بتتجاوب؛
  - حذف الملف مرتين بيرجّع 202 والطالب التاني بياخد 404؛
  - دفعة فيها ملف مرفوض مابتحفظش حاجة؛
  - `check_modal_runtime_cost.py` بـ`MODAL_PROFILE=bdccoworking`.
- **CLAUDE.md وتقرير الإصدار:** بالنتايج.

---

# خطة تجربة الطالب: الأوضاع التلاتة، ورد مبني على المادة، وذكاء الرد (2026-11-09)

## Context
**طلب المالك:** نحل من الجذر كل المشاكل اللي اتجمعت. الطالب لازم يقدر:
- **يختار** ملف أو درس أو كتاب أو مادة، **والرد يبقى منها بس** ومعاه المرجع؛
- **مايختارش** حاجة، فالرد من الموديل بس **ومن غير أي سطر**؛
- **يبعت صورة** من غير أي اختيار، فتروح للموديل زي الـmodel card؛
- ياخد **رد ذكي** بيفهم العامية والغلط، **ويرد على كل الأسئلة** اللي في الرسالة.

**الأدلة:**
- `design/review/ALL-PROBLEMS-AND-UX-AUDIT-20261109.ar.md`: حوالي 40 مشكلة بأرقام سطورها، والأخطر 5 اتأكدت يدويًا؛
- `RAG-GROUNDING-DIAGNOSIS-20261109.ar.md`: من الإنتاج. من بعد إصدار 11-08، 6 بس من 12 سؤال على مادة اتجاوبوا منها، و2 الكود رمى إجابتهم، و4 خدوا «مالقيتش» ثابت؛
- `REQUIREMENTS-RAG-NEXT-20261109.ar.md`: البحث، وقرارات المالك.

**قرارات المالك المعتمدة:**
- **مادة ومفيش مقطع مناسب:** سطر قصير **قبل** الإجابة، وبعده الموديل من معرفته؛
- **اختيار المقرر:** بيشمل ملفات الطالب الخاصة في المقرر ده؛
- **الموبايل:** من غير `material` = `none`؛
- **Harness²:** المحرّر جلسة Claude Code منفصلة، وشغّالة (`harness2-eval`).

**المبدأ:** كل تغيير في السلوك:
- بإعداد typed (§11)؛
- واختبار جنب الكود؛
- وقياس قبل وبعد على حالات Harness² (`tools/dev/harness_eval/cases.json`) وeval السودانيين؛
- ومن غير قوايم كلمات (`test_no_phrase_detectors.py`).

**الحقائق البنيوية** (فيه صورة؟ فيه مادة؟ لغة الحروف؟) بتيجي من البيانات. **ومعنى كلام الطالب** بيحدده الموديل في مخرج منظم.

## المرحلة 0: شبكة القياس قبل أي تعديل
- **مقاييس جديدة في `tools/dev/harness_eval/`**، بالبناء على أداة الجلسة:
  - `grounded_rate`: سؤال على مادة، وإجابته مسنودة بمقطع؛
  - `refusal_rate`: أي نص رفض ثابت، أو «مالقيتش»؛
  - `part_coverage`: كل جزء في السؤال المركّب ليه فقرة؛
  - `Recall@5` حسب اللهجة؛
  - `foreign_script_rate`.
- **خط الأساس** من جلسة Harness² (201 حالة) بيبقى المرجع. ومفيش مرحلة بتتعتمد لو مقياس اتأذى.

## المرحلة 1: الإجابة ماتترماش، ومفيش رفض (أعلى أثر، من غير GPU جديد)
1. **فحص الأرقام بيشيل الاستشهاد، مش الإجابة** (`scr/stores/library/literal_grounding.py`):
   - **دالة جديدة** `unsupported_citation_claims(text, sources)`: بترجّع الجمل اللي فيها أرقام مش موجودة بالحرف في مقطعها، علشان تتشال **علامة `[S#]` من الجمل دي بس**.
   - **في `raven_job_service.py`** (حوالي 2299–2314): بدل `CITED_LITERAL_REFUSALS`، النص بيتعدّل والإجابة بتفضل. والقرار بيسجّل `literal_unsupported_count`.
   - **الإعداد:** `RAVEN_LITERAL_GROUNDING_MODE=strip|off` (افتراضي `strip`).
   - `CITED_LITERAL_REFUSALS` بيفضل للقراية بس (`is_canonical_cited_literal_refusal` للصفوف القديمة).
2. **الاستشهاد بعد الإجابة** (post-hoc attribution، من ALCE وRARR). ده بيحل D2: الإجابة اللي من المقاطع من غير `[S#]` كانت بتاخد «مالقيتش».
   - **الآلية:** بعد التوليد، لكل جملة (لحد `RAVEN_CITATION_ATTRIBUTION_MAX_SENTENCES`) بنقيس سند كل مقطع بالـreranker. ونعيد استعمال `score_citation_support` (`retrieval_context.py:729`)، و`scr/shared/citation_support.py` (`CitationSupportSettings`): مكالمة batch واحدة، حوالي 40 زوج.
   - **الجملة اللي سندها ≥ `RAVEN_CITATION_ATTRIBUTION_MIN_SCORE`** (بيتعاير على حالات Harness² المعلّمة، والبداية من حد الصلة 0.1) **وماعليهاش علامة** بتاخد علامة أعلى مقطع.
   - **الإعدادات:** `RAVEN_CITATION_ATTRIBUTION_ENABLED` (افتراضي true بعد القياس).
3. **منطق سطر المصدر** (`raven_job_service.py:2340–2410`، و`DB/schemas/native_library.py:134` `GENERAL_KNOWLEDGE_FOOTERS`):
   - **من غير مادة** (`library_context is None`): **مفيش أي سطر** (نشيل `kind="general"`).
   - **مادة، وفيه مقاطع اتستعملت** (علامة صالحة بعد البند 2): المراجع بس.
   - **مادة، ومفيش ولا مقطع عدّى الحد** (`no_context` حقيقي): **سطر قصير في الأول** (`MATERIAL_NO_MATCH_LEAD` جديد، في `assistant_commands.py`)، وبعده إجابة الموديل. السطر بيتحط في `apply_outside_sources_declaration` بـ`position="lead"`.
   - **مادة، والمقاطع موجودة، والإجابة مالهاش سند** (حتى بعد البند 2): إعادة توليد مرة واحدة بسبب `ungrounded`، بالقاعدة الموجودة (`_generate_answer`، بنفس شروط الوقت). ولو فضلت كده: السطر القصير والإجابة.
   - **الصورة والتحية:** من غير أي سطر، زي النهارده.
4. **نشيل الرد الثابت `MATERIAL_NOT_FOUND`:**
   - **فرع `material_not_found`** (`raven_job_service.py:1836–1862`) يتشال. وحالة `no_context` تمشي في البند 3.
   - **`refers_to_selected_material`** مابقاش بيوجّه، وبيتشال من الـschema في المرحلة 5.
   - `MATERIAL_NOT_FOUND` بيفضل في الـallowlists للصفوف القديمة بس.
5. **الـprompts تتكتب من جديد قصيرة**، وكلها في `scr/shared/prompts/`. ومتقاس إن MedMO بيتجاهل الـsystem الطويل، فالقواعد في رسالة المستخدم.
   - **v12 لمسار المادة** (`answer.py`):
     - «جاوب من المقاطع، واستشهد بـ[S#] بعد كل معلومة منها، وفصّل»؛
     - «لو جزء من السؤال مالوش مقطع، جاوبه من معرفتك الطبية في فقرة لوحده من غير استشهاد»؛
     - **نشيل:** «abstain»، و«if unsure say so»، و«أجب بإيجاز»، و«ignore the excerpts»، و«answer only this request».
   - **مسار من غير مادة** (`raven-native-answer-v3`): مساعد طبي وعام، **أي موضوع**، بلغة السؤال، ومفصّل، ومن غير ذكر مصادر.
   - **`outside.py`:** نشيل «say … does not contain» و«briefly».
   - **`style.py`:** قاعدة اللغة بس. و«(No image was sent…)» بتتحط **بس لما** `refers_to_attachment` تبقى true من غير صورة (بند D7).
   - **الـversions بتطلع، والقديمة تفضل في الـallowlists.**
   - **النصوص النهائية بتتاخد من أحسن نتيجة في Harness²** (Propose–Probe–Compose)، مش من التخمين.

**الملفات:** `literal_grounding.py`، و`answer_contract.py`، و`raven_job_service.py`، و`native_library.py`، و`assistant_commands.py`، و`prompts/{answer,outside,style,_render}.py`، و`citation_support.py`.

**الاختبارات:**
- الحالتين (11:13 و11:17) بيتجاوبوا، وصفر `CITED_LITERAL_REFUSALS` في المخرجات؛
- إجابة من غير علامات بتاخد علامات بالـattribution؛
- من غير مادة = من غير سطر؛
- `no_context` = سطر قصير في الأول وبعده إجابة.

## المرحلة 2: الأوضاع التلاتة والاختيار
**نموذج الحالة** (`scr/DB/schemas/course_selection.py`، `CourseSelectionState`): **الاختيار حصري**. الأمر الجديد بيستبدل كل اللي قبله، وده ثابت (invariant) بيتحقق في `__post_init__`: واحد بس من (`selected` لوحده، أو `lessons`، أو `files`، أو `books`) غير فاضي.

1. **أوامر Raven** (`assistant_commands.py`):
   - **`_transition`:** `/درس` بيصفّر `files` و`books`، و`/ملف` بيصفّر `lessons` و`books`، و`/كتاب` بيصفّر `lessons` و`files` (A2).
   - **`/عام`:** alias لـ`/الغاء`.
   - **كل اختيار بيرد بسطر حالة بالاسم:** «هجاوبك من: …».
   - **نذكر `/كتب` في `_LIST_FOOTER`.**
   - **القوايم بصفحات:** `/دروس 2`، و`/ملفاتي 2`، و`/كتب 2`، بإعداد `RAVEN_MENU_PAGE_SIZE` (بدل القص عند 50/40، A6).
   - **`/امسح` بيعرض القايمة الجديدة بعده** (A7).
2. **الـthread بيورث الحالة كلها** (`jobs.py:873–896` `_seed_thread_course_selection`): نسخة كاملة من `CourseSelectionState` (الاختيار والمراجع)، مش `selected` بس (A1).
3. **زر الـLMS** (`jobs.py:790، 816، 825`): `preselect_course` و`clear_preselected_course` بيصفّروا `lessons` و`files` و`books` (A4).
   - **ومادة فيها أكتر من 50 فصل:** الزر بيمشي في نفس مسار تحقق `/مادة`. المقرر الكامل من غير قايمة فصول، فمابيطلعش `_SELECTION_TOO_LARGE` (A6).
4. **ملف اتمسح أو فشل:** عند حل الاختيار (`raven_chat_service.py:2346`، و`raven_job_service.py:3436`) بيتشال من الحالة، **ويتقال اسمه** في سطر، والسؤال يكمّل باللي فاضل أو بالوضع العام (A8).
5. **ملخص المقرر** (`raven_job_service.py:1698، 2819`) محصور في الاختيار (A5).
6. **ملفات الطالب في سؤال المقرر** (`management.py:627`): حدها منفصل عن حد الفصول، بإعداد `RAVEN_LIBRARY_COURSE_PRIVATE_FILES_MAX` (C7).
7. **الموبايل** (`assistant_mobile/contract.py`، و`service.py`، و`composition.py`):
   - من غير `material` = `none` (قرار).
   - **`course` اختياري** لما `material=none` أو فيه صور. والمحادثة العامة بتاخد قناة `mobile:<site>:<owner>:general:<conversation>` (`scr/shared/mobile_channel.py`)، علشان كل محادثة يبقى ليها تاريخها.
   - **حقل `books`:** كتب مكتبة الكلية المنشورة. والـendpoint `GET /v1/assistant/courses/{course}/books` بيعرضها (A9).
   - **الرد بيرجّع `scope`:** اللي اتجاوب منه فعلًا.
   - **«no_sources» بيبقى أسباب محددة:** `over_limit` و`withdrawn` (B14 في التقرير).
   - **ده تغيير في العقد.** ملف للمطوّر بيتكتب قبل الرفع.

**الاختبارات:**
- **في `test/scr/integrations/test_assistant_commands*`:** كل انتقال بين الأوضاع.
- **في `test_jobs.py`:** الـthread بيورث، والزر بيصفّر.
- **على MariaDB:** البحث ماطلعش مقطع من برّه الاختيار. نعيد استعمال فحص الفلتر في `hybrid_qdrant.py:447–499`، ونضيف حالة لكل وضع.

## المرحلة 3: الصور زي الـmodel card
1. **مسار رؤية لوحده** في `raven_job_service.py`، بيتنفّذ لما `selection.images` غير فاضي:
   - **مفيش بحث، ولا مادة، ولا ذاكرة** (B3، B5).
   - **الرسالة:** `[{"role":"user","content":[صور…, نص]}]` (`_gateway_chat_message` في `raven_chat_service.py:1890` مستعملة زي ما هي)، **ومن غير system** (نشيل `EDUCATIONAL_FREE` و`SOURCE_FREE_SYSTEM` من المسار).
   - **Sampling الـcard** كإعدادات typed: `RAVEN_IMAGE_TEMPERATURE=0.7`، و`_TOP_P=0.8`، و`_TOP_K=20`، و`RAVEN_CHAT_IMAGE_MAX_NEW_TOKENS=1024`. **ومن غير** `repetition_penalty` أو decoding guard الخاصين بالنص.
   - **من غير** `IMAGE_EDUCATIONAL_DECLARATIONS` (B7).
   - **الـversion:** `raven-native-image-v6`، والـallowlists بتفضل.
2. **نشيل بوابة المادة:** `IMAGE_NEEDS_COURSE` و`image_needs_course` من `raven_native_source.py:337–358` و`raven_chat_service.py:2367، 2391` (B2).
3. **صورة من غير نص في Raven** (`inbox.py:877–884`):
   - رسالة صورة **من غير** نص في نفس الـbatch، بعد `RAVEN_POLL_SETTLE_SECONDS`، بتبقى سؤال **بنص فاضي**.
   - المسار بيبعت الصورة لوحدها، وده بيطابق الـcard: الصورة، وبعدها نص لو موجود.
   - **ولو النص جه في رسالة بعدها** جوه نافذة الـsettle، بيتربط بيها (B1).
4. **صورة مرفوضة:** HEIC، وDICOM مضغوط، وأكبر من الحد.
   - `ImageInputRefused` بيبقى إشعار برسالة سببه (`image_unreadable_<reason>` في `SKIP_NOTICES`)، بدل ما يتجاهل (B5).
   - **HEIC:** إضافة `pillow-heif`، بنسخة مثبّتة وفحص الترخيص، **بقرار المالك** (B9).
5. **DICOM بالـmagic** (`DICM` عند البايت 128) بدل الامتداد، في `frappe_rest/parsing.py:88`. والإطار المختار بيتقال في الرد (B6).
6. **التجهيز:**
   - **يفضل:** `smart_resize` بنفس معادلة الـprocessor (اتقاس فرق 0) وPNG lossless.
   - **قرار للمالك:** EXIF transpose. الـprocessor مابيعملوش، بس من غيره صورة الموبايل بتوصل مقلوبة. **التوصية:** يفضل.
   - **Cache بالـsha256** علشان الصورة ماتتجهّزش 3 مرات (B8).
7. **الموبايل:** صورة من غير `course`، ومن غير `question` (`contract.py:199–200`).

**الاختبارات:**
- الـpayload بالظبط (صور ثم نص، ومفيش system، والـsampling)؛
- صورة من غير نص؛
- صورة مع مادة مختارة بتتجاهل المادة؛
- إشعار HEIC؛
- DICOM من غير امتداد.

## المرحلة 4: ملفات الطالب
1. **عدد الملفات الحقيقي في `_turn_facts`** (`raven_job_service.py:924`): من `pending_file_keys` بتاع الـjob. وبوابة `attachment_missing` بقت للصور بس (C1).
2. **سؤال جاي مع ملف = الملف ده بس** (`native_library.py:656` `widen_selection_with_files`): الملفات المرسلة **بتستبدل** الاختيار للسؤال ده، والـepoch جديد (C2).
3. **بعد «✅ جاهز»:** الملف بيتختار لوحده كنطاق المحادثة (`RAVEN_FILE_READY_SELECTS=true`)، ومعاه سطر «هجاوبك من الملف ده؛ /عام للرجوع» (C3).
4. **الملفات المعلّقة في قاعدة البيانات بدل الذاكرة:** نستعمل `rag_library_jobs` وحالة الـintake الموجودة (`InboxFileIntake.state`)، بدل `_pending_files` في الـprocess. **وأي ملف معلّق بعد المهلة** رده بيتعدّل لـ«❌ اتأخر… ابعته تاني» (C5).
5. **ملف من غير مادة:** إشعار صحيح بدل «أعد صياغة السؤال» (C4).
   - **حفظ ملف خاص من غير مقرر** بيحتاج نطاق شخصي في المكتبة، **وده مؤجّل لقرار المالك.**
6. **الموبايل** (`files.py`، و`composition.py:251`):
   - السؤال على ملف لسه بيتجهز بيستنى بـ`file_staging`، تحت نفس الـdeadline؛
   - القايمة فيها سبب الفشل؛
   - و`replace_file_id`.

## المرحلة 5: الفهم (أي لغة ولهجة) والمتابعة
1. **تحليل الرسالة v5** (`scr/shared/prompts/turn.py`، والـschema `raven_turn_analysis_v3`). **محتاج Modal redeploy للـallowlist.**
   - **حقول جديدة:**
     - `search_query_ar` (فصحى واضحة)؛
     - `search_query_en` (موجود)؛
     - `medical_terms_en`؛
     - `follow_up_topic` (موضوع المحادثة من آخر جولتين، مش آخر رسالة بس، F2)؛
     - `sub_questions[]`، كل جزء بنصه الإنجليزي (لحد 5).
   - **نشيل:** `refers_to_selected_material`.
   - **سبب فشل التحليل** (2 من 12): نقيس الأول من السجلات (timeout ولا قص `max_tokens` 384).
     - **الحل:** `RAVEN_TURN_ANALYSIS_MAX_TOKENS` بالحساب (5 أجزاء × الطول + الحقول)، والـtimeout بالقياس، ومحاولة واحدة تانية على JSON بايظ.
     - **مع `json_schema` (constrained decoding)** الـJSON مابيبوظش غير لو اتقص. ده نقيسه.
2. **البحث:**
   - **`both` يبقى 3 أسئلة:** الأصلي، والفصحى، والإنجليزي.
   - **وكل واحد بـrerank على نفس لغته.** نعيد استعمال `ExtraRetrievalQuery` (`retrieval_context.py:2333`).
   - **التجميع:** RRF، وبعدين حد الصلة.
   - **HyDE** (`hypothetical_answer_en` في نفس المكالمة) تجربة في Harness² الأول.
3. **مسار «مش واضح»** (`_turn_route`، و`prompts/social.py`): **مابيرجّعش سؤال بس**.
   - بيجاوب بأرجح فهم، ويقفل بسؤال توضيح قصير.
   - و`clarify` الصريح بيبقى بس لرسالة مالهاش محتوى.
4. **فحص الحروف الغريبة** (`answer_quality.py`):
   - `foreign_script`: حروف من كتابة مش عربي ولا لاتيني، بنطاقات Unicode (حقيقة بنيوية، مش قايمة كلمات).
   - **الإجراء:** بتبقى سبب إعادة توليد (greedy).
5. **`truncate_loop`:** نستثني السطور القصيرة والعناوين من مفتاح التكرار (D9).

## المرحلة 6: أكتر من سؤال في رسالة واحدة (الأسرع: التقسيم من مكالمة التحليل، يعني صفر مكالمة زيادة)
1. **التفعيل:** `RAVEN_LIBRARY_DECOMPOSITION_ENABLED=true` بعد القياس، و`RAVEN_TURN_SUB_QUESTIONS_MAX=5`.
2. **البحث لكل جزء بالتوازي** (`asyncio.gather` جوه `assemble`):
   - rerank على نص الجزء ونصه الإنجليزي؛
   - حصة `RAVEN_LIBRARY_SUB_QUESTION_KEEP` لكل جزء (2–3)، وسقف كلي `_DECOMPOSED_KEEP_MAX` (8–10)؛
   - نشيل المكرر؛
   - **وجيران للأسئلة الإضافية كمان** (`retrieval_context.py:1553`).
   - المرجع: Ammann et al. 2025، الأصلي + الأجزاء + rerank.
3. **الـprompt** (v12):
   - الأجزاء مترقّمة في رسالة المستخدم، و«جاوب كل سؤال في فقرة بعنوانه، بمراجعه»؛
   - **ومقاطع كل جزء متجمّعة تحت رقمه.**
4. **فحص التغطية** (حقيقة بنيوية: عدد الفقرات المترقّمة):
   - **لو جزء ناقص:** توليد تكميلي لـ**الجزء الناقص بس**، تحت نفس شروط الوقت.
   - **قص التكرار** مابيقصّش بعد عنوان جزء.

## المرحلة 7: الذاكرة
- **آخر إجابة للبوت بتدخل كاملة** (`RAVEN_HISTORY_LAST_ANSWER_FULL=true`)، والأقدم مختصرة (80 كلمة) زي النهارده (F1).
- **المتابعة:** المرساة بتبقى `follow_up_topic` من المرحلة 5 (F2).

## المرحلة 8: باقي الأداء
1. **إشعار «خلص» بدل الـpolling:**
   - **الإرسال:** الـdispatcher بيبعت `job_done:<job_id>` على Redis pub/sub **بعد commit** الحالة النهائية.
   - **الاستلام:** `_wait` في `assistant_mobile/service.py` بيشترك وبيستنى بـtimeout، والقراية من قاعدة البيانات تفضل هي الحَكَم.
   - **long-poll اختياري للتطبيق:** `GET turns/{id}?wait=25`.
2. **unit of work في الـdispatcher:** session لكل مرحلة في `raven_job_service.py`. والهدف أقل من 30 round trip للسؤال (القياس بـ`test_90_capacity_bench.py`).
3. **عدد workers الـapi:** بالقياس. وB3 (الـcache المشترك) خلّاه ممكن.
4. **المراحل 2–4 بتاعة تقرير السعة:** مدفوعة، على الإنتاج، بموافقة.

## التحقق النهائي (معايير القبول)
- **محليًا:**
  - `make ci`؛
  - الحزمة على MariaDB (الـ8 المعروفين بس)؛
  - الـratchet ≤ 254؛
  - الملفات الجديدة في `non_rag_inventory`؛
  - `test_no_phrase_detectors.py` عدّى.
- **على حالات Harness² (201) وeval السودانيين، قبل وبعد:**

| المقياس | الهدف |
|---|---|
| رفض ثابت | **0** |
| `grounded_rate` | ≥ 90% |
| تغطية الأجزاء | ≥ 95% |
| Recall@5 للعامية | ≥ 85% |
| حروف غريبة | 0 |
| Recall@5 الكلي وصحة الإجابات | **مايقلّوش** |

- **الإنتاج** (لما المالك يحدد المرحلة):
  1. backup؛
  2. Modal redeploy (schema التحليل، وsampling الصور)؛
  3. الإصدار، وبعدين الـdispatcher لوحده؛
  4. `assistant_e2e.py --images --raven`، ومعاها حالات جديدة للأوضاع التلاتة.
- **ملف لمطوّر الموبايل** بالعقد الجديد قبل الرفع: `material` الافتراضي `none`، و`course` اختياري، و`books`، و`scope`، و`Retry-After`.

## تعليمات التنفيذ من المالك (2026-11-09، 18:30 بتوقيت القاهرة)
- **بعد التستات وأحسن نتيجة:** الرفع على السيرفر، وتشغيل التستات هناك.
- **لو فلوس Modal خلصت:** نحوّل على حساب `ali-abdelhamid-ali`.
- **الحد:** الساعة 23:00 بتوقيت القاهرة. الماك هيقف 24:00.
  - لو الساعة 23:00 والشغل مخلصش: نخلّص اللي في إيدنا بأحسن شكل، ونرفع.

**مبدأ إضافي من المالك: مفيش ردود ثابتة (hard-coded) للطالب في حالات الإجابة.**
- **الكود بيحدد الحقيقة البنيوية** (مفيش مقطع عدّى الحد، أو مفيش صورة وصلت، أو الملف بيتجهز)، **وبيديها للموديل جوه الـprompt**.
- **والموديل هو اللي بيكتب الرد**: مثلًا جملة قصيرة بلغة الطالب إن المادة مافيهاش ده، وبعدها إجابته.
- **يعني:**
  - `MATERIAL_NOT_FOUND`، و`IMAGE_NOT_ATTACHED`، و`IMAGE_NEEDS_COURSE`، و`CITED_LITERAL_REFUSALS`، والـfooters الثابتة **بتتشال من مسار الإجابة**؛
  - **و«السطر القصير» في حالة `no_context`** بقى تعليمة للموديل في الـprompt (`no_match` fact)، **مش template**.
- **اللي بيفضل ثابت:**
  - **بيانات بنيوية:** قوايم الأوامر، وأرقامها، وأسماء الملفات المختارة؛
  - **رسايل التشغيل** اللي مفيش فيها سؤال للموديل أصلًا: الطابور، وحد الأسئلة، والعطل.

**النطاق الليلة** (بالأثر، وفي حدود الوقت):
1. **المرحلة 1:** 1.1 و1.3 و1.4 و1.5. والـprompts بتتعدّل بالحذف والإضافة بس، ومن غير إعادة كتابة كاملة.
   - **1.2** (الاستشهاد بعد الإجابة) **بيتأجل**، لأنه محتاج معايرة.
2. **المرحلة 3:** شيل البوابة، ومن غير system، وsampling الـcard، ومن غير بحث، ومن غير الجملة الثابتة. وصورة من غير نص في Raven لو الوقت سمح.
3. **المرحلة 2:**
   - اختيار حصري (A2)؛
   - الـthread بيورث كله (A1)؛
   - الزر بيصفّر (A4)؛
   - `/عام`؛
   - الموبايل من غير `material` = `none` (A10).
4. **المرحلة 4:** C1 وC2.

**بعدهم:**
- الحزمة على MariaDB، والـratchet؛
- commit محلي؛
- **الرفع:** backup، والإصدار، و`originals-init` للـvolume الجديد، والـdispatcher لوحده؛
- `assistant_e2e`.

**تأجيلات الليلة:**
- **Modal redeploy:** الـGPU يفضل على كوده الحالي. وتزامن التطبيق يفضل في حدود سعة الـGPU المقاسة (24) عن طريق الـenv، لحد قياس ModelLane.
- **المراحل 5–8.**

## قرارات المالك المطلوبة جوه الخطة
1. **EXIF transpose للصور:** يفضل؟ (التوصية: أيوه.)
2. **إضافة `pillow-heif`** لصور الآيفون؟
3. **ملف خاص من غير مقرر** (نطاق شخصي في المكتبة): دلوقتي ولا بعدين؟
4. **ترتيب التنفيذ:** المراحل 1، ثم 2، ثم 3، ثم 4، ثم 5، ثم 6، ثم 7، ثم 8، وكل مرحلة بـcommit محلي.

---

# خطة السعة: container واحد يستحمل 300 سؤال في نفس اللحظة (2026-11-09)

## Context
**طلب المالك:** كل الكود يتكيّف إن الـcontainer الواحد يستحمل 300 شخص.

**إجابات المالك على أسئلتي:**
- **الهدف:** 300 سؤال مبعوتين في نفس الثانية يتقبلوا ويتجاوبوا كلهم، من غير أخطاء ولا رفض. اللي في آخر الطابور مسموح يستنى، والمتوقع لآخر إجابة حوالي 1–3 دقايق.
- **كود الـGPU:** مسموح نعدّل فيه للهدف ده، **بقياس قبل ما نعتمد أي تغيير**. ده بيستثني قرار 11-08 («الـGPU يفضل زي ما هو») للحتة دي بس.

**المقاس النهارده** (قراية بس: سجلات Modal بتاعة 11-08 وتقرير الإصدار §7):
- **الـKV cache على L40S:** 165,882 token بـbf16 (K = 11.39 GB، وV = 11.39 GB). وفضل للـBGE والـreranker 10.4 GB.
  - `mem_fraction_static=0.75`، و`max_running_requests=32`، و`cuda_graph_max_batch_size=32`.
- **حجم الطلب الحقيقي** (سجلات eval السودانيين، 150 طلب):
  - context p50 = 790 token (فيها مكالمات تحليل الرسالة)، وp90 = 3,118، وmax = 5,641.
  - **سؤال إجابة كامل حوالي 3–5 آلاف token.**
- **النتيجة:** في نفس الوقت بيتولّد حوالي 40 إجابة بـbf16، وحوالي 80 بـFP8 KV. **الـ300 كلهم مايقدروش يتولّدوا في نفس اللحظة على L40S واحد.** الحل إن الباقي يستنى **جوه طابور منظّم**، مش إنه يترفض.
- **الـcontainer النهارده:**
  - بيوصل لـ24 متزامن بـ5 أسئلة في الثانية وp95 = 8 ثواني.
  - **فوق كده بيقع الـembedding والـreranker بـRuntimeError**، والتوليد مش هو السبب.
  - **السبب في الكود:** `QueryGpuExecutor` (`scr/gpu_modal/query_path_inference/providers.py:199`) بيشغّل لحد 200 thread بتنادي `encode`/`compute_score` على **نفس الموديل ونفس الـtokenizer** في نفس الوقت (`gpu_semaphore=200`، و`thread_pool_size=200`). والـmicro-batcher الموجود (`_EmbeddingMicroBatcher`، ‏272) مقفول، وبيغطي query embedding بس.

**حدود العدد في الطريق كله:**
| الطبقة | الإعداد | الحالي |
|---|---|---|
| الـdispatcher | `RAVEN_JOB_DISPATCH_CONCURRENCY` | 2، و**الكود بيرفض أكتر من 2** (`raven_job_service.py:607`) |
| عميل التوليد | `RAVEN_CHAT_MAX_INFLIGHT` | 2 (literal في `infrastructure/production/compose.yml:127`) |
| الطابور | `RAVEN_JOB_GLOBAL_QUEUE_LIMIT` | 120 (`compose.yml`) |
| الـgateway | `GATEWAY_POOL_MAX_INFLIGHT`، و`_MAX_INFLIGHT_CHAT/EMBEDDING/RERANK`، و`_MAX_INFLIGHT_REQUESTS`، و`_POOL_QUEUE_MAX_WAITERS`، و`_RATE_LIMIT_REQUESTS_PER_MINUTE` | 8، و6/8/8، و32، و16، و120 (كلهم env، ومفيش حد في الكود) |
| Modal | `max_inputs` / `target_inputs` / `max_containers` | 48 / 32 / 1 |
| SGLang | `max_running_requests`، و`cuda_graph_max_batch_size`، و`kv_cache_dtype`، و`mem_fraction_static`، و`schedule_policy` | 32، و32، وauto (bf16)، و0.75، وfcfs |
| الـembedding والـrerank | `gpu_semaphore`/`thread_pool_size`، و`max_queue_depth` | 200/200، و64 |
| خيوط الـdispatcher | anyio الافتراضي، **40 thread** لكل شغل blocking (42 مكان). الـretrieval بيمسك الـthread لحد 60 ثانية، فبيجوّع نداءات الـDB | مفيش إعداد |
| تسليم الإجابات | loop **واحد** بيسلّم إجابة ورا التانية (`raven_job_service.py:4088، 4135-4149`) | مفيش إعداد |
| بوابة الـGPU | فحص blocking لـ`gpu-control` بياخد 2 ثانية قبل **كل** claim (`raven_job_service.py:4122`) | — |
| قبول الأسئلة | أقفال من غير انتظار، وbackoff من 0.02 لـ0.4 ثانية (`raven_job_service.py:409، 770-790`)، فدفعة 300 بتطلّع `RavenJobQueueFull` (503) غلط | — |
| حد الـrerank | `RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS=20` (أقصاه 60)، ومفيش بديل لو فشل | 20 |
| طابور الـgateway | `GATEWAY_POOL_QUEUE_WAIT_SECONDS=0.05`، يعني لو الـpool مليان الطلب بيترفض فورًا. والـhttpx فيه 100 connection افتراضي (`gateway/app.py:967`) | — |
| الـinbox | **ماشي واحد واحد**: قبول وبعدين «⏳» لكل رسالة (`inbox.py:564-570`). يعني 300 سؤال = 300+ نداء لـFrappe ورا بعض | `FRAPPE_REST_POOL_SIZE=10` |
| الموبايل | التحقق من التسجيل في المقرر بيكلّم Frappe مع **كل** سؤال من غير cache (`assistant_mobile/composition.py:183`). و`ASSISTANT_MOBILE_FAILED_AUTH_PER_MINUTE=20` لكل IP، و**`ASSISTANT_MOBILE_CLIENT_IP_HEADER` فاضي**، فكل الطلاب ورا الـproxy بيبانوا IP واحد | — |
| الـcontainers | MariaDB `--max-connections=120`. والـapi: process واحد، و2 CPU، و2 GB. والـdispatcher: 1 CPU، و1 GB، و`pids_limit 256`. وRedis: `maxmemory 200mb` بـnoeviction | `compose.yml` |

## المبدأ
- **كل طبقة تقبل الـ300، وتحوّلهم لطابور منظّم قدام المورد الحقيقي.** المورد ده هو الـGPU: الـKV cache للتوليد، ومكالمة batch واحدة للـembedding والـrerank.
- **مفيش طبقة ترفض بـ429 أو 503** قبل ما الطلب يستنى وقته (الـdeadline بتاع 8 دقايق من القبول يفضل زي ما هو).
- **كل رقم إعداد typed وليه مصدر قياس** (CLAUDE.md §11)، ومفيش حد مكتوب في الكود.

## المرحلة 1: الـGPU (أعلى أثر؛ تعديل كود الـGPU مسموح للهدف ده)
**1.1 نعرف اسم الخطأ قبل ما نصلّحه (بروتوكول R).**
- `_call_provider` (`http_server.py:806`) بيسجّل اسم الـclass بس. نضيف **كود سبب من enum ثابت** بيتحدد من رسالة الاستثناء جوه السيرفر: `already_borrowed`، `cuda_oom`، `cuda_error`، `other`.
- ده من غير نص الطالب ومن غير رسالة حرة، فقاعدة الخصوصية بتفضل زي ما هي.
- اختبار: كل رسالة معروفة بتطلع الكود الصح، والرسالة نفسها مابتظهرش في السجل.

**1.2 Dynamic batching للـembedding والـrerank** (المرجع: Hugging Face TEI وInfinity؛ thread واحد لكل موديل بيجمع الطلبات المتزامنة في مكالمة واحدة).
- **التعديل:** نعمّم `_EmbeddingMicroBatcher` الموجود (`providers.py:272`) لـbatcher عام لكل موديل:
  - **hybrid embedding:** نجمّع نصوص كل الطلبات في `encode` واحدة، ونقسّم النتيجة على أصحابها بالترتيب.
  - **rerank:** نجمّع أزواج كل الطلبات في `compute_score` واحدة، ونقسّم الدرجات على أصحابها.
  - **العامل:** consumer واحد لكل موديل. يعني thread واحد بس بيلمس الـtokenizer والـmodel بتاعه، وده بيشيل سبب «Already borrowed» من أصله، ومن غير قفل حوالين كل مكالمة.
  - **حدود الـbatch:** عدد العناصر (`embedding_batch_size`/`rerank_batch_size`، 32 دلوقتي) و**ميزانية tokens لكل batch** (إعداد جديد)، لأن الأزواج الطويلة لحد 8192 بتكبّر الذاكرة.
  - **الانتظار:** `microbatch_window_ms` (10)، وطابور محدود بإعداد بيستوعب 300 طلب، بدل `max_queue_depth=64`.
- `gpu_semaphore`/`thread_pool_size` (200) يتشالوا من المسار ده، أو يبقوا 1 لكل موديل، وده بيعكس قرار 11-01 عن قصد وبسببه.
- **اختبارات:** fake model بيسجّل حجم كل batch:
  - 300 طلب متزامن بيتجمّعوا في batches ≤ الحد؛
  - كل طلب بياخد نتيجته هو بالظبط وبنفس الترتيب؛
  - خطأ في batch بيوصل لكل أصحابه؛
  - الإلغاء مابيكسرش الـbatch.

**1.3 SGLang للتوليد المتزامن الكبير.**
- **القيم المقترحة:**
  - `max_running_requests`: 32 → 128؛
  - `cuda_graph_max_batch_size`: 32 → 128؛
  - `schedule_policy`: `fcfs` → `lpm`، علشان الـprefix cache، لأن الـprompt بيبدأ بنفس النص الثابت.
- **SGLang نفسه** بيمسك الباقي في طابوره (`#queue-req`) لحد ما الـKV يفضى، وده الطابور المنظّم اللي عايزينه.
- **FP8 KV** (`fp8_e5m2`، لأنه مش محتاج scales؛ أو `fp8_e4m3` لو الـcheckpoint فيه scales): بيضاعف الـKV لحوالي 330 ألف token.
  - **بيتعتمد بس لو** `tools/dev/answer_replay.py` أثبت مفيش تدهور في الإجابات (نفس الحالات ونفس الـseeds)، **ومراجعة بشرية لعينة.**
- **`mem_fraction_static`:** بيترفع بس بعد ما نقيس ذاكرة الـbatcher في أسوأ batch. وإلا يفضل 0.75.
- **Modal:**
  - `max_inputs` 48 → 320، و`target_inputs` 300؛
  - `max_containers` يفضل 1 (طلب المالك: container واحد)؛
  - كله بيتكتب في `profiles.py` (`production`).
- **الـvalidators** في `config.py:342-368` بتفضل سليمة: `max_inputs ≥ max_running_requests`، و`target < max`.

## المرحلة 2: الـgateway (env بس، ومعاه إعداد واحد جديد)
- **حدود الطلبات المتزامنة:**
  - `GATEWAY_MAX_INFLIGHT_CHAT` = 320، و`GATEWAY_MAX_INFLIGHT_REQUESTS` و`GATEWAY_POOL_MAX_INFLIGHT` = 400.
  - الـembedding والـrerank = 320، لأن الـbatcher على الـGPU هو اللي بيعمل الطابور.
- **الطابور:**
  - `GATEWAY_POOL_QUEUE_MAX_WAITERS` يبقى ≥ 300؛
  - `GATEWAY_POOL_QUEUE_WAIT_SECONDS` يبقى انتظار حقيقي (حوالي 60 ثانية)، علشان الطلب يستنى بدل ما يترفض.
- **حد الدقيقة:** `GATEWAY_RATE_LIMIT_REQUESTS_PER_MINUTE` يبقى حوالي 3000. السبب: كل سؤال حوالي 4 طلبات (تحليل الرسالة، وembedding، وrerank، وتوليد)، فـ300 سؤال ≈ 1200 طلب. والحجز يتظبط على نفس النسبة.
- **connections الـhttpx:** إعداد جديد `GATEWAY_UPSTREAM_MAX_CONNECTIONS` (حوالي 400) في `scr/gpu_modal/gateway/app.py:967`، بدل الـ100 الافتراضي.
- **موارد الـcontainer:** CPU 1 → 2، وmem حوالي 1g. ده بيتأكد بالقياس.

## المرحلة 3: التطبيق (الـdispatcher، والـinbox، والموبايل، والـcompose)
**3.1 الـdispatcher** (`scr/integrations/raven_job_service.py` و`raven_job_dispatcher.py`):
- **حد التزامن:** نشيل الحد الثابت 2 (‏607)، ويبقى نطاق typed من 1 لـ512. و`RAVEN_JOB_DISPATCH_CONCURRENCY=300`، و`RAVEN_CHAT_MAX_INFLIGHT=300`.
- **خيوط الـretrieval:** `CapacityLimiter` منفصل (إعداد `RAVEN_JOB_RETRIEVAL_THREADS`، حوالي 320)، بدل حد anyio الافتراضي.
- **خيوط الـDB:** limiter تاني بحجم الـDB pool، علشان نداءات الـDB القصيرة مايتجوّعوش.
- **DB pool الـdispatcher:** بيتحسب من إعداد (`DB_POOL_SIZE`/`DB_MAX_OVERFLOW`، حوالي 20+20). الـsessions قصيرة، فمش محتاجين 300 connection.
- **التسليم:** عدة مسلّمين بالتوازي (إعداد `RAVEN_JOB_DELIVERY_CONCURRENCY`، حوالي 8)، بحد بيحمي Frappe بتاع الجامعة.
- **بوابة الـGPU:** نتيجة فحص `gpu-control` تتخزن لمدة TTL (إعداد)، بدل ما تتعمل blocking قبل كل claim.
- **قبول الأسئلة:**
  - الأقفال تستنى بحد (إعداد `RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS`) بدل رفض فوري؛
  - `RAVEN_JOB_GLOBAL_QUEUE_LIMIT` 120 → 600؛
  - `RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS` يفضل 480. الـ300 لازم يخلصوا جوه الوقت ده، يعني throughput ≥ 0.7 سؤال في الثانية، وده بيتقاس في المرحلة 4.
- **حد الـrerank:** `RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS` بيتحدد بالقياس تحت الـ300 (أقصاه 60 النهارده). والـretrieval budget اللي فوقه بيتعدّل بنفس النسبة.

**3.2 الـinbox** (`scr/integrations/frappe_rest/inbox.py`):
- القبول و«⏳» يتعملوا بالتوازي بحد (إعداد `RAVEN_INBOX_CONCURRENCY`، حوالي 8، وبيتطابق مع `FRAPPE_REST_POOL_SIZE`). **علشان مانضغطش على سيرفر الجامعة**، الحد ده يفضل صغير.
- `_MAX_PAGES_PER_POLL` و`RAVEN_POLL_PAGE_SIZE` يتأكدوا إنهم بيغطّوا 300 رسالة جديدة في poll واحد.

**3.3 الموبايل** (`scr/integrations/assistant_mobile/*`):
- **التسجيل في المقرر:** بنفس الـcache بتاع Raven (`FRAPPE_REST_IDENTITY_CACHE_SECONDS=300`)، عن طريق الـport الموجود.
- **IP الطالب:** `ASSISTANT_MOBILE_CLIENT_IP_HEADER` ياخد الـheader اللي الـproxy بتاع الـBench بيحطه. **ده bug حتى من غير الـ300:** 20 محاولة غلط في الدقيقة من أي طالب بتقفل الموبايل على الكل.
  - لازم نتأكد الأول إيه الـheader اللي nginx بيبعته. ده سؤال لإبراهيم، أو قراية سجل الـapi.
- **API:** limiter الـthreads بإعداد، و`--workers` حسب القياس.

**3.4 الـcompose** (`infrastructure/production/compose.yml`):
- القيم كلها تبقى `${RAG_…:-default}` بدل literals.
- MariaDB `--max-connections` بيتحسب من مجموع الـpools، وبهامش.
- `cpus`/`mem`/`pids_limit` للـdispatcher والـapi والـinbox، بالقياس.
- Redis `maxmemory` يتراجع لـ300 stream.

**الاختبارات اللي هتتغير:**
- `test/scr/DB/test_config.py:90`
- `test/scr/integrations/test_raven_job_service.py:1240، 3851`
- اختبارات الـcompose بتاعة الـrerank timeout "20"
- `test/scr/gpu_modal/gateway/test_config.py` و`test_pools.py` و`test_app.py`

**اختبارات جديدة:**
- 300 قبول متزامن، من غير 503 غلط؛
- limiter الـretrieval منفصل عن الـDB؛
- التسليم بالتوازي بحده؛
- الـinbox بالتوازي بحده؛
- cache التسجيل في الموبايل؛
- الـIP من الـheader.

## المرحلة 4: القياس (مدفوع، على الإنتاج، بالليل ومفيش طلاب، وبموافقة المالك على المرحلة)
- **الأداة:** `design/review/load/LOAD-TEST-RUNNER.py` نطوّره لسيناريو واقعي:
  - prompts حقيقية بتاريخ (عينة من eval السودانيين، بأطوال p50 وp90 وmax)؛
  - إجابات بطولها الطبيعي، من غير `max_tokens` صغير؛
  - ومعاها مكالمة تحليل الرسالة لكل سؤال.
- **الدفعات:** 24، ثم 48، ثم 96، ثم 192، ثم **300 دفعة واحدة في نفس الثانية**. ونكرر الـ300 مرتين.
- **ومعاها: 300 job من أول الطريق** (قبول، وطابور، وdispatcher، وتسليم):
  - بـ300 مالك وهمي في حساب داخلي، جوه الـdispatcher زي الـeval؛
  - **ومن غير نشر في Raven**، علشان مانبعتش 300 رسالة على سيرفر الجامعة.
  - السبب: عندنا طالب تجريبي واحد بس، وفيه قفل لكل طالب، يعني سؤال واحد في المرة.
- **التسليم على Raven** بيتقاس بحده (حوالي 8) على الطالب التجريبي بس.
- **معايير القبول عند الـ300:**
  - **صفر أخطاء** (مفيش 5xx ولا 429 ولا timeout ولا job فاشل)؛
  - **كل الـ300 اتجاوبوا** قبل الـdeadline (8 دقايق)؛
  - **مفيش OOM**، والـcontainer ماوقعش.
  - ونسجّل p50 وp95 وp99 والـthroughput، ومن SGLang: `#running-req` و`#queue-req` و`token usage` والذاكرة.
- **الحماية:**
  - **سقف تكلفة** حوالي 60 دقيقة L40S؛
  - بنوقف فورًا لو ظهر سؤال طالب حقيقي؛
  - `check_modal_runtime_cost.py` بعدها، بـ`MODAL_PROFILE=bdcenter-ai`.

## المرحلة 5: الرفع
- **محليًا:** `make ci`، والحزمة على MariaDB (الـ8 المعروفين بس)، والـratchet ماطلعش، والملفات الجديدة في `non_rag_inventory`.
- **commit محلي** (المالك طلب التنفيذ). **الـpush والـdeploy بيحددهم المالك.**
- **الـdeploy (لما المالك يحدد المرحلة):**
  - backup؛
  - `prepare2 run --yes --profile production` (Modal)؛
  - الإصدار، وبعدين **الـdispatcher لوحده** (درس RCA #17)؛
  - وبعدين e2e 39/39؛
  - وبعدين المرحلة 4.
- **الرجوع:** الإصدار اللي قبله، و`prepare2` على الـcommit اللي قبله، والـgateway بقيمه القديمة.

## التحقق النهائي
- **اختبارات الوحدة:** الـbatcher، والـsettings، والـvalidators، والـgateway admission عند 300، وحد الـdispatcher الجديد.
- **محليًا:** `make ci`.
- **على الإنتاج:** المرحلة 4 بمعاييرها، ومعاها e2e 39/39.
- **تقرير** `design/review/load/CAPACITY-300-<date>.ar.md`، وتحديث CLAUDE.md بالقيم الجديدة ومصدر قياسها.

## Context
- **طلب المالك:** خطة تقنية عميقة، وبعد ما يوافق نمشي فيها **لحد الآخر من غير ما نرجعله**، وفي الآخر تقرير مفصّل واحد. التنفيذ يشمل:
  - تعديلات الكود؛
  - الـdeploy؛
  - مسح الـembedding؛
  - رفع الكتب؛
  - التحقق؛
  - eval عميق يحاكي طلاب سودانيين على الكتب الجديدة على الإنتاج؛
  - load test للـcontainer الواحد.
- **أي مشكلة نقف عندها** بتتحل بـ**طريقتنا في اكتشاف الأخطاء** (القسم R تحت): ندوّر على الخطأ ونعرف اسمه العلمي، ونقرا الأبحاث **وكودها المرجعي**، ونقارنه بكودنا سطر بسطر، والفرق هو الحل.
- **الجسم التقني الكامل** (بنود A وB وC وD بالملفات والدوال والإعدادات والـmigrations والاختبارات، وخطوات الـdeploy بالأوامر، والملاحق) في `design/review/PLAN-RELEASE-20261108.ar.md`. الخطة دي بتضيف عليه 3 حاجات:
  1. بروتوكول اكتشاف الأخطاء؛
  2. المراجع والكود المرجعي لكل بند؛
  3. المراحل الجديدة: eval السودانيين، والـload test، والتقرير، والافتراضات.

## R) بروتوكول اكتشاف الأخطاء (بيتطبق على أي فشل أو أي سلوك مش متوقع)
1. **نوثّق العَرَض بالدليل:**
   - `request_id` أو `job_id`؛
   - السجل (`dc logs` بالفلتر)، و`answer_decision_json`، والـtrace؛
   - مخرج الاختبار الفاشل (آخر 80 سطر بس).
2. **نعيد إنتاجه في أصغر حالة:**
   - اختبار وحدة؛
   - أو replay بـ`tools/dev/answer_replay.py`؛
   - أو probe جوه الـdispatcher (زي `EARLY-STOP-*`).

   ومن غير ما نصلّح أي حاجة قبل ما نعيد الإنتاج.
3. **نعرف اسمه:** بحث بـWebSearch عن الاسم العلمي أو الهندسي. أمثلة: premature EOS، وlanguage confusion، وcross-lingual reranking gap، وsycophancy، وlost-in-the-middle، وthundering herd، وcold-start backpressure، وlock contention، وN+1 query.
4. **نقرا الأبحاث وكودها المرجعي** (مستودعات GitHub الرسمية أو المكتبة نفسها)، ونحدد بالظبط الدالة أو الإعداد اللي بيحل المشكلة.
5. **نقارن بكودنا** سطر بسطر: نفس الخوارزمية؟ نفس الإعدادات؟ نفس الترتيب؟ والفرق بيتكتب في جدول (المرجع ← عندنا ← الفرق).
6. **الحل = سد الفرق.** بإعداد typed واختبار بيثبّت السلوك، ومن غير hard-coding.
7. **نقيس قبل وبعد** على نفس الحالات. لو مفيش تحسّن، نرجع للخطوة 3.
8. **نسجّل كل حالة** في `design/review/RCA-LOG-<date>.ar.md`: العَرَض، والاسم، والمرجع، والفرق، والحل، والقياس. وده بيدخل التقرير النهائي.

**حد الوقت:** لو بند استهلك أكتر من 3 دورات من غير حل، **بيتأجل بتوثيق** (التقرير بيوضح ليه)، والخطة بتكمّل في الباقي. مفيش بند واحد يوقف الإصدار، إلا البنود الحاجزة: L1، والتحقق من Qdrant، وأمان البيانات.

## المراجع والكود المرجعي لكل بند (للمقارنة بكودنا وقت التنفيذ)
| البند | المرجع العلمي | الكود المرجعي اللي بنقارن بيه |
|---|---|---|
| G1 `min_tokens` / الوقف بعد المقدمة | سلوك EOS في نماذج الـinstruction. واتقاس عندنا: `matched_stop=151645`، واحتماله 36% | SGLang `srt/sampling/sampling_params.py` (`min_new_tokens`) و`srt/sampling/penaltylib/min_new_tokens.py`، ومعاهم `generation_config.json` و`tokenizer_config.json` بتوع MedMO (`eos_token_id`) |
| G3 اللغة والمصطلحات | Marchisio et al. 2024 «Language Confusion» (arXiv:2406.20052) | مستودع `for-ai/language-confusion` (الـprompts والمقياس) |
| G4 الصورة المخترعة | Sharma et al. 2023 (arXiv:2310.13548)، وGhost-100 (arXiv:2601.06460) | مثال الـjson_schema بتاع Qwen3-VL، وتعريفات الـschema عندنا |
| G6 «إنجليزي وبعدين عربي» | Etxaniz et al. 2023 self-translate (arXiv:2308.01223)، وWendler et al. 2024 (arXiv:2402.10588) | مستودع `juletx/self-translate` |
| G7a العامية والـrerank | Ma et al. 2023 Query Rewriting (arXiv:2305.14283)، وBGE-M3 (Chen et al. 2024) | `FlagOpen/FlagEmbedding` (`BGEM3FlagModel.compute_score` بالأوزان، و`FlagReranker.compute_score(normalize=True)`) |
| G7c التقسيم | Self-Ask (Press et al. 2022، arXiv:2210.03350) | مستودع `ofirpress/self-ask` |
| G8 دعم الاستشهاد | ALCE (Gao et al. 2023، arXiv:2305.14627)، وRARR | مستودع `princeton-nlp/ALCE` (citation recall/precision بالـNLI) |
| L4 اسم الدرس في الـembedding | Contextual Retrieval (Anthropic 2024)، وLate Chunking (arXiv:2409.04701) | `anthropic-cookbook` (contextual embeddings)، و`jina-ai/late-chunking` |
| L7 نوع الصفحة | The Power of Noise (Cuconasu et al. 2024، arXiv:2401.14887) | — (مصنّف هيكلي بتاعنا) |
| L8 الملخصات | RAPTOR (arXiv:2401.18059)، وGraphRAG (arXiv:2404.16130) | `parthsarthi03/raptor` (`cluster_tree_builder.py`)، و`microsoft/graphrag` |
| L1 حد الـ100 والـleases | N+1 query، وlock contention | توثيق Qdrant (`MatchAny`، والفلترة)، وSQLAlchemy `with_for_update(read=True)` |
| O1 بوابة الجاهزية | cold-start backpressure، وthundering herd | توثيق Modal (`scaledown_window`، و`min_containers`)، و`model_gateway_readiness.py` عندنا |
| الـload test | — | Locust (`HttpUser`، و`LoadTestShape`)، أو `asyncio`/`httpx` لو Locust مش متاح |

## المراحل بالترتيب (التفاصيل التقنية لكل واحدة في `PLAN-RELEASE-20261108.ar.md`)
**0.** القرارات بالافتراضات (تحت)، والنسخ الاحتياطي §9، ونقطة الأساس (الـratchet 265، والحزمة على MariaDB).

**1.** commit محلي للدفعتين 3 و4 (من غير `design/review/` ولا `image.png` ولا الملف المحذوف `design/bridge/STAGING-HANDOFF.ar.md`).

**2.** 3 مسارات متوازية (وكلاء، بملفات مش متداخلة، ومن غير متصفح):
- **A التوليد:** G1، وG4، وG2، وG5، وG3، وG8، وG7، وG6 (مقفول).
- **B المكتبة:** L1 ⚠️، وL3ب، وL3أ، وL9ب، وL5، وL4، وL9هـ، وL6، وL2، وL3ج، وL3د، وL9أ، وL9ج. وL7 هيكلي، وL8 وL9د مقفولين.
- **C التشغيل:** O1، وO3، وO4، وO6.

وفي نفس الوقت **وكلاء المحتوى** (المرحلة 6).

**3.** المسار D: حذف الـdense (O2)، و`qdrant_rebuild.sh`، والإعدادات (O5).

**4.** الدمج: سلسلة الـmigrations، و`make ci`، و`api_flow`، و`make test-mariadb` (الـ8 المعروفين بس)، والـratchet ≤ 265، وcommit.

**5.** القياس المدفوع على الإنتاج الحالي (`answer_replay`، وprobe WHO، و`turn_analysis_cases`)، وتفعيل اللي يعدّي.

**6.** المحتوى محليًا: تنزيل، و`verify_files.py`، والـmanifest، والفجوات.

**7.** الـdeploy (12 خطوة):
- البناء، ووقف المزامنة، وModal (ومعاه قياس FP8)؛
- الـbackup، والـmigrate، والتفعيل؛
- **`qdrant_rebuild.sh`** (مسح الـ4 collections)؛
- رفع المحتوى؛
- `lms_sync run --restage-all`، و`library_restage_private`، والبوابة بتستنى `ready`.

**8.** التحقق:
- عدد نقط Qdrant = chunks؛
- التقسيم عام/خاص؛
- مفيش dense؛
- رفع ملف طالب (العزل، والتكرار، وسؤال بيستنى ملفه)؛
- e2e 39/39؛
- الـeval قبل وبعد.

**9. (جديد) eval عميق بمحاكاة طلاب سودانيين على الكتب الجديدة (إنتاج):**
- **مجموعة الأسئلة:** حوالي 150 سؤال، في `tools/dev/eval_sudan_students.json`:
  - من محتوى الكتب اللي اترفعت فعلًا (نختار 15 مقرر من البرامج التلاتة)؛
  - كل سؤال مربوط بالمقطع الصح (`gold`: الـresource والصفحة وجملة مرجعية).
- **التوزيع:**
  - **اللغة:** عامية سودانية (حوالي 40%)، وفصحى (30%)، وإنجليزي (20%)، وخليط (10%).
  - **النوع:** معلومة، ومفهوم، ومركّب، و«بالتفصيل»، وملف أو درس كامل، وبيذكر اسم الكتاب، وبرّه المادة، وكلام عادي، وصورة مش موجودة، ومتابعة.
  - **الصياغة:** بأمثلة من أسلوب الطلاب الحقيقيين في الـ43 الحقيقية والمحجوزة، ومن غير قوايم كلمات في الكود. القايمة دي بيانات اختبار بس.
- **طريقة التشغيل:**
  - **(1) جوه السيرفر بنفس طريق الإنتاج** (الـassembler، والـreranker، والحد، والـprompt، والموديل)، بـselection حقيقي لكل مقرر. ده لأن الطالب التجريبي متسجّل في `assistant-canary` بس.
  - **(2) من القناتين:** عينة من 30 سؤال من الموبايل (`assistant_eval.py --isolate` بالـpacing) ومن Raven (`assistant_e2e`) على مقرر الـcanary والملف المرفوع، عشان نختبر الطريق الكامل.
- **المقاييس:**
  - **البحث:** Recall@5 وMRR للمقطع الصح (gold)، ونسبة اللي عدّى الحد.
  - **الإجابة:**
    - صحيحة ولا لأ (judge بقواعد على الجملة المرجعية، ومعاه مراجعة بشرية لعينة 30)؛
    - مسنودة بالاستشهاد (G8)؛
    - مكتملة (G2، ومن غير وقف بعد المقدمة)؛
    - اللغة صح، والمصطلحات الإنجليزي ≥ 2؛
    - طولها مناسب.
  - **السلوك:** صفر صورة مخترعة، وصفر loop، وصفر صدى، والرفض صح برّه المادة.
  - **الزمن:** p50 وp95، والتشغيل البارد لوحده.
  - **التقسيم:** لكل لغة، ولكل نوع، ولكل برنامج.
- **الناتج:** `design/review/eval/SUDAN-STUDENTS-EVAL-<date>.ar.md`، وفيه أسوأ 15 إجابة بنصها. وأي نمط فشل جديد بيدخل البروتوكول R.

**10. (جديد) load test للـcontainer الواحد (إنتاج، بالليل بعد 21:00 بتوقيت الخرطوم):**
- **المكان:** من جوه السيرفر (container مؤقت من نفس الـimage، أو `dc exec dispatcher`) على الـgateway مباشرة، بالتوقيع الداخلي، ومن غير ما يعدّي على حد أسئلة الطلاب.
- **الأداة:** Locust (`pip install locust` في container مؤقت، و`HttpUser` و`LoadTestShape`). ولو مش متاح: سكربت `asyncio` و`httpx` بنفس السيناريو.
- **السيناريوهات (كل واحد لوحده، وبعدين مخلوط):**
  - **(1)** سؤال كامل: embedding السؤال، وبعدين بحث Qdrant، وبعدين rerank (20)، وبعدين توليد (`max_tokens` 1024، و`min_tokens` 48).
  - **(2)** embedding بس (فهرسة).
  - **(3)** rerank بس.
- **التدرّج:** 1، 2، 4، 8، 16، 24، 32، 48 مستخدم متزامن، و3 دقايق لكل خطوة، وبنقف عند أول خطوة فيها:
  - خطأ ≥ 2%؛
  - أو p95 أكتر من 3 أضعاف خطوة الأساس؛
  - أو 429 من `max_inputs`.
- **اللي بنقيسه:**
  - الـthroughput (طلب في الثانية، وtoken في الثانية)؛
  - p50 وp95 وp99؛
  - الأخطاء حسب النوع؛
  - من `/metrics` في الـgateway وSGLang: `num_running_reqs`، و`num_queue_reqs`، و`token_usage` (KV)، و`gen_throughput`، والذاكرة.
  - الحد الفعلي لـ`max_running_requests=32` و`max_inputs=48`.
- **الأمان:**
  - **سقف تكلفة** ≤ 60 دقيقة L40S.
  - بنوقف لو فيه أسئلة طلاب حقيقيين (بنراقب `rag_chat_jobs` الجديدة).
  - `check_modal_runtime_cost.py` بعدها.
  - ومن غير ما نغيّر `max_containers`.
- **الناتج:** `design/review/LOAD-TEST-<date>.ar.md`:
  - **الـcontainer الواحد بيستحمل كام طالب متزامن** بزمن مقبول؛
  - عنق الزجاجة (KV، أو التوليد، أو الـembedding)؛
  - توصية (FP8، أو `max_running_requests`، أو `max_containers`) بالأرقام.

**11. التقرير النهائي:** `design/review/RELEASE-FINAL-REPORT-<date>.ar.md`. ومعاه تحديث CLAUDE.md. وفيه:
- كل بند اتعمل (الملفات، والاختبارات، والقياس)، وكل بند اتأجل وليه؛
- سجل RCA؛
- القياسات قبل وبعد؛
- نتايج الـdeploy والتحقق؛
- eval السودانيين؛
- الـload test؛
- التكلفة؛
- المخاطر الباقية؛
- اللي محتاج من المالك (الـpush، وD5، وD7).

## الافتراضات للقرارات (لو المالك ماغيّرهاش)
- **D1:** صياغة السؤال بتتبني، وبتتفعّل بس لو القياس اتحسّن.
- **D2:** الملخصات مقفولة. وD3 الـOCR مقفول.
- **D4:** ربط الملف بالدرس بس.
- **D5:** لو مفيش حساب كتابة في الـLMS، **المحتوى بيترفع في مكتبتنا مربوط بالدرس** (رفع أدمن بـ`lesson_ref` و`publication`، وفتح `RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED` وقت الرفع بس). والطالب مش هيشوفه في واجهة الـLMS.
- **D6:** استبدال صريح بس.
- **D7:** StatPearls مستبعد لحد التأكيد، والتغطية هتبقى حوالي 50% بدل 85%.
- **D8:** الـpivot مقفول، إلا بالقياس.
- **D9:** خارج النسخة.
- **D10:** مفيش قياس صور.
- **الـcommits:** محلية مسموحة بالموافقة على الخطة دي. **الـpush مش هيتعمل**، وبيتسجل في التقرير.

## التحقق النهائي (معايير القبول)
- الحزمة على MariaDB (الـ8 المعروفين بس)، والـratchet ≤ 265، و`make ci`.
- على الإنتاج:
  - Qdrant مطابق، والتقسيم سليم، ومفيش dense؛
  - ملف الطالب اشتغل؛
  - 39/39؛
  - eval السودانيين اتعمل وموثّق؛
  - الـload test بالأرقام؛
  - الـGPU رجع صفر؛
  - التقرير اتكتب.

# البلان التفصيلي للنسخة الجاية (2026-11-08)

> **المصادر:**
> - قايمة الاكتشاف (42 بند، تحت).
> - `design/review/eval/{QUALITY-REPORT,VALIDATION,RESEARCH-GENERATION,RESEARCH-RETRIEVAL}-20261108.ar.md`.
> - تصميم تفصيلي من 3 وكلاء: G = التوليد، L = المكتبة، O = التشغيل.
>
> **الشغل محلي لحد ما المالك يحدد مرحلة الـdeploy.** ومفيش commit ولا push من غير طلبه.

## 0) قرارات المالك قبل التنفيذ (حاجزة للبنود اللي جنبها)
| # | القرار | بيأثر على |
|---|---|---|
| D1 | **صياغة السؤال بالإنجليزي للبحث والـrerank** (`search_query_en` من تحليل الرسالة نفسه، من غير نداء زيادة). ده بيعكس قرار 11-02 اللي لغى الـrewrite | G7a |
| D2 | **نداءات GPU مدفوعة وقت الفهرسة:** ملخصات الملفات (L8)، وتصنيف الصفحات الملتبسة (L7 اختياري) | L7، L8 |
| D3 | **OCR للـPDF الممسوح في الـLMS** (بيعكس قرار ق-J) | L9د |
| D4 | **الملف المرفوع للـLMS:** يتربط بالدرس بس (المزامنة بتشوفه، والطالب مايشوفوش في الواجهة)، ولا نعدّل نص الدرس عشان يظهر للطالب؟ | O4 |
| D5 | **حساب كتابة في الـLMS** من الجامعة | O4، المرحلة 7 |
| D6 | **استبدال ملف الطالب تلقائيًا بالاسم**، ولا بس لما يطلب صراحةً؟ | L3د |
| D7 | **ترخيص StatPearls** يتأكد بشريًا. Wikipedia مقبول مؤقتًا. CEHJ يدوي | المحتوى |
| D8 | **تشغيل «إنجليزي وبعدين عربي» (G6)** بعد القياس | G6 |
| D9 | **ميزات البند 30–31** (👍/👎، ومسح السجل، وأكتر من مقرر، والفلتر، والتشغيل الدافي): تدخل ولا لأ؟ | — |
| D10 | **مصدر أشعة تشخيصها معروف** لقياس قراية الصور (البند 14) | قياس |

## 1) التنفيذ المحلي: 3 مسارات متوازية بملفات مش متداخلة، وبعدين مسار رابع لوحده
**قواعد:** نسخ احتياطي §9 قبل أي تعديل، واختبارات جنب الكود، وكل بند ليه إعدادات typed واسم env.

### المسار A: التوليد وتحليل الرسالة
**الملفات:** `raven_job_service.py` (أجزاء التوليد)، و`raven_chat_service.py`، و`prompts/*`، و`answer_quality.py`، و`native_library.py`، و`observability.py`.

| # | البند | التفاصيل | إعدادات | الجهد |
|---|---|---|---|---|
| G1 | **`min_tokens` للأسئلة الدراسية بس** | بارامتر لكل نداء، بيتبعت لما `turn_type ∈ {study_question, follow_up}` ومفيش صورة. مش بيتبعت للـsocial ولا الـclarify ولا النداءات المنظمة. الـgateway والسيرفر بيعدّوه، ومش محتاج Modal | `RAVEN_CHAT_ANSWER_MIN_TOKENS` (0 = مقفول، 0..512؛ الإنتاج 48) | S |
| G4 | **الصور والمرفقات** | تعريف وأمثلة أوضح لـ`refers_to_attachment` في `turn.py`، والـversion يبقى v3. تسجيل `refers_to_attachment` و`refers_to_selected_material` في الـmetric. وملف حالات معلّمة `tools/dev/turn_analysis_cases.json` | — | S |
| G2 | **كشف «الإجابة الناقصة»** | `finish_reason=stop` وعدد tokens أقل من الحد في مسار دراسي. سبب جديد `incomplete` لإعادة التوليد، وحقل `answer_incomplete` | `RAVEN_ANSWER_MIN_COMPLETE_TOKENS` (20، 0..256) | M |
| G5 | **تاريخ الـsocial والـclarify** | الـsocial من غير تاريخ، والـclarify بآخر رسالة طالب بس. والإجابات الناقصة تتشال من التاريخ (crud بنفس نمط `failure_notice_reply_message_ids`) | `RAVEN_SOCIAL_HISTORY` (none)، `RAVEN_CLARIFY_HISTORY` (last_student) | S-M |
| G3 | **اللغة والمصطلحات الإنجليزي في رسالة المستخدم** لكل المسارات | helper واحد `scr/shared/language.py` بدل 3 نسخ. `LANGUAGE_RULE` في `style.py`. والـprompt versions بتترفع | — | M |
| G8 | **فحص دعم الاستشهاد** (تسجيل بس) | الـreranker بيقيّم (الجملة، المقطع)، والنتيجة بتتسجل في الـdecision والـtrace | `RAVEN_CITATION_SUPPORT_ENABLED` (false)، و`_MIN_SCORE` 0.1، و`_MAX_SENTENCES` 8، و`_TIMEOUT_SECONDS` 5 | M |
| G7 | **حقول جديدة في تحليل الرسالة:** `search_query_en` (a)، و`question_scope` (b)، و`sub_questions` (c) | الـschema تبقى `raven_turn_analysis_v2`، و**محتاج Modal deploy** (الـallowlist). v1 وv2 مع بعض على الـGPU الأول. `whole_course` من شجرة الـLMS عن طريق `CourseOutlinePort`. `whole_document` من الملخصات (L8). والتقسيم: بحث لكل جزء، وحصة keep لكل جزء | `RAVEN_TURN_ANALYSIS_MAX_TOKENS` (384)، `RAVEN_TURN_SEARCH_QUERY_MAX_CHARS` (300)، `RAVEN_TURN_SUB_QUESTIONS_MAX` (3)، `RAVEN_LIBRARY_SEARCH_QUERY_SOURCE` (question\|rewrite\|both)، `RAVEN_LIBRARY_DECOMPOSITION_ENABLED` (false)، `_SUB_QUESTION_KEEP` 2، `_DECOMPOSED_KEEP_MAX` 8 | L |
| G6 | **«إنجليزي وبعدين عربي»** (مقفول) | إجابة إنجليزي (من غير بث)، وبعدين ترجمة بتحافظ على المصطلحات والـ[Sn]. لو الفحص فشل، الإنجليزي بيفضل | `RAVEN_ANSWER_PIVOT_LANGUAGE` (off)، `_TIMEOUT_SECONDS` 120، `_MAX_TOKENS` | L |

**الترتيب:** G1، G4، G2، G5، G3، G8، G7، G6.

### المسار B: المكتبة والفهرسة
**الملفات:** `management.py`، و`core.py`، و`pipeline.py`، و`semantic_chunker.py`، و`lms_sync.py`، و`library_api.py`، و`frappe_rest/inbox*.py`، و`identity.py`، و`hybrid_qdrant.py` (الدفعات بس).

| # | البند | التفاصيل | إعدادات / migration | الجهد |
|---|---|---|---|---|
| L1 ⚠️ | **حد الـ100 ملف** | استعلام واحد بدل N+1، وleases بالجملة بقفل مشترك، و`MatchAny` على دفعات بنتيجة أعلى k مطابقة بالظبط | `RAVEN_LIBRARY_SEARCH_MAX_RESOURCES` (1000)، `_QDRANT_VERSION_BATCH` (500)، `_CATALOG_MAX_COURSES` (100). وفهرس `ix_rag_library_search_leases_holder` | M |
| L3ب | **سباق أول رفع (503)** | savepoint، وبعد `IntegrityError` بنعمل replay | — | S |
| L3أ | **نفس الملف مرتين** | `private_content_key` (sha256 للمالك والمقرر والمحتوى)، وجدول aliases للمفتاح | عمود وجدول | M |
| L9ب | **أكواد أخطاء واضحة** | `LibraryConflict(code=…)` | — | S-M |
| L5 | **«؟» و«؛» في قاطع الجمل** | الـfingerprint بيتغيّر (`sentence_split: latin-arabic-v2`) | — | S |
| L4 | **اسم المقرر والفصل والدرس في الـembedding بس** | `embedding_text.py`، و`chapter_title` في الـcontext، و`embedding_text_version`. الـreranker من غير header لحد ما نقيس | `RAVEN_LIBRARY_EMBED_CONTEXT_HEADER` (on بعد الفهرسة)، `RAVEN_LIBRARY_RERANK_CONTEXT_HEADER` (off) | S-M |
| L9هـ | **الـPDF يبقى `document`** بدل `slides` | data migration مع L6 | migration | S |
| L6 | **إعادة فهرسة كاملة مرة واحدة** | `notes-index-v3`، و`attachments-index-v1` في الـdigest. والملفات الخاصة بتتعاد من الأصل المحفوظ (`stage_reextract_version` و`tools/library_restage_private.py`) | `RAVEN_LIBRARY_RESTAGE_BATCH` (20) | M |
| L2 | **السؤال يستنى ملفه** | ملفات نفس الـbatch، ومفاتيحها في الـjob، والـdispatcher بيستنى بـ`file_staging` تحت 480 ثانية، وبعدين بيضيف الملف للاختيار | عمود `pending_file_keys_json`، `RAVEN_INBOX_MAX_BATCH_FILES` (3) | L |
| L3ج | **حساب جديد بنفس الإيميل** | `identity_epoch` من `User.creation` | عمود + أداة ملء | M |
| L3د | **استبدال الملف** | `replace_file_id` (التلقائي حسب D6) | — | S |
| L9أ | **استكمال الفهرسة بعد crash** | embed وupsert لكل دفعة، وتخطي اللي اتعمل. وضبط `SEMANTIC_CHECKPOINT_ROOT` على volume | — | M |
| L9ج | **embedding الجمل مرتين** | cache بالمحتوى، وقياس `BUFFER_SIZE` | — | S-M |
| L7 | **نوع الصفحة** | مصنّف هيكلي على الـCPU، ومعاه LLM اختياري (D2). بيتوسم وقت الفهرسة وبيتستبعد وقت البحث | `RAVEN_LIBRARY_SEARCH_EXCLUDED_PAGE_KINDS`، `_PAGE_KIND_LLM` (off) | L |
| L8 | **ملخصات الملفات** (RAPTOR-lite، D2) | job `summarize` بعد التفعيل، وجدول ملخصات، ونقط `chunk_kind` | `RAVEN_LIBRARY_SUMMARIES_ENABLED` (off)… | L |
| L9د | **OCR للـLMS** (D3) | للصفحات اللي مافيهاش نص بس | `RAVEN_LMS_TOLERANT_OCR_ENABLED` (off) | M |

**الترتيب:** L1، L3ب، L3أ، L9ب، L5، L4، L9هـ، L6، L2، L3ج، L3د، L9أ، L9ج، وبعدين L7 وL8 وL9د بعد القرارات.

### المسار C: التشغيل والأدوات
**الملفات:** `model_wait.py`، و`worker.py`، و`tools/lms_sync`، و`tools/lms_content/*` (جديد)، و`tools/dev/*`، والـmigration بتاع خيارات المزامنة.

| # | البند | التفاصيل | إعدادات / migration | الجهد |
|---|---|---|---|---|
| O1 | **بوابة الجاهزية** | الـworker مايستلمش index أو reindex غير بـ`ready` طازة. والفحص بس لو فيه شغل GPU مستني، والـcleanup والـsync بيكمّلوا. والأدوات تستعمل `tools/dev/model_ready.py` | `RAVEN_LIBRARY_MODEL_READY_TTL_SECONDS` (120)، `_MODEL_WAIT_PROACTIVE` (true) | S-M |
| O3 | **خيارات المزامنة** | `--confirm-mass-withdrawal` و`--restage-all`، وحدث `lms_sync_failed` بمستوى error، وتنبيه DM اختياري للأدمن | عمود `lms_sync_options`، `RAG_LMS_SYNC_ALERT_RAVEN_CHANNEL` (فاضي) | M |
| O4 | **أداة الرفع للـLMS** | `plan` (الافتراضي، من غير كتابة) و`apply` و`verify` و`remove`، بحساب كتابة منفصل مش متوصّل بأي service، وmanifest فيه اسم الـ`File`. وبتتأكد قبل الرفع إن الـreader هيقبل الملف | — | M |
| O6 | **الـeval يمشي على قد الحد** | `rate_wait_seconds` و`server_seconds` منفصلين | — | S |

### المسار D (بعد دمج A وB وC): حذف الـdense وتنضيف الإعدادات
| # | البند | التفاصيل | الجهد |
|---|---|---|---|
| O2 | **حذف كود dense-v1 بالكامل** | حوالي 37 ملف اختبار، و`IndexProfile=hybrid-v1`، و`dense-v1` يفضل مقبول للقراية بس. ومعاه أداة `tools/production/qdrant_rebuild.sh` (تتأكد من الـbackup، وتحذف الـ4 collections، وبعدين `qdrant-init`) | L |
| O5 | **تنضيف إعدادات Qdrant والتقطيع (§11)** | `LibraryQdrantSettings` بتتقري مرة وبتتبعت. والـsemantic settings typed. ومفيش تغيير أسماء env | M |

**الـmigrations:** سلسلة Alembic واحدة بتترتب وقت الدمج (L1، L2، L3أ، L3ج، O3، L9هـ).

## 2) القياس قبل الاعتماد (مدفوع، بطلب المالك)
- **`answer_replay` و`assistant_eval`** (بالـpacing) على الـ43، ومعاهم probe WHO بالـ30، **قبل وبعد** المسار A.
- **eval RAG بإجابات معلّمة** (البند 32): أول مجموعة على WHO (30 سؤال متعلّمين)، وبعدين على المحتوى الجديد.
- **مقارنة D1:** `question` قدام `rewrite` قدام `both`.
- **قياس L4** (الـheader) بعد الفهرسة.

## 3) المحتوى محليًا (بالتوازي، 4 وكلاء)
- تنزيل من `ALL-sources.json`، وبعدين `verify_files.py`، وبعدين `MANIFEST` و`VERIFY`.
- قايمة الفجوات للكلية.
- من غير رفع.

## 4) الـdeploy (لما المالك يحدد، O8)
1. **قبل البدء:** `make ci` بـ0 فشل، والـratchet مازادش، وcommit بطلب المالك، والـbundle، و`install_release.sh` من غير activate، وإبلاغ إبراهيم.
2. **وقف المزامنة** (`RAG_LMS_SYNC_ENABLED=false`).
3. **Modal:** `prepare2 run --yes --profile production`. الدفعة 4 وG7 (v2) بيدخلوا هنا، وبنقيس FP8 (O7) على أول تشغيل بارد. FP8 بيتعتمد بس لو نقطة الأساس ضعف وأكتر، ومفيش تراجع في الـreplay، ومفيش OOM.
4. `dc stop api dispatcher library-worker`، وبعدين `backup.sh --stop-writers --label pre-rebuild`، ونسخة برّه السيرفر.
5. migrate، وبعدين قراية إن **مفيش ولا نسخة نشطة dense-v1**، وبعدين activate.
6. **`qdrant_rebuild.sh --backup … --yes`:** حذف الـ4 collections، وبعدين `qdrant-init`.
7. **رفع ملفاتنا للـLMS (O4):** backup للموقع، وبعدين `plan`، وبعدين `apply` على `assistant-canary` الأول، وبعدين المرحلة كلها، وبعدين `verify`.
8. **تشغيل المزامنة،** وبعدين `lms_sync plan`، وبعدين `run --restage-all --yes`، وبعدين `library_restage_private --yes`. والـworker بيستنى `ready` (O1).
9. **التحقق:**
   - نقط كل collection = chunks النسخ النشطة.
   - مفيش collections dense.
   - كل نقطة خاصة فيها `owner_user_id` وموجودة في `student_*` بس.
10. **اختبار رفع ملف طالب:** `POST /v1/assistant/files`، وبعدين سؤال بـ`selection` ليه استشهاد، وطالب تاني بياخد 404.
11. **`assistant_e2e.py --images --raven` (39/39)**، وeval قبل وبعد، و`check_modal_runtime_cost.py`.
12. **الرجوع:** `restore.sh --replace-collections`، والـrelease اللي قبلها، و`prepare2` على الـcommit اللي قبله، و`lms_content remove`.

## 5) بعد النجاح
- رد المطوّر، وإبراهيم، وتحديث CLAUDE.md.
- الـpush لـ`dev` وبعدين `main` بطلب المالك.

---

# النسخة الجاية (2026-11-08، مساءً): المرحلة 1، الاكتشاف

## طريقة الشغل اللي المالك حددها (بالترتيب)
1. **الاكتشاف:** نجمع كل التحسينات والإضافات، وكل حاجة اتأجلت في الشات، ونقيس الجودة الحالية ونقط الضعف. ← **إحنا هنا.**
2. **البلان:** قبل ما نكتبها، نأكد النقط بالترتيب مع المالك، ونقول لو فيه حاجة ناقصة. وبعدين نكتبها سوا.
3. **نعدّل الكود كله** حسب البلان (محلي).
4. **نجهّز الكود للـdeploy،** ونرفع على السيرفر.
5. **نمسح كل الـembedding على السيرفر نهائيًا.**
6. **نرفع ملفاتنا المتفق عليها** (حوالي 85%، والناقص مش مشكلة).
7. **نختبر Qdrant:** كل الـembedding اتخزن؟ والتقسيم عام/خاص صح؟
8. **نختبر رفع ملف طالب** ونتأكد إنه اتخزن.
9. **نحذف `university_materials` و`student_materials` القديمة** (الـcollections والكود)، لأننا مابنستعملهمش.

## قايمة الاكتشاف: كل التحسينات والمؤجّل (مصدر كل بند بين قوسين)

### أ) جودة البحث والإجابة
1. **أسئلة «الملف كله» أو «المقرر كله»** (لخّص الكتاب): `question_scope`، وملخصات متدرجة وقت الفهرسة (RAPTOR). (11-08: سؤال WHO، اتقاس 0.0006)
2. **اسم المقرر والفصل والدرس في النص اللي بيتعمله embedding.** (11-08)
3. **قاطع الجمل يعرف «؟» و«؛».** (11-08)
4. **سؤال عربي على كتاب إنجليزي:** ترجمة السؤال قبل البحث والـrerank. (مؤجّل 11-01. وفي 11-08 الأسئلة المحددة بالعربي جابت 0.99، فلازم نقيس الأول)
5. **تنضيف الفهرس** من الغلاف وصفحة الحقوق والفهرس والمراجع والمقدمة وأسئلة الـMCQ. (مؤجّل 11-01 و11-02)
6. **الـreranker بيقدّم صفحة الغلاف** لما السؤال يذكر اسم الكتاب. (11-02)
7. **تقسيم السؤال المركّب**، وبحث لكل جزء. والموديل بيجاوب الجزء الأول بس. (مؤجّل 11-02 و11-05)
8. **فحص إن الاستشهاد مسنود بالمصدر** عن طريق الـreranker، تسجيل بس (E). والموديل بيستشهد بصفحة غلط أو مابيستشهدش. (11-01، مخطط)
9. **اعتماد prompt الإجابة:**
   - v10 (plan ثم answer) لسه ماتقاسش؛
   - حلقة الـprompt ماخلصتش.
   (11-02 و11-05)
10. **تجربة «إنجليزي وبعدين عربي»** (F)، والمالك موافق على التجربة. وself-translate محتاج موديل منفصل، وده قرار تكلفة. (11-05)
11. **قياس إعدادات التوليد** (replay مدفوع)، وده بيحدد profile الإعادة. ومعاه قياس الـn-gram guard. (11-08، مبني ومستني)
12. **الإجابات العربي قصيرة أوي:** إجابة المعلومة جملة واحدة. (11-08)
13. **رسالة «مالقيتش» مضللة** في طلب الملخص، وفي «ضيف للمكتبة». (11-08)
14. **قراية الصور مش موثوقة.** محتاج قياس على أشعة تشخيصها معروف. (11-03)

### ب) المكتبة والفهرسة
15. **⚠️ مقرر فيه أكتر من 100 ملف، كل أسئلته بتفشل** (`management.py:763`). **لازم يتحل قبل رفع المحتوى**، لأن مقررات زي Visual Perception (27 درس) هتعدّي 100. (11-03، ولسه موجود)
16. **السؤال اللي جاي مع ملف يستنى الملف.** (11-08)
17. **نفس الملف لو اترفع مرتين بيتفهرس مرتين**، والمفروض نمنعه بالـsha256. وسباق أول رفع بيرجّع 503. (11-03)
18. **حساب جديد بنفس الإيميل بيورث ملفات القديم.** (11-03 P1)
19. **استبدال الملف:** النسخة القديمة بتفضل نشطة. (11-03 P1)
20. **crash في نص الفهرسة بيبدأ الـembedding من الصفر.** (11-03 P2)
21. **أخطاء المكتبة كلها `library_conflict`**، والأدمن مش عارف السبب. والدرس المحذوف بيخبي ملفات الأدمن. (11-01)
22. **التقطيع الدلالي بيعمل embedding للجمل**، يعني نداءات GPU مضاعفة. (11-08، قياس)
23. **الـPDF الممسوح ضوئيًا مابيتقريش في الـLMS** (مفيش OCR، قرار ق-J). وتسمية الـPDF `slides`. (11-08)

### ج) الـGPU والتشغيل
24. **مفيش أي طلب للـGPU قبل ما يبقى جاهز فعلًا** (11-08، ومعاه صورة سجل Modal من المالك).
    - **الأعراض:** عشرات من `POST /v1/hybrid/embeddings` و`GET /readyz` بترجع **503 في 0ms ومن غير container** وقت التشغيل البارد.
    - **مصدر الطلبات مش بس فهرسة الملفات:** كمان embedding السؤال في البحث (الـdispatcher، ومحاولات الـgateway، 8 في 20 ثانية)، وأدوات القياس.
    - **الحل:** بوابة جاهزية واحدة مشتركة (في الـgateway أو port مشترك).
      - كل اللي بينادي الـGPU (الـworker، والـdispatcher، والأدوات) **يستنى `ready` المؤكد بـbackoff**، وبعدين يبعت.
      - مفيش embedding ولا rerank ولا generation بيتبعت لـcontainer مش قايم.
      - طلب الإيقاظ واحد بس، مش طلب عن كل سؤال.
25. **مسح Qdrant وبناؤه من جديد**، وحذف الـdense القديم كود وcollections. (11-08)
26. **FP8 KV و`mem_fraction_static`** بالقياس، والمالك عايز FP8. (11-08)
27. **تأكيد السحب الكبير من الـLMS** (`--confirm-mass-withdrawal`)، و**تنبيه** لما المزامنة تفشل. ومفيش تنبيهات عمومًا. (11-08)
28. **سؤال اتعدّل في قناة هادية** بيستنى الرسالة الجاية. (11-03)

### د) نضافة الكود (§11)
29. **الإعدادات متفرقة وبتتقري وقت الـimport** (`qdrant.py`، و`semantic_ingestion.py`)، وإعدادات المكتبة اسمها بيبدأ بـ`RAVEN_`. (11-08)

### هـ) ميزات مستنية قرار المالك
30. B1 تقييم 👍/👎، وB2 مسح السجل، وM2 أكتر من مقرر في سؤال موبايل، وR6 فلتر المقررات في Raven. (11-05)
31. تشغيل دافي للـGPU (warm floor)، وده قرار تكلفة. (11-05)

### و) التقييم والمحتوى والمتابعة
32. **eval RAG كامل بإجابات معلّمة** على كتب حقيقية، فيه: Recall@5، والـfaithfulness، والاستشهادات، ولكل نوع سؤال. (11-08)
33. **المحتوى:**
    - تنزيل وتحقق؛
    - تأكيد ترخيص StatPearls بشريًا؛
    - Wikipedia مقبول مؤقتًا؛
    - CEHJ يدوي؛
    - قايمة الفجوات للكلية.
34. **متابعات:** رد مطوّر الموبايل، وإشعارات إبراهيم، والـpush لـ`dev` و`main`، وحساب كتابة في الـLMS.

### ز) جديد من قياس الجودة (11-08، `design/review/eval/QUALITY-REPORT-20261108.ar.md`)
35. **الإجابة بتقف بعد المقدمة** («…كالتالي:»): 8 من 43، والموديل هو اللي بيوقف. **محتاج قياس السبب** (الـsampling والـrepetition_penalty) قبل أي إصلاح.
36. **تشخيص صورة مش موجودة:** «الأشعة اللي بعتها طبيعية ولا لأ؟» اترد عليه «غير طبيعية».
37. **أخطاء علمية في الإجابات العربي من المعرفة العامة.** بيدعم تجربة «إنجليزي وبعدين عربي» (بند 10).
38. **المصطلحات الطبية مش بتتكتب بالإنجليزي** في الإجابات العربي.
39. **العامية بتفشل في الـrerank** (0.01–0.03) مع إن المقطع موجود في أول 20. والفصحى أضعف من الإنجليزي. الحل: صياغة السؤال للـrerank (فصحى أو إنجليزي). وده بيوسّع بند 4.
40. **الإجابة المقطوعة بتتنسخ من التاريخ** («ok»). فلتر التاريخ لازم يشيل الإجابة الناقصة كمان.
41. **الرد على الكلام العادي بالإنجليزي** على رسالة عربي.
42. ~~زمن ردود شاذ~~ **اتحقق منه، ومش مشكلة في السيستم:**
    - السبب حد الأسئلة: 10 كل 5 دقايق، فالـAPI رجّع 429. وأداة الـeval بتستنى وتحسب الانتظار في الزمن.
    - الـjobs نفسها خلصت في 0.5–3 ثواني.
    - **التعديل:** الـeval يمشي على قد الحد.

## التحقق والأبحاث (11-08)
- **الملفات:**
  - `design/review/eval/VALIDATION-20261108.ar.md`
  - `RESEARCH-GENERATION-20261108.ar.md`
  - `RESEARCH-RETRIEVAL-20261108.ar.md`
  - `EARLY-STOP-*.jsonl`
- **الوقف بعد المقدمة:**
  - الموديل نفسه بيطلّع `<|im_end|>` (`matched_stop=151645`، واحتماله 36% بعد «are»).
  - ده بيحصل في **كل** إعدادات التوليد، ومع أي system prompt، وكمان من غير system prompt خالص.
  - **`min_tokens: 48` بيحلها بالكامل** ومابيطوّلش الإجابة القصيرة. بس بيطوّل التحيات، فيتطبّق على الأسئلة الدراسية بس.
  - `logit_bias` على EOS: مالوش أثر.
- **الصورة المخترعة:** تحليل الرسالة رجّع `refers_to_attachment=false`. ومفيش تسجيل للحقل ده (فجوة مراقبة).
- **«ok»:** اتحلل كـsocial، والـsocial بيبعت التاريخ كله، فنسخ الإجابة المقطوعة. وفلتر التاريخ مش هيلقطها.
- **المصطلحات الإنجليزي ولغة الرد:**
  - التعليمة موجودة في الـsystem بس، وسطر السؤال في رسالة المستخدم بيقول «in Arabic» بس.
  - مسار social وclarify مالهمش تعليمة لغة في رسالة المستخدم.
- **الـ503:** الـdispatcher **مابيبعتش embedding قبل الجاهزية** (0 من 14 فشلوا). الـ503 جت من:
  - فحوص الجاهزية نفسها، ودي بتصحّي الـGPU؛
  - **سكربتات القياس بتاعتي** اللي بتنادي من غير فحص؛
  - والـworker الساعة 11:21.

## ترتيب البلان المقترح (للتأكيد مع المالك قبل الكتابة)
**ق: قرارات وموارد قبل البدء**
- حساب كتابة في الـLMS.
- تأكيد ترخيص StatPearls بشريًا.
- ميزات البند 30 و31: تدخل ولا لأ.
- مصدر أشعة تشخيصها معروف للبند 14.
- تكلفة موديل ترجمة (self-translate).

**1. التوليد (أعلى أثر):**
- `min_tokens` للأسئلة الدراسية.
- كشف «الإجابة الناقصة» للتاريخ والإعادة.
- اللغة والمصطلحات في رسالة المستخدم لكل المسارات.
- الصور: تحسين التحليل وتسجيل الحقل.
- تاريخ الـsocial.
- تجربة «إنجليزي وبعدين عربي».

**2. البحث:**
- صياغة السؤال للـrerank (`search_query_en`) عشان العامية والفصحى.
- اسم المقرر والفصل والدرس في الـembedding.
- «؟» في قاطع الجمل.
- نوع الصفحة (غلاف، أو فهرس، أو مراجع).
- أسئلة الملف أو المقرر كله.
- تقسيم السؤال المركّب.
- فحص الاستشهاد (تسجيل بس).

**3. المكتبة:**
- حد الـ100 ملف ⚠️.
- السؤال يستنى ملفه.
- التكرار والسباق.
- نفس الإيميل.
- استبدال الملف.
- استكمال الفهرسة.
- أكواد الأخطاء.
- embedding الجمل مرتين.
- الـOCR للـLMS، وتسمية `slides`.

**4. الـGPU والتشغيل:**
- بوابة الجاهزية للـworker والأدوات.
- أداة إعادة بناء Qdrant، وحذف كود الـdense.
- تأكيد السحب، والتنبيه.
- السؤال المعدّل.
- تنضيف الإعدادات (§11).
- الـeval على قد حد الأسئلة.
- **أداة رفع للـLMS** (الـclient مافيهوش upload).

**5. القياس:**
- eval RAG كامل بإجابات معلّمة.
- replay التوليد.
- v10.
- FP8 و`mem_fraction` (وقت الـdeploy).

**6. المحتوى محليًا** (بالتوازي مع 1–5): تنزيل وتحقق.

**7. الـdeploy (لما المالك يحدد):**
- build، وbackup، وModal، وmigrate.
- **مسح كل الـcollections.**
- رفع ملفاتنا في الـLMS.
- مزامنة وembedding بعد `ready`.

**8. الاختبار على السيرفر:**
- أعداد Qdrant والتقسيم.
- رفع ملف طالب.
- e2e 39/39.
- eval قبل وبعد.

**9. بعد النجاح:**
- حذف الـcollections القديمة لو فضلت.
- رد المطوّر، وإبراهيم، والـpush.

## قياس الجودة الحالية (✅ اتعمل 11-08)
1. **`assistant_eval.py`** (43 سؤال: حقيقي ومحجوز) على الإنتاج الحالي، كخط أساس للسلوك.
2. **probe البحث** (`WHO-RERANK-PROBE`) على ملف WHO، بحوالي 30 سؤال متعلّمين بالنوع:
   - معلومة، ومفهوم، ومركّب، وعام؛
   - برّه المادة؛
   - عربي فصحى، وعامية، وإنجليزي؛
   - سؤال بيذكر اسم الكتاب.

   ولكل سؤال: الـrecall، ودرجة الـrerank، وعدّى الحد ولا لأ، والإجابة.
3. **النتيجة:** جدول نقط الضعف بالأرقام، وده اللي بيحدد أولويات البلان.

---

# مسودة سابقة (قبل طريقة الشغل الجديدة): المراحل A وB وC

## Context
**قرارات المالك النهارده:**
- الـGPU يفضل زي ما هو.
- الجامعة موافقة إننا نرفع محتوى مؤقت في الـLMS.
- **مفيش embedding** غير لما آخر نسخة ترتفع على السيرفر.
- **مفيش رفع كتب أو مواد على السيرفر دلوقتي.**
- المحتوى يبقى للمقررات اللي موجودة بس، باللي لقيناه (573 درس من 671).

**اللي اتأكد بالقياس على الإنتاج:**
- Qdrant مطابق لقاعدة البيانات (1204 و444 نقطة)، ومفيش batch ضاع.
- لكن **أول job بيخبط في الـGPU النايم ويفشل** قبل ما الـworker يستنى. ده حصل لملف WHO الساعة 11:21.
- السؤال اللي بيتبعت مع ملف بيتجاوب قبل ما الملف يخلص.
- البحث مابيشوفش أسماء المقرر والفصل والدرس.
- قاطع الجمل مابيعرفش «؟».
- مفيش طريقة نأكد بيها سحب محتوى كبير من الـLMS.

**الهدف:**
1. نسخة واحدة نضيفة فيها كل التعديلات.
2. وقت رفعها، Qdrant يتمسح ويتبني من الصفر، من غير أي خلط بين القديم والجديد، ومن غير ما أي job يتبعت قبل ما الـGPU يبقى جاهز فعلًا.
3. المحتوى يتجهز ويتأكد منه محليًا بس.

## المرحلة A: تعديلات الكود (محلي)
**A0: اللي اتعمل ولسه ماترفعش.**
- `a34decc` (تنضيف التاريخ).
- الدفعة 3: فحص الإجابة وإعادة التوليد.
- الدفعة 4: السد الأمني لـ`custom_logit_processor`، والـdecoding guard مقفول، و`profiles.py`.
- دول بيدخلوا النسخة زي ما هم، والـcommit بطلب المالك.

**A1: مفيش job على GPU نايم.** الملفات: `scr/stores/library/model_wait.py` و`worker.py:564`.
- `ModelWaitGate` تبقى **مقفولة من الأول**.
- لو فيه job `index` أو `reindex` مستني: الـworker مايستلمهوش غير لو آخر `ready` حصل من أقل من `RAVEN_LIBRARY_MODEL_READY_FRESH_SECONDS`. الافتراضي 240، وده أقل من الـscaledown (300).
- الفحص بيصحّي الموديل، **فبيحصل بس لو فيه شغل GPU مستني فعلًا**. `cleanup` و`lms_sync` بيتاخدوا من غير فحص.
- `cold_start_seen` يفضل احتياطي.
- اختبارات: البوابة مقفولة، وبعد `ready` بتتفتح، والـ`ready` القديم بيرجّع الفحص، ومفيش فحص لو مفيش job GPU.

**A2: اسم المقرر والفصل والدرس في النص اللي بيتعمله embedding بس.**
- `ClaimedIndexContext` (`contracts.py:371`) ياخد `chapter_title`، بنفس طريقة `_lesson_title` في `core.py:1761`.
- في `_embed_chunks` (`pipeline.py:599`) النص اللي بيتبعت هو `"<course> — <chapter> — <lesson> — <book>\n" + chunk.text`، وده للـdense والـsparse.
- `payload.text` و`text_digest` مابيتغيروش، عشان `_validate_payload` في `hybrid_qdrant.py:621` يفضل سليم.
- الـpayload بياخد `embedding_text_version`.
- الإعداد `RAVEN_LIBRARY_EMBED_CONTEXT_HEADER` (الافتراضي true). وبيتقاس على الـeval بعد الرفع، والقفل = false ومعاه reindex.

**A3: قاطع الجمل يعرف «؟» و«؛».**
- `_SENTENCE_SPLIT_REGEX` (`semantic_chunker.py:25`) يبقى `(?<=[.?!؟؛])\s+`.
- إصدار سياسة التقطيع يدخل في الـ`chunking_fingerprint`.

**A4: إعادة فهرسة كاملة مرة واحدة.**
- `LESSON_NOTES_INDEX_REVISION` يبقى `"notes-index-v3"` (`lms_sync.py:433`).
- ثابت جديد `LMS_ATTACHMENT_INDEX_REVISION` يدخل في الفرعين بتوع `_attachment_digest` (`lms_sync.py:497,501`).
- بكده مزامنة واحدة بتعيد استخراج وتقطيع وembedding كل محتوى الـLMS.

**A5: السؤال اللي جاي مع ملف يستنى الملف.**
- الـinbox (`frappe_rest/inbox.py` في `_question`، بنفس منطق `_batch_image`) يربط الـ`File` اللي في نفس `message_batch_id`، ويبعت `idempotency_key` بتاعه مع السؤال.
- الـdispatcher (قبل الـretrieval، بنفس نمط `answer_queue_wait.py`) يسأل `InboxFileIntake.state`:
  - **لسه بيتجهز:** requeue بـ`failure_kind="file_staging"`، تحت نفس الـdeadline (8 دقايق).
  - **جاهز:** يدخل في الاختيار (`private_resource_ids`).
  - **اترفض:** رد ثابت.

**A6: تأكيد السحب الكبير.**
- `tools/lms_sync run --confirm-mass-withdrawal` بيوصّل `confirm_mass_withdrawal` لـ`LmsSync.run` (`lms_sync.py:554`) عن طريق `lms_sync_targets` أو flag على الـjob.
- وحدث `lms_sync_failed` بمستوى error في السجل، فيه الكود.

**شروط كل تعديل** (CLAUDE.md §11):
- إعدادات typed، واختبارات جنب الكود.
- `make lint-ratchet` ≤ 265، والحزمة على MariaDB (الـ8 المعروفين بس)، والملفات الجديدة في `non_rag_inventory`.

## المرحلة B: تجهيز المحتوى (محلي بس، بالتوازي مع A)
- **4 وكلاء تنزيل** بنفس المسارات L1–L4، من `ALL-sources.json`، لمكان `.cache/lms-content-20261108/files/<course_id>/<ch>-<l>/<اسم الملف زي ما هو>`.
- **صفحات HTML** بتتحفظ PDF أو TXT نظيف، ومعاها سطر المصدر والترخيص.
- **ND** (StatPearls وCLEAR): من غير أي تعديل.
- **الافتراضي لحد ما المالك يقرر:**
  - **Wikipedia:** مقبول كمحتوى مؤقت.
  - **StatPearls:** مايتنزّلش غير بعد ما إنسان يأكد الترخيص ويتأكد إن مفيش قيد AI (NCBI حاجب الأدوات).
  - **CEHJ:** يدوي بس.
  - **نسخ OpenStax القديمة:** مستبعدة.
- **التحقق:** `verify_files.py` (نفس محمّل الـLMS، من غير OCR)، وبعده `MANIFEST-20261108.csv` و`VERIFY-20261108.ar.md`.
- الفجوات (98 درس) قايمة للكلية.
- **مفيش رفع على السيرفر ولا الـLMS، ومفيش embedding.**

## المرحلة C: السيرفر (لما المالك يحدد المرحلة بس)
1. إبلاغ إبراهيم.
2. `build_release.sh <commit>`، ونقل الملفات، والتحقق من `SHA256SUMS`، و`install_release.sh` من غير activate.
3. `dc stop api dispatcher library-worker`.
4. إيقاف المزامنة: `RAG_LMS_SYNC_ENABLED=false` (`RUNBOOK §11.5`).
5. `backup.sh --stop-writers --label pre-<commit>`. ده بياخد snapshot لكل الـcollections، ونسخة برّه السيرفر.
6. migrate لو الـhead اتغيّر، وبعدين `install_release.sh --activate`.
7. Modal: `prepare2 run --yes --profile production`، لأن الدفعة 4 فيها تعديل في `http_server`. وبعدين `dc up -d gateway`.
8. **التنضيف:** `DELETE /collections/<name>` للأربعة (`*_hybrid_v1` والـdense القديمة)، عن طريق `qdrant_api` في `backup-lib.sh:197`. وبعدين `qdrant-init`، فبيتعملوا فاضيين.
9. `dc up -d`.
10. `tools.lms_sync run --yes`. البوابة (A1) بتستنى `ready`، وبعدين بيتعمل embedding لكل المحتوى في collections نضيفة.
11. **التحقق من الأعداد:** نقط Qdrant = مجموع chunks الـmanifests النشطة. وصفر job فاشل.
12. ملف WHO الخاص بيترفع تاني من Raven، أو بيتسحب.
13. `assistant_e2e.py --images --raven`، والـeval، و`check_modal_runtime_cost.py`، وتشغيل المزامنة تاني.

**الرجوع:** `restore.sh --replace-collections` من الـbackup.

## التحقق
- **محليًا:** اختبارات الوحدة لكل من A1–A6، والحزمة على MariaDB، و`lint-ratchet`، و`verify_files.py` على كل الملفات المنزّلة.
- **على الإنتاج** (المرحلة C): عدد النقط = عدد الـchunks، و`index failed = 0`، ومفيش محاولة تانية بسبب cold start، و39/39 في الـe2e.

---

# خطة أفضل الممارسات: التكرار، والنسخ من السياق، والأخطاء العلمية، وكفاءة الـGPU (2026-11-08)

> **سجل تاريخي.**

## Context
- **المشكلة:**
  - صورة المالك فيها الـjob `2304dd01` (2026-11-08، على الإصدار `45c297b`): إجابة متكررة («يُعرف باسم الجسم البصري» ×3)، وفيها أخطاء علمية.
  - **السبب المثبت بالأرقام:** `ROOT-CAUSE-REPETITION-HALLUCINATION-20261108.ar.md`.
    1. المادة اللي اختارها الطالب مفيهاش غير مقطعين، فالإجابة طلعت من ذاكرة موديل 8B بالعربي.
    2. نفس الإجابة الفاسدة كانت **مرتين في التاريخ**، والموديل نسخها بالـgreedy.
    3. `repetition_penalty` في SGLang v0.5.19 بيتحسب على الإجابة بس ومرة واحدة لكل توكن، فمش بيمنع النسخ من السياق.
    4. كاشف التكرار كان بيدوّر على 8 كلمات، وكان فيه bug في التشكيل.
- **المطلوب:** نطبّق أفضل ما في الأبحاث، بالترتيب الأعلى أثرًا والأقل تكلفة، **ومن غير hard-coding**، وكل رقم يتقاس على الإنتاج قبل ما يتعتمد.
- **اللي اتعمل محلي ولسه ماترفعش:** تنضيف التاريخ.
  - الإجابة المشوهة مابترجعش للـprompt: seq-rep-4 > 0.11، أو صدى، أو فاضية، والحكم على النص زي ما الموديل طلّعه.
  - تصليح التشكيل.
  - اتقاس على 96 إجابة: 12 اتشالوا وكلهم فاسدين، و84 فضلوا.
  - الحزمة كلها عدّت (الـ8 المعروفين بس)، والـratchet 265.

## المراحل (بالترتيب، وكل مرحلة بقياس قبل ما نعتمدها)

### المرحلة 0: رفع تنضيف التاريخ (جاهز)
- commit محلي على `mvp-0.0.2`، وبعدين `build_release.sh`، وبعدين backup و`install_release.sh --activate`، وبعدين `assistant_e2e.py --images --raven` (39/39).
- **الدليل:** نعيد سؤال الصورة نفسه في نفس المحادثة، ونتأكد إن السجل فيه `history_answer_dropped_repetitive` وإن الإجابة اتغيّرت.

### المرحلة 1: أداة قياس ثابتة جوه الـrepo (بدل سكربتات الـscratchpad)
- **أداة جديدة:** `tools/dev/answer_replay/`:
  - `build.py`: بيبني bundle بالحالات والـprofiles؛
  - `runner.py`: بيتشغّل جوه حاوية الـdispatcher (`docker exec -i … python -`)، وبيستخدم `MedMoHttpChatClient` و`_gateway_request` زي ما اتجرّب قبل كده، ومعاه إعادة محاولة على 429 و503؛
  - `score.py`.
- **الحالات:**
  - أسئلة `tools/dev/eval_questions.json` (حقيقية ومحجوزة)؛
  - **حالات بتاريخ مسموم** (إجابة متكررة في التاريخ، زي 2304dd01)؛
  - أسئلة «بالتفصيل» بالعربي والإنجليزي.
- **المقاييس** (من `scr/shared/answer_quality.py`، من غير ما ننسخ الكود):
  - `repetition_rate` (seq-rep-4)؛
  - `new_word_count` (الصدى)؛
  - فاضي؛
  - `finish_reason`، والتوكنز، والزمن؛
  - نسبة المصطلحات الإنجليزي في الإجابة العربي؛
  - وقف بعد مقدمة. ده علامة قياس بس، وموجودة في `tools/dev/assistant_eval.py`.
- **الـprofiles العشوائية:** بنشغلها بـ`sampling_seed` (موجود في SGLang)، **3 seeds** لكل حالة، عشان النتيجة تتكرر بنفس الشكل.
- **المخرجات:** `design/review/eval/REPLAY-<profile>-<date>.jsonl`، وملخص `.ar.md`.
- **الاختبارات:** `test/tools/dev/test_answer_replay.py` (البناء والتقييم من غير GPU).

### المرحلة 2: قياس الـdecoding (من غير redeploy؛ الإعدادات بتعدّي للـGPU زي ما هي)
- **الـprofiles اللي هنقيسها** (Holtzman 2020):
  1. الحالي: `temperature 0` و`repetition_penalty 1.1`؛
  2. إعدادات الـmodel card: `0.7` و`top_p 0.8` و`top_k 20`، مع `repetition_penalty 1.1`؛
  3. nucleus: `0.6` و`top_p 0.9`، مع `repetition_penalty 1.05`.
- **شرط الاعتماد** (على المجموعتين، والـ3 seeds):
  - صفر إجابة مشوهة؛
  - الوقف بدري ≤ الحالي؛
  - طول إجابات «بالتفصيل» ≥ الحالي؛
  - **مراجعة بشرية** (المالك أو طبيب) لعينة من 12 إجابة في الصحة العلمية: لازم ماتبقاش أسوأ.
- **لو profile كسب:** يبقى الافتراضي عن طريق `RAVEN_CHAT_ANSWER_*` في compose و`.env.production`.
- **لو ماحدش كسب:** الـgreedy يفضل، والـprofile الأحسن يبقى profile إعادة التوليد في المرحلة 3.

### المرحلة 3: فحص كل إجابة جديدة، وإعادة توليد مرة واحدة (C2، للقناتين)
**الإعدادات:**
- **`SamplingProfile`** (frozen dataclass) في `scr/integrations/raven_chat_service.py`، فيه:
  - `name` و`temperature` و`top_p` و`top_k` و`presence/frequency/repetition_penalty` و`fields()`.
  - الـprofile بتاع الإعادة بيتقرا من `RAVEN_ANSWER_RETRY_*` (`TEMPERATURE` و`TOP_P` و`TOP_K` و`REPETITION_PENALTY`)، وقيمه من المرحلة 2.
- **`AnswerQualitySettings`** (`scr/shared/answer_quality.py`)، حقول جديدة:
  - `answer_max_repetition_rate`: الافتراضي من نفس القياس، 0.11؛
  - `answer_repetition_ngram_words` (4)؛
  - `regeneration_enabled` (true)؛
  - `regeneration_timeout_seconds` (مثلًا 120)؛
  - والـenv: `RAVEN_ANSWER_*`.
- **فحص الإجابة الجديدة:** دالة `degenerate_answer(text, question, …)` بتعيد استعمال `repetition_rate` و`new_word_count`.

**تمرير الـprofile** (معامل اختياري `sampling: SamplingProfile | None = None`؛ `None` = السلوك الحالي):
- `MedMoHttpChatClient._generate` (≈902، بعد `payload.update(sampling_extras())` في 925) و`generate_with_telemetry` (887)؛
- `_generate_with_telemetry` في `raven_chat_service.py:1860` و`raven_job_service.py:4433`؛
- `stream_chat_answer` (1814)؛
- `scr/stores/llm/medmo_chat_model.py:126`؛
- الـfakes في `test_medmo_chat_model.py` و`test_raven_trace_binding_order.py`.

**الربط في `_generate_answer`** (`scr/integrations/raven_job_service.py`، بعد `answer, _ = _answer_fields(outcome)` عند ≈1823، وقبل `truncate_loop`):
- **الحكم على الإجابة زي ما طلعت**، ومعاه فحص الفاضي بعد `strip_outside_sources_declarations` (≈1891).
- **إعادة التوليد بتتعمل بس لو كل ده صح:**
  - `regeneration_enabled`؛
  - المسار مش صورة، ومش structured، ومش social أو clarify، ومش v10؛
  - الوقت الباقي (`_native_library_remaining_seconds`، 442) ≥ `regeneration_timeout_seconds`؛
  - `lease.assert_held()`.
- **خطوات المحاولة التانية:**
  - `invocation = dataclasses.replace(invocation, run_id=uuid4())`، وحدث `"plan"` بالـrun_id الجديد، وتحديث `run_id` المحلي (بيتستعمل في `bind` و`_record_native_library_retrieval` و`_stage_timing`)؛
  - **من غير** `mark_generation_started` تاني (بيرمي `JobLeaseLost`)، و**من غير** `_run_native_library_generation`؛
  - `anyio.fail_after(remaining)`؛
  - `on_delta=None` (الموبايل مفيهوش بث؛ وفي Raven، `generation_finished` بيحمل النص النهائي)؛
  - نفس `model_messages`، و`sampling=retry_profile`.
- **لو التانية مشوهة كمان:** نسلّم الأقل تكرارًا بعد `truncate_loop`. **الطالب عمره ما يفشل.**
- **قفل القناة في Redis:** بنزوّد `regeneration_timeout_seconds` على `lease_seconds` (≈1255) لما الإعادة تكون مفعّلة. ونتأكد إن `generation_lease_seconds=460` كفاية، وإلا بنرفعه في compose بقياس.

**السجل والتتبع:**
- **`answer_decision`:** حقل اختياري جديد `regeneration_reason: Literal["empty","repetitive","echo"] | None`، على نمط `observation_kind`:
  - التحقق في `__post_init__`؛
  - `canonical_json` فقط لو موجود؛
  - أشكال `from_canonical_json` (≈836)؛
  - `_native_answer_decision` (≈4270)؛
  - `trace_redaction.py`: `IDENTIFIER_FIELDS` و`_ENUMS`.
  - **ماينفعش نستعمل `fallback_status`،** لأنه جزء من العقد العام.
- **LangSmith:** قاعدة `prior_answer_outcome_invalid` (`trace_langsmith.py:678-680`، و`tools/langsmith_verification/langsmith_linkage.py:384`، و`test/scr/test_trace_linkage.py:230-237`) بتسمح بـrun إجابة سابق **واحد** لما الـdecision يكون فيه `regeneration_reason`.
- **المقاييس:** `error_code=answer_regenerated_<reason>` و`answer_regeneration_kept_better`، ومش محتاجين allowlist.

**الاختبارات:**
- `_run_m53_library_answer` يقبل `raw` كـsequence: الأولى مشوهة والتانية سليمة. ونتحقق من:
  - مكالمتين؛
  - run_id جديد؛
  - `regeneration_reason`؛
  - لا `mark_generation_started` تاني؛
  - `on_delta=None`.
- حالات: الوقت مش كفاية، فمفيش إعادة؛ الاتنين مشوهين، فالأقل تكرارًا؛ صورة أو social، فمفيش إعادة.
- تحديث التعليقات اللي بتقول «never regenerates» (≈1660 و2137 و2627).

### المرحلة 4: منع تكرار الـn-gram على الـGPU (built-in في SGLang)، والسد الأمني اللي ليه أولوية
**أ. سد أمني فوري، حتى لو الميزة مقفولة:**
- `http_server.py` (`_validate_chat_payload` ≈918، جنب رفض `rid`): أي `custom_logit_processor` أو `custom_params` جاي من العميل يترفض بـ400.
- نفس الرفض في الـgateway (`scr/gpu_modal/gateway/app.py` ≈1206)، كطبقة دفاع تانية.

**ب. الميزة (مقفولة افتراضيًا):**
- **الإعدادات:** `config.py`، حقل `sglang_enable_custom_logit_processor` (bool صارم زي `allow_scale_to_zero`، 273-298)، ومعاه `decoding_guard_ngram_size` و`decoding_guard_window_size`. وفي `_validate_relationships` نتأكد إن الـguard مايتفعلش من غير الـflag.
- **التشغيل:** `runtime.py` (≈212، زي `--enable-metrics`) بيضيف `--enable-custom-logit-processor`.
- **الصورة:** `Dockerfile` فيه `RUN python -c "import dill, sglang.srt.sampling.custom_logit_processor"` كبوابة build. ولو `dill` ناقص، بنضيفه بإصدار مثبّت.
- **السيرفر:** `http_server.py` بيقبل اسم من allowlist بس، `decoding_guard: "raven_no_repeat_ngram_v1"`، على نمط `_validate_structured_response_format` (976-1012).
  - السيرفر هو اللي بيحقن `custom_logit_processor` (`DeepseekOCRNoRepeatNGramLogitProcessor.to_str()`، وبيتحسب مرة واحدة عند الإقلاع) و`custom_params` بقيم السيرفر.
  - وبيرفض الاسم لو الـflag مقفول.
- **العميل:** `RAVEN_CHAT_ANSWER_DECODING_GUARD` (None | الاسم)، وبيتبعت من `sampling_extras`.
- **الاختبارات:**
  - `test_runtime.py`: الـflag حسب الإعداد؛
  - `test_http_server.py:540-598`: الحقن موجود، وحقل العميل بيترفض، والاسم بيترفض لو الـflag مقفول؛
  - `test_config.py`.
- **التشغيل الفعلي:**
  - redeploy لـModal (بموافقة)، وبعدين المرحلة 1 بـguard مقفول ومفتوح، وn-gram ∈ {8, 12, 16} توكن. ده لأن التوكنز العربي متقطعة، والقيمة الصغيرة ممكن تمنع تكرار مصطلح طبي مشروع.
  - **شرط الاعتماد:** صفر تكرار، ومفيش مصطلح متقطع، ومفيش زيادة في الوقف بدري.

### المرحلة 5: إعدادات الـGPU (كفاءة واستهلاك)، بالقياس
**أ. القيم بتاعة الإنتاج تبقى مكتوبة في الكود:**
- ملف profile متتبَّع (`scr/gpu_modal/query_path_inference/profiles.py`: `production = {modal_gpu: "L40S", …}`).
- `prepare2 run --profile production` بيطبّقه، وبيرفض النشر من غير profile.
- **السبب:** النهارده L40S جاي بس من `RAG_QUERY_MODAL_GPU` في سطر الأمر، والافتراضي L4 (اللي فشل يوم 11-01).

**ب. قياس الذاكرة الحقيقي:**
- `gpu_free_bytes_after_load` و`kv_pool_tokens` و`kv_bytes_per_token` و`resolved_kv_cache_dtype` بيتسجّلوا في الـreadiness (`http_server.py`) وفي `validate_runtime_measurements` (`config.py:388`)، **بس ماحدش قراهم ولا اعتمد عليهم.**
- بنجمعهم من أول تشغيل بارد (log وreadiness)، ونكتبهم في تقرير.

**ج. `--kv-cache-dtype fp8`** (طلب المالك):
- L40S (Ada) بيدعم FP8.
- **الخيارات:**
  - `fp8_e5m2`: مش محتاج scales؛
  - `fp8_e4m3`: أدق، بس محتاج scales للـK وV. لو الـcheckpoint مافيهوش، بيستعمل 1.0.
- **الخطوة الأولى:** نقرا `config.json` بتاع الـcheckpoint على الـvolume `medmo-model` (قراية بس)، ونشوف `kv_cache_scheme` أو الـscales.
- **المكسب المتوقع:** نص البايتات لكل توكن KV، يعني تقريبًا ضعف الطلبات الطويلة اللي بتشتغل مع بعض.
- **القياس:**
  - `kv_pool_tokens` قبل وبعد؛
  - المرحلة 1 على نفس الحالات: التكرار، والطول، والوقف بدري، وعينة مراجعة بشرية، ومعاها **مسار الصور والسياق الطويل**.
- **الاعتماد:** لو مفيش أي تدهور، بيتكتب في الـprofile.

**د. `--mem-fraction-static`:**
- 0.75 اتحط يوم 2026-10-11 (commit «phase 2») **كقيمة بداية محافظة على L4 (24 GB)** عشان BGE-M3 والـreranker يشتغلوا جنبه، و**ماتقاسش أبدًا.** الكود نفسه بيقول «Requires measured combined memory headroom».
- **على L40S:** بعد قياس (ب)، نحسب المساحة اللي BGE-M3 والـreranker محتاجينها (بالـbatch 32 والطول 8192)، ونرفع الـfraction لأعلى قيمة آمنة، وبعدين نقيس OOM تحت ضغط.

**هـ.** `--schedule-policy lpm` (إعادة استعمال الـprefix cache) و`microbatch_enabled`: قياس بس، **ومفيش تغيير من غير رقم.**

### المرحلة 6: المحتوى، والحل الأساسي للأخطاء العلمية (RAG)
- **مزامنة LMS كاملة دلوقتي:** `python -m tools.lms_sync run` (GPU، بموافقة). دي بتعيد تقطيع الملاحظات (`LESSON_NOTES_INDEX_REVISION="notes-index-v2"`، في `scr/stores/library/lms_sync.py:433`)، وبتصلّح إن الإجابة بتاخد سطر العنوان.
- **تقرير تغطية لكل مادة** (`python -m tools.lms_sync report`): المقاطع والصفحات لكل مقرر، وبيوضّح المواد الفاضية زي «بصريات فسيولوجية».
- **طلب للكلية عن طريق إبراهيم:** كتب ومحاضرات كل مقرر تتحط في الـLMS كملفات مرفقة بالدروس (المزامنة اليومية بتاخدها). أو المالك يرفعها بنفسه من `/v1/admin` (رفع بـ`lesson_ref`، وبعدين `publication`)، ونجهّز له ملف خطوات.

### المرحلة 7: العربي والـprompt (قرارات وتجارب، ومفيش اعتماد من غير قياس)
- **Self-translate** (Etxaniz 2023): MedMO فشل فيها. محتاجة موديل ترجمة منفصل، وده قرار تكلفة للمالك. هنكتب اختيارين وتكلفتهم.
- **هيكل الإجابة جوه رسالة المستخدم** (P4/P6): نكمّل الجولات بأداة المرحلة 1، وبنفس شرط الاعتماد.

## الترتيب والرفع
| الدفعة | المحتوى | Modal؟ |
|---|---|---|
| 1 | المرحلة 0 | لأ |
| 2 | أداة المرحلة 1، والمرحلة 2 (قياس) | لأ (قياس مدفوع) |
| 3 | المرحلة 3، ومعاها الـprofile اللي كسب | لأ |
| 4 | المرحلة 4 (السد الأمني والميزة مقفولة)، و5-أ، وقراءات 5-ب، وبعدين قياس 4-ب و5-ج و5-د | **أيوه** |
| 5 | المرحلة 6 | مزامنة GPU |

- كل دفعة: commit محلي، وbackup، ورفع، و`assistant_e2e.py`، وتقرير.
- مفيش push غير بعد تأكيد المالك.

## التحقق
- **اختبارات الوحدة** جنب كل تغيير، والحزمة كاملة على MariaDB (الـ8 المعروفين بس)، و`make lint-ratchet` ≤ 265، وتسجيل الملفات الجديدة في `test/inventory/non_rag_inventory.py`.
- **على الإنتاج:**
  - `assistant_e2e.py --images --raven` (39/39)؛
  - أداة المرحلة 1 قبل وبعد كل تغيير: صفر إجابة مشوهة على المجموعتين، و3 seeds؛
  - السجلات: `history_answer_dropped_*` و`answer_regenerated_*`.
- **بعد أي شغل على Modal:** `tools/check_modal_runtime_cost.py`.
- **تحديث CLAUDE.md** بكل قرار.

---

# الخطة المجمّعة: إصلاح كل الأخطاء من أصلها، ومن غير hard-coding (2026-11-05)

## Context
- **النهارده اتراجع الإنتاج كله:**
  - خط الأساس: 43 سؤال؛
  - تتبّع 45 سؤال في LangSmith مرحلة مرحلة؛
  - 79 إعادة على موديل الإنتاج.
- **الأخطاء اللي اتكررت في الأسئلة الحقيقية والمحجوزة:**
  - loop؛
  - وقف بعد «وهي:»؛
  - إعادة كلام الطالب؛
  - رد فاضي؛
  - تشخيص صورة مش متبعتة؛
  - تأليف محتوى درس أو ملف؛
  - ذاكرة وملخص بيثبّتوا الهلوسة؛
  - استشهاد على كلام مش في المصدر؛
  - أخطاء علمية بالعربي.

**طلب المالك:** نصلّح كل خطأ **من أصله**، ونحسّن كل الردود بشكل عام (مش مخصص للرسايل اللي اتبعتت)، و**من غير أي hard-coding**: لا قوايم كلمات، ولا regex على لغة الطالب، ولا ردود على كلمات بعينها.

**قرارات المالك (2026-11-05):**
- تقسيم الرسالة الطويلة اللي فيها أكتر من سؤال، والبحث لكل جزء، **يتأجل**.
- نعمل تجربة «إنجليزي وبعدين عربي» للأخطاء العلمية.
- R5 وM1 وB3 والـthreads في LangSmith اتعملوا، ويفضلوا.

**المرجع:**
- `design/review/ROOT-CAUSES-AND-PRINCIPLED-FIXES-20261105.ar.md`
- `DEEP-TRACE-ANALYSIS-20261105.ar.md`
- `EVAL-BASELINE-20261105.ar.md`

**الحالة:**
- كل شغل النهارده محلي.
- الحزمة على MariaDB: 8595 عدّوا، والـ8 المعروفين بس، والـratchet 265.
- مفيش commit ولا رفع.

## مبدأ التصميم (القاعدة اللي بيتحكم بيها على أي تغيير)
- **القرار اللي بيعتمد على معنى كلام الطالب بياخده الموديل بمخرج منظم،** والكود بينفّذ حسب قيمة enum، مش حسب كلمات.
- **القرار اللي بيعتمد على حقيقة بنيوية بياخده الكود من البيانات:** فيه صورة؟ فيه مادة؟ النتايج اترفضت؟
- **أي رقم** (حد، أو penalty، أو طول) بيبقى **إعداد typed** وليه مصدر: قياس، أو معايرة على بيانات معروف إجابتها.
- **النصوص الثابتة اللي بتظهر للطالب** (رسايل النظام) **قوالب بنعرضها**، مش أدوات كشف. **ماتتستعملش أبدًا** لاكتشاف حاجة من كلام الطالب.
- **أوامر Raven** (`/مواد` و`/درس`…) واجهة معرّفة زي أسماء الـendpoints، مش تخمين لمعنى كلام الطالب. فدي مش hard-coding.

## A. نشيل المنطق المكتوب hard-coded
| المكان | البديل |
|---|---|
| `scr/shared/answer_style.refers_to_unsent_image` (regex) | C1: تحليل الرسالة، ومعاه حقيقة `attachments.images` |
| `scr/shared/answer_style.is_social_turn` (قايمة تحيات) والاستعمالين في `raven_job_service.py` | C1 (`turn_type=social`) |
| `raven_chat_service._SUMMARY_SELF_DESCRIPTION` (regex) | السبب اتعالج من الأصل: الملخص v2 بيسجّل كلام الطالب بس. ونسيب الفحص البنيوي القديم (`is_usable_summary`: فاضي، أو من غير حروف) |
| `answer_quality.ends_on_lead_in` | يتشال من الكود اللي بيشتغل على الإنتاج، ويفضل علامة قياس في `tools/dev/assistant_eval.py` بس |
| `retrieval_context._CLARIFICATION_PATTERNS` (regex لـ«ما خطواته») | C1 (`turn_type=unclear`) |
| `retrieval_context._native_followup_anchor` (قايمة «ok/تمام/شكرا») | **فاضل بقرار المالك:** إعادة صياغة البحث متأجلة. هنشيل منه قايمة الكلمات بس، ونستعمل `turn_type` من C1 علشان رسايل الموافقة ماتبقاش «موضوع» البحث |

## B. التوليد (loop والوقف بعد «وهي:»)
- **السبب:** تدهور النص في الـgreedy decoding.
- **الحل:** `RAVEN_CHAT_ANSWER_REPETITION_PENALTY=1.1`، وده متوصّل في compose من W3 (`scr/integrations/raven_chat_service.py` `sampling_extras`).
  - القيمة الافتراضية في compose هتبقى `${RAG_CHAT_ANSWER_REPETITION_PENALTY:-1.1}`.
  - القيمة اتقاست: 10/10 من غير loop ولا وقف.
  - **`presence_penalty` ممنوع**، لأنه زوّد الوقف.
- **احتياطي باقي:** `truncate_loop` (مقياس إحصائي).

## C. تحليل الرسالة قبل الإجابة (بديل كل القوايم)
### C1. مكالمة صغيرة بمخرج منظم، للقناتين
**الـprompt والـschema:** `scr/shared/prompts/turn.py` (جديد). `TurnAnalysis` بـPydantic، `extra=forbid`، وفيها:
- `turn_type`: `study_question`، أو `follow_up`، أو `social`، أو `unclear`؛
- `refers_to_attachment`: هل الرسالة بتتكلم عن صورة أو ملف مبعوت؛
- `refers_to_selected_material`: هل بتسأل عن الدرس أو الملف أو المادة المختارة نفسها.

**المدخل:** الرسالة، وآخر رسالتين بس، و**حقائق بنيوية من الكود:** `attachments.images`، و`attachments.files`، و`material`.

**الربط:**
- module لوحده في `scr/integrations/` جنب `raven_question_plan.py`، وبيعيد استعمال نمطه (`run_question_plan` و`QuestionPlanOutcome`): مكالمة JSON صغيرة، و`max_tokens` إعداد، و**أي فشل بيرجع للمسار الحالي** (`study_question`).
- **الإعدادات:** `RAVEN_TURN_ANALYSIS_ENABLED` و`_MAX_TOKENS` و`_TIMEOUT_SECONDS`.

**التوجيه في الـdispatcher** (`raven_job_service.py`، في مكان `is_social_turn` و`_unsent_image_turn`)، جدول enum في مكان واحد:
| الحالة | المسار |
|---|---|
| `social` | prompt قصير للرد (`scr/shared/prompts/social.py`)، من غير بحث ولا سطر مصدر |
| `unclear` | prompt بيسأل الطالب يوضّح سؤاله |
| `refers_to_attachment` و`images=0` و`files=0` | قالب «ابعت الصورة أو الملف مع السؤال»، من غير ما يكلم الموديل |
| `refers_to_selected_material` ومفيش ولا مصدر عدّى الحد | قالب «مالقيتش ده في المادة المختارة»، من غير ما يكلم الموديل |
| غير كده | المسار الحالي |

**GPU:** الـschema الجديدة لازم تتضاف لقايمة الـschemas المسموحة في `scr/gpu_modal/query_path_inference/http_server.py`، جنب `raven_question_plan_v1`. **وده محتاج redeploy لـModal بموافقة المالك.**

**القياس:** دقة التصنيف على `tools/dev/eval_questions.json`، لأن كل سؤال فيه متعلّم نوعه (`kind`)، ومعاها الزمن الزيادة.

### C2. احتياط من غير كلمات
بعد التوليد: لو الإجابة فاضية، أو التشابه بينها وبين السؤال ≥ `RAVEN_ANSWER_ECHO_SIMILARITY` (إعداد)، نعيد مرة واحدة بالمسار `unclear`. **عمر الرد الفاضي ما يبقى فشل للطالب.**
- **المكان:** `scr/shared/answer_quality.py`، وبيتعمل من غير قوايم.

## D. الذاكرة
- **D1. إجابات المساعد في الذاكرة بتتختصر،** لأن الموديل بيفضّل ينسخ من السياق.
  - الحد: `RAVEN_HISTORY_ASSISTANT_MAX_TOKENS`، والافتراضي حوالي 120 token، وبالـtoken counter الموجود.
  - **المكان:** `_without_cited_sources_blocks` في `raven_job_service.py`.
  - **أسئلة الطالب بتفضل كاملة.**
- **D2.** ✅ الملخص v2 بيسجّل كلام الطالب بس (اتعمل).

## E. فحص دعم الاستشهاد
- **الفحص:** كل جملة عليها [S#] بتتقيّم قدام نص المقتطف بتاعها **بالـreranker نفسه** (`LibraryRerankerPort` في `scr/stores/library/retrieval_context.py`).
- **لو أقل من `RAVEN_CITATION_MIN_SUPPORT`:** العلامة تتشال، وده بيتسجّل في الـdecision والـtrace.
- **الحد بيتعاير على بيانات معلّمة:** أزواج صح وغلط من الـeval، ومن مصدر الـcanary. وبنستعمل `scr/stores/library/reranker_calibration.py` الموجود.
- **ولحد ما المعايرة تخلص:** الفحص بيسجّل بس (`observe-only`).

## F. تجربة «إنجليزي وبعدين عربي» (قرار المالك)
- **إعداد** `RAVEN_ANSWER_PIVOT_LANGUAGE=off|en` (الافتراضي `off`).
  - في الأسئلة العربي **من غير مادة**: مكالمة تكتب الإجابة بالإنجليزي، وبعدين مكالمة تترجمها للعربي، والمصطلحات الطبية تفضل بالإنجليزي. الـprompts في `scr/shared/prompts/pivot.py`.
- **القياس:** نفس الأسئلة العلمية العربي من الـeval، بالطريقتين (`off` و`en`)، ومراجعة بشرية من المالك أو طبيب.
- **مابيتفعّلش على الإنتاج غير بعد الموافقة.**

## G. التشغيل والمراقبة
- **G1.** الاختبارات ماتبعتش traces: `test/conftest.py` بيحط `LANGSMITH_TRACING=false` و`LANGCHAIN_TRACING_V2=false` على مستوى الملف، من غير fixture.
- **G2.** `prompt_version` و`turn_type` يتسجّلوا في metadata الـtrace.
- **G3.** تحديث CLAUDE.md بكل القرارات:
  - الأوامر، والحد المشترك، والـthreads، و10 endpoints؛
  - السطر، والملخص v2، وplain v2؛
  - `repetition_penalty`، وتحليل الرسالة، والـpivot.

## H. الترتيب، وكل خطوة بقياس
1. **محلي:** A، وB (الإعداد)، وC1، وC2، وD1، وE (observe-only)، وF (مقفول)، وG.
   - اختبارات وحدة جنب الكود؛
   - `api_flow` على MariaDB للقناتين؛
   - الـratchet ≤ 265؛
   - `non_rag_inventory`.
2. **الحزمة كاملة على MariaDB.**
3. **أستأذن المالك في:**
   - commit محلي (عشان صورة الإصدار)؛
   - redeploy لـModal (عشان schema التحليل)؛
   - الرفع: backup، وبلاغ لإبراهيم قبلها بساعة، وmigration `20261024_mobile_conversations` قبل الـAPI.
4. **على الإنتاج:**
   - `assistant_e2e.py --images --raven` (32 بند)؛
   - الـeval «بعد» بـ`--isolate`، **مرتين**، ونقارنه بخط الأساس سؤال سؤال، **والمحجوزة لازم تتحسن كمان**؛
   - بنود الـedge cases: threads حقيقية، وملف في Raven، و`/دروس` على مقرر LMS، والـGPU نايم، وحد الأسئلة، والضحك والموافقة؛
   - مزامنة LMS لإعادة تقطيع الملاحظات (GPU)؛
   - `check_modal_runtime_cost.py`؛
   - ملف نتايج.
5. **تجربة F:** بموافقة، ومراجعة بشرية.
6. **بعد تأكيد المالك:** commit، وبعدين push على `dev` وبعدين `main`.

## Verification
- **كل خطأ في `DEEP-TRACE-ANALYSIS`** ليه سطر في ملف النتايج: قبل، وبعد، والدليل (`request_id` والـtrace).
- **صفر استعمال لقوايم كلمات أو regex على كلام الطالب في الكود اللي بيشتغل على الإنتاج.** نتأكد بـgrep على الأسماء المشالة (قسم A)، وباختبار في `test/boundaries` بيفشل لو `refers_to_unsent_image` أو `is_social_turn` أو `_SUMMARY_SELF_DESCRIPTION` رجعوا.
- **الـeval:** صفر loop، وصفر إعادة كلام، وصفر رد فاضي، وصفر صورة مخترعة، ووقف بدري ≤ خط الأساس، على **المجموعتين**، وفي التشغيلتين.

---

# الخطة الكاملة لكل اللي فاضل: من خط الأساس لحد الـpush (2026-11-05)

## السياق
- **اللي اتعمل على الجهاز ومتختبر محليًا:** W1 لـW6، وسطر مصدر الإجابة. والحزمة على SQLite: 8023 عدّوا، والـ8 المعروفين بس، والـratchet 265.
- **مفيش حاجة اترفعت.** الإنتاج لسه على `1cb0262`.
- **المالك:**
  - وافق على خط الأساس المدفوع؛
  - طلب إن **كل ميزة تبقى على Raven والموبايل الاتنين**، كل واحدة بالطريقة اللي تناسبها (`CHANNEL-PARITY-20261105.ar.md`)؛
  - وطلب يشوف خطة بكل حاجة هتتعدّل وهتتعمل قبل التنفيذ.
- **القواعد:**
  - البند مايبقاش ✅ غير بعد اختبار ينجح 100% على الإنتاج؛
  - مفيش bridge؛
  - مفيش أي تعديل في Raven ولا الـLMS؛
  - مفيش commit ولا push من غير طلب؛
  - backup قبل أي كتابة على الإنتاج، وبلاغ لإبراهيم قبلها بساعة؛
  - النسخ الاحتياطية للملفات حسب §9 قبل أي تعديل.

## المرحلة 1: خط الأساس على الإنتاج الحالي (موافَق عليه، مدفوع)
1. من الجهاز، ومن المسار العام، بالطالب التجريبي. الأمر مقسوم على سطرين عشان القراية بس:
   `.venv/bin/python tools/dev/assistant_eval.py --site https://motc.albasarcamp.org --api https://motc.albasarcamp.org/assistant-api --credentials .cache/local-backend/test-student.credentials --course assistant-canary`
   `--out design/review/eval/BASELINE-1cb0262-20261105.jsonl`
   - التشغيل في الخلفية.
   - كلمة السر من الملف بس، ومابتتطبعش.
   - من غير `--isolate`، لأن الإنتاج مالوش `conversation_id`. ده بيتسجّل في التقرير.
2. **ربط كل `request_id` بقاعدة البيانات** (قراية بس): `outcome` و`finish_reason` و`prompt_version` و`source_count` والمدة.
3. **التقرير** `design/review/EVAL-BASELINE-20261105.ar.md`: عدد كل علامة لكل مجموعة (حقيقي ومحجوز)، وأسوأ 10 إجابات بنصها.
4. `tools/check_modal_runtime_cost.py`، والـcontainer لازم يرجع لصفر.

## المرحلة 2: ميزات التساوي بين القناتين (محلي، ومن غير GPU)
كل بند معاه:
- اختبارات وحدة جنب الكود؛
- رحلة `api_flow` (Raven أو الموبايل)؛
- تسجيل في `non_rag_inventory`؛
- ratchet ≤ 265.

**الأوامر في Raven بتترد قبل الذاكرة والبحث والموديل** (`answer_reason="assistant_command"`)، زي `/مواد` بالظبط.

| # | الميزة | Raven | الموبايل | الملفات |
|---|---|---|---|---|
| R1 | عرض ملفاتي | أمر `/ملفاتي` (`/myfiles`): قايمة مترقّمة في المادة المختارة بالحالة (بيتجهز، أو جاهز، أو اترفض)، والقايمة بتتحفظ في حالة المحادثة علشان الأرقام | موجود (`GET files`) | `scr/integrations/assistant_commands.py` (parse والرد)، و`raven_job_service._assistant_turn` (التنفيذ)، و`library_api.StudentFiles.page`، و`scr/DB/schemas/course_selection.py` (قايمة الملفات المعروضة، format v3، والقراية بتقبل v1 وv2) |
| R2 | مسح ملف | `/امسح_ملف 2` (`/deletefile 2`) على رقم من آخر `/ملفاتي`، والرد «🗑️ اتمسح» | موجود (`DELETE files/{id}`) | نفس الملفات، و`StudentFiles.delete` |
| R3 | اختيار دروس | `/دروس` بيعرض فصول ودروس المادة المختارة مترقّمة، وبعدين `/درس 3 5` (لحد 50) | موجود (`lessons`) | `assistant_commands.py`، و`management.list_course_lessons` (نفس مصدر الموبايل)، و`course_selection.py` (`lessons`)، والسؤال بيتحل بـ`resolve_native_library_selection(lesson_refs=…)`، نفس طريق الموبايل |
| R4 | اختيار ملف للسؤال | `/ملف 2` من قايمة `/ملفاتي` | موجود (`files`) | `course_selection.py` (`files`)، والحل بـ`private_resource_ids` |
| R5 | حد الأسئلة | 10 أسئلة كل 5 دقايق للطالب، **مجموع القناتين**، ومعاه رد ثابت «وصلت للحد…» | موجود (10 كل 5 دقايق)، وبيتعدّ مع Raven كمان | `NativeJobInboxAcceptor` في `frappe_rest/inbox_runtime.py` (عدّ قبل القبول من `rag_chat_jobs`)، و`assistant_mobile/service.py` (نفس العدّاد)، والإعدادات `RAVEN_RATE_LIMIT_PER_WINDOW`/`WINDOW_SECONDS`. ده بيقلل استهلاك الـGPU |
| M1 | قايمة المحادثات | الـthreads ظاهرة في Raven | `GET /v1/assistant/conversations?course=&limit=&before=`: `conversation_id`، وأول سؤال، وآخر وقت، وعدد الأسئلة | `assistant_mobile/store.py` (group by channel)، و`service.py`، و`routes.py`، و`scr/shared/mobile_channel.py` (استخراج الـid)، والعقد |
| B3 | رسالة «الموديل بيصحى» | الـreconciler بيعدّل «⏳» لـ«⏳ الموديل بيصحى، ممكن ياخد لحد 5 دقايق…» لما الـjob يستنى بسبب `model_cold_start` | `message` بتاع `request_in_progress` بيتغيّر بنفس المعنى، من `failure_kind` بتاع الـjob | `frappe_rest/inbox.py` (reconciler)، و`assistant_mobile/contract.py`/`service.py` |
| B4 | سطر مصدر الإجابة | ✅ اتعمل | ✅ اتعمل (العلامة في التطبيق، حسب رد المطوّر) | — |

**بنود صغيرة فاضلة من الخطة القديمة:**
- **W3-ب:** لو الـloop اتقص وفضل نص قصير جدًا، إعادة محاولة واحدة بـpenalty أعلى. **بيتأجل لحد ما الـeval يبيّن إنه محتاج،** عشان مانصرفش نداء زيادة.
- **W5-ج:** سجل `raven-inbox` يطبع ملخص كل poll عن طريق `log_metric` (قرا كام، وقبل كام، وتجاهل كام). بنضيف حقول أعداد للسياسة في `scr/observability.py`.

**محتاجين قرار المالك، وماينفذوش في الخطة دي:**
- B1: تقييم 👍/👎؛
- B2: مسح السجل؛
- M2: أكتر من مادة في سؤال على الموبايل؛
- R6: فلتر قايمة المقررات في Raven.

**تحديث العقد للمطوّر:** M1، و`conversation_id`، و`question`، والسطر، وB3. وده في `MOBILE-DEVELOPER-REPLY.ar.md`.

## المرحلة 3: التأكيد المحلي قبل الرفع
1. **الحزمة كاملة على MariaDB** (`provision_non_rag_mariadb.py`): مفيش غير الـ8 المعروفين، والـratchet ≤ 265.
2. **رحلات `api_flow` جديدة:**
   - Raven: thread، ورفع ملف لحد ✅، و`/ملفاتي`، ومسح، و`/دروس`، و`/درس`، و`/ملف`، وحد الأسئلة.
   - الموبايل: محادثات، وقايمة المحادثات، و`question`.
3. **صورة الإصدار:** `tools/production/build_release.sh <commit> --platform linux/amd64`، وده بيشغّل smoke الصورة.
   - **السكربت بيبني من commit**، فمحتاج commit محلي على `mvp-0.0.2` من غير push. والملفات اللي بتدخل الـcommit هي الكود والاختبارات بس، من غير `design/review/` ولا `image.png`.
   - **الـcommit ده بيستأذن فيه المالك في نفس طلب الرفع.**

## المرحلة 4: الرفع (بعد موافقة المالك، وكتابة على الإنتاج)
1. بلاغ لإبراهيم قبلها بساعة.
2. `backup.sh --stop-writers --label pre-<commit>`.
3. `build_release.sh`، وبعدين rsync، والتحقق من `SHA256SUMS`، وبعدين `install_release.sh --activate`.
4. **`.env.production`،** ومعاه نسخة احتياطية:
   - إعدادات منع التكرار اللي هيختارها الـeval. **قبل الرفع:** نجرّب 3 إعدادات على الإنتاج الجديد بعد التفعيل، على أسئلة «اشرح بالتفصيل» بس (حوالي 10 أسئلة × 3)، ونختار.
   - `RAVEN_RATE_LIMIT_*`.
5. `dc up -d`، و`dc ps` كله healthy.
6. **مفيش `keys-init`،** لأن المفاتيح ماتغيرتش.

## المرحلة 5: الاختبار على الإنتاج (مدفوع، كجزء من موافقة الرفع)
1. **`assistant_e2e.py --images --raven`:** الـ32 بند القديمة، ولازم كلها تعدّي.
2. **بنود جديدة على Raven بالطالب التجريبي:**
   - thread بذاكرة منفصلة؛
   - رفع PDF صغير لحد ✅، وسؤال بيستشهد بيه؛
   - `/ملفاتي`، و`/امسح_ملف`، و`/دروس`، و`/درس`، و`/ملف`؛
   - سؤال بيشاور على صورة من غير صورة، بيرجّع الرد الثابت؛
   - حد الأسئلة.
3. **بنود جديدة على الموبايل:** `conversation_id`، و`GET conversations`، و`question`.
4. **الـeval «بعد» بـ`--isolate`:** نقارن بخط الأساس سؤال بسؤال. والنجاح معناه تحسّن على **المحجوزة** كمان: صفر loop، وصفر إعادة كلام، وصفر صورة مخترعة، وصفر سطر مصادر مكرر.
5. **LangSmith:** عينة prompts من غير «المصادر:» ولا علامات اتجاه ولا ملخص فاضي. وسجل الـdispatcher بيبيّن كود أي `stale` لو اتكرر.
6. **مزامنة LMS كاملة** (GPU) علشان إعادة تقطيع الملاحظات (`notes-index-v2`)، وبعدها سؤال الـcanary.
7. `check_modal_runtime_cost.py`.
8. **ملف النتايج:** `design/review/PRODUCTION-TEST-RESULTS-<date>.ar.md`.

## المرحلة 6: بعد النجاح
1. **تحديث الملفات:**
   - CLAUDE.md: القرارات الجديدة (سطر مصدر الإجابة، والـthreads، و`conversation_id`، والأوامر الجديدة، والحد المشترك، والـsummary v2، وplain v2، والحارس)، والإصدار المنشور؛
   - الخطة.
2. **الملفات اللي المالك بيبعتها:**
   - **المطوّر:** العقد المحدّث، ومرجع الإصدار الجديد، والرد؛
   - **إبراهيم:** إشعار الرفع، وطلب قفل البوت القديم.
3. **بعد ما المالك يأكد إن Raven والموبايل شغالين معاه:** commit، وبعدين push على `dev` وبعدين `main` (bdcbiz)، وبعدين نقارن الكود الشغال بـ`main`.

## الترتيب الزمني
1. المرحلة 1، وفي نفس الوقت المرحلة 2.
2. المرحلة 3.
3. **نقف ونستأذن في الرفع.**
4. المرحلة 4، وبعدين 5.
5. **نقف ونستأذن في الـcommit والـpush.**
6. المرحلة 6.

---

# خطة تحسين الـMVP: من المراجعة الكاملة لـRaven والموبايل (2026-11-05)

> **قاعدة المالك:** البند مايتعلّمش ✅ غير لما يتعمله اختبار وينجح 100%، ومعاه الدليل.
>
> **طريقة الشغل:**
> - كل خطأ بنوصل لسببه الحقيقي، ونتتبّع الطلب كامل: قاعدة البيانات وLangSmith والسجلات.
> - الإصلاح بيبقى في الآلية نفسها، ومفيش أي حالة خاصة لسؤال بعينه.
> - بنقيس على الأسئلة اللي اتسألت فعلًا، **ومعاها مجموعة أسئلة جديدة محجوزة** (held-out) ماحدش سألها قبل كده.
>
> **قرارات ثابتة:**
> - مفيش أي اعتماد على الـbridge.
> - مفيش أي تعديل في Raven ولا في الـLMS.
> - أي نداء GPU مدفوع لازم المالك يطلبه.
> - مفيش commit ولا push من غير طلب المالك.
>
> **فيدباك المطوّرين:** لما يوصل، بيتضاف للجدول نفسه، بنفس الطريقة.

## السياق: إيه اللي اتراجع
**المصادر:**
- كل صفوف `rag_chat_jobs` من أول رفع REST: 42 سؤال، و32 ملخص، من طالبين، على Raven والموبايل.
- الرسايل نفسها من Raven: الـDMs بتاعة البوت، وأي threads.
- 87 run في LangSmith (`mekka-RAG-eye-uni`).
- سجلات الـdispatcher.
- محتوى المكتبة.
- عدّ ملفات الـLMS، بحساب الخدمة وقراية بس.

**النتيجة باختصار:** البحث والحماية سليمين: كل نتيجة مالهاش علاقة اترفضت بحد الصلة. المشاكل في **ثلاث مناطق**:
- **المحتوى:** المكتبة شبه فاضية.
- **اللي بنبعته للموديل:** الذاكرة، والملخص، والـprompts.
- **إعدادات التوليد.**

ومعاها ميزات ناقصة: الـthreads، والملفات من Raven، والمراقبة.

## النتايج، كل واحدة ومعاها دليلها
| # | النتيجة | الدليل | القناة |
|---|---|---|---|
| F1 | **المكتبة مافيهاش كتب.** فيها 1187 ملف `notes.txt` (نص الدروس، 1178 منهم أقل من 1000 حرف)، وPDF واحد بس. وفي الـLMS كله 4 ملفات مرفقة بدروس، و6 ملفات PDF. ومادة «بصريات فسيولوجية» اللي عبدالله اختارها فيها ملاحظتين «[QA]» (328 و375 حرف). | استعلام المكتبة و`frappe.client.get_count` | الاتنين |
| F2 | **الذاكرة بتتبعت للموديل ومعاها سطر «المصادر: لا توجد»، وعلامات الاتجاه، والإجابات الفاسدة.** الدالة `strip_outside_sources_declarations` بتدوّر على `"\n\n" + footer`، بس Raven بيحوّل السطور لمسافات، فالسطر مابيتشالش. وعلامة RLM (U+200F) مش في `_INVISIBLE_LEADING`. والموبايل بيبني ذاكرته من `answer_content` والسطر متخزّن جواه. | الـprompts في LangSmith من 11:01 لـ11:45. و«يعني ايه عين ؟» رجّعت الإجابة الفاسدة اللي قبلها بالحرف | الاتنين |
| F3 | **ملخص الذاكرة مالوش معنى** («تم تحديث الملخص… باستخدام هذا قطعة من النص.»، 13–21 token)، وبيتحط في كل prompt بعده | `model_run:summary`، وبعدين `[Untrusted conversation summary]` | الاتنين |
| F4 | **الإجابة من غير مادة** (`raven-native-answer-v1`) مالهاش غير قواعد أسلوب. مفيش دور طبي، ولا «فصّل»، ولا منع لإعادة الكلام | `prompt_build` | الاتنين (`material:none`) |
| F5 | **prompt «مفيش مصدر»** (`scr/shared/prompts/outside.py`) فيه جمل عربي، وده ضد قرار «الـprompts إنجليزي بس»، وفيه بقايا JSON (`style.py`). وبيأمر الموديل يجاوب من المعرفة العامة **حتى لو السؤال عن الدرس أو الملف المختار**، فبيخترع. | «Summarize the course lesson» ← «history of the COVID-19 pandemic»، و«رمز الاختبار في upload-test.pdf» ← «assistant-canary»، و«لا توجد معلومات في هذا الملف» | الاتنين |
| F6 | **تكرار وتقطيع:** temperature 0 ومفيش أي penalty. إجابتين خلصوا بـ`length` وفيهم تكرار، وتلاتة وقفوا بعد مقدمة | «الجسم النقطي» ×20، و«الجسم البصري» ×N، و«منها:»، و«This lesson covers the following» | الاتنين |
| F7 | **إعادة كلام الطالب:** في الكلام العادي، البوت بيرد بنفس الجملة | «يعني ايه ؟»، و«لول وجه مين» | الاتنين |
| F8 | **صورة مش متبعتة بيتشخّصها،** وإجابات الصور جملة واحدة ومتناقضة | «تورم في الوجه»، و«COVID-19… lungs clear» | الاتنين |
| F9 | **البحث بيقدّم سطر العنوان على المحتوى:** نفس سؤال الكود رجع عنوان الدرس 3 مرات من 4 بدل الكود | `Assistant Canary / … Lesson` في 20:34 و21:20 و21:21 | الاتنين |
| F10 | **`native_source_stale` في سؤال صورة بعد `/مادة`، والرسالة اللي اتبعتت غلط** («تم تعديل السؤال»). الصورة نفسها ثابتة (اتقرت مرتين ونفس البصمة)، والسبب مش متسجّل في أي مكان | `2ef1c8c0…`: الـtrace فيه `queue_wait` بس | Raven |
| F11 | **الـPDF في Raven بيتجاهل،** وأي نوع ملف مش مدعوم بيتجاهل من غير ما يقول حاجة | `inbox.py:589` | Raven |
| F12 | **مفيش threads:** كل حاجة في DM واحدة من أكتوبر. و`get_all_threads` للبوت فاضية | API | Raven |
| F13 | **في الموبايل محادثة واحدة لكل مقرر** | العقد | الموبايل |
| F14 | **المراقبة:** سجل `raven-inbox` سطر فاضي كل 5 دقايق. والـjob الفاشل مالوش سبب في LangSmith. والرسايل اللي اتجاهلت مش متتبّعة | السجلات | الاتنين |
| F15 | **التشغيل البارد:** من 140 لـ485 ثانية (حد الانتظار 480)، والطالب مابيشوفش غير «⏳» | `dur` | الاتنين |
| F16 | **بوت قديم بنفس الاسم** | Raven User | Raven |
| F17 | **سؤال عربي على مادة إنجليزي** (اتأجل قبل كده): الترجمة قبل البحث | المراجعة 11-01 | الاتنين |

## مسارات الشغل (بالترتيب)
### W0. مجموعة تقييم ثابتة، وأداة تشغيل (قبل أي إصلاح)
**الأسئلة:** ملف `tools/dev/eval_questions.json` فيه:
- (أ) الـ42 سؤال الحقيقية بالنص؛
- (ب) حوالي 40 سؤال جديد محجوز، من نفس الأنواع: كلام عادي، ومتابعة، وشرح بالتفصيل، وسؤال عن درس أو ملف بعينه، وإشارة لصورة من غير صورة، وسؤال مركّب، وعربي وإنجليزي، ومع مادة ومن غيرها.

**الأداة:** توسيع `tools/dev/assistant_e2e.py` بـ`--eval <file>`. بتسأل بالطالب التجريبي عن طريق الموبايل وRaven (في thread أو DM جديد لكل مجموعة)، وبتكتب جدول:
- `outcome` و`finish_reason` و`source_count`؛
- الطول؛
- علامة تكرار (n-gram مكرر)؛
- علامة إعادة كلام (الإجابة ≈ السؤال)؛
- علامة «المصادر» مكررة؛
- علامة «جملة تأكيد» في الملخص.

**بيتشغّل مرتين:** قبل الإصلاح (خط الأساس) وبعده. النداءات مدفوعة، فبيتشغّل بطلب المالك بس.

**الدليل:** ملف خط الأساس في `design/review/EVAL-BASELINE-<date>.ar.md`.

### W1. نضافة الذاكرة والملخص (F2، F3)
- **الـhistory بيتبني من الإجابة المخزّنة** بعد ما نشيل منها سطر المصادر، مش من نص Raven المنشور. والنقطة المشتركة هي `_without_cited_sources_blocks` في `raven_job_service.py:785`.
- **`strip_outside_sources_declarations`** تشيل السطر في آخر النص سواء قبله `\n\n` أو مسافة. ونضيف U+200F وU+200E وLRI/PDI/RLI/FSI لـ`_INVISIBLE_LEADING`، ونشيل علامات الاتجاه من أي نص داخل للـhistory.
- **نستبعد من الـhistory** أي إجابة `finish_reason=length` أو فيها تكرار، ونستبعد الإجابات اللي اتقطعت.
- **`answer_content`** يتخزّن من غير سطر «المصادر: لا توجد» (السطر بيتضاف بس على حافة النشر، زي علامات الاتجاه). القراية تفضل تقبل الصفوف القديمة.
- **الملخص:** نرفض أي ملخص أقصر من حد معين، أو بيبدأ بجملة تأكيد، أو بيردد الـprompt، ومايتحطّش. ونراجع `scr/shared/prompts/memory.py`.
- **الحد** إعدادات: `RAVEN_SUMMARY_MIN_TOKENS` وأمثالها.

### W2. الـprompts (F4، F5، F7، F8)
كلهم في `scr/shared/prompts/` بالإنجليزي بس.
- **مسار «من غير مادة»** بيستعمل نفس `answer.py`: دور طبي، و«فصّل حسب السؤال»، و«بلغة السؤال»، و«ماتعيدش كلام الطالب». ونشيل `raven-native-answer-v1` ونطلع إصدار جديد. والإصدار القديم يفضل في الـallowlists بس.
- **`outside.py` إنجليزي بس.** والقاعدة: لو السؤال عن **الدرس أو الملف أو المادة المختارة** ومفيش مصدر، قول إنها مش موجودة في المادة ومتخترعش. وده بيتحدد في الكود (نوع السؤال، وفيه `selection` أو لأ)، مش متساب للموديل.
- **`style.py`:** نشيل بقايا JSON. ونضيف: الكلام العادي يترد عليه بإيجاز ومن غير ما نعيده.
- **إشارة لصورة مش متبعتة:** رد ثابت قبل الموديل، `image_referenced_without_image`، وده detector واحد مشترك.
- **سطر ثابت قبل إجابة «من غير مادة»** في Raven («الإجابة عامة ومش من كتب الكلية؛ اختار مادة بـ/مواد»)، وفي الموبايل الحقل `outcome` كفاية.

### W3. التكرار والدخول في loop (F6): مسار كامل لوحده
**اللي حصل:** حالتين لحد دلوقتي، والاتنين في سؤال واحد («اشرحلي تشريح العين بالتفصيل»):
- **11:06:** «الجسم النقطي: وهو الجزء الداخلي…» اتكررت لحد ما الحد خلص (`finish_reason=length`، حوالي 27 ثانية).
- **11:21:** «الجزء الداخلي يُعرف باسم "الجسم البصري"…» دخلت loop بنفس الشكل.
- **وبعدها انتشرت:** «يعني ايه عين ؟» (11:45) رجّعت أول جزء من الـloop بالحرف، لأنه كان في الذاكرة.

**الأسباب، بالترتيب:**
1. **greedy decoding:** `RAVEN_CHAT_ANSWER_TEMPERATURE=0`، ومفيش أي `presence_penalty` أو `frequency_penalty` أو `repetition_penalty`. موديل 8B (FP8) بالـgreedy معروف إنه بيدخل في loop في الإجابات الطويلة. وده سبب إن الحالتين جم في طلب «بالتفصيل».
2. **إعداداتنا مختلفة عن الموديل:** الـmodel card بتاع MedMO/Qwen بيستعمل temperature 0.7 وtop_p 0.8 وtop_k 20. ونصيحة Qwen للموديلات المضغوطة: `presence_penalty` بين 0 و2 (بيتقال 1.5) ضد التكرار اللانهائي. **القيم دي لازم نتأكد منها من الـcard وملف `generation_config.json` بتاع الـcheckpoint على الـvolume** قبل ما نعتمدها. احنا كنا اخترنا 0 لأن الـsampling خلّى MedMO يوقف بدري (قرار 2026-11-02)، بس ده اتقاس من غير penalty.
3. **مفيش مادة:** الموديل بيكتب «تشريح بالتفصيل» من دماغه، ومن غير نص يمسك فيه، فبيلف حوالين نفس الجملة. وده بيرجعنا لـF1 وW2.
4. **الذاكرة بتنقل الـloop:** الإجابة الفاسدة بتدخل الـhistory، والسؤال اللي بعدها بيكمّلها. وده بيتحل في W1.

**الإصلاح:**
- **(أ) إعدادات التوليد** كإعدادات typed بحدود، في نفس مكان `RAVEN_CHAT_ANSWER_TEMPERATURE`: `RAVEN_CHAT_ANSWER_PRESENCE_PENALTY` و`FREQUENCY_PENALTY` و`REPETITION_PENALTY` و`TOP_P` و`TOP_K`.
  - **الأول:** نتأكد إن الـgateway (`scr/gpu_modal/gateway/app.py`) وسيرفر SGLang بيعدّوا الحقول دي (allowlist). ولو لأ: redeploy لـModal بموافقة المالك.
- **(ب) القيم بالقياس، مش بالتخمين:** نشغّل مجموعة W0 (ومنها 10 أسئلة «اشرح بالتفصيل» عربي وإنجليزي) على 3 إعدادات:
  - temperature 0 مع `presence_penalty` 1.5؛
  - temperature 0 مع `repetition_penalty` 1.05؛
  - إعدادات الـcard (0.7 وtop_p 0.8 وtop_k 20) مع `presence_penalty` 1.5.

  **نختار** الإعداد اللي فيه صفر loop، وأقل وقف بدري، وأحسن طول ودقة. وبعدها المالك يراجع عينة إجابات.
- **(ج) حارس بعد التوليد (deterministic)** في مكان واحد مشترك للقناتين، وبيتنفذ قبل التخزين والنشر:
  - بيلقط جملة أو n-gram (مثلًا 8 كلمات) اتكرر أكتر من 3 مرات، أو `finish_reason=length` مع نسبة تكرار عالية.
  - **لو لقى:** يقص الإجابة عند آخر جملة سليمة قبل أول تكرار، ويعلّمها `answer_quality=repetition_truncated` في الـdecision والـtrace.
  - **لو اللي فضل قصير جدًا:** إعادة محاولة واحدة بـpenalty أعلى. ولو فشلت، رسالة ثابتة «ماقدرتش أجهز إجابة كويسة، جرّب تسأل بشكل أدق».
- **(د) الذاكرة:** أي إجابة اتعلّمت `repetition_truncated` أو `length` ماتدخلش الـhistory ولا الملخص (W1).
- **(هـ) الوقف بدري** (إجابة بتخلص بعد «منها:»): الحارس بيلقط مقدمة بتخلص بنقطتين من غير محتوى، وبيعمل نفس الإعادة الواحدة.
- **(و) المراقبة:** نسبة التكرار، و`finish_reason`، وعدد الـtokens، كلها في الـtrace. ولوحة بسيطة في تقرير الـeval فيها عدد الـloops لكل إعداد.

**الدليل:** في الـeval، صفر loop في المجموعتين (الحقيقية والمحجوزة)، و`length` بس للإجابات الطويلة فعلًا ومن غير تكرار. وتجربة السؤالين اللي عملوا loop.

### W4. البحث في ملاحظات الدروس (F9)
- نفحص تقطيع `notes.txt`: هل سطر المسار (المقرر / الفصل / الدرس) بيتحط chunk لوحده أو في أوله، فبيكسب الـrerank؟
- **الحل:** المسار يبقى metadata، مش نص في الـchunk، أو يتدمج مع المحتوى. ومحتاج إعادة فهرسة للملاحظات (1187 ملف صغير، وده رخيص).

### W5. الأعطال والمراقبة (F10، F14)
- **سبب كل `NativeRavenSourceStale` / `RavenNativeSourceDenied`** يتسجّل: الرسالة والمرحلة في السجل، وفي الـtrace كـerror.
- **نعيد سيناريو F10** بالطالب التجريبي (صورة، وبعدين `/مواد`، وبعدين `/مادة`، وبعدين الصورة تاني) لحد ما نوصل للسبب ونصلّحه.
- **الرسالة للطالب:** «تم تعديل السؤال» تتقال بس لما فيه تعديل فعلًا. غير كده: «حصلت مشكلة، ابعت السؤال تاني».
- **سجل `raven-inbox`:** ملخص لكل poll، فيه قرا كام وقبل كام وأسباب التجاهل.

### W6. ميزات Raven والموبايل (F11، F12، F13)
- **رفع ملف الطالب من Raven:** PDF وDOCX وPPTX وTXT تدخل مكتبته الخاصة في المادة المختارة، عن طريق `library_api.StudentFiles` (نفس مسار الموبايل).
  - الرد «📄 بجهّزه»، وبعدين يتعدّل لـ«✅ جاهز» أو «❌ اترفض».
  - **ومن غير مادة مختارة:** رسالة ثابتة.
  - أي نوع مش مدعوم: تنبيه.
  - النسخ الاحتياطية اتاخدت (`raven-files-20261105`).
- **الـthreads** (اتأكدنا منها في `raven/api/threads.py` على `fac2b92`): `create_thread` بيضيف البوت لوحده.
  - الـinbox يقرا `get_all_threads(is_ai_thread=0)` جنب الـDMs.
  - **إثبات الـthread:** `is_dm_thread=1`، والرسالة الأصلية في DM مثبوت، والأعضاء الطالب والبوت بس.
  - **الحالة** بـ`(site, thread_id)`، وأول مرة بتورث مادة الـDM (`inherit_native_course_selection` موجود).
  - **الرد** جوه الـthread.
- **الموبايل:** `conversation_id` اختياري في `ask` و`turns` و`turns?course=`، والقناة `mobile:<course>:<conversation>`. ده تغيير في العقد، فيتكتب في `MOBILE-DEVELOPER-REPLY.ar.md` ويتبلّغ.

### W7. المحتوى (F1): قرار وطلب برّه الكود
- **من غير كتب، الـRAG مش هيقدر يجاوب من المادة** مهما اتحسّن الكود.
- **المطلوب من الكلية (عن طريق إبراهيم):** يرفعوا كتب ومحاضرات كل مقرر كملفات مرفقة بالدروس في الـLMS. والمزامنة اليومية بتاخدها لوحدها.
- **أو المالك يرفعها بنفسه** من `/v1/admin`: رفع بـ`lesson_ref`، وبعدين `publication`.
- **ونتأكد** إن الـ4 ملفات المرفقة اتفهرست (فيه job فهرسة واحد فاشل، وواحدة `lms_sync` فاشلة).

### W8. حاجات تانية
- **F15:** تعديل نص «⏳» لما الانتظار يطول («الموديل بيصحى، ممكن ياخد لحد 5 دقايق»). والـwarm floor بفلوس، فقرار المالك.
- **F16:** في إشعار إبراهيم.
- **F17:** ترجمة السؤال قبل البحث، ورا إعداد. بعد W7، لأنه مالوش معنى من غير كتب.

## الترتيب والـcheckpoints
| # | البند | الدليل | الحالة |
|---|---|---|---|
| 1 | W0 الأسئلة، والأداة، وخط الأساس | الجدول قبل الإصلاح | 🟨 الأداة والأسئلة جاهزين ومتختبرين (`tools/dev/assistant_eval.py`، 16 سؤال حقيقي و27 محجوز، 10 اختبارات). خط الأساس مستني طلب المالك (مدفوع) |
| 2 | W1 الذاكرة والملخص | اختبارات وحدة، و`api_flow` للقناتين، وLangSmith من غير «المصادر:» في الـhistory | 🟨 الكود والاختبارات عدّوا (`clean_history_answer`، وملخص v2، ورفض الملخص اللي بيوصف نفسه). فاضل نتأكد في LangSmith بعد الرفع |
| 3 | W2 الـprompts | نفس اللي فوق، ومعاه الـeval | 🟨 plain v2، وoutside إنجليزي، وقاعدة نقل الرموز بالحرف، ورد ثابت على صورة مش متبعتة. الاختبارات عدّت، وفاضل الـeval |
| 4 | W3 التكرار والـloop: الإعدادات بالقياس، والحارس، والذاكرة | الـeval: صفر loop في المجموعتين، والسؤالين اللي عملوا loop بقوا سليمين | 🟨 الحارس بيقص الـloop، والإعدادات `RAVEN_CHAT_ANSWER_*_PENALTY`/`TOP_P`/`TOP_K` متوصّلة في compose (الـgateway بيعدّيها من غير redeploy). القيم مستنية الـeval |
| 5 | W5 المراقبة، وF10 | سيناريو الصورة ينجح، والسبب متسجّل | ⬜ |
| 6 | W4 البحث | سؤال الكود يرجّع الكود 4 من 4 | 🟨 جلسة W4: الملاحظة لحد 256 token بقت chunk واحدة (252 من 261 ملاحظة متقطعة). الـcanary طلع مشكلة قراية، واتعالجت في W2. إعادة التقطيع بمزامنة بعد الرفع، ومحتاجة GPU |
| 7 | W6 الملفات من Raven | رفع، ثم ✅، ثم سؤال يستشهد بالملف | ⬜ |
| 8 | W6 الـthreads ومحادثات الموبايل | thread بذاكرة ومادة منفصلة، و`conversation_id` | ⬜ |
| 9 | الحزمة كاملة وratchet ≤ 265، وبعدين رفع واحد بـbackup | `dc ps` كله healthy | ⬜ |
| 10 | الـeval بعد الرفع: الحقيقية والمحجوزة | تحسّن على المجموعتين، مش الحقيقية بس | ⬜ |
| 11 | W7 مع الكلية | كتب متفهرسة لمادة واحدة على الأقل، ونعيد الـeval | ⬜ |

## الملفات الأساسية
- `scr/integrations/raven_job_service.py`: الـhistory، و`_without_cited_sources_blocks`، والـstale.
- `scr/DB/schemas/native_library.py`: الـstrip، و`_INVISIBLE_LEADING`.
- `scr/stores/library/retrieval_context.py:2320`: إضافة سطر المصادر.
- `scr/shared/prompts/{answer,outside,style,memory}.py`.
- `scr/integrations/frappe_rest/{inbox,inbox_runtime,parsing,settings,raven_source}.py`: الملفات والـthreads.
- `scr/integrations/library_api.py`: `StudentFiles`، و`scr/stores/library/management.py`.
- `scr/integrations/assistant_mobile/*`: `conversation_id`.
- `scr/gpu_modal/gateway/app.py`: نتأكد إن الـpenalty بيعدّي.
- `tools/dev/assistant_e2e.py`: الـeval.

## التحقق
- **كل مسار:** اختبارات وحدة جنب الكود، و`api_flow` على MariaDB للقناتين، و`make lint-ratchet` ≤ 265، والحزمة كاملة (الـ8 المعروفين بس).
- **الـeval قبل وبعد** على المجموعتين، والنتايج متسجّلة سؤال بسؤال. والنجاح معناه تحسّن على المحجوزة كمان.
- **LangSmith:** نفحص عينة من الـprompts. مفيش «المصادر:» ولا علامات اتجاه ولا ملخص فاضي.
- **بعد أي شغل على Modal:** `tools/check_modal_runtime_cost.py`.

## معلّق من الخطة اللي قبلها
- **(و)** push على `dev` وبعدين `main`، بعد تأكيد المالك.
- **(ي)** ملفات المطوّر في `design/review/OUTBOX-20261105/`، وبتتبعت بعد (و). ولو `conversation_id` اتعمل، العقد يتحدّث قبلها.
- **(ج7)** إشعار إبراهيم. وفيه كمان طلب البوت القديم.
