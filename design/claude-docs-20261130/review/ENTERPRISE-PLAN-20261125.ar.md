# خطة Enterprise: مراجعة الكود كله والتحسينات (2026-11-25)

> **قرار المالك:** «راجع كل الكود و اعمل بلان و اعمل كل التحسينات ... و قسمه ك ميل ستون ... و بعدين اعمل بوش علي ال dev فقط و متسالنيش».
> وبعدها: «و تعمل الk8s و تعمل اللود تست و الكود بتاعه مع k6 ... كوملكس و هاي بروداكشن و كل الفيتشرز المتاحه في الk8s و الامان و الاسكيلبل و التوفير و الllm-d».

> **طريقة الشغل (سياسة BDC):**
> - **التنفيذ:** وكلاء Codex بنموذج `gpt-6.1-terra`، والتشخيص والمراجعة الأمنية بـ`gpt-6.1-sol` للقراءة بس.
> - **المنسّق هو البوابة:** بيراجع كل diff، وبيشغّل الحزمة على MariaDB، وبيعمل الـcommit.
> - **حدود الوكلاء:** مفيش وكيل بيلمس السيرفر أو git.
> - **الرفع:** push على `dev` بس.
> - **ممنوع:** release، أو Modal deploy، أو نداء موديل مدفوع.
> - **أي سلوك محتاج قياس على الموديل:** بيفضل ورا إعداد مقفول افتراضيًا.

## الحالة (2026-11-25، آخر تحديث)
| المرحلة | الحالة |
|---|---|
| M0 المراجعة | ✅ 43 ملاحظة |
| M1–M4 (المسارات L1–L5 والدمج INT) | ✅ متدمجة في `mvp-0.0.2`، والحزمة على MariaDB 9821 نجح و0 فشل، والـratchet 287 |
| M5 Kubernetes | ✅ 8 overlays صالحة (kubeconform وkube-linter و112 اختبار) |
| M6 k6 | ✅ على منصة الحمل المحلية بصورة الفرع `45893d4` بعد ترحيل قاعدتها: العقد 25/25، والحمل 119/119، والضغط 809/809 بـp95 7.3 ث |
| الرفع | push على `dev` بس؛ مفيش release ولا Modal |

## M0 مراجعة الكود كله (✅ خلصت)
4 مراجعين بـ`gpt-6.1-sol`، قراءة بس، كل واحد على منطقة:
- **A:** `scr/integrations`.
- **B:** `scr/stores`.
- **C:** `scr/DB` و`scr/shared` والـtraces.
- **D:** الـGPU والـgateway والـinfra والـCI.

النتيجة: 43 بند متثبت بالكود. القايمة الحرفية في الملحق آخر الملف.

## المسارات (كل مسار ملفاته مايتداخلش فيها حد، وكل واحد بيتنفذ في worktree منفصل)
| المسار | البنود | الملفات اللي يمتلكها |
|---|---|---|
| L1 التسليم والـinbox | A1 (P0)، A3، A5، A7، A8، A9 | `scr/integrations/frappe_rest/*` |
| L2 الـdispatcher والموبايل | A2، A4، A6، A11، A12 | `raven_job_service.py`، `assistant_mobile/*` |
| L3 الـDB والـshared والأمان | C1–C9، وA10 (ذرية حد الأسئلة في `jobs.py`) | `scr/DB/*`، `scr/shared/*`، `scr/trace_langsmith.py`، و`alembic` (migration للفهرس C8) |
| L4 المكتبة | B1 (P0)، B2–B10 | `scr/stores/*` |
| L5 البنية والـGPU والـCI | D1 (P0)، D2 (P0)، D3–D12 | `infrastructure/ci/*`، `.github/*`، `tools/production/*`، `scr/gpu_modal/*`، `compose.yml` |

**الترتيب:** L1 وL3 وL4 وL5 بالتوازي (4 وكلاء كحد أقصى)، وبعدها L2 (`raven_job_service.py` بيتأثر بـL1 وL3).

## المراحل
- **M1+M2 (الصحة والأمان والموثوقية والأداء):** المسارات L1–L5 أعلاه.
  - **لكل بند:** إصلاح من الجذر، واختبار بيفشل قبل الإصلاح وبينجح بعده.
  - **لكل مسار:** نسخ §9، وratchet ≤ 288.
- **M3 الملاحظة والتشغيل:** metric لكل فشل جديد بيتلقط في M1/M2 (الـdeadlocks، والـbreaker، والـlease، والـbackup)، وتنبيهات Prometheus الأساسية (تُستعمل في M5).
- **M4 الاختبارات والـCI:**
  - الحزمة كاملة على MariaDB بـ0 فشل؛
  - إصلاح حارس الـCI (D1): runner للاختبارات منفصل عن runner الإنتاج، والتحقق من الـfork ببيانات الحدث، وحصر الـworkflows؛
  - تحديث `PIPELINE.md`.
- **M5 Kubernetes** (بيحل محل `infrastructure/k8s` القديم، وفيه stream-relay ومفيهوش raven-inbox ولا auth-replay):
  - Kustomize ‏`base` + overlays: dev وstaging وprod.
  - **الخدمات:** api، وdispatcher، وraven-inbox، وlibrary-worker، وgateway، وmigrate Job، وMariaDB وQdrant (StatefulSet، أو external في prod)، وRedis وauth-replay Redis.
  - **الأمان:**
    - PSA restricted؛
    - securityContext: non-root، وread-only rootfs، وdrop ALL، وseccomp RuntimeDefault؛
    - NetworkPolicies: default deny ومعاها allow صريح؛
    - RBAC بأقل صلاحية، وServiceAccount لكل خدمة من غير token تلقائي؛
    - external-secrets (ExternalSecret) بدل Secret في git؛
    - صور بالـdigest، وسياسة Kyverno للتحقق؛
    - PriorityClasses.
  - **التوسع:**
    - HPA للـapi على CPU والطلبات؛
    - KEDA ScaledObjects للـdispatcher على طول طابور الـjobs (MariaDB/Prometheus) والـworker؛
    - PDBs، وtopology spread، وanti-affinity، وstartup/readiness/liveness probes، وgraceful termination.
  - **التوفير:**
    - KEDA scale-to-zero للـworker؛
    - node pools للـspot مع tolerations للمهام القابلة للمقاطعة؛
    - requests/limits مقاسة؛
    - VPA في وضع recommend.
  - **الملاحظة:** ServiceMonitors، وPrometheusRules (SLO: p95 السؤال، والأخطاء، وعمق الطابور، وصحة الـGPU)، وdashboards.
  - **M5-GPU ‏llm-d (overlay اختياري بدل Modal):**
    - InferencePool (GAIE v1.6.2) وEPP، بـprefix-cache-aware routing وtoken-load scorer؛
    - model server ‏SGLang (llm-d v1.0.0 بيدعمه على NVIDIA) لـMedMO-8B-Next-FP8، ومعاه BGE-M3 والـreranker؛
    - KEDA على مقاييس الـEPP مع scale-to-zero؛
    - الـgateway بتاعنا بيشاور على الـInferencePool.
    - **P/D disaggregation مش متبني:** موديل 8B على GPU واحد مش محتاجه. ده متوثق بسببه.
  - **التحقق محليًا:**
    - `kubectl kustomize` لكل overlay؛
    - kubeconform (schemas الـCRDs)؛
    - kube-linter أو polaris؛
    - smoke على Kubernetes بتاع OrbStack للخدمات الـCPU، من غير GPU.
- **M6 k6:** `tools/load/k6/`:
  - **سيناريوهات:** smoke، وload، وstress، وspike، وsoak، وburst-3500، على `/v1/assistant/ask` و`turns` و`files`؛
  - **thresholds مربوطة بالـSLO:** p95 ≤ 10 ث للسؤال، وأخطاء < 0.1%؛
  - **مصادقة:** tokens تجريبية؛
  - **التشغيل:** محليًا على الـstack المحلي بـGPU وهمي (`fake_modal`)، من غير أي نداء مدفوع ومن غير الإنتاج، والتقرير بالأرقام.
- **الختام:**
  - الحزمة كاملة على MariaDB (0 فشل)، والـratchet، و`check-workflows`، و`secret-scan`، والتحقق من الـk8s، وk6؛
  - الـcommits؛
  - push على `dev`؛
  - تحديث CLAUDE.md والـREADME.

## الملحق: نتائج M0 الحرفية

### المراجع A
المراجعة محلية، بلا تعديل أو شبكة أو خادم. النتائج التالية مثبتة بتتبّع الكود؛ المحاكاة المذكورة استخدمت بدائل في الذاكرة فقط.

1. [P0] [frappe_rest/rest_delivery.py:89](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/frappe_rest/rest_delivery.py:89>) — التسليم يتحقق من السؤال فقط ويتجاهل `lms_source_lessons`؛ سحب enrollment بعد التوليد لا يمنع نشر محتوى الدرس.
   الإصلاح: حقن منفذ تفويض وإعادة اعتماد دروس provenance قبل النشر، والفشل المغلق عند الرفض — سلوك الطالب: نعم — يحتاج قياس: لا.

2. [P1] [raven_job_service.py:3118](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/raven_job_service.py:3118>) — فشل Redis في `lease.release()` يخرج من العامل إلى `TaskGroup`؛ فينتهي dispatcher وتُلغى مهام التسليم والتوليد الأخرى. أُعيد إنتاجه.
   الإصلاح: احتواء أخطاء تحرير lease مع الاعتماد على TTL، وعزل أخطاء المهام المتوقعة عند حد العامل — سلوك الطالب: نعم — يحتاج قياس: لا.

3. [P1] [frappe_rest/inbox.py:1405](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/frappe_rest/inbox.py:1405>) — بين فحص `is_waiting_for_model` وكتابة إشعار البدء، قد ينشر dispatcher الإجابة ويسجلها `delivered`؛ ثم يستبدلها الإشعار نهائيًا. أُعيد إنتاجه.
   الإصلاح: توحيد كتابات الحالة والإجابة في ناقل مرتب لكل رد، أو فرض CAS عند التعديل — سلوك الطالب: نعم — يحتاج قياس: لا.

4. [P1] [assistant_mobile/channel.py:132](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/assistant_mobile/channel.py:132>) — الاستعلام يجلب أقدم 500 سؤال؛ السؤال 501 وما بعده لا يظهر في `history_through_source`، فيُرفض كمصدر غير متاح رغم قبوله.
   الإصلاح: جلب المصدر المطلوب مباشرةً ثم نافذة التاريخ السابقة له؛ وفصل بيانات إنشاء المحادثة عن النافذة — سلوك الطالب: نعم — يحتاج قياس: لا.

5. [P1] [frappe_rest/inbox.py:713](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/frappe_rest/inbox.py:713>) — بعد تراكم أكثر من `20 × page_size` رسالة بقناة، تُقرأ أحدثها فقط ثم يتقدم cursor متجاوزًا الأقدم؛ reconciler يعيد استخدام السقف نفسه.
   الإصلاح: حفظ موضع استكمال لكل قناة ومنع تقدم cursor العام فوق نطاق لم تكتمل قراءته — سلوك الطالب: نعم — يحتاج قياس: لا.

6. [P1] [assistant_mobile/service.py:331](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/assistant_mobile/service.py:331>) — عند تزامن طلبين مصورين بنفس `request_id`، يستدعي خاسر الإدراج `_replay` دون الصور؛ إن لم يُكتب job بعد، قد يقبله كنص بلا صورة.
   الإصلاح: تمرير المرفقات في replay وحفظ manifest مرتبط بـidempotency قبل السماح لأي محاولة بقبول job — سلوك الطالب: نعم — يحتاج قياس: لا.

7. [P1] [frappe_rest/delivery.py:160](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/frappe_rest/delivery.py:160>) — `find` ثم `send_message` ليستا ذريتين؛ inbox وdispatcher يستطيعان رؤية غياب الرد معًا وإنشاء ردين بنفس `reply_key`. أُعيد إنتاجه.
   الإصلاح: فرض uniqueness للمفتاح عند الإدراج في Raven، وتسجيل `Message.name` في سجل تسليم مشترك — سلوك الطالب: نعم — يحتاج قياس: لا.

8. [P1] [frappe_rest/delivery.py:190](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/frappe_rest/delivery.py:190>) — البحث يفحص أول 20 ردًا فقط؛ بعد 20 مراجعة/إشعار مرتبط بالسؤال، لا يجد المفتاح اللاحق ويضيف ردًا جديدًا عند كل إعادة تسليم. أُعيد إنتاجه.
   الإصلاح: lookup مفهرس بالمفتاح الدقيق أو خريطة دائمة إلى `Message.name`؛ وإكمال pagination للسجلات السابقة — سلوك الطالب: نعم — يحتاج قياس: لا.

9. [P1] [frappe_rest/rest_delivery.py:97](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/frappe_rest/rest_delivery.py:97>) — التحويل إلى `RavenDeliveryError` يُسقط `retry_after_seconds`؛ رد Frappe بـ429 و`Retry-After=60` يصبح إعادة محاولة كل ثانيتين افتراضيًا، بلا backoff تصاعدي.
   الإصلاح: حفظ مهلة upstream عبر عقد الخطأ وتخزين تأخير تصاعدي مع jitter في إعادة جدولة التسليم — سلوك الطالب: نعم — يحتاج قياس: لا.

10. [P1] [assistant_mobile/service.py:295](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/assistant_mobile/service.py:295>) — عدّ الأسئلة منفصل عن قبولها؛ عند وجود 9 أسئلة يستطيع طلبان متزامنان قراءة 9 ثم الوصول إلى 11 رغم حد 10، وكذلك بين Raven والموبايل.
    الإصلاح: تطبيق فحص الحد والقبول داخل معاملة واحدة تحت قفل الطالب المشترك في acceptance coordinator — سلوك الطالب: نعم — يحتاج قياس: لا.

11. [P2] [assistant_mobile/store.py:258](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/assistant_mobile/store.py:258>) — كل صفحة conversations تحمل جميع turns للطالب في المقرر وتجمعها في Python، ثم تُطبق الصفحة لاحقًا؛ تكلفة الصفحة تنمو مع التاريخ كله.
    الإصلاح: تجميع المحادثات في DB أو read model مخصص، مع keyset pagination وحد للاستعلام — سلوك الطالب: لا — يحتاج قياس: لا.

12. [P2] [assistant_mobile/service.py:614](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/integrations/assistant_mobile/service.py:614>) — قائمة turns تنفذ `view` بالتتابع لكل عنصر؛ كل عنصر يفتح قراءة job مستقلة، والمسلَّم يضيف استعلامات citations، فتتضاعف الرحلات مع حجم الصفحة.
    الإصلاح: منفذ قراءة دفعي للـjobs والمصادر الخاصة بالصفحة مع الحفاظ على تحقق الملكية — سلوك الطالب: لا — يحتاج قياس: لا.

نتائج المحاكاة حرفيًا: `REPLY_SCAN_AFTER_20: PASS`؛ `REPLY_CREATE_RACE: PASS`؛ `COLD_START_OVERWRITE: PASS`؛ `REDIS_RELEASE_CASCADE: PASS`؛ و`PASS` هنا يعني نجاح إعادة إنتاج العيب.
البوابات: `make lint-ratchet` واختبارات MariaDB لم تُشغّل؛ لا نتيجة نجاح مُدّعاة.
أهم 3 بنود: **1 تسليم محتوى بعد سحب الصلاحية؛ 2 انهيار dispatcher بسبب تحرير lease؛ 3 استبدال الإجابة النهائية بإشعار الانتظار.**

### المراجع B
المراجعة محلية وقراءة فقط على `mvp-0.0.2`. نجحت 4 محاكاة لدوال فعلية ببدائل داخل الذاكرة؛ لم تُشغّل بوابات المشروع أو اختبارات MariaDB.

1. [P0] [core.py:918](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/library/core.py:918>) — `reindex` يقبل مصدرًا أصبح `deletion_pending`: إذا قرأ الـAPI الإصدار `v1` ثم تفعّل رفع `v2`، يُستنسخ النص القديم كـ`v3`؛ يفعّله `complete_job` ويجدول حذف `v2`.
   الإصلاح: تحقق ذري تحت قفل المورد من تطابق `source_version_id` مع الإصدار النشط، وارفض مصادر التنظيف؛ احفظ نسب الإصدار للتحقق عند التفعيل — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

2. [P1] [core.py:1300](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/library/core.py:1300>) — إكمال الفهرسة يقفل `job → version → resource`، والتنظيف يقفل `resource → version → job`؛ التزامن يولّد `deadlock`. إذا خسر العامل، يحوّل `worker.py:679` الخطأ إلى `worker_failure` نهائي.
   الإصلاح: وحّد ترتيب الأقفال في جميع المسارات، وأعد معاملات DB العابرة بميزانية محدودة بدل إنهاء المهمة — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

3. [P1] [hybrid_qdrant.py:462](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/library/hybrid_qdrant.py:462>) — كل batch تحصل على `timeout_seconds` كاملًا؛ الاختيارات التي تتجاوز 500 إصدار تنفذ طلبات متسلسلة، ولا يُفحص انتهاء مهلة البحث إلا بعد عودتها. يتكرر ذلك بين collections في المسار المجمع.
   الإصلاح: مرّر deadline مطلقًا، واحسب الوقت المتبقي قبل كل طلب داخلي، وتوقف عند نفاده — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

4. [P1] [worker.py:580](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/library/worker.py:580>) — بعد `cold_start_seen` تعود `run_once` قبل المطالبة بأي عمل؛ تتوقف معها مهام `cleanup` و`lms_sync` وجدولتها حتى انتهاء انتظار الموديل، افتراضيًا 900 ثانية.
   الإصلاح: طبّق بوابة الموديل على `index/reindex` فقط، واستمر في مطالبة المهام الأخرى والمصالحة — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

5. [P1] [safe_web.py:143](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/documents/safe_web.py:143>) — `response.read(65536)` يستخدم مهلة خمول socket؛ خادم يرسل بايتات متباعدة قبل انتهائها يستطيع احتجاز القراءة طويلًا بعد مهلة الجلب الإجمالية، التي لا تُفحص داخل القراءة.
   الإصلاح: استخدم قراءة محدودة بكل دفعة متاحة مع deadline فعلي، وحدد مهلة مستقلة لحل DNS وقراءة headers — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

6. [P1] [extraction.py:1613](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/documents/extraction.py:1613>) — تحليل صفحة PDF وبناء نصها يحدثان داخل العامل قبل حد الأحرف؛ `ingestion_graph.py:121` يفحص المهلة بعد رجوع المحلل فقط، بينما heartbeat يستمر. التحليل البطيء يتجاوز المهلة ويحجز العامل.
   الإصلاح: شغّل المحلل في subprocess بحدود وقت وذاكرة قابلة للإنهاء، وأعد نتيجة استخراج محدودة الحجم — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

7. [P2] [lms_sync.py:593](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/library/lms_sync.py:593>) — يُحفظ تغيير عنوان الكتالوج قبل `_reindex_retitled`؛ توقف العملية بينهما يفقد طلب إعادة الفهرسة. المزامنة التالية ترى العنوان unchanged، والملاحظات ذات المحتوى الثابت تُتجاوز، فتبقى عناوين المورد وQdrant قديمة.
   الإصلاح: سجّل طلب إعادة الفهرسة في outbox ضمن معاملة تحديث الكتالوج، ثم استهلكه بصورة idempotent — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

8. [P2] [core.py:743](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/library/core.py:743>) — `list_lms_resources` يحمّل جميع الإصدارات بجميع أعمدتها، بما فيها `extracted_text` و`extraction_manifest` من نوع LONGTEXT؛ تستدعيه المزامنة عدة مرات حتى لطلب درس واحد، فتزداد الذاكرة والنقل بحجم المكتبة وتاريخها.
   الإصلاح: اقرأ أعمدة الحالة المطلوبة فقط، واستخرج أحدث إصدار ونتائج المحاولات باستعلامات محدودة؛ حمّل سجل الرفض عند الحاجة — سلوك مرئي للطالب: لا — يحتاج قياس: لا.

9. [P2] [core.py:2157](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/library/core.py:2157>) — فحص مشاركة الأصل يبحث في كل `rag_library_versions` بواسطة `original_relative_path` غير المفهرس، مع احتجاز أقفال المورد والإصدار؛ كل cleanup يضيف مسحًا عامًا مع نمو التاريخ.
   الإصلاح: قيّد البحث بـ`resource_id` ليستفيد من فهرسه الحالي، وأضف فهرسًا مناسبًا لمسار الأصل إذا لزم البحث العابر للموارد — سلوك مرئي للطالب: لا — يحتاج قياس: لا.

10. [P2] [semantic_checkpoint.py:59](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/stores/library/semantic_checkpoint.py:59>) — عند تفعيل `checkpoint_root` تُكتب ملفات مستقلة لكل إصدار دون quota أو TTL؛ إكمال الفهرسة وحذف الإصدار لا ينظفانها، فتتراكم متجهات الإصدارات المنتهية وتستهلك القرص باستمرار.
    الإصلاح: اربط تنظيف checkpoints بثبوت manifest ودورة حذف الإصدار، مع TTL للمحاولات المهجورة وحد إجمالي للمساحة — سلوك مرئي للطالب: لا — يحتاج قياس: لا.

أهم 3 بنود: **1 — استبدال المحتوى الأحدث؛ 2 — deadlock يتحول لفشل نهائي؛ 3 — تجاوز مهلة البحث داخل batches.**

### المراجع C
المراجعة قراءة فقط على `mvp-0.0.2`. لم يثبت عيب `P0`، ولم تُعدّل ملفات أو تُستخدم الشبكة.

- [P1] [scr/shared/service_auth.py:1018](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/shared/service_auth.py:1018>) — فجوة `keyring` مؤكدة: تبديل الملف بين `stat` و`read_text` يتجاوز فحص صلاحيات الملف المقروء وحجمه؛ والتحقق اللاحق يأتي بعد قراءة غير محدودة.
  الإصلاح: فتح descriptor واحد بـ`O_NOFOLLOW`، وفحص `fstat` قبل/بعد قراءة محدودة بـ32769 بايت، ورفض تغيّر البصمة. مرئي للطالب: لا — يحتاج قياس: لا.

- [P1] [scr/shared/image_input.py:192](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/shared/image_input.py:192>) — صورة PNG صغيرة مضغوطة بحجم 144 مليون بكسل تمر بتحذير فقط؛ تُفك وتُنسخ قبل التصغير، فتستهلك مئات الميغابايت لكل طلب، وقد تؤدي الطلبات المتزامنة إلى `OOM`.
  الإصلاح: حد أبعاد صارم قبل `load`، وإعداد موحّد لعدد البكسلات المفكوكة، وحد لتزامن الفك وذاكرته. مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] [scr/DB/crud/memory.py:664](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/DB/crud/memory.py:664>) — سباق `ABA`: عامل تلخيص يقرأ `(version=0, watermark=None)`؛ قبول اختيار مواد جديد يعيدهما للقيمتين نفسيهما عند السطر334؛ ثم ينجح العامل القديم في إعادة ملخص المواد السابقة لأن `CAS` لا يفحص `selection_epoch`.
  الإصلاح: تمرير `rag_library_selection_version` ضمن لقطة التلخيص وشرط الكتابة، وعدم إعادة استخدام إصدار الملخص. مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] [scr/DB/crud/jobs.py:1236](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/DB/crud/jobs.py:1236>) — ترتيب أقفال معكوس: تأكيد التسليم يقفل `conversation_state` ثم وظيفة الملخص؛ وإكمال الملخص يقفل الوظيفة عند1277 ثم الحالة عند1280. تزامنهما يسبب `deadlock`؛ ومسار إكمال الملخص لا يعيد المعاملة، فيحوّل الناتج المدفوع إلى `uncertain`.
  الإصلاح: توحيد ترتيب الأقفال وإعادة محاولة معاملة الحفظ وحدها بحد و`backoff` عند أخطاء التعارض. مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] [scr/DB/crud/jobs.py:1247](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/DB/crud/jobs.py:1247>) — `coalescing` يزيد العداد دون تحديث مصدر التلخيص. وصول إجابة أحدث أثناء ملخص نشط يعيد جدولة الوظيفة نفسها؛ العامل يعود إلى `question_message_id` القديم ويقرأ التاريخ حتى إجابته القديمة، ثم قد يغلق الطلب الأحدث دون تغطيته.
  الإصلاح: حفظ frontier مستقل لأحدث إجابة مطلوبة، يلتقطه العامل لكل محاولة، مع إبقاء هوية الوظيفة ثابتة. مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] [scr/DB/database.py:182](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/DB/database.py:182>) — لا تُفرض مهل socket للقراءة والكتابة؛ `PyMySQL` المثبّت يجعل افتراضيهما `None`. عند قبول DSN دونها وتعطّل الاتصال بعد فتحه، يمكن احتجاز thread واتصال وأقفال بلا حد؛ `pool_timeout` لا يعالج ذلك.
  الإصلاح: إعدادات typed ومحدودة لـ`connect/read/write_timeout` تمر عبر `connect_args` لكل engine. مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] [scr/trace_langsmith.py:791](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/trace_langsmith.py:791>) — أخطاء تصدير LangSmith تتجاوز تنقية السجلات: الفلتر يعالج `create_feedback` فقط، بينما SDK المثبّت يضمّن `response.text` في الاستثناء ويسجله عند فشل إرسال traces؛ فإذا أعاد المزوّد نص الطالب ضمن الخطأ دخل السجل.
  الإصلاح: إخضاع namespace الخاص بالـSDK كله للـformatter الآمن، وإسقاط نص الرسالة والاستثناء لصالح metadata محدودة. مرئي للطالب: لا — يحتاج قياس: لا.

- [P2] [scr/DB/crud/jobs.py:1711](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/DB/crud/jobs.py:1711>) — البحث بـ`raven_reply_message_id` بلا فهرس مطابق في model أو migrations؛ الفهرس المتاح يضيّق للمحادثة ثم يفحص تاريخ وظائفها. يتكرر المسار في قراءة القرار والتحقق من الإجابة والمراجع.
  الإصلاح: migration لفهرس `(owner_user_id, site, channel_id, raven_reply_message_id)`؛ واستخدام `job_key` للفحص بهوية السؤال حين يتاح اشتقاقه. مرئي للطالب: لا — يحتاج قياس: لا.

- [P2] [scr/DB/crud/native_answer_evidence.py:245](</Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/scr/DB/crud/native_answer_evidence.py:245>) — `N+1` أثناء حفظ الأدلة: لكل مصدر `session.get` مستقل بعد قفل صف الوظيفة؛ في المعاملة الجديدة تنمو رحلات القراءة مع عدد المصادر، ويظل القفل محتجزًا خلالها.
  الإصلاح: اشتقاق جميع IDs ثم جلب الموجود باستعلام `IN` واحد، ومقارنته محليًا قبل إضافة الناقص. مرئي للطالب: لا — يحتاج قياس: لا.

البوابات: `ISOLATED_OFFLINE_CHECKS: PASS (3)`؛ `ALEMBIC_HEADS: PASS (1)`.
`MARIADB_TESTS: NOT RUN (read-only; no server/network)`

أهم 3 بنود: سباق قراءة `keyring`، استهلاك ذاكرة فك الصور، غياب `selection_epoch` عن حفظ الملخص.

### المراجع D
مراجعة محلية للقراءة فقط؛ دون تعديل أو شبكة أو خادم. النتائج التالية مثبتة بالكود؛ لا تتضمن تقييم جودة الموديل.

- [P0] D1 — `infrastructure/ci/runner_guard.sh:35` — فحص الـfork يُتجاوز عند غياب `GITHUB_HEAD_REPOSITORY`، ولا تضبطه الـworkflows؛ كما يقبل الحارس workflows أخرى من أي فرع. حساب مسموح يستطيع تجاوز قيد النشر من `main` على runner يملك Docker.
  الإصلاح الجذري: التحقق من مصدر PR عبر بيانات الحدث، ورفض الهوية الناقصة، وفصل runner الاختبارات عن صلاحيات الإنتاج مع حصر workflow النشر — سلوك مرئي للطالب: لا — يحتاج قياس: لا.

- [P0] D2 — `tools/production/backup.sh:279` — النسخة تحفظ مجلدَي originals وreports فقط، وتُسقط `rag-mobile-images` رغم استخدامه افتراضيًا في `compose.yml:99`. عند الاستعادة تعود وظائف الأسئلة المعلّقة دون صورها، ويفشل resolver برسالة `mobile question image is gone`.
  الإصلاح الجذري: إضافة volume الصور إلى backup وmanifest وrestore، مع حفظ مهل انتهاء الصور والتحقق من محتواها — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] D3 — `infrastructure/ci/deploy.sh:49` — فشل النسخ أو الترحيل أو التفعيل بعد إيقاف الكتّاب يترك الخدمات متوقفة؛ وظيفة `e2e` التابعة للإصدار الفاشل لا تعمل لتستدعي rollback. وبعد تفعيل جزئي، إعادة التشغيل قد تخرج مبكرًا عند السطر 43 رغم تعطل الخدمات.
  الإصلاح الجذري: تسجيل مراحل النشر وإضافة تعافٍ يراعي حالة schema، وجعل إعادة التشغيل تستكمل الخدمات وتتحقق منها حتى إذا كان `current` مطابقًا — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] D4 — `infrastructure/ci/deploy.sh:49` — قائمة الإيقاف تُسقط `raven-inbox`. يوقفه backup مؤقتًا ثم يعيده عند `backup.sh:295`، فيبدأ الترحيل وهو يكتب cursor ووظائف الأسئلة في MariaDB.
  الإصلاح الجذري: إيقاف جميع `WRITER_SERVICES` قبل النسخ وإبقاؤها متوقفة حتى اكتمال الترحيل والتفعيل؛ تطبيق القائمة نفسها في rollback — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] D5 — `.github/workflows/deploy.yml:27` — نشر GPU يسبق بناء إصدار التطبيق؛ فشل البناء يترك التطبيق القديم مع GPU الجديد. وحتى rollback عند فشل `e2e` يعيد التطبيق وحده، فتظل تغييرات عقد GPU الفاشلة فعّالة.
  الإصلاح الجذري: ربط إصدار GPU بإصدار التطبيق، وتجهيز الاثنين قبل التحويل، وتسجيل endpoint/إصدار GPU السابق ضمن مسار الرجوع — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] D6 — `infrastructure/ci/deploy.sh:66` — فحص الصحة يحصي الأسطر غير السليمة من `dc ps` دون التحقق من الخدمات المتوقعة؛ الحاوية التي خرجت تختفي من العرض الافتراضي، فيمكن إعلان نجاح النشر مع غياب `api` أو `dispatcher`.
  الإصلاح الجذري: فحص `ps --all` بصيغة JSON ومطابقة مجموعة الخدمات المطلوبة وحالة running/healthy لكل منها — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] D7 — `scr/gpu_modal/gateway/app.py:1184` — تصريح breaker يُحجز قبل انتظار `global_limit`، لكن الانتظار يعالج `TimeoutError` فقط. إلغاء الطلب أثناء الانتظار يسرّب تصريح `half-open`؛ ومع الحد الافتراضي 1 تُرفض كل محاولات التعافي التالية.
  الإصلاح الجذري: وضع ملكية التصريح داخل `try/finally` يشمل انتظار السعة في مسارَي JSON وstream؛ المحاكاة أعادت `NEXT_HALF_OPEN_PROBE: REFUSED` — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] D8 — `scr/gpu_modal/query_path_inference/scale_control.py:106` — تجديد السعة بالتزامن مع انتهاء lease قد يُطبَّق على autoscaler ثم يُمحى من المخزن بواسطة الحارس القديم؛ أثبتت المحاكاة `server_floor=4 stored_floor=0`، فينتهي الحارس وتبقى GPUs محجوزة بلا انتهاء فعّال.
  الإصلاح الجذري: تسلسل موزّع لتغييرات السعة لكل app، مع version للـlease وتسوية دورية بين الحالة المطلوبة والفعلية والتعافي من الفشل الجزئي — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] D9 — `scr/gpu_modal/gateway/service_auth.py:63` — الجسم يُقرأ كاملًا قبل التحقق من التوقيع وقبل admission؛ حلقة القراءة عند السطر 137 بلا مهلة. اتصالات متوازية بطيئة أو أجسام كبيرة تستهلك اتصالات وذاكرة خارج حدود السعة.
  الإصلاح الجذري: مهلة كلية لقراءة الجسم وحد استقبال متزامن قبل authentication، مع تحرير الموارد عند الإلغاء وتجاوز المهلة — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] D10 — `tools/production/backup-lib.sh:154` — اتصال Qdrant وقراءة `cat <&3` بلا deadline؛ إذا قبل Qdrant الاتصال ولم يُنهِ الرد، يعلق backup محتفظًا بالقفل والكتّاب المتوقفين، فلا يصل إلى cleanup.
  الإصلاح الجذري: مهلة للعملية كاملة تشمل connect/read وطلبات snapshots، مع إنهاء العملية التابعة وتشغيل cleanup عند انتهائها — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P1] D11 — `tools/production/owned_stack.py:17` — قائمة الخدمات لا تحتوي `raven-inbox` وقائمة volumes لا تحتوي `rag-mobile-images`، بينما `validate_compose` يشترط تطابقًا كاملًا؛ لذلك ترفض أدوات lifecycle ملف Compose الحالي قبل تشغيله.
  الإصلاح الجذري: تحديث inventory وخطط الاعتماد وترتيب start/stop وoverride معًا، والتحقق من تطابقها مع Compose الحالي — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

- [P2] D12 — `infrastructure/production/compose.yml:635` — عدد workers يأتي من `RAG_GATEWAY_WORKERS`، ومقسوم ميزانيات admission يأتي مستقلًا من `RAG_GATEWAY_REPLICAS` عند السطر 661. رفع الأول وحده يضاعف الحدود الإجمالية ومعدل الطلبات دون رفض الإعداد.
  الإصلاح الجذري: اشتقاق عدد العمليات ومقسوم الميزانية من إعداد واحد، مع تحقق عند التشغيل من العدد الفعلي — سلوك مرئي للطالب: نعم — يحتاج قياس: لا.

البوابات: `PYTHON_AST: PASS (42 files)`؛ `BASH_SYNTAX: PASS (14 files)`. لم تُشغّل اختبارات تكاملية التزامًا بقيد عدم تشغيل الخدمات.
أهم 3 بنود: D1 حراسة CI، D2 فقد صور الأسئلة عند الاستعادة، D3 التعافي من النشر الجزئي.
