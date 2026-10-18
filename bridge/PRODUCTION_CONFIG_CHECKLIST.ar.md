# قائمة تحقق إعداد البريدج قبل تفعيله

هذه قائمة source-only مستندة إلى سلوك المصدر وتجربة native محلية اصطناعية. ليست أمر تفعيل أو قبول إنتاجي، ولا تطلب قراءة قاعدة الجامعة أو أسرارها. رفع كود GitHub أو إنشاء release لا يثبت أن الصورة تحتويه أو أن الخدمة تستخدمه. لا تبنِ صورة جديدة أثناء hold المالك.

- اضبط `raven_chat_bridge_timezone` من System Settings أو helper Frappe الفعلي عند فراغها. `_utc` في `lms_read.py` يرفض naive timestamps دون قيمة ZoneInfo صالحة. كانت القيمة الفعالة في fixture المحلية `Asia/Kolkata`؛ ليست دليلًا على timezone الجامعة، ولا تستبدلها بـhost TZ أو تخمين بلد.
- حافظ على eligibility وWebsite User وEducation Student والسياسة الفعلية للأدوار دون تعطيلها لتجاوز اختبار. `native_browser_context` يعيد schema_version/owner_user_id/parent_channel/thread_channels بعد توقيع native-read وlive ownership؛ thread cap64 يرفض overflow. لا يفتح owner-only exception بقية القراء، ولا يُحوّل browser bearer إلى S2S credential.
- طابق site وHTTPS origin وissuer وregistered callback تحت `/assistant-api/auth/callback` حرفيًا، واحفظ `/assistant-api` في proxy وHost الصحيح وثقة TLS المحددة. تحقق من Secure/HttpOnly/SameSite للـcookies، وCSRF وPKCE S256 وstate وlogout/revoke. لا تستنتج full native UI من HTTP200 أو OAuth وحدهما، ولا تستخدم verify=false أو insecure global trust.
- طابق purpose/site/authority في keyrings دون كشف secrets: native-read للقراءة، result-write للتسليم، وjobs على FastAPI لقراء حالة job/citations. Redis replay لازم، ولا يُمسح لقبول signature معاد. لا تثق بـowner/channel من body متصفح؛ مصدر owner هو OAuth/session، ومع كل استخدام تُعاد صلاحيات parent/thread والموارد المستخدمة.
- نجاح signed `native_reader.library_identity`/enrollment لا يكفي لقبول مكتبة المتصفح. كشف الاختبار المحلي A بمقررين وB بمقرر، لكن BrowserLibraryService رفض 403 عند غياب canonical imported course nodes. شغّل استيراد الكتالوج الكامل والمخوّل عبر `scr/stores/library/lms_import.py::import_lms_catalog` في التطبيق، لا ACL widening أو SQL publication يدوي. أثبت العقد قبل tree/attachments/private uploads. course/lesson IDs الخام تحتاج mapping موثوقًا؛ يبقى الاسترجاع داخل الموارد المنشورة والمخوّلة.
- عيّن `raven_chat_bridge_lms_sync_principal` فقط لهوية service ليست User حقيقيًا؛ `_require_lms_principal` يرفض collision بعد signature وقبل قراءة LMS. طابقه مع API `RAVEN_LMS_SYNC_PRINCIPAL` عند sync الفعلي. `lms_file` يقرأ offset/length محدودين بعد إثبات published/listed attachment، ولا يقبل arbitrary filesystem path.
- كن صريحًا: principal صالح + bridge enabled + URL صالح تجعل `lms_sync_notify_enabled()` true؛ لا تفترض علم تعطيل مستقلًا غير موجود. نافذة range المحلية تكون بعد fixture commit ودون LMS/File writes، مع workers متوقفة وAPI `RAVEN_LMS_SYNC_ENABLED=false` و`RAVEN_CHAT_WAKE_ON_OPEN=false`، ثم استعادة principal absent/reload. إضافة config وحدها ليست enqueue في doc hooks المراجعة، لكنها لا تثبت خلو jobs قديمة. لا تنسب هذا الإجراء للجامعة.
- `RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED` مستقل عن auth وعن sync؛ فتحه يحتاج pipeline الطالب الخاصة وownership/A-B denial والاستخراج وsemantic chunks وصفحات حقيقية. لا تستخدم العلم القديم `RAVEN_MODEL_WAKE_ON_OPEN_ENABLED` بدل العلم الفعلي `RAVEN_CHAT_WAKE_ON_OPEN`. لا تشغّل العمال أو GPU من نجاح جلسة OAuth.
- قبل قبول إنتاج فعلي، أثبت image/source binding وحفظ تطبيقات Press الأخرى وخطة backup/rollback والسعة، ثم job/callback/reply IDs ومراجع بشرية صحيحة بلا S-labels تقنية وبدون صفحات مختلقة، وتكرار السؤال بلا document re-embedding، وLangSmith trace/feedback على الحساب المخوّل. لا تعتبر source upload أو release أو native local HTTP قبولًا لهذه الشروط. الجامعة وChrome وALL LMS indexing مراحل قبول مستقلة.

القيم والمعرفات المحلية في أدوات التجربة تخص `native-target.raven.localhost` فقط. لا تنشر tokens أو passwords أو raw site config أو keyrings في artifacts عامة، ولا تنقل fixture IDs إلى الإنتاج. يُحسم كل تشغيل حي بواسطة المالك بعد إثبات الإعدادات والهوية الحالية، دون تعديل source tests لقبول نتيجة غير مثبتة.


## تهيئة schema لاختيار مكتبة المتصفح

بعد ضبط `raven_chat_bridge_dispatch_mode="browser"` و`raven_chat_bridge_browser_auth_enabled=true`، شغّل lifecycle reconciliation الصارمة صراحةً:

```sh
bench --site EXACT_OWNED_SITE execute raven_chat_bridge.provisioning.provision_lifecycle_schema
```

التثبيت الأول في server/default mode قد لا ينشئ حقول الاختيار. تضيف الدالة الحقول الخمسة الخفية/read-only اللازمة للمصدر والتفضيل في browser dispatch الصحيح أو patch mode، دون تفعيل patch flag. تتحقق من dispatch/auth config قبل أي mutation، وترفض invalid browser config. `Raven Message Action` تبقى patch-only؛بدونpatch تزالbridge-ownedactions القديمة فقط وفقname+functionbinding،ولا تمسactionsالجامعة. صلاحية/نوعحقولموجودةغيرمطابقةتؤديSTOPلاsilentoverwrite. after_installصارم؛after_migrateيبقيالسياسةالحاليةبتعطيلbridgeعندالفشل.

قبلقبولbrowser tree/preference أثبت actual Custom Field records وmeta وDBcolumns للحقولالخمس ثمread-onlyHTTP. هذا lifecyclefix لايغيّرACL أوrawLMS/metadataimport أوsource/File/selectionauthorization،ولايثبتnativeUI/Universityacceptance منsource-tests.

## متطلبات native feedback الدائم — candidate فقط

يلزم lifecycle additive لستة حقول مخفية/read-only وفهرس `rag_native_feedback_due`، مع EXPLAIN فعلي يراجعه Root قبل تشغيل scheduler. لا message actions جديدة ولا تعديل Raven app.

يستخدم worker purpose مستقل `native-feedback` وkeyring خاصاً في `raven_service_auth_native_feedback_keyring_file`، مع key ID صريح في `raven_chat_bridge_native_feedback_key_id`. يضبط Backend المعرف نفسه في `RAVEN_NATIVE_FEEDBACK_KEY_ID`؛ keyring الخاص به يحتاج principal مخوّلاً لهذا purpose وsite/authority/channel/owner المناسبة. لا قيم مفاتيح في الوثائق ولا استخدام signer قديم لإرسال revision. حزمة SDK هي `0.1.2` وwheel مثبتة SHA في packaging.

قبل producer activation يلزم migration `20261021_native_feedback_cursor` وlifecycle وsource guards واختبارات Root. لا تتغير legacy default للجواب الذي لا cursor له؛ بعد cursor تُرفض legacy mutations بـ409. pending/exhausted intent محفوظة، ولا reset أو queue flush. uninstall الذي يجد revision محفوظاً وdowngrade الذي يجد cursor يرفضان فقد الحالة. لا يثبت هذا المستند تشغيل production أو University DDL أو native UI.

حماية R2 تشمل before_save وbefore_rename لصفوف thumbs على managed replies. يلزم RQ2.6.1 بالمصدر المثبت وnative delivery job timeout45 وUnixSignalDeathPenalty/SIGALRM فعّال؛ lease60 ليست بديلاً عن hard job deadline. reconcile يدرج jobs فقط. attempts تُحجز قبل HTTP؛ أي exhaustion أو crash أخير يبقى ظاهراً ومحفوظاً، ولا reset تلقائياً. أي runtime مختلف يرفض الإرسال قبل reservation؛ Root يثبت البيئة الفعلية قبل activation.
