# الـdev signing console (للتطوير المحلي بس)

أداة بتخليك تجرّب كل endpoint في الـAPI **يدوي من Swagger في المتصفح**: تكتب الـbody
بنفسك، ترفع ملف، وتشوف الـchunks اللي اتعملت له.

كل endpoint (غير الـ4 health) محتاج توقيع RFC 9421 بـpurpose معيّن، والمتصفح ما يقدرش
يعمله. الـconsole بيعرض Swagger UI لنفس الـOpenAPI بتاع الـAPI الحقيقي، وكل طلب بيعدّي
عليه **بيتوقّع بنفس طريقة الـbridge** (signature + content-digest + nonce جديد) بالـpurpose
اللي بوابة الـAPI نفسها بتطلبه للمسار (`service_route_policy` في
`scr/integrations/service_auth.py`)، وبعدين يتبعت للـAPI والرد يرجع زي ما هو.

## الأمان باختصار

- بيسمع على **`127.0.0.1:18090` بس**. أي bind تاني بيترفض (`0.0.0.0`، `::`، `localhost`،
  أي port تاني). جوه Docker الـconsole نفسه ما بيفتحش أي TCP port خالص: بيسمع على Unix
  socket في volume خاص، والـingress (لوحده على network مخصوصة) هو اللي بيعمل publish
  لـ`127.0.0.1:18090`.
- بيوقّع للـsite المحلي **`raven.localhost` بس**. أي keyring لـsite تاني بيوقف التشغيل، وأي
  طلب بـsite تاني بيترفض (400 `dev_console_site_refused`).
- بيوقّع كـ**مستخدمين تجريبيين بس** (`@example.invalid`).
- المفاتيح بتتقري جوه الـprocess بس (الـbridge keyrings: `bridge-outbound.json`،
  `bridge-library.json`، `bridge-admin.json`). ما فيش مفتاح بيظهر في log أو response.
  الـkeyring بتاع الـAPI (`api-runtime.json`) عمره ما بيتعمل له mount.
- أي header يبعته المتصفح كـcredential أو routing claim (`Authorization`، `Cookie`،
  `Signature*`، `X-Chat-Owner`، `X-Raven-*`) **بيتشال**؛ الـconsole بيحط توقيعه هو.
- عرض الـchunks **قراءة فقط**: Qdrant بـ`scroll` بس، والـDB بـsession الـserver نفسه رافض
  فيها أي كتابة (`SET SESSION TRANSACTION READ ONLY`). الـAPI URL والـQdrant والـDB لازم
  يكونوا محليين (loopback أو اسم service في Docker)؛ أي host تاني بيترفض، عشان الـconsole
  ما يتوجّهش أبدًا لسيرفر الجامعة.

## المتطلبات

1. الـstack المعزول شغال بـsigned auth (`api-start.sh up -d`، يعني `.auth.runtime.env`
   موجود)، والـAPI شغال على `rag-chat-api:8080`.
2. الـkeyrings متجهزة: `python3 infrastructure/raven_isolated/prepare_service_auth_keyrings.py`
   (بيضيف الناقص بس، وعمره ما بيغيّر مفتاح موجود).
3. المستخدمين التجريبيين موجودين في الـsite المحلي (cohort الـ`rag-library-cohort-20261001-*`)،
   لأن الـAPI بيتأكد من هوية المستخدم ودوره عن طريق الـbridge.

## التشغيل (أمر واحد)

```bash
infrastructure/raven_isolated/dev-console.sh up
```

وبعدين افتح: **http://127.0.0.1:18090/docs**

الأمر ده بيبني image خاص بالـconsole (`raven-dev-console:latest`، من غير ما يلمس image
الـAPI)، وينسخ الـ3 bridge keyrings لـvolume خاص (mode 0600)، ويشغّل الـconsole والـingress
بـ`--no-deps`، يعني **ما بيشغّلش ولا بيعيد تشغيل** الـAPI أو الـgateway أو أي حاجة بتكلم
موديل.

أوامر تانية:

```bash
infrastructure/raven_isolated/dev-console.sh status   # حالة الـcontainers
infrastructure/raven_isolated/dev-console.sh logs     # الـlogs (من غير أي مفتاح أو body)
infrastructure/raven_isolated/dev-console.sh down     # يوقف ويشيل الـconsole بس
```

### بديل من غير Docker (على الجهاز مباشرة)

```bash
RAVEN_DEV_CONSOLE_API_URL=http://127.0.0.1:18081 \
RAVEN_DEV_CONSOLE_KEYRING_DIR=infrastructure/raven_isolated/.service-auth \
RAVEN_DEV_CONSOLE_QDRANT_URL=http://127.0.0.1:6333 \
.venv/bin/python -m tools.dev_console serve
```

هنا الـconsole بيكلم الـAPI على الـport المنشور `18081` وبيوقّع بالـauthority
`rag-chat-api:8080` (زي `tools/student_simulation`). الـDB مش متاحة من الجهاز، فقسم الـDB في
عرض الـchunks هيقول `dev_console_database_not_configured`.

## اختيار المستخدم («اعمل كأني»)

في الشريط اللي فوق صفحة Swagger:

| الحقل | المعنى |
|---|---|
| **اعمل كأني** | `student-1` … `student-6` (طلاب تجريبيين) أو `library-admin` (الـModerator). |
| **أو مستخدم تجريبي** | أي مستخدم `...@example.invalid` (غير كده بيترفض). بيغلب على الاختيار اللي فوقه. |
| **الـchannel** | الـRaven channel. مطلوب لـ`/v1/raven/jobs*` و`/v1/chats*`. `student-1` له channel افتراضي `5shl6i2gsq`. |
| **الـsite** | ثابت: `raven.localhost`. |

الاختيار بيتحفظ في المتصفح. الـconsole بيحط في الـclaims اللي الـpurpose محتاجها بس:

| المسار | الـpurpose | الـclaims |
|---|---|---|
| `/v1/raven/jobs*` | `jobs` | owner + channel |
| `/v1/chats*` | `chat-metadata` | owner + channel |
| `/v1/data/*`، `/v1/processes/*` | `library` | owner بس |
| `/v1/admin/academic-resources*` | `library-admin` | owner بس (والـAPI بيتأكد إنه Moderator) |
| باقي `/v1/admin/*` | `admin` | من غير claims |
| `/v1/health/*` | — | من غير توقيع |

كل operation في Swagger مكتوب في أولها الـpurpose اللي هيتوقّع بيه، وكل رد فيه header
`x-dev-console-purpose`. رفض الـconsole نفسه بيرجع بنفس شكل أخطاء الـAPI
(`{"error", "detail", "request_id"}`) بكود ثابت يبدأ بـ`dev_console_`.

## تجربة: ارفع ملف وشوف الـchunks

1. اختار **`student-1`**.
2. `GET /v1/data/library/tree` → خد `course_ref` بتاع مادة.
3. `POST /v1/data/documents` → اختار الملف (PDF/DOCX/TXT)، واكتب `course_ref` (و`title` لو
   عايز). الرد فيه `job_id` و`resource_id` و`version_id`.
4. `GET /v1/processes/{job_id}` → تابع حالة الـjob.
5. افتح **http://127.0.0.1:18090/dev-console/chunks** (أو اللينك في الشريط)، وحط الـ`version_id`
   (أو الـ`resource_id`)، أو دوس على الملف من «آخر النسخ المرفوعة». هتشوف:
   - **الـDB**: الـchunks من `extraction_manifest` بالترتيب: النص، والصفحة/الصفحات، والطول،
     و`token_count`، وحالة الـjob.
   - **Qdrant**: الـpoints في كل collection (dense و hybrid) بفلتر الـversion: النص، والصفحة،
     والطول، والـpayload كامل.

   نفس البيانات JSON من `GET /dev-console/api/chunks?version_id=...`، وهي كمان ظاهرة في
   Swagger تحت tag الـdev-console.

**مهم عن الفلوس:** الـchunks بتتسجّل في الـDB **قبل** الـembedding. بعد كده الـworker بيحتاج
embedding من الـgateway، ودي **نداءات مدفوعة** محكومة بالـcost ledger: من غير envelope
معتمد وفعّال الـledger بيرفض (fail closed) والـjob بيفشل في خطوة الـindexing، فتلاقي الـchunks
في قسم الـDB بس ومفيش points في Qdrant. ما تجهّزش envelope عشان الـconsole من غير موافقة
صريحة (CLAUDE.md §2).

## ملاحظات

- ملفات Swagger UI (JS/CSS) بتتحمّل في المتصفح من `cdn.jsdelivr.net` زي FastAPI العادي.
- عرض الـchunks بيقرا مباشرة من Qdrant والـDB من غير صلاحيات الطالب: أداة تطوير على بيانات
  تجريبية بس.
- الـconsole بيستخدم `scr/` من الـtree اللي اتبنى منه الـimage بتاعه؛ `dev-console.sh up`
  بيعيد البناء كل مرة.
- الكود: `tools/dev_console/`، والاختبارات: `test/tools/dev_console/` و
  `test/infrastructure/raven_isolated/test_dev_console_compose.py`.
