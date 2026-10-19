# ربط Raven 3.0.0 بالمساعد الجامعي — مسار A₀

هذه وثيقة commissioning لـWP9، وليست إثبات نشر حي. القرار A₀: **Raven واجهة DM فقط؛ Bridge وحدها ترسل الوظائف وتسلّم بطاقات الإجابة**. لا تنفذ الأدوات inference أو نشرًا أو أوامر bench، ولا تضيف Raven AI Function. تشغيلها الحي بعد WP2 وWP8؛ الاختبارات المرفقة اصطناعية بالكامل.

المراجع المعتمدة: FINAL-ARCHITECTURE، ملحق round5 الخاص بـModal الذي يصحح حظر المحتوى المحمي، وخطة repo-round4 §3/§7. الواقع المكتشف: Raven 3.0.0، openai-agents 0.24.0، openai 3.34.0، enqueue الأصلي لـ`handle_ai_thread_message` **بلا queue argument، أي default**. وجود SDK لا يثبت استعمال محرك الجامعة. لا GPU محلية؛ generation الافتراضية على Modal الجامعة للفئات المعتمدة، وBGE/rerank محليان على مضيف RAG الثالث.

## بوابات قبل التهيئة

- Press تثبّت **Frappe app فقط** من artifact WP7؛ لا backend أو بيئة inference داخل bench. WP8 تثبت site install/migrate والإصدار الفعلي، لا نجاح build وحده.
- افحص تقرير التحصين: تقرير 18 أكتوبر يثبت إغلاق Redis الخارجي واستعادة نحو16GiB، لكن القرص بقي84%، و8GiB buffer pool إعداد للبدء التالي ولم تصبح فعلية، وتدقيق النسخ الخارجية فشل بسبب S3 credentials. هذه نتائج سابقة، لا شهادة جاهزية للإطلاق؛ WP8 يغلق الشروط بأدلة جديدة دون إعادة تشغيل عمياء.
- `ai_chat` موجودة، لكن typo `no_of_wokers` وعدد العمال والاستمرار بعد redeploy تحتاج إثبات WP8. الهدف worker واحد لـ`ai_chat` وواحد لـ`assistant_files`، بلا عمل مساعد على default/short/long. gunicorn المكتشف=1؛ رفعه عبر Press وبقياس، لا تحرير supervisor المولّدة يدويًا.
- يبقى قبول AI/generation/library push مطفأ حتى اكتمال المعايير. لا تحذف guards أو Vault أو tombstones عند rollback. لا توصل RAG إلى Frappe أو MariaDB الجامعة؛ الاتصالات S2S يبدأها Frappe فقط. REST commissioning من محطة تشغيل مخولة ليست قناة backend runtime.
- يلزم حساب تشغيل مخصص على الموقع بصلاحيات قراءة DocTypes/Settings/Bot/Function وكتابة Settings/Bot، وقراءة بيانات المستخدمين والأعضاء. رسائل DM وبطاقاتها تُقرأ باعتماد صاحب المحادثة؛ System Manager ليس عضوًا في محادثات الطلاب ولا نمنحه تجاوزًا لها. لا يستعمله backend. حسابا الطالبين لهما credentials منفصلة وأقل صلاحية؛ لا تعطهما صلاحيات account التشغيل.

## الإعداد الدقيق لـA₀

| DocType / الحقل | القيمة المطلوبة | الدلالة |
|---|---|---|
| Raven Settings.enable_ai_integration | `0` | مسار AI الأصلي مغلق |
| Raven Settings.enable_openai_services | `0` | خدمات OpenAI مغلقة |
| Raven Settings.enable_local_llm | `0` | native Local LLM مغلقة أيضًا |
| OpenAI Password في Raven Settings | فارغ | الأدوات تكتشف `api_key` أو `openai_api_key` من DocType الفعلية وتفرغهما إن وجدا؛ لا تخمّن اسمًا عند الغياب |
| Raven Settings.openai_compatible_api_key | فارغ | لا credential provider في A₀ |
| Raven Settings.local_llm_api_url | فارغ | لا مسار بديل إلى gateway |
| Raven Settings.local_llm_provider | غير مستخدم؛ يمكن إبقاء metadata القديمة | `OpenAI Compatible` تخص تجربة B′ فقط |
| Raven Bot.bot_name | `University Study Assistant` افتراضيًا | بوت خدمة واحدة للجامعة، لا بوت لكل طالب |
| Raven Bot.is_ai_bot | `0` | ليست native AI agent؛ لا يُستخدم هذا flag لتقرير أهلية Bridge |
| Raven Bot.model_provider / model | `Local LLM` / `medmo-8b-fp8` | metadata خاملة؛ ليست دليلاً على provider الذي أجاب |
| Raven Bot.bot_functions | `[]` | لا ربط أدوات في A₀ |
| Raven Bot.enable_file_search / enable_code_interpreter | `0` / `0` | الأداتان native OpenAI فقط |
| Raven Bot.allow_bot_to_write_documents / use_google_document_parser | `0` / `0` | لا document writes أو parser خارجي |

حقول Settings/Bot/Function أعلاه روجعت مقابل inventory Raven 3.0.0 المعطى وخطة §3؛ التحقق الحي من metadata شرط إضافي، لا تدعي fixtures أنها مصدر Raven الأصلي. الأداة ترفض missing fields بدل إرسال إعدادات غير معروفة. تتطلب metadata الحقول الأمنية المذكورة. إن اختلفت النسخة، راجع DocType/controllers مع WP2 ثم عدّل العقد والاختبارات.

`is_ai_bot` مؤشر لتعامل Raven الأصلي مع AI، وليس هوية مالك المحادثة أو authorization. البوت العادية يجب أن تبقى مرئية وقابلة للمراسلة في DM مع flags السابقة مطفأة؛ WP2 يثبت ذلك على النسخة المثبتة ويمنع native dispatch لهذا bot في كل entry/retry/thread path. **لا تعالج اختفاء البوت بتفعيل is_ai_bot أو enable_ai_integration من لوحة Raven.** إذا احتاجت الواجهة flag ما، يراجع المالك القرار بعد guard ضيقة واختبار عدم enqueue وعدم fallback؛ أدوات A₀ الحالية ترفض هذا الانحراف.

Settings عامة على الموقع؛ تغييرها يعطل native AI للبوتات الأخرى كذلك. قائمة inventory للبوتات الأخرى تبقى للمراجعة التشغيلية؛ الأداة لا تعدل سجلاتها. legacy bots المرتبطة بـ`student_user` أو تكرار اسم service bot تمنع apply قبل أي كتابة؛ ترحيل روابطها ورسائلها مسؤولية WP2، لا حذفها أو دمجها تلقائيًا. Raven AI Function الموجودة وغير المرتبطة يمكن أن تبقى خاملة؛ الأداة لا تنشئها ولا تحذفها.

## دخول الطالب وDM والمسار المسؤول عن الإجابة

1. زر المساعد asset ثابتة في LMS، ينادي entry جلسية مع CSRF. لا provisioning في after_request أو تحميل صفحة Raven. session تحدد `User`؛ رفض Guest والمعطل وSystem User والحسابات ذات أدوار staff. يلزم `Website User` ودور طالب من `raven_chat_bridge_student_roles` الفعلية وStudent record إذا كانت سياسة الموقع تتطلبه. role Raven User وحدها لا تكفي.
2. قد يحمل دور Raven User في Raven3 `desk_access=1` فيرفع Frappe المستخدم إلى System User عند الحفظ؛ WP2 يحافظ على نوع Website User بعد grant وعلى كل save لاحق، دون تحويل أدوار staff أو منح Desk. اختبر إزالة دور الطالب وتعطيل الحساب بعد فتح DM.
3. تنشئ entry Raven User للطالب عند الحاجة، وبصورة idempotent DM pair بين Raven User الطالب و`Raven Bot.raven_user` الوحيدة. `Raven Channel.is_direct_message=1` و`is_thread=0`، و`dm_user_1/dm_user_2` والأعضاء الفعليون هما الطرفان فقط. لا public channel أو invites/DocShare توسعها. كل طالب له channel مستقلة؛ لا state/history/memory للطالب على bot المشتركة.
4. source message commit يكتب outbox صغيرة≤2KiB بهويات/revision/digest فقط. لا HTTP أو Redis/RQ enqueue داخل document hook. pump في `ai_chat` تدفع envelope موثوقة إلى control API الخاصة بـWP1/3؛ file parts في `assistant_files`، لا GPU wait في Frappe web/worker.
5. WP2 ينفذ checkpoints بعد claim وقبل text/rerank ثم generation ثم delivery وكل view. permits أحادية الاستخدام ومربوطة بـjob/revision/stage/dependency digest، وبداية العملية خلال≤1s؛ انتهاء نافذة admission يعيد gate. المالك مشتق من native binding، لا bot id أو owner من browser/model. Qdrant مرجع IDs مشتقة فقط؛ native LMS هي authority.
6. gateway تستدعي deployment الجامعة على Modal: MedMo8B FP8/L4، min1/max4/buffer0 وtarget/max concurrency=1 مبدئيًا. account/region/routing/policy/image/weights/tokenizer digests يثبتها WP5. الفئات غير المعتمدة ترفض سحابيًا؛ لا fallback عام. LangSmith وAgents SDK tracing وfacade/stream/shared answer cache مغلقة.
7. Frappe تسحب النتيجة، تعيد gate، ثم تكتب ciphertext في Answer Vault وبطاقة Raven وdelivery receipt بمعاملة واحدة وحتمية. لا plaintext في Raven message/history/search/export/attachment. مشتقات AI لها retention30 يومًا؛ النص الأصلي للطالب تحت سياسة Raven، لا حذف جماعي للرسائل.
8. viewer داخل تجربة Raven تقرأ Vault عبر session والمالك والإذن الحالي وexpiry في كل طلب. لا browser→RAG أو token URL طويلة العمر. revoke يمنع view التالية ولو ظلت بطاقة قديمة. kill-switchs للقبول/generation/delivery والـview منفصلة، ولا تعطل LMS.

**realtime للمساعد:** IDs opaque وstatus فقط، مثلاً `{"job_id":"<UUID>","answer_id":"<UUID>","status":"ready"}`. لا question/chunk/answer/lesson title أو serialized Raven Message. راجع events الأصلية وإشعارات DM/push/email؛ حذف stream خاصة لا يثبت منع native publish. صيغة البطاقة أدناه منفذة في Vault والـviewer؛ إثبات real Raven/realtime يبقى ضمن commissioning الحي.

## أدوات commissioning وطريقة تشغيلها

من جذر المستودع، Python≥3.12 ومكتبة Python القياسية فقط؛ لا pip أو SDK أو اتصالات inference. جميع أسماء النطاقات في الأمثلة placeholders. لا تمرر token كـargument، ولا تستعمل `set -x` أو `curl -v`. صيغة قيمة token هي `api_key:api_secret` دون كلمة `token`؛ REST يضيف `Authorization: token …` بنفسه.

```sh
umask 077
export RAVEN_SITE_URL='https://<university-site>'
export RAVEN_SITE_TOKEN_FILE='/private/operator/site.token'
# بديل ملف token: RAVEN_SITE_TOKEN من secret manager، دون طباعته.
python -m tools.raven_linkage.snapshot > /private/operator/raven-before.redacted.json
python -m tools.raven_linkage.plan --dry-run
python -m tools.raven_linkage.apply --yes
```

ملف token عادي مملوك للمستخدم الحالي بلا صلاحيات group/world، وsymlinks مرفوضة؛ environment بديل عند تعذر file mount. HTTPS مع التحقق الافتراضي للشهادة، بلا تعطيل TLS، ولا redirects أو ambient HTTP proxies. مهلة الطلب20s وحد response4MiB؛ pagination حتى10k صف ثم fail closed. لا تظهر remote errors أو bodies أو credentials في stdout/stderr. `snapshot` إسقاط allowlist: aliases hashed للمعرّفات، flags، credential presence فقط، وعدد functions؛ لا أسماء طلاب أو URLs أو instructions أو tool params. هذه pseudonyms وليست anonymisation؛ الأثر يبقى ملف تشغيل مقيدًا، وليس backup لاسترجاع الأسرار.

`plan` تقرأ الحالة وmetadata وتعرض target/operation/field names فقط، دون قيم قديمة حساسة. `--dry-run` صريحة اختيارية لأن plan لا تكتب أصلًا. `apply --yes` تعرض diff منقحة قبل الكتابة، ثم تعيد القراءة وتطبّق الحالة المطلوبة: Settings أولًا لتعطيل native dispatch، ثم bot واحدة، ثم readback. إعادة التشغيل بعد نجاحها صفر mutations. إن فشل الطلب أو readback تبقى الإعدادات الآمنة المطبقة؛ أصلح السبب وأعد التشغيل، فلا transaction موزعة ولا rollback يعيد OpenAI. لا تغيّر Site Config أو ACL أو hooks أو roles ولا تنشئ DMs أو اختبارات قبول؛ ذلك WP2/8/10.

خروج CLI: `0` نجح العمل المحدد، `1` فشلت assertions أو توجد blockers في plan، `2` خطأ schema/transport/credentials أو apply بلا `--yes`. نجاح apply يعني تطابق الإعداد، ولا يعني نجاح قبول النظام. لتجربة offline بلا site أو token:

```sh
python -m tools.raven_linkage.plan --dry-run --fixture test/tools/raven_linkage/fixtures/a0.json
python -m tools.raven_linkage.snapshot --fixture test/tools/raven_linkage/fixtures/a0.json
python -m tools.raven_linkage.apply --yes --fixture test/tools/raven_linkage/fixtures/a0.json
python -m pytest test/tools/raven_linkage -q
```

fixture يجب أن تحمل `synthetic_only=true`؛ apply تغير نسختها في الذاكرة فقط، ولا تكتب الملف. `verify` **ترفض fixture كدليل حي**؛ unit tests تختبر المنطق بـREST doubles صراحة.

### verify بعينتي طالبين

WP10 تنشئ مسبقًا طالبَي اختبار ومحادثتين ورسائل canary معتمدتين. أنشئ ملف samples خاصًا على محطة التشغيل، بنفس شكل `test/tools/raven_linkage/fixtures/samples.json`: `student_roles` أسماء الأدوار الفعلية، و`students` عنصران لكل منهما `user` (User id)، `channel` (DM id)، `message` (رسالة موجودة في DM نفسها). لا tokens داخله. يستحسن أن تكون message هي بطاقة الرد لإثبات history القراءة الفعلية.

```sh
export RAVEN_STUDENT_A_TOKEN_FILE='/private/operator/student-a.token'
export RAVEN_STUDENT_B_TOKEN_FILE='/private/operator/student-b.token'
# البديل: RAVEN_STUDENT_A_TOKEN وRAVEN_STUDENT_B_TOKEN.
python -m tools.raven_linkage.verify --samples /private/operator/samples.json
```

الأداة تطابق هوية كل token عبر `frappe.auth.get_logged_user`، وتفحص enabled/Website User/دور الطالب وغياب staff roles، وRaven User enabled والـDM pair والأعضاء الاثنين. تثبت own history وقراءة own message، ثم تطلب channel/message للطرف الآخر بالـgeneric REST، وتفحص foreign filtered lists. direct read يجب أن يرفض403/404، والـlist إما فارغة أو403؛ 401/429/5xx ليست عزلًا ناجحًا. admin يثبت أن negative-control message موجودة ومربوطة بالقناة الصحيحة، فلا ينجح الاختبار بسبب ID وهمية.

تقرأ الأداة آخر bot message من **كل DM** بترتيب `creation desc, name desc` وبفلتر `is_bot_message=1, bot=<service Raven User>`، وتتحقق من المحتوى في الذاكرة دون طباعته. يجب أن يكون text JSON بالضبط:

```json
{"type":"assistant_answer_reference","answer_id":"a71c1d10-0000-4000-8000-000000000001","job_id":"b71c1d10-0000-4000-8000-000000000001","status":"ready"}
```

هذه UUIDs اصطناعية. UUID canonical لكلا المعرفين، بلا extra keys أو HTML أو answer أو file/content/image/link_preview. الشكل الصارم يمنع اعتبار «بطاقة تحتوي الجواب» مرجعًا آمنًا. WP2 يثبت renderer داخل Raven؛ إذا اختير شكل آخر، يتغير العقد وvalidator واختبارات canary معًا قبل القبول، ولا يخفف validator إلى مجرد البحث عن answer_id.

العينتان إثبات sample فقط؛ لا تغنيان عن مصفوفة WP10 لـDocShare/search/export/files/realtime/native endpoints وrevoke وrole mutation لكل upgrade. لا تتحقق هذه الأداة من plaintext القديمة أو backups؛ لها inventory وترحيل مستقلان.

### منفذ runtime — منفذ في INTEGRATION-1

REST Settings لا تكشف effective hooks أو flags داخل `site_config`. **لا نستنتج أن override أزيل من غياب حقل في snapshot.** تطلب verify GET مصادقة ومقيدة بحساب commissioning:

`/api/method/raven_chat_bridge.commissioning.linkage_status?bot_name=<name>`

المنفذ منفذ في `bridge/raven_chat_bridge/commissioning.py`، ويقبل GET/POST لحساب Administrator أو System Manager فقط مع `Cache-Control: no-store`. تعيد Frappe envelope `{"message":{…}}` وتشتق القيم من current runtime لا config يرسلها العميل. ممنوع arbitrary method/path execution، أو secrets أو نصوص أو owner من العميل. الشكل الدقيق في `test/tools/raven_linkage/fixtures/a0.json` تحت `runtime`:

| الحقول | القيمة / مصدر الإثبات |
|---|---|
| schema_version / profile / raven_version | `1` / `a0` / `3.0.0` الفعلية؛ الترقية تستلزم مراجعة المصفوفة |
| service_bot_names | القائمة الكاملة لكل bots المُدارة، بما فيها legacy؛ يجب أن تساوي اسم سجل service bot الوحيدة |
| native_dispatch_blocked | `true` من guard فعالة؛ اختبار enqueue منفصل مطلوب، لا مجرد claim |
| vault_mode / reference_card_format | `true` / `assistant-reference-v1` |
| public_entry_enabled / fallback_enabled / stream_enabled | `false` جميعها |
| shared_cache_enabled / facade_enabled / tracing_enabled | `false` جميعها؛ يشمل SDK tracing |
| control_queue / files_queue | `ai_chat` / `assistant_files`؛ WP8 يثبت العمليات الفعلية أيضًا |
| effective_hooks | resolved hooks لكل التطبيقات: `after_request` قائمة، و`override_whitelisted_methods` و`override_doctype_class` و`extend_doctype_class` خرائط، حتى عند كونها فارغة |

غياب المنفذ أو أي evidence/field يفشل verify. الأداة ترفض bridge after_request، وlegacy managed_visibility overrides، وأي channel override للأسماء المحددة في المصفوفة، وأي Raven Message class wrapper. status هي إفادة runtime موثوقة من Frappe؛ لا تثبت وحدها أن guard لا يمكن تجاوزها أو أن source artifact صحيح. WP8 تربطها بالـcommit/digests، وWP10 تختبر المسارات الممنوعة والسجلات فعليًا.

## مصفوفة إزالة القديم والتراجع — التنفيذ لـWP2

| القديم / الملف | البديل المطلوب | دليل قبول الإزالة | rollback الآمن |
|---|---|---|---|
| `hooks.py` → overrides `raven.api.raven_channel.get_all_channels/get_channels/create_direct_message_channel` و`raven.api.raven_users.get_list` إلى `managed_visibility.py` | native DM isolation + policy checks ضيقة في entry/send/view | effective hook maps بلا legacy؛ generic REST وnative RPC/search/export/DocShare لطالب آخر ترفض | AIoff مع guards الحالية؛ لا تعِد overrides العامة كحل لإخفاء تسرب |
| `hooks.py` → `extend_doctype_class` أو `override_doctype_class` لـRaven Message؛ `overrides.BridgeRavenMessage` | bot غير native AI + guard ضيقة مثبتة لمنع double dispatch | لا class wrapper في resolved hooks؛ send/retry/thread/edit لا تنادي `handle_ai_thread_message` ولا OpenAI | لا إزالة guard قبل بديل مثبت؛ ارجع artifact متوافقًا مع Vault أو أبق المساعد متوقفًا |
| `hooks.py.after_request` → `lms_entry.inject_lms_assistant_button` و`browser_auth.include_raven_browser_adapter` | asset ثابتة + entry CSRF جلسية عند ضغط الزر | لا bridge after_request؛ page load بلا provisioning/network/enqueue | أوقف entry وAI؛ أبق LMS تعمل، ولا ترجع HTML injection |
| `provisioning.py` → bot لكل `student_user` وlegacy channel bindings | بوت الجامعة الوحيدة + DM pair مستقلة | plan ترفض legacy/duplicate؛ WP2 ترحّل mappings والبيانات دون دمج history | احفظ mappings وبيانات الأصل مشفرة؛ لا تعِد per-student dispatch |
| inbound callback/native readers/browser stream وUI patches القديمة | Frappe outbound typed control/files + local Vault viewer | الطلبات القديمة ترفض/غير موجودة؛ network evidence backend→Frappe صفر؛ لا plaintext/realtime | إيقاف القبول/التسليم، مع الاحتفاظ بتوقيع responses وguards/Vault/tombstones |
| `motc_web_chat` وrag-chat القديم | entry والـdispatch القديمان مطفآن بعد جرد المستهلكين بواسطة WP8 | لا double answer أو fallback عند إطفاء Modal؛ credentials منفصلة | لا إعادة خدمة قديمة unhealthy أو plaintext history كـfallback؛ حفظ rollback artifact لا يعني تشغيله |

هذه المسارات خارج WP9، فلم تتغير في هذا الفرع. اختبارات الإزالة لا تُحذف: WP2 تحتفظ دلاليًا باختبارات `bridge/tests/test_student_isolation.py` و`test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_provisioning.py` وevents/hooks، وتستبدل assertions الخاصة بالمسار المتقاعد بإثبات رفضه، ثم تثبت own access وcross denial على native Raven. اختبارات WP9 تضيف رفض كل نوع legacy hook، ولا تدعي أنها استبدلت اختبارات runtime.

## خيار B′ المؤجل: native Raven Local LLM + retrieve_course_context

**ليس ضمن pilot A₀ ولا تنفذه apply.** دعم الإصدار مثبت: `agents_integration` يبني `OpenAIProvider(base_url=local_llm_api_url, use_responses=False)` ويصنع `@function_tool` من Raven AI Function. الاسم OpenAIProvider adapter بروتوكول؛ لا يثبت اتصال OpenAI عندما URL جامعية. file_search/code interpreter محصوران بـOpenAI ويظلان مطفأين.

لو اختاره المالك لاحقًا في تجربة مستقلة، بعد تعطيل dispatch A₀ لنفس البوت لمنع ازدواج المحرك:

- Raven Settings: `enable_openai_services=0` وOpenAI key فارغة؛ `enable_ai_integration=1` و`enable_local_llm=1` بعد gates المطلوبة، و`local_llm_provider="OpenAI Compatible"`، و`local_llm_api_url=https://<university-gateway>:8443/v1` **لا** `/chat/completions`، و`openai_compatible_api_key` credential ضيقة للـadapter الجامعية فقط.
- Raven Bot: `is_ai_bot=1` و`model_provider="Local LLM"` و`model="medmo-8b-fp8"`، وباقي الأدوات/writes مطفأة. gateway الحالية signed ليست Bearer provider جاهزة؛ يلزم adapter آمنة تبقي permit/manifest/budget وتحظر fallback. لا تفتح endpoint بلا permit لإرضاء Raven settings screen.
- Raven AI Function مسماة `retrieve_course_context`: `function_path="raven_chat_bridge.raven_tools.retrieve_course_context"`، `strict=1`، `requires_write_permissions=0`؛ `type` **قيمة Python-path الفعلية من DocType المثبتة**، لا label مخترعة. `params` لسؤال نصي ومقرر اختياري فقط، دون owner/allowlist أو document permission من النموذج. `reference_doctype` لا تمنح إذنًا. لا تنشأ أو تربط في `Raven Bot.bot_functions` قبل تنفيذ الدالة وحماية context/gates.
- **مشكلة queue:** native Raven `frappe.enqueue(handle_ai_thread_message, …)` بلا queue → default RQ التي يستهلكها عمال عامة. `raven_chat_bridge_queue=ai_chat` لا يعيد توجيه Raven الأصلي تلقائيًا. يلزم seam مدعومة أو extension ضيقة لتوجيه كل dispatch/follow-up/retry/tool work إلى `ai_chat` وإثبات الاستمرار بعد redeploy، بلا monkeypatch عامة أو تعديل غير مدار لـRaven core.
- native tool/history/output persistence وrealtime وSDK tracing تحتاج اعتراضًا مثبتًا قبل text/generation/delivery/view؛ مجرد استدعاء tool مع allowlist لا يحقق I2 أو I7. لا raw tool results أو answers في Raven؛ النموذج لا يحمل campus credentials ولا أدوات كتابة.

قبول B′: synthetic eligible Website User ترسل من DM؛ spy/worker evidence يثبت صفر native assistant jobs على default/short/long وكلها على ai_chat؛ exactly one dispatch path؛ tool schema/context مشتقان من session؛ crossed owner/course وrevoke عند كل حاجز ترفض؛ stale admission يعيد permit؛ trace/storage/realtime بلا canary plaintext؛ Vault/card/view مع revoke-after-delivery؛ Modal الجامعة request/deployment/model digest مطابقان؛ إطفاء Modal ينتج deferred/failed دون OpenAI. تثبت real tool calling مع SDK pins المثبتة، لا provider health فقط. عند فشل أي بند يبقى B′ مؤجلًا؛ لا تشغّل A₀ وB′ معًا كـfallback.

## قبول «محركنا أجاب» — يسلمه WP10

أرسل canary من جلسة طالب حقيقية ومقرر معتمد، ثم اجمع metadata التالية دون prompt/chunks/answers/PII في التقرير. تحفظ mappings الطلاب محليًا محمية، وتستعمل opaque IDs في artifacts. يلزم كل component أن يتيح IDs عبر تدقيق داخلي مقيد، لا توسيع browser API.

| المصدر | المعرفات/الأدلة المطلوبة للربط |
|---|---|
| Raven/entry وWP2 outbox | site/tenant opaque id، channel id، source message id، source revision، outbox/event id، commit timestamp، actor binding مشتق من session |
| WP3 accepted/claimed job | job id، idempotency/event binding، lease/attempt id، accepted/claimed timestamps؛ تطابق source/revision |
| WP2 native checkpoints | checkpoint id، permit id لكل stage، stage/revision، dependency/manifest digest، policy revision، issued/expiry/start timestamps وdecision؛ لا allow cached |
| WP4 retrieval/writer | resource/version/lesson/placement/semester tuple refs وchunk ids، retrieval model/tokenizer/index revision/digests؛ full prompt dependencies تشمل ما دخل فعلًا لا citations فقط |
| WP5 gateway | gateway request id، job/permit/manifest binding، university workspace/account opaque id، approved cloud class، compute/routing region، gateway image digest، decision/status/timestamps |
| WP5 Modal | deployment/app name، platform request/container/execution id المتاح، model/weights/tokenizer/image digests، effective L4/min1/max4/buffer0/concurrency1؛ corroboration من metadata تشغيل الحساب الجامعي |
| WP2 delivery | result id، answer/Vault id، deterministic Raven card message id، delivery receipt id، job/revision/dependency digest وcurrent delivery gate/timestamp؛ exactly one receipt/card عبر retry |
| WP2 viewer + WP10 browser | view request/audit id، answer/job id، current permit/dependency binding، authorized view status/time؛ النص يُفحص في ذاكرة runner ولا يكتب في التقرير |

تسلسل الإثبات: source→accepted job→fresh permits→retrieval dependencies→gateway request→**دليل تشغيل Modal الجامعة**→pulled result→Vault/card/receipt→view ناجحة داخل Raven. الاسم `medmo-8b-fp8` داخل bot أو response mock لا يكفي؛ طابق request id وdigests مع سجل gateway وبيانات deployment الحقيقية. سجل release commit/digests والوقت والassertions والlatencies بلا محتوى.

ثم أعد القراءة بطالب B، واسحب enrollment/role/lesson permission لطالب A بين المراحل وعند view؛ يجب رفض الإفراج التالي. اختبر edit/delete/retry/lost receipt وModal-off بلا fallback، وzero backend-initiated connections إلى الجامعة، وغياب canary من generic APIs/search/export/realtime/logs/Modal storage. تنظف canary مع tombstone موثقة بعد حفظ أدلة metadata. نجاح fixtures وverify sample وحدهما لا يحققان هذا القبول الإنتاجي.

INTEGRATION-1: `test/end_to_end/test_a0_linkage.py` drives the real RPC into the strict WP9 verifier. It checks current resolved guard hooks, complete managed-bot inventory, installed Raven version, operator authorization, no writes, and drift refusals. Runtime evidence remains distinct from live enqueue/Press/network acceptance.


## تصحيح عوائق commissioning — 2026-10-19

- `assistant_authorization_mode=fresh_reads` هو الافتراضي؛ البديل الوحيد `policy_locks`. وضع fresh_reads يعيد قراءة enrollment/publication/lesson gate/placement عند كل checkpoint وقبل delivery وكل view، بلا authorization cache. يقفل enrollment الحالية بـ`get_value(for_update=True, cache=False)` ويقرأ course/source وmetadata بقفل native حالي. تعاد READ COMMITTED بعد reconnect؛ لا قفل DB أثناء HTTP أو inference. `assistant_policy_lock_coverage=false` لا تمنع هذا الوضع؛ policy_locks تحتفظ بشرط coverage المدققة وترفض غيابها.
- **الخطر المتبقي:** نافذة TOCTOU هي معاملة البوابة native القصيرة. أقفال الصفوف الموجودة لا تثبت تغطية86 موضع تعديل خام ولا تقفل صفوفًا غائبة تحت READ COMMITTED؛ قد يتسابق تعديل لصف سياسة آخر مع قراءة داخل البوابة نفسها. وبعد commit يمكن أن يتقاطع revoke مع عملية سبق السماح لها وبدأت ضمن permit TTL≤1s؛ البوابة التالية تعيد القراءة وترفض. لا ذرية موزعة ولا إلغاء فوري مضمون. عند رفض هذا الخطر لفئة بيانات: policy_locks بتغطية مثبتة أو إبقاء الفئة مغلقة، مع اختبار تزامن MariaDB حي قبل القبول.
- `raven_chat_bridge_enabled=false` افتراضيًا؛ تفعيله مع `assistant_profile=a0` يشغّل outbox/control حتى مع `assistant_generation_enabled=false`. المفتاح generation يمنع إصدار generation permit فقط (`unavailable` بالعقد المجمد)، ويبقي control لمعالجة رفض runner؛ لا يمنع scope/text/delivery/view. لا يرسل JobEnvelope المجمد مفتاحًا جديدًا، ويجب أن تظل generation على backend/gateway OFF أيضًا. `assistant_view_enabled=false` و`assistant_library_push_enabled=false` مفتاحان مستقلان افتراضيًا. توقف generation ينتج بطاقة ثابتة **المساعد غير متاح حاليًا** بلا سؤال/إجابة/مقتطف في البطاقة أو logs؛ تكرار الحالة لا يكرر البطاقة.
- فحص artifact قبل التشغيل: `bench --site <site> execute raven_chat_bridge.commissioning.selfcheck`. يختبر signer المثبت بتوقيع canonical vector المجمدة، ثم توقيع/تحقق حالي ورفض tampered body؛ لا شبكة ولا keyrings حقيقية. يظهر أيضًا في `linkage_status.signer_selfcheck` مع versions و`ok` و`canonical_vector`؛ strict verify ترفض فشل الفحص. الإصداران المراجعان SDK=0.2.1 وhttp-message-signatures=2.0.1؛ pin الأخيرة موجود صراحة في pyproject. لا pip overlay في الحاوية الحية.
- verify تستخدم operator بهوية System Manager لقراءة الإعدادات؛ كل طالب يقرأ رسالته وبطاقة البوت عبر credentials الخاصة به. وجود negative control مثبت بالقراءة الإيجابية للمالك، ثم رفض الطرف الآخر؛ لا حاجة إلى Raven Admin أو فتح ACL الرسائل. مع generation OFF تقبل الأداة فقط البطاقة العربية الثابتة بلا attachments، وتظل ترفض أي plaintext answer أو رسالة حرة.
- العقد المجمد الحالي يستخدم `unavailable` لرفض gateway المعطلة؛ Bridge تقبل كذلك الحالة الطرفية المعروفة `failed/generation_disabled` بعد التحقق من توقيع الرد وتطبق عليها بقية فحوص الشكل والربط. لا قبول عام لـerror strings. توحيد reason عبر WP1/WP3/WP5 مطلوب؛ لا يُعد smoke قديم دليلًا على canary الحالية.

ما تبقى تشغيليًا: artifact Press جديدة وselfcheck على bench الفعلية؛ DNS دائمة عبر Press بدل /etc/hosts المؤقت؛ إعادة canary من الفهرسة حتى checkpoint/رفض generation_disabled وفحص logs؛ إثبات browser composer؛ فحص maintenance-mode errors السابقة؛ متطلبات المضيف الثالث والموارد والنسخ الاحتياطي؛ ثم حساب/region/data classes وModal deployment وmanifest/pins المعتمدة. لا تشغيل حي أو نشر من اختبارات هذه الحزمة.
