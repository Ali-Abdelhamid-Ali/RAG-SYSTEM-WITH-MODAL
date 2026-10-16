# تجهيز الربط المحلي — دون بناء صور أو تشغيل تلقائي

المشروع الوحيد: `rag-fastapi-modal-20261016`. خدمات vendor الأربع قائمة بالفعل؛ لا `down -v` ولا recreate للـvolumes. الصور الموجودة تستخدم كاعتماديات مع bind للمصدر الجديد RO، وليست صور إصدار إنتاجية. لا اتصال جامعة أو تشغيل GPU ضمن مولّد الإعداد أو اختبارات الوحدات.

## ملفات التحضير

أمر المولّد التالي ينشئ **ملفات جديدة فقط** داخل private directory الذي جهزه root؛ يرفض الكتابة فوق إعداد سابق. لا يقرأ `app-db.env` أو أي أسرار قديمة أو ملفي Modal. يقرأ manifest وbytes ملفات tokenizer العامة للتحقق من hashes، ولا يحمل models.

من worktree `m13-fastapi-modal-20261016`:

```sh
PYTHON_DOTENV_DISABLED=1 ../../../.venv/bin/python -m tools.fastapi_modal_local.provision_runtime \
  --fixture-dir "/Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/.cache/m13/fastapi-modal-validation-20261016/local-services-private" \
  --code-dir "/Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/.claude/worktrees/m13-fastapi-modal-20261016" \
  --model-dir "/Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/.cache/m13/fastapi-modal-validation-20261016/model-artifacts" \
  --bundle-dir "/Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/.cache/m13/fastapi-modal-validation-20261016/synthetic-model-corpus"
```

المخرجات 0600 وdirectory keys 0700:

| الملف | المستخدم | المحتوى |
|---|---|---|
| `runtime-keys/api-runtime.json` | API وdispatcher وlibrary-worker | jobs/chat-metadata/native-read/result-write/gateway/library/library-admin/admin، scope raven.localhost |
| `runtime-keys/gateway-inbound.json` | gateway | gateway فقط |
| `runtime-keys/bridge-fixture.json` | synthetic fixture | native-read/result-write فقط |
| `runtime-keys/validation-runtime.json` | أدوات الاختبار | مفاتيح اختبار محددة بلا result-write |
| `app-runtime.env` | API والعمال | endpoints داخلية، redis DB2، replay المنفصل، semantic config وexact MedMO artifacts، synthetic LMS principal، opaque service/cursor credentials جديدة |
| `gateway-runtime.env` | gateway | signed auth isolated، authority gateway:8080، replay Redis؛ لا مفاتيح Modal |
| `bridge-runtime.env` | fixture | authority raven.localhost، bundle RO، callback SQLite داخل volume مملوك |
| `runtime-reports/` | API والعمال وأدوات الاختبار | directory جديدة0700 وbindRW عند `/var/lib/validation` وreportdir عند `/var/lib/validation/lms-sync` |
| `validation-runtime.env` | أدوات التحقق | project/database/authority/api/gateway/bundle endpoints المحددة |
| `runtime.compose.env` | Compose | paths وصورتا dependency المثبتتان فقط، بلا credentials |

ملفا root الموجودان `modal-endpoints.runtime.env` و`modal-proxy.runtime.env` يمران **لـgateway فقط** بعد ملف إعداده. `app-db.env` الموجود يمر لـAPI/العمال دون عرضه. لا تستخدم `docker compose config` دون تحويله إلى سجل خاص؛ قد يعرض secrets من env files. يمكن `config --quiet` للتحقق دون طباعة.

صور الاعتماد المثبتة:

- API: `sha256:a8ad4dccaec0a34592c9d7f1475038c34bde32f8994d42380aa04e0beae19512`
- gateway: `sha256:226c8fa98e74348e11b61a7c007206d5df3a68c1a26e23e38f99ccd16b8ac9f6`

## مراجعة root قبل التشغيل

ادمج `compose.vendor.yml` ثم `compose.runtime.yml` مع ملفي env: `compose.env` ثم `runtime.compose.env` وباسم المشروع المحدد. لا build/pull. افحص وجود كل bind source، ولا تسمح لـDocker بإنشاء directory مكان source مفقود. أهمها gateway من `scr/gpu_modal/gateway`، وtokenizers من root cache خارج worktree، وfixture من `synthetic-model-corpus`.

شغّل probe metadata فقط باستخدام صورة API نفسها، UID الافتراضي10001، وmount `runtime-keys` RO: افحص uid/mode/readability لكل JSON دون فتح المحتوى أو طباعته. يجب ألا يكون الملف group/world-readable؛ يجب أن يراه process بمالكUID10001. إن لم يتحقق ذلك **توقف** واستخدم owned secret volume/init-copy مراجع لاحقاً؛ لا root API ولاchmod عالمي لتجاوز الحارس. تجربة root السابقة أثبتت أن OrbStack يعرض ملفات0600 الحالية بمالك10001، لكنها لا تغني عن فحص المفاتيح المولدة.

ترتيب one-shots الذي ينفذه root بعد المراجعة:

1. `run --rm --no-deps init-data`: يضبط ملكية0700 للـvolumes الجديدة originals/callbacks فقط، network none. لا يعدّل host files.
2. `run --rm --no-deps migrate`: `alembic upgrade head` إلى `20261019_browser_sessions` فوق `20261019_library_lms_sync_job`. الجداول مملوكة لـDB الخدمة؛ لا جامعة.
3. `run --rm --no-deps provision-qdrant`: provision collections في Qdrant الخاص بهذا المشروع.
4. تشغيل `bridge-fixture` و`gateway` ثم `api` والتحقق من health المعلن. لا تعتبر مجرد process liveness برهان model readiness.
5. تشغيل `dispatcher` و`library-worker` **بواسطة root عند بدء نافذة model tests**: إعداد LMS enabled وperiodic sync قد يطلب indexing وبالتالي GPU عند تشغيل worker. ليس التحضير خطوة مجانية لتشغيل العامل دون قصد.

لا تستخدم `--remove-orphans` على مشروع آخر، ولا attach للشبكات/volumes القائمة من raven-isolated. شبكة هذا المشروع ordinary bridge بسبب سلوك OrbStack المثبت مع internal networking؛ المنافذ المنشورة loopback فقط. هذا وصف اختبار محلي، وليس config جامعة/production.

## فصل browser acceptance

`RAVEN_BROWSER_AUTH_ENABLED=false` في إعداد stack synthetic الأول عمداً: fixture الحالية HTTP وتثبت signed native source/LMS/callback، ولا تدعي أنها OAuth Frappe TLS حقيقية. لا نختلق client ID أو issuer لإظهار handoff ناجح. طبقة browser HTTP والـMariaDB والأقفال منفذة ومختبرة، لكن قبول browser المتصل يحتاج provider TLS origin مضبوطاً وOAuth client حقيقياً وsigned native_browser_context الجديد على نفس tenant. تفعيلها لاحقاً يتطلب ملفات private client secret وseal32 bytes وإعدادات `RAVEN_BROWSER_*`؛ يرفض startup اختلافsite أو أصلcallback/native reader عنprovider. لا تفقد هذا البند من معيار اكتمال الهدف.

## الأدلة الحالية والحدود

- 163 اختباراً محلياً ناجحاً تشمل OAuth revoke400 مقابل401/403، cookies الجامعة، tenancy، rawHTTP/mount، جلسات SQLite وmain وownership وboundary ratchet وprovision.
- ثلاثة اختبارات MariaDB فعلية ناجحة في0.88s، على `rag_nonrag_test_fastapi_modal_20261016` المحروسة بالـprefix/sentinel فقط: refresh race وlogout race وPKCE single-use. الإيصال root cache `SOL_MARIADB_AUTH_TEST_RESULT_R7.json`، log خاص0600.
- MariaDB runtime DB `rag_fastapi_modal_20261016` لم تعتبر migrated أو API مقبولة بمجرد نجاح test DB.
- لا تشغيل runtime overlay أو جامعة أو GPU بواسطة المؤلف، ولا صورة جديدة أو قبول إنتاجي. root يملك تشغيل Docker والتحقق الحقيقي والنشر؛ image build الجامعة مؤجل وفق تعليمات المستخدم.

## علم migration لقاعدة الاختبار الجديدة

خدمة `migrate` وحدها تضبط `RAG_RUN_MODE=api` و`RAVEN_LEGACY_PROJECTION_RETIRE=1`، مطابقاً لـ`infrastructure/production/compose.yml`. هذا تصريح ترحيل لقاعدة الخدمة الجديدة المملوكة فقط، لتجاوز حارس تقاعد الإسقاط التاريخي في revision20261002؛ ليس إذناً لتغيير قاعدة جامعة أو قاعدة قديمة مجهولة. لا يرث API أو العامل هذا العلم، ولا تتغير ملفات env المولدة. بعد توقف migration جزئياً يفحص root revision الحالية ثم يكمل `alembic upgrade head`؛ لا reset ولا stamp ولا إعادة كتابة تاريخ migrations. بعد تطبيق20261002 يصبح العلم بلا أثر إضافي.
