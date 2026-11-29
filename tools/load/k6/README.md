# اختبارات حمل المساعد وRaven

LANE DECISION: `material=course` هو المسار الافتراضي — قياس البحث الكامل بدل الاكتفاء بـnone.
LANE DECISION: التوقيع RFC 9421 منفذ بـk6/crypto — اختبار offline يقارن headers مع `service_auth.sign_http_request`، بما فيها multipart ثنائي وclaims عربية.
LANE DECISION: لا تشغيل مدفوع ولا سعة حقيقية مُدعاة — النتائج المحلية تخص التطبيق مع fake GPU معلن في sampler.

## التشغيل

اتبع [rig](../rig/README.md) و[fakes](../fakes/README.md) لإنشاء بيئة محلية معزولة وصورة الكود الحالي وفهرس مقرر فعلي.
الـoverride يستبدل عناوين upstream كلها ويمسح ملفات env الموروثة للـgateway؛ ليس مصدره `.cache`.

```sh
python tools/load/rig/make_tokens.py --count 20000 --output tools/load/rig/students.tokens
BASE_URL=http://127.0.0.1:18080 TOKENS_FILE="$PWD/tools/load/rig/students.tokens" COURSE=anatomy FAKE_LATENCY=modelled bash tools/load/k6/run.sh smoke
# جهّز SERVICE_KEYS_FILE الخاص وهويات CHAT_* كما في rig ثم:
bash tools/load/k6/run.sh contract-all
RATE=2 VUS=200 bash tools/load/k6/run.sh load
VUS=4000 CAPACITY_RATES=2,4,8,16,24,32,48,64 bash tools/load/k6/run.sh capacity-steps
```

متغيرات shell يجب تصديرها للتشغيلات اللاحقة. `run.sh` يمرر إعدادات config، ويربط التوكنات والمفاتيح للقراءة فقط، ويرفض ملف مفاتيح بغير 0600. لا تطبع مفاتيح/رموز المعمل ولا تضعها في git.
كل iteration تستخدم طالبًا جديدًا؛ انتهاء ميزانية التوكنات يوقف الاختبار بدل تلويث قياس السعة بحد 10/300ث. لا تعِد استخدام المجموعة قبل انقضاء النافذة؛ `--start` يولد مجموعة مستقلة. contract-all يحتاج 32 هوية ويستعمل حوار CHAT_* مهيأ. تتوفر `make_tokens.py` القديمة لـdev_static للتوافق؛ مولد rig هو مسار 20 ألف طالب.

`lib/config.js` يقرأ الإعدادات ويتحقق من النطاقات، و`MIX` هو JSON بأسماء الرحلات في `lib/mix.js` وأوزان موجبة. الافتراضي 55% بحث course/selection و25% Raven و5% none وباقي النسبة تصفح ومتابعة. `COURSE_REF` و`CHAPTER_REF` هما aliases الكتالوج المستورد؛ افتراضيا lms:course:anatomy وlms:chapter:anatomy-chapter-1. اضبطهما على الأسماء الفعلية في المعمل.

السيناريوهات: smoke، contract-all، load، stress، capacity-steps، breakpoint، spike، burst-3500، soak، protections، raven-load، mixed-channels، ingestion-under-load، cold-start، chaos، recovery، وgateway المستقل. contract/burst اسمان قديمان محفوظان. capacity-steps يثبت كل حمل 180ث بعد انتقال ثانية واحدة؛ breakpoint يستخدم abortOnFail وdelayAbortEval. spike يقفز ×10 في ثانية؛ burst يعرض 3500 iteration/ث لثانية. الرقم المعروض لا يثبت تنفيذها جميعًا؛ dropped_iterations يلغي المرحلة.

الموبايل يغطي none/course/selection/صور1–4/صورة بلا نص/رفع ثم سؤال ثم حذف/التصفح/متابعة conversation_id. Raven يغطي سؤالًا مع ⏳ ثم إجابة، والأوامر والـthread والصورة والملف والتعديل والتتابع. mixed-channels يثبت 5 أسئلة موبايل و5 Raven ثم يطلب 429 لنفس الطالب. رحلة Raven تثبت id أول رد مرتبط ثم تتابع تعديله مباشرةً، مع قراءة أحداث متبادلة لرؤية إشعار منفصل. لا يشترط أن ترى placeholder إن كان التعديل النهائي سبق أول قراءة؛ غياب الرد حتى المهلة يسجل journey_timeouts. schemas مبنية من OpenAPI الفعلي، وتتحقق الاستجابات تلقائيًا في غلاف HTTP.

protections يتطلب معمل حماية مستقلًا: اضبط `PROTECTION_MAX_BODY_BYTES` على حد الطلب، و`AUTH_FAILURE_ATTEMPTS` فوق حد المصادقة الفاشلة، و`OTHER_STUDENT_FILE_ID` لملف مملوك لطالب آخر فعلًا. بعد اختبارات 401/429/417/413/404، يطلب `PROTECTION_QUEUE_FULL=1` والطابور ممتلئًا بواسطة الأوركستراتور ليثبت 503 وRetry-After؛ إن لم يُسلَّح يفشل صراحةً. لا يخفّض الاختبار حدود المنصة. لا تستخدم profile الحماية لإثبات السعة.

cold-start يحتاج إعادة تشغيل fake-modal مع FAKE_COLD_SECONDS قبل الحمل؛ chaos تغييرات المعمل الخارجية موثقة في rig ويجريها الأوركستراتور. recovery يراقب health دون طرح أسئلة جديدة؛ sampler يثبت أن الطابور فرغ وأن uncertain=0. ingestion-under-load يرفع الملفات مع الأسئلة؛ اضبط MIX لإدراج ingestion ضمن load إذا أردت نسبًا مستقلة. gateway يوقع /readyz وchat/hybrid/rerank مباشرةً.

## القياس والتحليل

```sh
# LOAD_DATABASE_URL وLOAD_REDIS_URL بيئة خاصة: loopback وقاعدة rag_local/rag_load_* فقط.
# للشهادة المحلية: SSL_CERT_FILE="$LOAD_TLS_DIR/cert.pem"
python tools/load/sampler.py --output tools/load/k6/results/samples.jsonl --seconds 1500
python tools/load/analyze.py tools/load/k6/results/samples.jsonl --k6 tools/load/k6/results/RUN/k6.jsonl --output tools/load/k6/results/BREAKPOINT.ar.md
```

جهّز مجلد results أولًا، وشغّل sampler قبل الحمل وأبقِه أثناء recovery. sampler كل5ث: docker stats أو `--resources kubectl`، stats الوهميين، gateway/Qdrant metrics، Redis INFO، وMariaDB SHOW GLOBAL STATUS + طابور jobs المحلية داخل `START TRANSACTION READ ONLY`. مصادر غير متاحة تُسجّل باسم الاستثناء فقط؛ غياب البيانات لا يصبح نجاحًا. Kubernetes يرسل millicores ويقرأ CPU limits فقط عبر go-template لحساب النسبة دون قراءة env الخاصة بالحاويات؛ غياب limit للمولد يجعل النسبة غير مقاسة. Docker CPU النسبة كما يعلنها Docker.

analyze يقرأ ساعة phase_clock_ms من k6 ليحاذي مراحل العينات تلقائيًا؛ `--phases` يقبل JSON `[{name,start,end}]` بطوابع UTC epoch صريحة لضم recovery أو مراحل أوركستراتور. يعزو إتمام job المتأخر إلى مرحلة قبوله، ويزيل تكرار عيناته، ويحسب p50/p95/p99 سيرفر وعميل، المعروض/المنجز، بداية الأخطاء وميل الطابور وأول تشبع مرصود. زمن السيرفر من accepted_at/completed_at فقط؛ زمن العميل يشمل polling وRetry-After.

A5: انكسار عند 5xx>0.1% أو timeout أو server p95>10ث أو نمو الطابور60ث أو عمر سؤال>480ث أو uncertain/stuck أو recovery فاشل. dropped_iterations>0 أو CPU k6>80% أو تشبع fake-frappe يلغي المرحلة ويمنع عدها نقطة انكسار. أول مكوّن متشبع هو دليل زمني مرصود، لا إثبات سببية. أي غياب في server timing أو queue أو قياس مصادر أساسية يظهر unmeasured. `summary.json/html/junit.xml` نتائج k6 وthresholds؛ تقرير analyzer هو المرجع للانكسار. لا يتم تجاوز Retry-After، ولا يُستخدم زمن polling كزمن سيرفر.

## حدود التغطية والإثبات

`coverage.json` يسجل41 عملية HTTP في app.openapi: 37 لها رحلات و4 مستبعدة بسبب موثق (web ingestion خارج الشبكة المعزولة، وإنشاء/تعديل/حذف nodes أكاديمية محلية تحتاج catalog أكاديمي إضافي). التغطية المعلنة خطة تنفيذ وليست سجل نجاح؛ `route_exercised` يوضح العمليات المنفذة فعليًا. مسارات Raven وgateway خارج OpenAPI التطبيق موثقة منفصلًا. test_route_coverage يقارن الاتجاهين، واختبارات MockTransport تشغل FrappeRestClient والـinbox الحقيقيين.

فحص Node يثبت ربط كل وحدات JS وتهيئة الخيارات وJSON/HTML/JUnit بدون شبكة؛ فحص k6 الحقيقي يحتاج الصورة المثبتة grafana/k6:0.54.0 محليًا ويُتخطى إن لم تتوفر. لا يوجد رقم انكسار حقيقي حتى تشغيل rig وتجميع عيناته، ولا رقم L40S حقيقي من هذه المحاكاة.

جولة إصلاح polling: `lib/polling.js` يفرض فاصلًا لا يقل عن ثانية، حتى لو كانت قيمة POLL_INTERVAL_SECONDS أقل؛ كل طلب polling يأخذ timeout لا يتجاوز الوقت المتبقي من POLL_TIMEOUT_SECONDS. ينطبق ذلك على Raven وturns والملفات وprocesses والحماية المشتركة. 503 مع Retry-After يُحسب protection/backoff؛ ask يعاد بنفس request_id والمادة والصور، وبعد القبول تستمر المحاولة عبر GET turn، حتى النجاح أو المهلة. لم يتغير مخزن الصور أو حد مساحة القرص.

لا توجد رحلة 403/not_enrolled مقصودة في contract-all. COURSE يُشتق من COURSE_REF إذا كان lms:course: ولم يُحدد COURSE، والـaliases والدروس الافتراضية تتبع المقرر؛ تحديد قيمتين مختلفتين يرفض التشغيل عند التهيئة. رفض تسجيل غير مقصود يبقى check فاشلًا، وتظهر هوية الرحلة في HTTP tags وفي سجل load_refusal الآمن دون سؤال أو token. ملخص التشغيل القديم الذي لا يحمل وسم الرحلة لا يكفي وحده لنسبة 403 إلى رحلة بعينها.
