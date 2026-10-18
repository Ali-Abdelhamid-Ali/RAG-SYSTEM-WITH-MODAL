# عقد مواد المساعد داخل Raven

هذه إضافة إلى browser-direct handoff، داخل محادثة المساعد الشخصي نفسها. محرر السؤال ومشبك الملفات وإرسال الرسائل وتاريخها تبقى وظائف Raven الأصلية. لوحة «مواد المساعد» مملوكة للبريدج وتظهر فقط بعد إثبات parent/thread الحالي بواسطة signed current context؛ لا تستخرج نصوصًا من DOM ولا تستخدم اسم المساعد كصلاحية.

## المسارات

المسارات التالية تحت `/assistant-api` في FastAPI. كلها POST مع opaque Bearer و`credentials: omit`، دون cookies أو owner من المتصفح. لكل عملية current context جديد وfresh course grants حيث يلزم. الحقول الإضافية مرفوضة.

| المسار | المدخلات | المخرجات الأساسية |
|---|---|---|
| `/v1/library/tree` | `channel_id` | شجرة course/chapter/lesson المسموحة، الاختيار المحفوظ، حالة توافره، `private_upload_enabled` |
| `/v1/library/selection` | `channel_id,courses` | `saved,courses`؛ حفظ server-canonical course/chapter/lesson/private-resource UUIDs، بحد 8 مقررات |
| `/v1/library/attachments` | `channel_id,cursor` | IDs وأسماء وأحجام مرفقات PDF المملوكة، 32 عنصرًا وصفحة تالية صريحة |
| `/v1/library/private-files` | `channel_id,course_ref` | الملفات الخاصة للمستخدم في المقرر؛ overflow بعد 50 يُرفض صراحةً |
| `/v1/library/pdf` | `channel_id,source_message_id,course_ref` | 202 مع `job_id,resource_id,version_id,status`؛ لا URL ولا bytes من المتصفح |
| `/v1/library/status` | `channel_id,job_id` | حالة job خاصة بالمستخدم والمقرر؛ UUID مستخدم آخر لا يمنح قراءة |

الواجهة تعرض مقررًا واحدًا للحفظ، وتسمح باختيار chapter أو lesson والملفات الخاصة الجاهزة. اختيار متعدد محفوظ سابقًا يُعلن قبل استبداله؛ لا يُحذف صامتًا. `courses: []` يمسح الاختيار صراحةً، ويمنع الأسئلة الجديدة من الرجوع إلى اختيار conversation قديم في API.

## المنافذ الموقعة في البريدج

كلها `raven_chat_bridge.api.*`، موقعة owner/channel bound، والتحقق من signature/replay يسبق بيانات Raven. `save_browser_library_selection` يستعمل RESULT_WRITE؛ `native_browser_library_preference` و`native_browser_pdf_attachments` و`read_browser_private_pdf` تستعمل NATIVE_READ. تتطلب browser dispatch mode وإثبات current native channel ACL، ولا تنشئ bot أو channel. تبقى ميزات المكتبة الثانوية معطلة في pilot الحالي كما يقرر `pilot_scope.deny_optional_feature`؛ لا يُعد ذلك قبولًا لمتطلب PDF في تجربة pilot.

يلتقط native insert hook الاختيار المحفوظ داخل transaction نفسها، مع row locks، في source snapshot. السؤال الأول المخزن في parent ينقل اختياره إلى thread الجديدة. تعديل سؤال قديم لا يلتقط تفضيلًا أحدث. بعد قبول job الدائم يأتي RESULT_WRITE ack مع CAS؛ لا يعيد ack المتأخر حالة delivered إلى pending.

## PDF الخاص

يرفع الطالب PDF عبر مشبك Raven الأصلي ويرسله، ثم يختاره من قائمة metadata الخاصة بالمحادثة. البريدج يثبت exact source owner/channel وFile owner/private/attached doctype/name/field، ولا يستعمل file URL كصلاحية أو fetch target. اختلاف File records التي تتشارك URL لا يمنح قراءة سجل غير مرتبط.

الحد 50 MiB. القراءة من ملف عادي داخل `private/files` دون symlinks، بحد فعلي وحساب SHA256 وإعادة إثبات metadata/current ACL قبل الرد. الرد binary Werkzeug Response وفق pinned Frappe handler، مع source/channel/digest/length headers؛ لا يكفي download dict لنقل هذه headers. API يستقبل stream محدودًا ويثبت digest والحجم وPDF magic مستقلًا. لا تمر bytes عبر مسار JSON المحدود بـ98 KiB.

يعاد live context/course grant بعد كتابة الأصل وقبل stage/version/index queue؛ السحب يمنع version/index queue وينظف الأصل غير المرجع وresource الفارغة إن أنشئت مؤقتًا؛ لا يعني ذلك انعدام كل DB mutation قبل السحب. idempotency مشتقة server-side من owner/channel/source/course/content digest؛ إعادة الطلب لا تعيد embedding لكل سؤال. worker الموجود يتولى extraction/semantic chunks/indexing. feature flag الخاصة بالرفع تظل افتراضيًا false، ولا تُسمى مفعّلة من مجرد وجود الزر.

## حدود الإثبات

اختبارات Python وASGI وNode الحالية تختبر source/use cases وORM أو DOM doubles محددة؛ اختبار handler ينفذ pinned function مع Response double لأن Werkzeug غير مثبت في host test environment. ليست إثبات native Frappe OAuth أو Socket.IO أو Chrome/CSP أو رفع PDF حقيقي عبر Raven. هذه تحتاج قبولًا منفصلًا على fresh native bench، ثم اختبار owner A/B والعضوية المسحوبة، مع feature flag مراجعة. لا يتغير أي مصدر Raven/LMS، ولا توجد واجهة محادثة بديلة أو fallback خفي إلى S2S في browser mode.
