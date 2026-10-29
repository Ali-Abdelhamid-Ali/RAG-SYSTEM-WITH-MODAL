# حالات المحتوى الاصطناعية المتغيرة

هذه أداة تحقق محلية فقط. لا تمثل Frappe أو الجامعة، ولا تكتب صفوف موارد أو إصدارات في SQL التطبيق، ولا تفهرس Qdrant أو تشغّل نماذج بنفسها. تستمر الفهرسة عبر `tools.lms_sync` والـlibrary-worker الأصليين. الرفع الخاص يجب أن يستخدم API التطبيق الموثّق والهوية الأصلية؛ لا يقدم هذا المسار رفعًا بديلًا.

## التفعيل الصريح

تبقى fixture الحالية بلا تغيير افتراضيًا. لتجربة الحالات، يضبط root على **bridge-fixture المملوكة فقط**:

- `VALIDATION_FIXTURE_CONTROL_ENABLED=true` حرفيًا.
- `VALIDATION_PROJECT=rag-fastapi-modal-20261016`، مع توقيع isolated وsite `raven.localhost`.
- `VALIDATION_FIXTURE_CONTROL_KEY_ID` يحدد معرّف المفتاح المخصص نفسه عند المرسل والمستقبل؛ يرفض startup المفتاح المفقود أو المخالف للغرض/site أو غير active، ويرفض الطلب الموقّع بمفتاح library-admin آخر ولو ادعى controller نفسه.
- تبقى المفاتيح وRedis والـcallback SQLite الخاصة بالمشروع نفسه، دون طباعة قيمها.

مسار التحكم الوحيد `POST /validation/synthetic-state` ليس endpoint بريدج أو LMS منشورًا. يتطلب توقيع library-admin الرسمي بمفتاح اصطناعي مخصص لهذا الغرض (يلزم provision صريح من root؛ لا يُعاد استخدام مفتاح native-read) fresh/replay-checked مع owner `synthetic-fixture-controller@service.invalid` ودون channel. هويتا الطالب وخدمة sync لا تملكان التحكم، حتى لو كان الطلب موقّعًا. التحكم لا يتاح في production mode أو مشروع آخر. لا تغيّر ملف fixture الأصلي أو مفتاحًا أو قاعدة التطبيق.

SQLite الخاصة بالـfixture تحفظ phase/revision؛ restart لا يعيد baseline. التقدم متسلسل وذرّي بشرط expected_revision؛ التكرار أو التخطي 409، وإعادة nonce 401. لا reset أو rollback محتوى خفي. عند الحاجة لإعادة تجربة يبدأ root مشروع fixture مستقلًا بقاعدة جديدة؛ لا يحذف حالة سابقة أو ينفذ SQL يدويًا.

## خطوات root داخل validation-runtime

يكون `VALIDATION_BRIDGE_URL=http://bridge-fixture:8080`، مع dotenv معطّل كما في README. CLI يرفض عناوين بديلة. كل محاولة تحتاج receipt جديدًا؛ يكتب حجز STARTING قبل الاتصال ونتيجة منفصلة `.result.json`. إذا انقطع الاتصال، اقرأ الحالة بطلب جديد ولا تكرر advance عميانيًا. لا retries ولا redirects أو trust_env.

قراءة الحالة دون تغيير:

```sh
python -m tools.fastapi_modal_validation.scenario_control --receipt /var/lib/validation/scenario-read-1.json --owner-approved-live
```

التقدم الأول بعد موافقة root على نماذج حقيقية:

```sh
python -m tools.fastapi_modal_validation.scenario_control --phase multichunk --expected-revision 0 --receipt /var/lib/validation/scenario-multichunk-1.json --owner-approved-live
```

ثم داخل library-worker، راجع plan قبل تنفيذ الفهرسة:

```sh
python -m tools.lms_sync plan --json
python -m tools.lms_sync run --yes
python -m tools.lms_sync status --json
```

يضيف multichunk ملفًا اصطناعيًا من ثلاث صفحات وفقرات غير طبية إلى الدرس الأصلي، ويحافظ على PDF الأرقام الأصلي كاملًا. لا يثبت طول النص وحده أن semantic chunker نجح؛ يجب قياس manifest mode/tokenizer/revision ووجود 2–32 chunks وصفحات مثبتة من worker/Qdrant الحقيقيين. يمكن اختبار السؤال الرقمي الحالي عبر live-job بعد published active versions؛ لا يعتبر جواب الأرقام إثباتًا لاسترجاع موضوعات الملف الجديد.

مراحل التحكم اللاحقة، واحدة فقط في كل مرة، بعد تسجيل نتيجة الفهرسة ومقارنة الحالة:

| phase | expected_revision | التغيير المحدد |
|---|---:|---|
| new_ids | 1 | درس جديد `synthetic-added-lesson-20261016` وملف جديد `synthetic-added-file-20261016` ضمن course/chapter الأصليين |
| changed | 2 | محتوى PDF الدرس الجديد يتغير إلى revision1 مع hash وmodified جديدين؛ PDF الأصلي وملف multichunk ثابتان |
| deleted | 3 | المرفق الجديد يختفي من lesson/file؛ الدرس يبقى بلا مرفق |
| unpublished | 4 | الدرس الجديد يختفي من catalog وlesson؛ course والدرس الأصلي يبقيان |
| revoked | 5 | `library_identity` للطالب يعيد enrollment فارغًا؛ enabled/Student تبقيان لدعم assistant وملفاته الخاصة |

صيغة الأمر نفسها مع اسم receipt جديد وphase/revision مطابقين. لا تدعي قبول كل مرحلة بمجرد HTTP200 للتحكم: بعد sync يُقارن مورد/نسخة/attempts/points لكل alias. يلزم رفض SQL authorized-resource selection عند enrollment revocation قبل Qdrant، وعدم إعادة embedding للموارد الثابتة، وعدم استرجاع نقاط المورد المحذوف أو الدرس غير المنشور. يمكن full sync الأصلي هنا أن يختبر reconciliation دون notice؛ **لا يثبت ذلك native File hooks أو مسار notice-trigger**. اختبار notice منفصل بمالك أدوات التحقق باستخدام عقد production الحقيقي.

## أدوات القبول الجديدة وحدودها

يشرح `SCENARIO_RUNTIME.ar.md` أداتي scenario_acceptance وprivate_upload_probe المنفصلتين. runtime.py وjob_probe.py المشتركان خارج هذا التعديل. لا تغيّر الأدوات المشروع الجاري قبل مراجعة root وإعادة تحميله الصريحة. كل هذه أدلة أداة واختبارات offline حتى تصل إيصالات التنفيذ الفعلي؛ ليست قبولًا للجامعة أو Modal أو الفهرسة. يظل catalog.modified ثابتًا في بعض المراحل بينما lesson/file تتغير؛ full sync الأصلية تعيد قراءة الدروس، فلا تفترض الأداة أن ذلك يثبت كل مسارات event-only incremental أو native hooks.
