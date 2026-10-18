# تصميم standalone bridge كـmodular monolith

`raven_chat_bridge` تطبيق Frappe واحد، وartifact وتثبيت ومجال ثقة واحد داخل bench.
الوحدات مقسمة حسب المسؤولية مع contract dependencies يُختبر ساكنًا، دون نقل
public dotted paths أو إدخال microservices داخل التطبيق. Raven وLMS تطبيقان
خارجيان يتعامل معهما bridge عبر native Frappe ORM؛ خدمة المساعد وbrowser-auth
issuer والمحاكي وحدات نشر خارجية، وليست أجزاء من monolith.

## شجرة الملفات الفعلية

```text
frappe_raven_chat_bridge/
├── pyproject.toml / setup.py       # nested app package؛ root pyproject للنشر من monorepo
├── module_boundaries.json         # مالك كل module وallowed imports الفعلية
├── endpoint_contracts.json / ENDPOINTS.ar.md # inventory43callables ومدخلاتها/مخرجاتها
├── IMPLEMENTATION_PLAN.ar.md       # نطاق مغلق وحالة acceptance
├── ARCHITECTURE.md / PRESS_INSTALL.md
├── deploy/ai_chat_worker.conf      # تعريف queue worker، ليس أسرارًا
└── raven_chat_bridge/
    ├── hooks.py                   # تركيب Frappe hooks والـscheduler/override
    ├── provisioning.py            # eligibility وbot/parent DM وحقول التطبيق
    ├── pilot_scope.py             # exact scope وlive evidence وrequest snapshot
    ├── events.py                  # handoff/use cases/callbacks/browser operations
    ├── native_reader.py           # signed identity/history/image reads
    ├── overrides.py / ui_actions.py# native Raven integration
    ├── lms_entry.py               # LMS button وcourse preselection
    ├── lms_read.py                # signed catalog/lesson/file
    ├── lms_sync_notify.py          # after-commit content notices
    ├── library_selection.py       # channel selection وimmutable source snapshot
    ├── library_actions.py         # session-authorized private library operations
    ├── stream_adapter.py          # Frappe native bindings وrelay configuration
    ├── stream_relay.py            # relay protocol/state وdedicated process
    ├── managed_visibility.py       # own managed bot/channel visibility وnative guards
    ├── raven_message_guard.py      # narrow native batch privacy override
    ├── browser_auth.py            # opt-in dormant native Raven asset inclusion
    ├── public/js/browser_auth.js  # memory-token browser adapter
    ├── service_auth.py / transport_tls.py # signed S2S وTLS trust
    ├── timing.py                  # bounded timing metadata
    ├── wsgi_s2s_guard.py           # signed-request HTTP boundary
    ├── identity_retirement.py      # committed deletion confirmation
    ├── lms_fixture.py / library_fixture.py # controlled local fixtures
    └── modules.txt / patches.txt / raven_chat_bridge/__init__.py
```

## المسؤوليات والعقود

| الوحدة | المدخل | الناتج والملكية |
|---|---|---|
| identity/provisioning | Frappe session user وlive roles/Student | bot وparent DM لمالك مؤهل؛ لا browser user claim |
| foundation/security | configured exact scope وتوقيع وTLS | رفض مغلق أو evidence immutable داخل invocation؛ لا issuer |
| chat | native message/channel/revision أو callback موقع | after-commit queue وdurable acceptance ثم native reply idempotent |
| LMS | dedicated signed service principal أو session course entry | catalog/lesson/file مقيدة بالخادم وcourse selection metadata |
| library | session channel وopaque IDs | selection snapshot وprivate resource operations المسموحة |
| stream | native binding وowner/channel proof | trusted realtime events دون تغيير native history ownership |
| browser | same-origin auth endpoints وopaque job ID | memory access وcontext/submit/pending/status/library؛ browser لا يرسل owner/site أو نص السؤال كهوية مصدر |
| integration | Frappe lifecycle وHTTP requests | تركيب الوحدات دون تغيير public entry paths |

`module_boundaries.json` يحدد dependencies على مستوى الملفات؛ اختبار AST يرفض
module بلا مالك أو business dependency جديدة أو import إلى `scr/FastAPI/Modal`.
foundation لا تعتمد على business slices. الاعتمادات الحالية بين `events` و
`library_selection` وبين stream modules موثقة في العقد؛ بعض الاستيرادات داخل
functions لتجنب import cycle. لم تُنقل مسؤولياتها أو تُلغَ بجولة refactor واسعة.
هذا contract يضبط توسع الاقتران الحالي، ولا يدعي أن المشروع أصبح clean architecture
بواجهات منفصلة بالكامل.

تظل المسارات العامة مثل `raven_chat_bridge.events.call_chat_service` و
`native_reader.library_identity` و`lms_read.lms_catalog` وكل hook/class override
كما هي؛ queue محفوظة قبل upgrade تستمر في العثور على callable. الحماية داخل
orchestration/use cases وكذلك entry boundaries، كي لا يتجاوزها worker قديم.

## مسارا التشغيل

المسار المتزامن: session الطالب → eligibility وpilot gate → ensure bot/DM أو
LMS entry. الوصول إلى المقرر يُحسم من enrollment الحقيقي؛ signature service
principal لا تمنحه catalog عامًا في pilot. `discovery` تكشف فقط enrolled live IDs؛
ثم `bootstrap` تعيد receipt بلا egress؛ ثم `bound` تقبل parent/threads المثبتة فقط.

المسار غير المتزامن: native Raven message → ownership/revision/scope → immutable
selection وhandoff marker → queue بعد commit → worker يعيد authorization → signed
legacy S2S acceptance → Backend ينفذ المعالجة → signed result callback → native reply.
في browser dispatch: owner-targeted IDs-only event وpending recovery → Bearer submit بالمعرّفات فقط → current context وsigned trusted submit envelope (saved selection/image IDs) → shared durable acceptance → signed CAS acknowledgment. _enqueue وqueued worker وreconcile محجوبة مركزيًا عن إرسال S2S job في browser mode؛ لا fallback خفي.
reconcile يفحص managed pending markers فقط في legacy. Bearer يفوض Browser API، بينما signed S2S يبقى لقنوات native read/result acknowledgment/callback؛ token browser لا يفوض هذه القنوات
ولا يُستخدم لكتابة reply أو لإسناد هوية طالب من browser.

## browser token handoff

الـbackend الخارجي يملك OAuth code/state/PKCE exchange وrefresh family وHttpOnly
`__Host-` cookie (Secure، Path=/، دون Domain) وCSRF وإصدار opaque access token عشوائي محفوظ hash لدى الخدمة. bridge لا يخزن refresh token ولا يقرأ cookie ولا
يفك JWT. `browser_auth.js` يحتفظ بالـaccess في closure فقط؛ لا storage أو URL أو
log/event يحمل token. refresh/session single-flight وlogout generation fence يمنعان
عودة token من response قديم بعد sign-out. `expires_in` integer بين 1 و120 ثانية؛
وقت refresh يراعي family lifetime المتبقي، و401 يعيد الطلب مرة واحدة فقط.

| الطلب إلى same-origin prefix | body/headers | الناتج raw JSON |
|---|---|---|
| GET `/auth/session` | credentials same-origin | authenticated وcsrf_token |
| POST `/auth/session` أو `/auth/refresh` | `{}` و`X-CSRF-Token`؛ Origin يرسله browser | access_token وBearer وexpires_in؛ cookie rotation خارج bridge |
| POST `/auth/logout` | نفس CSRF/cookie policy | logged_out؛ backend revoke |
| GET `/v1/context` | Bearer وcredentials omit | schema_version:1/parent_channel/thread_channels؛ لا owner أوcourse أوtest_only |
| POST `/v1/jobs/status` | Bearer وcredentials omit و`{job_id}` فقط | job_id/status/updated_at/terminal |
| GET `/auth/start` | top-level navigation صريحة | provider redirect ثم callback إلى Raven path ثابت بلا tokens |

config opt-in: `raven_chat_bridge_browser_auth_enabled=true` فقط، و
`raven_chat_bridge_browser_api_prefix` افتراضيًا `/assistant-api`؛ prefix محلي من segment واحدة تطابق `/[a-z0-9][a-z0-9-]{0,47}`
تمامًا مثل backend، دون nested paths أو URL أو query أو traversal. reverse proxy يجب أن يوجه هذا
prefix لخدمة auth الخارجية المناسبة، مع cookie/TLS/Origin policy الخاصة بها.
الـpublic proxy يحذف كل cookies من `/v1` ولا يمرر في `/auth` إلا assistant
cookies المصرحتين؛ Bearer requests تستخدم `credentials: omit` صراحة. يجب أن
يطابق prefix إعداد الخدمة الخارجية تمامًا؛ إعداد simulator المعتمد `/assistant-api`.
لا يوصل proxy signed S2S namespaces عبر browser prefix.

تثبت `after_request` رسميًا في Frappe 16.34.0 عبر `run_after_request_hooks` قبل
`process_response`، بينما Raven pinned يضع `no_cache=1` ويبني boot بنفسه:
[مصدر Frappe](https://github.com/frappe/frappe/blob/v16.34.0/frappe/app.py)،
[مصدر Raven](https://github.com/The-Commit-Company/raven/blob/fac2b927982cd2fb84c032715ebd6e4aafc9ea3f/raven/www/raven.py).
لهذا لا يُفترض أن Desk `app_include_js` يصل Raven SPA. hook الجديد يفحص response
ويستخدم HTML parser لتحديد closing head الفعلي، ويضيف external self asset فقط؛
يتجاوز compressed/streamed/public cache وCSP غير المتوافق ويحافظ CSP دون تخفيفه.

المستهلك الفعلي لبدء الدخول هو زر LMS الموجود والمملوك للـbridge: بعد نجاح
`open_assistant` وeligibility/pilot gate، يضيف response حقل `assistant_auth_path`
فقط عند opt-in، بقيمة prefix الثابتة مع `/auth/start`. الزر ينتقل لهذا المسار؛
لا يرسل return URL ولا owner أو token. عند opt-out يبقى `raven_path` والسلوك
القديم دون حقل إضافي. bootstrap لا يعيد auth path ولا يبدأ OAuth. prefix غير
صالح يرفض قبل provisioning. callback الخارجي يثبت مسبقًا Raven parent DM path
الصحيح؛ لا يأخذ return URL من browser.

على Raven يُحمّل asset خاملًا للطالب الذي لديه bot وparent DM موجودان ومثبتان
بالقراءة فقط؛ HTML load لا ينشئ bot/DM ولا يرسل auth request. server يضع parent
ID canonical وinitial thread مثبتًا إذا كان المسار له. JS يفعّل exchange فقط على
`/raven/dm-channel/<own-parent>` أو child thread مصرح صراحة من server proof أو
context الموثّق. alternative `/raven/threads/<id>` يبقى غير فعّال في هذه النسخة.
لا تُستخدم أسماء العرض أو browser query claims لإثبات الهوية.

يراقب adapter `pathname` فقط عبر `popstate` وclick وMutationObserver بنمط rAF
محدود؛ لا يقرأ DOM text ولا يعترض history ولا يعمل network polling. يستخدم replaceState محلياً فقط لتنظيف fragment العودة الثابت. انتقال
peer/doctor→own assistant عبر click Raven الحالي يفعّل initialize. الخروج يرفع
epoch ويمحو access من memory ويمنع requests/events المتأخرة؛ refresh cookie
تبقى مملوكة للخدمة لكنها لا تُستعمل خارج own route. peer/doctor load أو العمل
فيهما لا يبدأ assistant auth. داخل own route، نتيجة session الصريحة
`authenticated:false, csrf_token:null` تفعّل consumer موجوداً داخل bootstrap
ليبدأ OAuth مرة واحدة؛ أخطاء503/CSRF/invalidJSON لا تبدأ login. SDK العام يبقى
بلا redirect تلقائي. يمنع fragment callback ثابت غير سري تكرار redirect عند
حجب cookies، ثم يُزال محلياً. thread intent اختيارية، لا تفويض: يشفرها backend
مع state، ولا يعيد المستخدم إليها إلا إذا كانت ضمن signed current context؛
وإلا يرجع إلى parent الخاص. زر LMS الموجود يبدأ المسار نفسه، و`start()` الصريح
يبقى متاحاً. لا UI بديلة أو claim أن React استهلك جميع context/status methods.

الأصل external asset مع `?v=<SHA256>` محسوب من JS bytes المعبّأة؛ اختبار HTML
يطابق digest الملف الفعلي، فلا تعتمد cache invalidation على app version ثابتة.
هذه tests Node مع browser bootstrap فعلي داخل VM وresponse/ORM fixtures؛ actual
Chrome/provider callback وnative Raven ACL في الجامعة يحتاجان قبولًا منفصلًا.

## اسم المساعد وعزل البيانات

المعرّف `Raven Bot.name/bot_name` وmapping `student_user` وDM IDs تبقى ثابتة.
بعد ضغط المساعد ونجاح eligibility/ownership فقط، يُحدَّث display في Raven User
المملوك للبوت إلى `<User.full_name> Assistant`، مع حد طول140. تشابه اسمي طالبين
لا يدمج bot IDs أو channels. لا rename للـbot، ولا transfer لمالك، ولا bulk
migration أو تعديل عرض عند مجرد تحميل Raven. البوتات الموجودة تُحدّث عند
الـexplicit ensure التالي؛ تغيير Raven Bot يدويًا قد يعيد عرض الاسم الثابت، ثم
يعيد ensure التصحيح. migration تشغيلية عامة تحتاج مراجعة G2 منفصلة. بعد commit فقط يُبطَل Frappe
document cache وnative Raven get_users list cache، حتى لا يعيد cache الاسم
القديم؛ الاختبار يثبت ترتيب الاستدعاء دون ادعاء قياس UI حية.

هذا الفصل يتبع pinned Raven: bot autoname يعتمد bot_name بينما on_update ينسخه
إلى Raven User display:
[DocType](https://github.com/The-Commit-Company/raven/blob/fac2b927982cd2fb84c032715ebd6e4aafc9ea3f/raven/raven_bot/doctype/raven_bot/raven_bot.json)،
[controller](https://github.com/The-Commit-Company/raven/blob/fac2b927982cd2fb84c032715ebd6e4aafc9ea3f/raven/raven_bot/doctype/raven_bot/raven_bot.py).

وجد source audit أن native composer retry يسترجع batch بـclient_id قبل ownership.
لذلك `raven_message_guard` هو override ضيق لطريقة send الموجودة، يحمي كل
managed batch بقراءة metadata لكل الصفوف قبل content، مع owner/session وactual
channel وmembership وcanonical own bot/root/parent. requested channel وحده لا
يكفي. metadata unknown/error/malformed تفشل مغلقًا؛ unmanaged لا تُستثنى إلا بعد
تصنيف إيجابي. guard يبقى فعالًا حتى عندما dispatch enabled=false. يحافظ native
behavior للمحادثات غير المُدارة. post-delegate checks تمنع serialization عند
race؛ قد يحمّل native content داخليًا في race window قبل هذا الرفض، ولا نَدّعي
zero internal reads لكل race. الرفض الثابت لforeign batch يسبق content reads.

اختبارات المالكين A/B تعمل مع shared nonpilot policy، لا تُعتبر single-student
pilot proof عزلًا لجميع الطلاب. تشمل forged IDs وpeer/doctor/history/files/status
وnative batch retry الحقيقي من pinned source مع fake ORM. هذه source proof؛
native Raven ACL وprivate File HTTP endpoints الأخرى تبقى خارج ادعاء هذا guard،
ويلزم runtime privacy validation للمستوى الكامل.

في G2 يجب أن يساوي effective Frappe override resolution للطريقة
`raven.api.raven_message.send_message_with_attachments` هذا guard بالضبط وسط
التطبيقات14. أي override collision أو اختلاف pinned native signature = STOP؛
لا تستبدل تطبيقًا آخر بصمت ولا تعتبر source hook وحده إثبات تركيب حي صحيح.

## تمديد feature ونشرها

ابدأ بعقد input/output ومالك الهوية، ثم اختر الوحدة وأضف dependencies المبررة
إلى contract واختبار negative authorization. أبقِ public dotted paths متوافقة؛
لا تثق في user/channel/course claim من browser. mutation يلي ownership/live gate،
والـqueue يعيد التحقق، والتوقيع يلي exact scope. أضف assets إلى wheel packaging
واختبر raw shipped bytes، ثم وثّق ما اختُبر فعليًا في simulator مقابل الخدمة الحقيقية.

pilot يعطّل notifications وprivate-library actions وidentity-retirement egress
وstream relay كما وثّق PRESS_INSTALL. المحاكي الخارجي يغطي عقودًا مختارة فقط؛ لا
يدعي هذا التصميم أن كل endpoint قديم له implementation في المحاكي. tests المحلية
Python fixtures وNode JS حقيقي؛ لا تعادل live Frappe أو جامعة أو GPU validation.
يلزم SOURCE review جديد، artifact hashes، revision معتمد وimage rebuild ثم
live/G2/capacity/rollback approvals المقررة قبل rollout. المصدر نفسه قابل للنشر
كتطبيق واحد؛ الخدمة الخارجية لها image وsecrets وlifecycle منفصلة.


## تحديث النطاق المصرح: المساعد الخاص فقط

`managed_visibility.py` integration boundary يملك أربعة RPC compatibility wrappers، وRaven User/Bot/Channel permission/query hooks وRaven Channel validation. fresh metadata تربط stable bot ID بـstudent_user؛ display name ليس authorization. permission hot path يستعلم exact name/raven_user metadata باستعلامين bounded، دون global cache أو content. ordinary peer/doctor/unmanaged bot behavior يمر native. generic document guard يعيد True للـown/unmanaged كي تستمر role checks الأصلية، ويرفع PermissionError للـforeign managed.

**G2 STOP إلزامي قبل site activation/cutover:** أثبت effective override binding لكل المسارات الخمسة، وeffective has_permission hook order الذي يشغّل guard قبل أي hook يرجع False. Frappe pinned يشغّل reversed hooks ويتوقف عند False ثم قد يسمح share fallback؛ لذلك enabled=false ليس containment لفجوة legacy ACL. اختبار pinned wrong-order يثبت الخطر وSTOP ولا يعد نجاح privacy. لا framework patch ولا before_request عام.

الاختبارات المحلية تستعمل دوال native مقتطفة مثبتة hashes لمسار existing DM ولـpermissions/share؛ ليست Frappe runtime. يلزم G2 native REST/list/read/create validation وexisting shared foreign documents بالترتيب الفعلي. لا حذف للقنوات القديمة ولا mutation خارج explicit assistant click. Browser adapter bytes لم تتغير بعد Chrome fixture proof.


## فرق لاحق معزول: File update notice

بعد Freeze3 أضيف `File.on_update` إلى hook إشعار LMS الموجود، لتغطية تحديث سجل الملف نفسه بعد commit؛ insert duplicate يُتجاهل وrollback لا يرسل. الحدث يحمل IDs/timestamp فقط، وprivate lesson PDF يخضع عند القراءة لقواعد student-visible attachment نفسها؛ private flag ليس إذنًا عامًا. ملفات محادثات الزميل/الدكتور وRaven غير المرتبطة بـCourse Lesson لا تُشعر. هذا وصف مرحلة تجهيز File.on_update التي نُشرت في إصدار `4c2f66c`؛ لا يغيّر Freeze3 التاريخي، ولا يثبت أن تغيير المصدر فُعّل على الخادم.

في إصدار `4c2f66c` بقيت notification معطلة في pilot. أما هذا الامتداد فيبقيها off افتراضيًا مع opt-in محدد بالـmanifest، دون إضافة sync/GPU. full sync الخارجي له debounce/retries وperiodic reconciliation، لكنه ليس جزءًا من monolith ولا دليل تشغيل الجامعة. تعديل bytes خارج Frappe دون حدث لا يُعد trigger مضمونًا؛ الملفات خارج hashing budget قد تحمل digest=None فيعتمد كشف التغيير على metadata/modified.


## تحديث محدد: إشعار trigger تجريبي

أضيفت capability metadata-only محددة بـmanifest من المشغل، وافتراضيها off. يلتقط البريدج parent tuple قبلالحذف، وينتظرcommit ثم يعيد scope/principal/hash checks قبلالإرسال؛ المحاكي يعيدreceipt وdedup فقط، دون استيعاب PDF أوفهرسة أوجواب تعليمي. لا تتغير صلاحيات قراءةالطالب أوالمحادثة، ولا تُقبل إشعارات عامة. راجع [CONTENT_TRIGGER.ar.md](CONTENT_TRIGGER.ar.md) و[notice-contract.json](notice-contract.json) والمثال الصناعي [notice-manifest.example.json](notice-manifest.example.json).

هذا لا يثبت التقاط كل محتوى جديد تلقائيًا: unknown autogenerated IDs وعمليات LMS التي تتجاوز doc_events وdetach/direct-disk writes لها gaps موثقة. الاختبار الحي يتطلب نافذة G2 منفصلة لمحتوى معتمد؛ read-only PDF لا يأذن بالتعديل. اختبارات الحزمة standalone لا تحتاج monorepo أوsimulator checkout، وتُفصل عن اختبارات HTTP/Redis والصورة وFrappe الفعلية. إعداداتmetadata/vendor/license والتحويلات السابقة محفوظة؛ لا تغير هذا تحديث التطبيق بدلاًمنها.


## حدود الإصدار المرشح الحالي

عقود browser المباشرة والـlibrary consumer موثقة في BROWSER_DIRECT_HANDOFF.ar.md وBROWSER_LIBRARY_CONTRACT.ar.md؛ context/status ليسا وحدهما consumer كاملًا. لا تُنسب اختبارات source أو synthetic raven.localhost إلى native UI أو الجامعة. قبول feedback المتأخر في Backend يثبت route/outbox/SDK مستقلًا؛ metadata root القديمة snapshot، والحالة الحالية أعلى immutable event revision. private upload وnative browser/production acceptance ما زالت معلقة، ولا تمنح هذه الوثيقة deploy GO.
