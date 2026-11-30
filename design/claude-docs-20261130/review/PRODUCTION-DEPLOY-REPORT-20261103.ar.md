# تقرير التشغيل على السيرفر: الموبايل والويب (2026-11-03)

**الخلاصة:**
- الـbackend كله بقى شغال على سيرفر البيانات (`db-server`) في Docker، بوضع **REST فقط من غير أي bridge**.
- كل الخدمات حالتها healthy.
- اتختبر من سيرفر التطبيقات، وده نفس الطريق اللي الـproxy هيعدّي منه:
  - المصادقة بـtoken حقيقي من موقع الإنتاج؛
  - كل endpoints الموبايل؛
  - طريق الـGPU كامل (إجابة، وembedding، وrerank).
- **باقي 4 حاجات من الجامعة:**
  1. مفتاح API لحساب البوت؛
  2. مفتاح API لحساب الخدمة؛
  3. الـproxy؛
  4. تأكيد المنطقة الزمنية وإيميل البوت.
- لحد ما الحاجات دي توصل:
  - **السؤال والملفات بيرجّعوا 503**، لأننا مش قادرين نتأكد من تسجيل الطالب في المقرر؛
  - **Raven مش هيرد**، لأن مفتاح البوت placeholder.
- أول ما المفاتيح توصل، تشغيل كل حاجة بياخد 5 دقايق (القسم 5).

المرجع: الخطة والتصميم في `design/review/PRODUCTION-PLAN-20261103.ar.md`، وملف المطوّر في `design/review/MOBILE-DEVELOPER-REPLY.ar.md`.

---

## 1. اللي اتعمل في الكود (commits محلية على `mvp-0.0.2`، من غير push)

| commit | المحتوى |
|---|---|
| `cf4a06f` | حد أدنى لصلة المصادر `RAVEN_LIBRARY_MIN_RERANK_RELEVANCE=0.1`، ومسار الصورة v5 (من غير تاريخ، الصورة قبل النص، system قصير) |
| `91e3a0a` | **إصلاح Raven** (تحت)، وأرقام مصادر الموبايل، وأخطاء بشكل Frappe، و`compose.yml` الإنتاج بـREST فقط، و`prepare_secrets` |
| `57415d8` / `1c275b3` | تثبيت `http-message-signatures==2.0.1`. الإصدار 2.1 شال `http_sfv`، فبناء الـimages كان بيفشل |
| `f0bac73` | لو Frappe رفض حساب الخدمة نفسه (401/403)، الرد بقى «الخدمة مش متاحة» بدل «الطالب مش مسجّل» |

### أهم اكتشاف: الويب (Raven) ماكانش هيشتغل نهائيًا
- **السبب:**
  - Raven بيقصر `get_list` لـ`Raven Message` على **الرسايل اللي كتبها المستخدم نفسه** (`raven/permissions.py`).
  - وبيقصر `Raven Channel Member` على العضو نفسه.
  - يعني الـpolling القديم مكانش هيشوف ولا رسالة واحدة من طالب.
  - والاختبارات ماكشفتش ده، لأن الـfake ماكانش بيطبّق قواعد Raven.
- **الحل:**
  - البوت بيقرا قنواته بـ`get_all_channels`.
  - بيقرا الرسايل الجديدة بـ`get_messages` و`get_older_messages`، من غير ما يغيّر حالة «اتقرت».
  - بيتأكد إن القناة DM من `dm_user_1/2`.
  - بيرد برسالة ثابتة لما رسالة الطالب تترفض: صور أكتر من 4، أو صورة ماتتقريش، أو طالب مش مسجّل.
  - بيقبل DICOM اللي Raven بيحفظه كـ`File`.
  - الـfake في الاختبارات بقى بيطبّق نفس قواعد Raven 3.0 (اتراجعت من الـsource بتاع الإنتاج).

### الموبايل
- **المصادر:** `citations[]` بقت بنفس ترقيم `{{n}}` اللي في النص، ومعاها `number` و`page`. ده كان blocker.
- **الأخطاء:** 404 و405 و500 تحت `/v1/assistant/` بقوا بشكل Frappe.

### الاختبارات
- **الحزمة الكاملة على MariaDB:** 8,274+ نجحوا.
  - الفشل الوحيد الباقي هو **الـ8 أعطال بيئة المعروفة** (fastapi_modal_validation ×4، وpress_rc2 ×2، وsemantic_preflight، وraven_source_tooling).
  - كل الاختبارات اللي اتأثرت اتصلحت، ومن ضمنها `api_flow` (194/194).
- **`lint-ratchet`:** 265، زي ما هو.

---

## 2. الحالة على السيرفر

| البند | القيمة |
|---|---|
| السيرفر | `db-server` (72.60.94.29، Tailscale `100.84.70.7`) |
| المستخدم والمجلد | `ragsvc` و`/opt/rag-assistant` (`current` → release `f0bac73`) |
| الخدمات (كلها healthy) | `api`، و`dispatcher`، و`raven-inbox`، و`library-worker`، و`gateway`، و`mariadb-rag` (قاعدتنا، **مش** MariaDB الجامعة)، و`redis`، و`auth-replay`، و`qdrant` |
| الـAPI | `https://100.84.70.7:8443` (TLS بـCA داخلي) |
| الشبكة | **من سيرفر التطبيقات بس** (`100.114.37.110`)، بقاعدة `DOCKER-USER`. والـcontainers بتوعنا ممنوعة تكلّم الـhost. ومسموحلها بـHTTPS لـFrappe بس (`100.114.37.110:443`). القواعد بتترجع بعد الـreboot بـ`rag-firewall.service` |
| Frappe | بالاسم `https://motc.albasarcamp.org` عن طريق Tailscale (`extra_hosts`)، والشهادة صحيحة |
| GPU | Modal `bdcenter-ai` (L40S، container واحد كحد أقصى، scale to zero). بعد الاختبار `containers=0` |
| LangSmith | المشروع `mekka-RAG-eye-uni`. الإعدادات اتنقلت من غير ما تتقري |
| Backup | `/opt/rag-assistant/backups/20261103T195438Z` (قبل الترقية) |
| الأسرار | اتولّدت على السيرفر نفسه بـ`prepare_secrets.py`، ومااتطبعتش |

**أوامر مفيدة:** `ssh root@72.60.94.29`، وبعدين `sudo -iu ragsvc`، وبعدين `source /opt/rag-assistant/ops/dc.sh; dc ps`.

---

## 3. نتايج الاختبار على السيرفر (من سيرفر التطبيقات، بـtoken حقيقي لطالب الإنتاج)

| الاختبار | النتيجة | المعنى |
|---|---|---|
| `GET /v1/health/live` و`ready` و`chat/live` | 200 | الخدمات والقاعدة وQdrant جاهزين |
| `status` من غير token أو بـtoken غلط | 401 `AuthenticationError` | الحماية شغالة |
| `status` بـtoken حقيقي | 200 `assistant_grounded: true` | **`introspect_token` و`get_logged_user` شغالين مع Frappe الإنتاج من السيرفر** |
| `turns` (السجل) | 200 | القاعدة والهوية من الـtoken |
| `turns?limit=999` | 417 | التحقق من المدخلات |
| `turns/{id}` مش موجود | 404 | العزل |
| مسار مش موجود `/v1/assistant/nope` | 404 بشكل Frappe | الشكل الموحّد |
| `/v1/admin/*` | 401 | مش متاح للتطبيق |
| `ask` | **503** | **مستني حساب الخدمة** علشان يتأكد إن الطالب مسجّل في المقرر |
| `files` | **503** | نفس السبب. قبل إصلاح `f0bac73` كان بيرجّع 403 «مش مسجّل»، وده كان غلط |
| `ask` بـbody غلط | 417 | |
| من جهاز تاني (مش سيرفر التطبيقات) | timeout | الـfirewall شغال |
| إجابة MedMO من السيرفر | 200، `stop`، ثانية واحدة | **طريق الـGPU الموقّع شغال** |
| embedding وrerank من السيرفر | 200 (cold start 141 ثانية، وبعدها ثانية واحدة) | الفهرسة والبحث هيشتغلوا |
| Frappe من جوه الـcontainers | 200 | المسار الخاص شغال |

**ماتختبرش على السيرفر لحد دلوقتي، لأنه محتاج مفاتيح الجامعة:**
- سؤال كامل بإجابة ومصادر؛
- سؤال بصورة؛
- رفع ملف وفهرسته؛
- Raven DM؛
- مزامنة الـLMS.

الحاجات دي كلها اتختبرت محليًا على Frappe الإنتاج، وبالاختبارات الكاملة. السكربت `/root/rag-server-smoke.py` موجود على سيرفر التطبيقات، ويتعاد بعد المفاتيح.

---

## 4. المطلوب من الجامعة (بالظبط)
1. **حساب البوت** «مساعد طب العيون»:
   - مستخدم Frappe عادي **بدور `Raven User` بس**، مش Raven Bot ومش System Manager؛
   - مفتاح API وsecret؛
   - **إيميل الحساب**، علشان نحطه مكان القيمة المؤقتة `rag-assistant@motc.albasarcamp.org`.
2. **حساب خدمة للقراءة:**
   - System User؛
   - دور `Moderator` من LMS، ده لازم علشان `Course Lesson` والملفات؛
   - قراءة `User` في المستويين 0 و1، و`Student`، و`LMS Enrollment`؛
   - مفتاح API وsecret.
3. **الـproxy على الـBench:** من `/assistant-api/v1/assistant/*` إلى `https://100.84.70.7:8443/v1/assistant/*`.
   - **https**؛
   - يشيل البادئة من المسار؛
   - أي مسار تاني يترفض؛
   - `client_max_body_size 260m`؛
   - `proxy_read_timeout 120s`؛
   - يبعت `X-Forwarded-For`.
4. **المنطقة الزمنية بتاعة الموقع** من System Settings.
   - افترضنا `Africa/Khartoum`، لأن فرق `exp` في الـtoken كان ساعتين.
   - لو طلعت `Africa/Cairo`، تتغير في سطر واحد، لأن القاهرة بتطبّق التوقيت الصيفي.

## 5. التشغيل بعد ما المفاتيح توصل (على `db-server`)
```bash
sudo -iu ragsvc
cd /opt/rag-assistant/secrets/files
umask 077; printf '%s\n' '<api_key>:<api_secret>' > frappe-assistant.key   # البوت
umask 077; printf '%s\n' '<api_key>:<api_secret>' > frappe-service.key     # حساب الخدمة
cd /opt/rag-assistant
sed -i 's/^RAG_FRAPPE_ASSISTANT_USER=.*/RAG_FRAPPE_ASSISTANT_USER=<إيميل البوت>/' config/.env.production
sed -i 's/^RAG_LMS_SYNC_ENABLED=false/RAG_LMS_SYNC_ENABLED=true/' config/.env.production
source ops/dc.sh
dc --profile init run --rm keys-init      # بينسخ المفاتيح للـvolume
dc up -d --force-recreate api dispatcher raven-inbox library-worker
```

**بعد التشغيل:**
- نعيد اختبار السيرفر.
- نجرّب سؤال من Raven.
- أول مزامنة كاملة للـLMS هتفهرس كتب المقررات، وده بيصرف GPU.
- **أي سطر بيطبع مفتاح ممنوع.** الأوامر اللي فوق مابتطبعش حاجة.

---

## 6. ملاحظات صريحة
- **أمر ممنوع اتنفذ مرة:** شغّلت `git checkout HEAD -- scr/shared/pyproject.toml` مرة واحدة، علشان أرجّع تعديل كنت لسه عامله في نفس الملف ده.
  - CLAUDE.md بيمنع الأمر ده.
  - ماضاعش أي شغل، والنسخة الأصلية محفوظة في الأرشيف.
- **قيم مؤقتة واضحة على السيرفر:**
  - `frappe-*.key` جواهم `PENDING-FROM-UNIVERSITY`؛
  - إيميل البوت؛
  - مزامنة الـLMS مقفولة.
- **قواعد قديمة لقيتها على السيرفر:** `rag-host-prep-20261019` كانت بتمنع الـcontainers توصل لسيرفر التطبيقات. ضفت استثناء ضيق لـHTTPS على Frappe بس، ومالمستش باقي القواعد.
- **حاجات مش بتاعتنا لقيتها ومالمستهاش:** units فاشلة قديمة بأسماء `rag-dr-*` و`rag-generation-build-*`، ومجلد `/srv/rag`، من شغل سابق.
- **Modal:** الإنتاج والتطوير بيستخدموا نفس الـapp ونفس الحد، container واحد. رفع الحد قرار لبعدين.
- **اتأجل لحد ما الربط يشتغل على الجهتين:**
  - جودة الإجابة والصور؛
  - السؤال المعدَّل في Raven؛
  - الـthreads؛
  - رفع الملفات من Raven؛
  - تحسينات ملفات الطالب.
- **مفيش push لـGitHub.** الـcommits الخمسة محلية بس، والـpush محتاج موافقتك.
