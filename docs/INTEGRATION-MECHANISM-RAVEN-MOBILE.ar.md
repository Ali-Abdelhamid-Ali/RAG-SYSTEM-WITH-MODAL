# آلية الربط: Frappe/LMS ⇄ Raven ⇄ الجسر ⇄ الخلفية ⇄ GPU، وعقد تطبيق الموبايل

**التاريخ:** 26 أكتوبر 2026. **الغرض:** توثيق عقد الربط في هذا الريبو وتثبيت ما **لن يتغيّر** بقرار الأساس (قلب علي + طبقة تكامل main)، وما سيتغيّر داخليًا فقط. المعرّفات والأشكال أدناه مُراجعة مقابل كود الجسر في هذا الريبو؛ حالة النشر الفعلية تُتحقق تشغيليًا ولا تُستنتج من هذه الوثيقة.

## 1. المكوّنات ومكانها
| المكوّن | أين يعمل | دوره |
|---|---|---|
| Frappe + LMS + Raven | موقع الجامعة (bench 59) | الهوية والجلسة، المقررات والتسجيلات والملفات، قنوات الرسائل والـthreads والـrealtime (socketio) |
| الجسر `raven_chat_bridge` (تطبيق Frappe) | الموقع نفسه | 8 نقاط RPC، hooks على `Raven Message`/`Raven Bot`/`Raven Channel`، Outbox/Control للأحداث، الخزنة (`vault.py`)، السياسات والنطاق التجريبي، القبول (`commissioning.py`) |
| الخلفية RAG (FastAPI + runner + mediated writer + retrieval) | db-server (100.84.70.7)، 10 حاويات | قبول المهام (exchange)، التصاريح (permits)، الاسترجاع، بناء الموجّه، الختم، التخزين المشفر، الفهرسة |
| البوابة (gateway) | db-server | التحقق من الوجهات والتصريح والبصمات قبل استدعاء GPU؛ `/readyz?probe=upstream` |
| خدمة التوليد | Modal (L4/L40S) `university-assistant-generation-prod` | MedMo 8B FP8 عبر SGLang؛ الهوية مثبتة بالبصمات في المنيفست |
| Qdrant + MariaDB الخلفية + مخزن النص المشفر | db-server | المتجهات، الكتالوج، النصوص المشتقة المشفرة، tombstones |

## 2. مسار سؤال الطالب (كما يعمل اليوم، بالأزمنة المقاسة في المحاولة 14)
1. **فتح المساعد:** الطالب (جلسة Frappe) يستدعي `raven_chat_bridge.lms_entry.open_assistant` → يُنشأ/يُستعاد DM بينه وبين بوت الخدمة المشترك (`assistant_service_bot` من إعداد الموقع) ويُطلق `wake_intent` لتسخين GPU.
2. **اختيار المقرر:** `library_actions.library_tree(channel_id)` يعيد مقررات النطاق التجريبي المصرّح بها؛ `save_library_selection(channel_id, course_id)` يثبّت المقرر على القناة.
3. **السؤال:** رسالة Raven عادية من الطالب في القناة. hook `before_insert` على `Raven Message` يتحقق ويكتب صف Outbox (حجم ≤ 2048 بايت؛ بلا نص سؤال في metadata).
4. **Control:** عامل الجسر يلتقط Outbox، يبني `JobEnvelope` (المقرر من القناة لحظة المعالجة، لقطة نطاق، مهلة 120 ث، سياسة عام/مؤرَّض)، يوقّعه (RFC-9421) ويرسله إلى `exchange` في الخلفية؛ يُنشر `assistant_question_reference` بحالة `received` (≈2.7 ث).
5. **التصاريح الحديثة (fresh_reads):** الخلفية تطلب ثلاثة تصاريح من الجسر عبر نقاط التحقق: النطاق (قبل البحث)، النص (بعد الاسترجاع وقبل فك المقاطع)، التوليد (قبل الإرسال إلى GPU؛ صلاحية ثانية واحدة). كل تصريح يُستهلك مرة واحدة (CAS) ويرتبط بـdependency hash.
6. **الاسترجاع:** dense على Qdrant ضمن النطاق المصرّح، إعادة ترتيب، فك النصوص المشفرة للمقاطع المصرّحة فقط؛ `searching` تُنشر.
7. **التوليد:** البوابة تتحقق من الوجهة والبصمات والتصريح ثم تستدعي Modal؛ `generating` تُنشر؛ MedMo ≈ 2.2 ث.
8. **الختم والتخزين:** النتيجة تُختم مع الاقتباسات (تسميات S1.. ↔ معرّفات تبعيات مصرّحة) وتُشفَّر (AES-GCM) في الخزنة؛ تُنشر بطاقة `assistant_answer_reference {answer_id, job_id, status: ready}` (≈23–40 ث منذ الإرسال).
9. **العرض:** `raven_chat_bridge.vault.view_answer(vault_id)` بجلسة الطالب: يعيد التحقق من المالك وأهلية المقرر وحداثة الرؤية، ثم يفك التشفير ويعيد داخل `message` الحقول `{vault_id, status, answer, answer_mode, citations[{label, dependency_id, attribution}], warning}` مع `Cache-Control: no-store`؛ أي خطأ = 403 عام.
10. **الحذف والاحتفاظ:** حذف مصدر → tombstone + جريدة تُعاد بعد أي استعادة؛ النتائج 30 يومًا؛ الكاتب الوسيط يحجر الكتابات غير المؤكدة.

## 3. عقد تطبيق الموبايل (ثابت، لن يتغيّر بقرار الأساس)
| الخطوة | النداء | المصادقة | الاستجابة |
|---|---|---|---|
| اكتشاف | `POST /api/method/raven_chat_bridge.api_bootstrap.get_assistant_bootstrap` | كوكي Frappe + `X-Frappe-CSRF-Token`، أو `Authorization: token key:secret` | `service_bot`, `enabled{generation,general_answer,view,wake}`, `pilot{in_scope}`, `status_protocol: question-card-v1`, `reference_card_fields: [text, content]`, `viewer_method`, `contract_version: assistant-bootstrap-v1` |
| فتح | `lms_entry.open_assistant` | نفسها | `parent_channel_id` |
| المقررات | `library_actions.library_tree` / `save_library_selection` | نفسها | قائمة المقررات المصرّحة / تأكيد الاختيار |
| السؤال | رسالة Raven نصية في القناة (واجهة Raven القياسية) | نفسها | — |
| الحالة | قراءة رسائل البوت في القناة: JSON في `text` و`content` | — | `received → searching → generating → ready` (+ `warming/deferred/refused`) |
| الإجابة | `vault.view_answer(vault_id)` | نفسها | النص + المصادر + التحذير إن كانت عامة |
**قواعد العميل:** لا تخزين محلي لنص الإجابة؛ إعادة النداء عند كل فتح؛ لا إعادة إرسال تلقائي؛ لا تغيير الاختيار بين الإرسال وبطاقة received؛ لا ترويسات ادعاء (`owner`, `job_id`, …) فهي مرفوضة.

## 4. هل يحتاج الربط مع الموبايل أو Raven تعديلًا بقرار الأساس؟
**لا.** القرار المدقَّق يحتفظ بطبقة تكامل main كما هي (8 RPC، Outbox/Control، البطاقات، الخزنة، socketio)، ويستبدل **داخل الخلفية** محرّك الاسترجاع والحوار بقلب فرع علي. ما يتغيّر خلف العقد نفسه:
- الموجّه يصبح أغنى (تاريخ مفوَّض، متابعة، 20→3 وجيران، ميزانية)؛ الاستجابة للعميل كما هي.
- `view_answer` يبقى؛ قد تُضاف حقول اختيارية (عنوان المصدر/الصفحة) دون كسر الحقول الحالية.
- اختيار الفصل/الدرس يُضاف كحقل اختياري في `save_library_selection` لاحقًا (توسعة متوافقة).
- ما **يُحذف** من فرع علي (نموذج المحادثة الموازي، OAuth المتصفح، مرحّل البث، 39 RPC) لم يكن جزءًا من عقد الموبايل أصلًا.
**ما يحتاج تعديلًا فعليًا:** لا شيء في التطبيق؛ وفي الجسر فقط إن قررت الإدارة البث التدريجي لاحقًا (إصدار جزئي مفوَّض عبر socketio).

## 5. الحالة التشغيلية الآن ونقاط المراقبة
- الأعلام في إعداد الموقع: `assistant_generation_enabled`، `assistant_general_answer_enabled`، `assistant_view_enabled`، `assistant_wake_enabled`، `assistant_library_push_enabled`؛ النطاق: `assistant_pilot_courses` (≤8)، `assistant_pilot_principals`.
- `commissioning.linkage_status` (System Manager) يعيد البوت والهوكس وفحص الموقّع، والأعلام `assistant_generation_enabled` و`assistant_general_answer_enabled` و`assistant_view_enabled` و`assistant_library_push_enabled` و`assistant_policy_lock_coverage` (لا يعيد `assistant_wake_enabled`).
- بوابة الإنتاج: أداة القبول `tools/acceptance_v2` (12 خطافًا) ناتجها `production_accepted`؛ آخر المحاولات أثبتت المسار حتى العرض 200 وإجابة مؤرَّضة مستشهدة؛ المتبقي معيار الأداة (الرمز) وتحقق التنظيف.
- الأزمنة: توليد 2.2 ث؛ بطاقة ready 23–40 ث؛ الفارق مسار تحكم (تصاريح وبطاقات وتسخين) قابل للتحسين دون إسقاط الضمانات.

## 6. مراجع
[تسليم الموبايل](MOBILE-HANDOFF.ar.md)، وملفات الجسر: [`api_bootstrap.py`](../bridge/raven_chat_bridge/api_bootstrap.py)، [`lms_entry.py`](../bridge/raven_chat_bridge/lms_entry.py)، [`library_actions.py`](../bridge/raven_chat_bridge/library_actions.py)، [`control.py`](../bridge/raven_chat_bridge/control.py)، [`vault.py`](../bridge/raven_chat_bridge/vault.py)، [`commissioning.py`](../bridge/raven_chat_bridge/commissioning.py)، [`config.py`](../bridge/raven_chat_bridge/config.py)، [`ui_actions.py`](../bridge/raven_chat_bridge/ui_actions.py).
