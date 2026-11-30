# خطة التشغيل الحقيقي: الموبايل والويب (Raven) على الإنتاج (2026-11-03)

**مصدر هذه الخطة:** طلب المالك: «نجهز الاثنين، ونرفع على السيرفر، ونتست كـbackend، وبعدين نبعت للمطور». وهي مبنية على:
- ثلاث مراجعات للكود: الموبايل، وقناة Raven، وجاهزية النشر؛
- مطابقتها بمصدر Raven 3.0 وFrappe 16 المحفوظ محليًا؛
- فحص للقراءة فقط على سيرفر البيانات.

**خارج النطاق لحد ما الربط يشتغل على الجهتين:**
- تحسين جودة الإجابة والأداء؛
- التحسينات المؤجلة؛
- أي شيء فيه bridge.

## 1. تصميم النظام

```
            الطالب (تطبيق الجامعة)                الطالب (Raven ويب أو تطبيق Raven)
                    │ HTTPS + Bearer (OAuth الجامعة)              │ رسالة DM للبوت
                    ▼                                             │
     motc.albasarcamp.org/assistant-api/  (proxy الـBench)        │
                    │ Tailscale فقط، /v1/assistant/* فقط          │
                    ▼                                             ▼
  ┌────────────────────────── db-server (100.84.70.7) ── Docker ───────────────────────────┐
  │  api  ── /v1/assistant/*  (API واحد لأي عميل: موبايل أو ويب)                            │
  │  raven-inbox ── polling لقنوات البوت (get_all_channels → get_messages) ──┐              │
  │                                                                          ▼              │
  │        نفس الـuse cases: قبول السؤال → job في MariaDB → dispatcher → retrieval/answer   │
  │  dispatcher ── التسليم: Raven (رسالة ⏳ ثم تعديلها) | الموبايل (turn يُقرأ بالـrequest_id) │
  │  library-worker ── فهرسة الملفات + مزامنة LMS (REST بحساب الخدمة)                        │
  │  mariadb-rag · redis · qdrant · gateway (→ Modal الخاص، لا يُعرض للعملاء)                 │
  └────────────────────────────────────────────────────────────────────────────────────────┘
                    │ REST بحساب البوت وحساب الخدمة (قراءة)
                    ▼
            Frappe الإنتاج (Raven 3، LMS)، بلا أي تعديل عند الجامعة
```

**القرارات:**
1. **API واحد للعملاء:** `/v1/assistant/*`، بعقد واحد وأخطاء بشكل Frappe.
   - أي عميل جديد (تطبيق أو موقع ويب) يستعمله بـtoken OAuth من الجامعة.
   - قبول أي عميل جديد بيتم بإضافة `client_id` بتاعه في `ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS`، من غير endpoint جديد.
2. **Raven مش عميل للـAPI، هو قناة.** بنقراه ونرد عليه بحساب البوت، والاتنين بيمرّوا على نفس الـuse cases. مفيش endpoint خاص بـRaven، ومفيش أي تعديل على Raven.
3. **الأمان:**
   - الـAPI مش مكشوف للإنترنت. الوصول من سيرفر التطبيقات بس، عن طريق Tailscale والـfirewall.
   - الـtoken بيتحقق منه بـ`introspect_token` و`get_logged_user`.
   - البوت وحساب الخدمة بمفاتيح API محفوظة في ملفات 0600.
4. **الـscale:**
   - كل خدمة stateless، والحالة كلها في MariaDB وRedis وQdrant.
   - الـinbox عليه lease، فمش ممكن نسختين تقروا في نفس الوقت.
   - الـdispatcher بيشتغل بطابور دائم.
   - الـGPU بيوقف لما مايكونش فيه شغل (scale to zero).

## 2. النواقص اللي اتأكدنا منها

### أ. قناة Raven (blocker: مش هتشوف ولا رسالة طالب)
1. Raven بيضيف شرط `owner = المستخدم` على أي `get_list` لـ`Raven Message` (`raven/permissions.py:raven_message_query`). يعني الـpolling الحالي (`owner != assistant`) هيرجع فاضي دايمًا.
2. قايمة `Raven Channel Member` بترجّع للبوت الصف بتاعه هو بس، فإثبات «القناة فيها الطالب والبوت» بيفشل دايمًا.
3. سجل المحادثة وصور السؤال بيتقروا بنفس الـ`list_messages`، فالطالب مش هيظهر فيهم.
4. الـ`FakeFrappeRest` في الاختبارات مش بيطبّق قواعد Raven، فالاختبارات كانت بتعدّي ومش بتكشف ده.

**الحل:**
- **قراءة القنوات:** `raven.api.raven_channel.get_all_channels`، وده بيرجّع قنوات الـDM بتاعة البوت ومعاها `last_message_timestamp`.
- **قراءة الرسايل:** `raven.api.chat_stream.get_messages` مع `update_last_visit=false`، للقنوات اللي فيها رسايل جديدة بس.
- **إثبات الـDM:** من `dm_user_1` و`dm_user_2` و`is_direct_message` و`is_self_message` في مستند القناة.
- **السجل:** `get_messages` مع `base_message`.
- **الـfake:** بيطبّق نفس قواعد Raven في الاختبارات.

**المتبقي:**
- [مهم] رفع حد ملف الصورة لـ25MiB.
- [مهم] قبول DICOM لما Raven يحفظه كـ`File`.
- [مهم] رسالة ثابتة للطالب لما رسالته تتجاهل، زي الصور الكتير أو الصورة اللي ماتتقريش.
- [لاحقًا] السؤال المعدَّل بعد إرساله، وأسئلة الـthread، وعلامة «(edited)».

### ب. API الموبايل
1. **[blocker] أرقام المصادر:** `citations[]` لازم تمشي بنفس ترقيم `{{n}}` اللي في النص، والمصادر اللي ليها نفس الكتاب والصفحة تتدمج في رقم واحد، ويتضاف رقم الصفحة.
2. **[blocker] تشغيل الـAPI:** `ASSISTANT_MOBILE_API_ENABLED=true` في الإنتاج.
3. **[مهم] الـIP الحقيقي للطالب:** `ASSISTANT_MOBILE_CLIENT_IP_HEADER`. من غيره كل الطلبة هيتحسبوا على IP الـproxy، فيشتركوا في حد واحد للمحاولات الفاشلة.
4. **[مهم] ملفات الرفع المؤقتة:** تتحفظ على disk volume مش على `/tmp` 256m. والطلب اللي مالوش `Content-Length` يترفض.
5. **[مهم] ترتيب الفحص في `ask` بالصور:** نفحص الحقول والـrate limit الأول، وبعدين نقرا الصور.
6. **[مهم] 404 و405 و500 على `/v1/assistant/*`** يرجعوا بشكل Frappe.
7. **[لاحقًا]** الباقي اللي في المراجعة: idempotency بتاع الصور، والـRetry-After، ونتيجة لكل ملف لوحده.

### ج. النشر
1. **[blocker] `compose.yml` بتاع الإنتاج** محتاج إعادة كتابة لوضع `rest` بس:
   - نشيل `RAG_BENCH_BASE_URL` و`RAVEN_BRIDGE_*` و`RAVEN_STREAM_*`؛
   - نضيف `FRAPPE_REST_*` و`ASSISTANT_MOBILE_*` و`RAVEN_INTEGRATION_MODE=rest`؛
   - نضيف خدمة `raven-inbox`؛
   - نضيف الـsecrets الاتنين بتوع مفاتيح Frappe.
2. **[blocker] `FRAPPE_REST_SITE_HOST` مش موجود في الكود** (CLAUDE.md كان غلطان).
   - **الحل من غير كود:** `extra_hosts: motc.albasarcamp.org:100.114.37.110`، ونكلّم Frappe بالاسم. كده الشهادة صحيحة والطريق خاص.
3. **[blocker] الـproxy بتاع الجامعة:**
   - يكلّمنا بـ**https**، لأن الـAPI بيقدّم TLS بس؛
   - يشيل `/assistant-api` من المسار؛
   - `client_max_body_size` لا يقل عن 260m؛
   - `proxy_read_timeout` لا يقل عن 60s؛
   - يبعت `X-Forwarded-For`.
4. **[مهم] Modal:** `max_containers=1` مثبّت في الكود، ونفس الـapp بيخدم التطوير والإنتاج. هنبدأ بـcontainer واحد على L40S، ورفع الحد قرار لاحق.
5. **[مهم]** إضافة `raven-inbox` لقايمة الـbackup.

## 3. اللي لازم يجي من الجامعة (مقدرش أعمله بنفسي)
1. **حساب البوت** «مساعد طب العيون»:
   - مستخدم Frappe عادي بدور `Raven User` بس، ومش Raven Bot؛
   - API Key وSecret.
2. **حساب خدمة:**
   - System User؛
   - دور `Moderator` من LMS، علشان `Course Lesson` والملفات؛
   - قراءة `User` (المستويين 0 و1) و`Student` و`LMS Enrollment`؛
   - API Key وSecret.
3. **الـproxy** بالمواصفات اللي في (ج-3).
4. **قيمة `time_zone`** بتاعة الموقع.
5. **مطوّر الموبايل:** يربط التطبيق بالعقد اللي في ملف المطوّر.

## 4. الخطة التقنية (بالترتيب)
1. **Raven:**
   - `client.py`: نضيف `get_all_channels` و`channel_messages` (`get_messages`، أو `base_message` للسجل).
   - `inbox.py`: الاكتشاف بالقنوات، والكيرسر `(modified, name)` زي ما هو.
   - `raven_source.py`: إثبات الـDM بالـ`dm_user_*`، والسجل بـ`get_messages`.
   - الـfake بيطبّق قواعد Raven.
   - حد الصورة 25MiB، وقبول DICOM كـ`File`، ورد ثابت على الرسايل اللي بتتجاهل.
2. **الموبايل:** نصلّح كل الـblockers وكل المهم في (ب).
3. **الإنتاج:** `compose.yml` بوضع `rest` بس، و`app.env.example`، و`prepare_secrets` للمفاتيح، و`backup-lib`، والـRUNBOOK.
4. **الاختبارات:** وحدة، و`api_flow` على MariaDB، و`lint-ratchet`، وبعدين commit محلي.
5. **النشر:**
   - بناء الصور ونقلها لـdb-server؛
   - الأسرار؛
   - migrations؛
   - تشغيل الخدمات؛
   - الـfirewall بحيث مايدخلش غير `erp`.
6. **الاختبار على السيرفر:** سكربت واحد بيختبر كل الـendpoints بـtoken حقيقي، مباشرة من سيرفر التطبيقات عن طريق Tailscale. وأي حاجة محتاجة حسابات الجامعة بتتعلَّم «مستني».
7. **التسليم:** تقرير مفصل، وملف المطوّر النهائي.

## 5. اللي هيتأجل لبعد الربط
- جودة الإجابة والصور؛
- تقسيم الأسئلة المركبة؛
- الأداء؛
- رفع ملفات الطالب من Raven؛
- الـthreads؛
- تحسينات ملفات الطالب.
