# تحقق FastAPI وgateway وModal ببيانات اصطناعية

هذه أدوات تحقق للمشروع المحلي `rag-fastapi-modal-20261016` فقط. لا تنشر Modal، ولا تشغّل Docker، ولا تتصل بالجامعة. root وحده ينفذ الأوامر الحية. لا بناء image جديدة ضمن هذا التسليم. تشغيل النموذج الحقيقي يختلف عن اختبارات HTTP doubles، وعن اختبار Frappe/LMS الجامعي غير المثبت هنا.

## التحضير الذي لا يستخدم GPU

من جذر worktree وبـ Python الخاص بالمشروع:

```sh
PYTHON_DOTENV_DISABLED=1 python -m tools.fastapi_modal_validation offline --directory /absolute/fresh/synthetic-model-corpus --run-id synthetic-modal-20261016
PYTHON_DOTENV_DISABLED=1 python -m tools.fastapi_modal_validation extract --fixture /run/validation/fixture/fixture.json --receipt /var/lib/validation/pdf-extraction.json
```

المجلد الأول يجب أن يكون جديدًا. fixture الأساسية التي جهزها root موجودة بالفعل في `.cache/m13/fastapi-modal-validation-20261016/synthetic-model-corpus` في المستودع الرئيسي؛ لا تعاد كتابتها. PDF مثبت SHA، ويحمل الأرقام الاصطناعية 12.5 و125. استخراج الصفحة يأتي من extractor الحقيقي. ملف التجهيز يعلن أنه لم يُفهرس ولم يطلب نموذجًا. `offline` يستورد المكتبة القياسية فقط؛ المراحل الأخرى تشغل runtime منفصلًا بعد فحص الإذن والمشروع وتعطيل dotenv.

## العقود والبيئة

تضبط البيئة عبر ملفات المشروع الخاصة التي يولدها مالك compose؛ لا تطبع القيم السرية ولا تستخدم `env` أو `docker inspect` الكامل. يجب أن تكون مجلدات الإيصالات خاصة وقابلة للكتابة بواسطة UID الخدمة، والـfixture والأدوات/tokenizer mounts للقراءة فقط. لا تُستخدم volumes أو services من `raven-isolated-*`.

| الخدمة | القيم غير السرية المطلوبة |
|---|---|
| جميع عمليات التحقق الحية | `VALIDATION_PROJECT=rag-fastapi-modal-20261016`، `PYTHON_DOTENV_DISABLED=1`، `RAVEN_CHAT_SITE=raven.localhost`، `MODEL_GATEWAY_URL=http://gateway:8080` |
| التوقيع | `RAVEN_SERVICE_AUTH_MODE=signed`، `RAVEN_SERVICE_AUTH_ENVIRONMENT=isolated`، `RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP=true`، `RAVEN_SERVICE_AUTH_KEYRING_FILE` مسار خاص مثبت، `RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL` إلى auth-replay المملوك |
| validation-runtime | `RAVEN_SERVICE_AUTH_AUTHORITY=api:8000`، `VALIDATION_API_URL=http://api:8000`، `VALIDATION_BRIDGE_URL=http://bridge-fixture:8080`، `VALIDATION_DATABASE=rag_fastapi_modal_20261016`، `DATABASE_URL` خاص إلى mariadb ونفس قاعدة البيانات، `RAVEN_LIBRARY_QDRANT_URL=http://qdrant:6333` |
| توقيع models/chat | keyring يحوي purpose `gateway`؛ `RAVEN_CHAT_GATEWAY_KEY_ID` يطابقه إن ضُبط. يحتاج `RavenChatServiceSettings` أيضًا `RAVEN_CHAT_SERVICE_TOKEN` و`RAVEN_CHAT_CURSOR_SECRET` و`RAVEN_CHAT_REDIS_URL` و`MODEL_GATEWAY_API_KEY` غير فارغ وفق validator الحالي، حتى عند استخدام التوقيع. هذه قيم مشروع اصطناعية يولدها provision ولا توضع في الإيصالات |
| bridge-fixture | `VALIDATION_FIXTURE_PATH=/run/validation/fixture/fixture.json`، `VALIDATION_CALLBACK_DB=/var/lib/validation/callbacks.sqlite`، `RAVEN_SERVICE_AUTH_AUTHORITY=raven.localhost`، receiver keyring به `native-read` و`result-write` المطابقان للمرسلين |
| live-job | `VALIDATION_EXCLUSIVE_GATEWAY=true`: لا requests أخرى إلى gateway أثناء القياس، ولا restart له. signer keyring به `jobs` و`chat-metadata` و`native-read`، جميعها site `raven.localhost` |
| library-worker | `RAVEN_LMS_SYNC_ENABLED=true`، `RAVEN_LMS_SYNC_PRINCIPAL=synthetic-lms-sync@service.invalid`، `RAVEN_BRIDGE_CALLBACK_URL=http://bridge-fixture:8080/api/method/raven_chat_bridge.events.deliver_job_result`، `RAVEN_BRIDGE_CALLBACK_HOST=raven.localhost`، `RAVEN_LIBRARY_CHUNKING_MODE=semantic` مع tokenizer pin المثبت وactual embedding provider |

مفاتيح JSON وفق `ServiceAuthSettings` هي قائمة عناصر، لكل عنصر `key_id,purpose,site,secret,status,not_after`؛ secret base64 يُولد عشوائيًا داخل provision ولا يطبع. لا تنشئ هذه الأداة مفاتيح. receiver api يحتاج jobs/chat-metadata المطابقين، gateway يحتاج gateway، والـworker/dispatcher يحتاج native-read/result-write/gateway حسب استخدامه. authority يُربط بالـHost الذي يستقبله الطرف؛ override إلى `raven.localhost` مسموح هنا فقط في isolated same-host. native LMS read owner-only بلا channel، بينما source/history/callback owner+channel.

يبقى `RAVEN_MODEL_COST_LEDGER_PATH` فارغًا و`RAVEN_EVALUATION_BUDGET_V2_ENABLED=false` وفق قرار المالك؛ الأداة لا تنشئ ledger. لا تغيّر timeouts لإخفاء cold failure: dense/hybrid/rerank يستخدمون client120s، chat إعداد الخدمة الحالي (افتراضي420s)، مع max_tokens64 فقط في probe.

تشغيل fixture داخل خدمة compose المملوكة:

```sh
python -m uvicorn tools.fastapi_modal_validation.bridge_fixture:create_app --factory --host 0.0.0.0 --port 8080
```

تُستخدم factory بملفات المشروع الخاصة فقط. SQLite يحفظ callback الاصطناعي وdedup، ويعيد reply_message_id المطلوب حرفيًا في delivery receipt. لا يطبق Frappe permissions ولا يتظاهر بكونه جامعة. route الجديدة `api.native_browser_context` تُعيد schema1 مع parent اصطناعي ثابت؛ استخدام المتصفح/OAuth الحقيقي منفصل.

## أوامر root داخل validation-runtime المملوك

بعد فحص compose الفعلي من مالكه، تُنفذ الأوامر التالية داخل الخدمة نفسها، لا على بيئة الجامعة. مسارات الإيصالات جديدة في كل محاولة، ويُمنع retry عند وجود STARTING أو نتيجة غير مؤكدة.

```sh
python -m tools.fastapi_modal_validation readiness --receipt /var/lib/validation/readiness-cold-1.json --owner-approved-live
python -m tools.fastapi_modal_validation live-models --fixture /run/validation/fixture/fixture.json --receipt /var/lib/validation/models-cold-1.json --owner-approved-live
```

readiness طلب واحد فقط. `/readyz` دون query لا يوقظ النماذج **فقط إذا كان إعداد gateway `readyz_probe_upstreams=false`**؛ يثبته مالك compose. `--wake-upstream` طلب صريح منفصل يوقظ النماذج وقد ينتهي timeout15s؛ ليس warmup مضمونًا. لا health polling لقياس scale-down. إن فشل اختبار cold120s، يحتفظ بالإيصال ويُسمى cold E2E غير مثبت؛ يمكن root إجراء warmup صريح ثم تجربة جديدة باسم جديد لاختبار model contract الدافئ. لا redeploy يدوي؛ prepare2 CLI هو مسار النشر المسموح إن لزم بالفعل.

model probe يستخدم actual dense/hybrid/rerank/chat clients. يتحقق من vectors1024 وfinite/L2، revision pins، sparse غير فارغ، dense/hybrid parity بتسامح1e-5 لنفس المدخلات/النموذج، وrerank يجعل نص الجرعة أعلى من نص المجال. unsigned401، wrong-model400، nonce replay401 تُختبر قبل العمل المدفوع. chat SSE/chunks/finish/tokens evidence نقل فقط؛ **root يراجع أن الإجابة تميز12.5mg عن125mg**. nonempty ليست semantic PASS. لا يدّعي harness أنه يمنع retries داخل provider أو gateway.

لتهيئة الفهرس الحقيقي مرة واحدة داخل library-worker، بعد قيام fixture والـgateway والـvendors والتحقق من الإعدادات:

```sh
python -m tools.lms_sync plan --json
python -m tools.lms_sync run --yes
python -m tools.lms_sync status --json
```

هذه أدوات التطبيق الأصلية: تسحب catalog ثم lesson ثم PDF الحقيقي من fixture، وتفهرس عبر actual pipeline والنماذج. قد تنشئ body وPDF كموارد منفصلة، فلا نفترض embedding واحدًا. لا manual SQL publication. actor الموافقة الداخلي الأصلي `lms-sync` مدعوم كـModerator في fixture. انتظر published active versions قبل job:

```sh
python -m tools.fastapi_modal_validation live-job --fixture /run/validation/fixture/fixture.json --receipt /var/lib/validation/job-1.json --owner-approved-live
```

live-job يفحص الموارد والإصدارات وindex jobs/attempts وQdrant counts الخاصة بالدرس فقط، بحدود9/17/33 وصفوف answerjobs3، ويرفض overflow أو وجود answerjob مسبق. يرسل طلبًا واحدًا موقّعًا، يستطلع status كل2s حتى300 مرة، ويتطلب delivered model outcome وcitation برقم صفحة، ثم يكرر payload نفسه مرة واحدة مع nonce جديد. يشترط ثبات job/reply/index/versions/points/attempts. فشل الشبكة أو المقارنة STOP دون إعادة إرسال تلقائية.

## عدادات Modal الحقيقية والـcold والـscale-down

الأداة تقرأ `GET http://gateway:8080/metrics` فقط؛ لا يوقظ Modal. تستخلص حصريًا `gateway_upstream_requests_total{service,status}` و`gateway_cold_start_retries_total{service}` للنماذج الأربعة المعروفة، و`process_start_time_seconds`. لا تحفظ tenant/key labels أو metric payload الكامل. labels الخاصة بـhealth/network تبقى منفصلة عن200/503، حتى لا تُسمى health call generation. هذه عدادات محاولات HTTP upstream الفعلية من gateway، وليست عدد infer ناجح أو فاتورة GPU.

models يحفظ before/after/delta. job يحفظ before initial request ثم first completed ثم after repeat؛ يتطلب restart-free counters وعدم زيادة أي upstream/cold counter بعد التكرار. attribution خاص بهذه التجربة فقط تحت exclusive gateway؛ لا workloads خارج التجربة متزامنة. الـdispatcher الأصلي ينشئ summary بعد delivery؛ الأداة تنتظر delivered للـfollowups الفعلية عبر query محدد للـsite/owner/channel وkind title/summary بحد5 (يرفض5)، قبل أخذ repeat baseline. تسجل حالات ومحاولات هذه الأعمال وتوقف إن فشلت أو بقيت pending. initial job delta يشمل summary calls الفعلية إن حدثت؛ لا يدعي أن كل chat call جواب الطالب. fixture له عنوان محدد لتجنب title intent افتراضي، ويعيد assistant source الذي خزنه callback لدعم summary الأصلي. لا restart/reset للعدادات أثناء القياس. حالة عدم زيادة العداد لا تعوض عدم وجود index published أو callback.

root يسجل عبر Modal CLI read الحالة قبل cold call وبعده ثم بعد idle، دون health polling. سجل timestamps وcontainer/task counts الفعلية؛ scale-to-zero لا يُثبت من config أو mocks. لا تقرأ token/config secrets في التقرير.

## الاختبارات والحدود

```sh
PYTHON_DOTENV_DISABLED=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -p anyio.pytest_plugin -o addopts='' --import-mode=importlib test/tools/fastapi_modal_validation -q
```

conftest يمنع socket connect وDNS. actual provider serialization وModelInvocation وchat settings وSDK signing وFrappeLmsReader→ASGI مثبتة باختبارات محلية؛ HTTP/Redis/SQL/Qdrant/Modal doubles معلنة داخل الاختبارات ولا تُسمى إثباتًا حيًا. artifacts لا تحفظ tokens أو keyrings أو headers. raw output الوحيد هو نصوص اصطناعية/metadata محددة. STARTING يبقى منفصلًا عن `.result.json` النهائية ولا يُحذف تلقائيًا.
