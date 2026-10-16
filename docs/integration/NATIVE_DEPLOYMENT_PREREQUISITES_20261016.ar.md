# متطلبات الربط الأصلي قبل التفعيل

هذه متطلبات تشغيل كشفها اختبار محلي اصطناعي على Frappe/Raven/LMS أصليين. رفع المصدر، وإنشاء release، وبناء صورة، وتفعيل خدمة، وقبول إنتاج الجامعة مراحل منفصلة. لا يثبت نجاح HTTP أو OAuth محليًا نجاح واجهة الطالب أو فهرسة الجامعة أو النشر الإنتاجي. يظل حظر بناء صور جديدة قائمًا إلى قرار المالك، ولا تتطلب هذه الوثيقة قراءة قواعد الجامعة أو ملفات إعداداتها.

## الزمن والهوية والكتالوج

يجب ضبط `raven_chat_bridge_timezone` من قيمة Frappe الفعلية: System Settings ثم helper المنطقة الزمنية الفعالة عند فراغ القيمة. `raven_chat_bridge/lms_read.py::_utc` يرفض timestamps غير المزودة بمنطقة زمنية إن غاب هذا الإعداد؛ لا تستنتج المنطقة من نظام المضيف أو البلد. أعطى اختبار الموقع المحلي `Asia/Kolkata` مع System Settings فارغة؛ هذا دليل محلي فقط، وليس إعداد الجامعة المقترح.

نجاح `native_reader.library_identity` الموقّع، أو إرجاع enrollment صحيح، لا ينشئ course nodes داخل قاعدة التطبيق. `scr/integrations/library_browser.py::BrowserLibraryService._actor` يستخدم resolver بهوية حديثة، و`library_access.py` يمنح فقط canonical course refs ذات nodes مستوردة وصحيحة. في التجربة أعادت الهوية مقررين لـA ومقررًا لـB، ومع ذلك كانت عمليات المكتبة 403 عندما كان عدد canonical imported course nodes صفرًا. لا توسع ACL ولا تنشئ grants اصطناعية لتجاوز ذلك.

قبل قبول browser tree أو attachments أو private upload، استورد كتالوج LMS الفعلي الكامل والمخوّل بالمسار الموجود `scr/stores/library/lms_import.py::import_lms_catalog`، ثم تحقق من nodes والعلاقات والنسخة المستوردة. استيراد metadata لا يساوي فهرسة المستندات؛ أول مزامنة محتوى تتطلب جردًا وحجمًا وتكلفة وموافقة المالك وفق خطة التشغيل. لا تتجاوز queue/worker أو تنشر versions يدويًا في SQL. تبقى course/chapter/lesson IDs ومعرفات الموارد canonical ومربوطة بالمالك وenrollment الحالي.

## النقل والإعدادات

OAuth يستخدم issuer/origin المسجلين حرفيًا وcallback الثابت تحت `/assistant-api/auth/callback`، مع Authorization Code وS256 وstate وCSRF الأصليين. proxy يحفظ prefix وHost وHTTPS، ويمرر فقط cookies المخصصة لمسار auth، ولا يمرر native session cookies إلى API. TLS يتحقق من hostname والسلسلة دون تعطيل verification؛ `SSL_CERT_FILE` للعملاء المعتمدين على process trust يحتفظ بالجذور العامة ويضيف CA المحلية عند الاختبار فقط. لا تعرض secrets أو keyrings أو tokens أو cookie values في السجلات. يحتفظ كل عميل بقيمة site/authority الصحيحة؛ نجاح OAuth وحده لا يثبت بقية روابط القراءة أو callback.

browser bearer ليس مفتاح S2S. استخدم purpose الموافق لكل عملية: native-read للقراءة الأصلية، jobs لحالة job/citations، library لعمليات مكتبة الطالب، result-write لتسليم النتيجة. owner يأتي من OAuth/session الموثقة، لا من body المتصفح. يلزم live owner/channel/thread proof قبل الكشف أو التنفيذ. Redis replay مورد تشغيلي مطلوب؛ لا تمسح nonces لتجاوز الرفض. تبقى key IDs وsite وauthority والـaudience متطابقة دون نشر قيم المفاتيح.

العلم الفعلي لفتح النماذج هو `RAVEN_CHAT_WAKE_ON_OPEN`؛ ضعه false في مرحلة auth-only. العلم القديم `RAVEN_MODEL_WAKE_ON_OPEN_ENABLED` لا يحل محله. `RAVEN_LMS_SYNC_ENABLED` و`RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED` علمان مستقلان؛ لا تفترض تشغيلهما من نجاح browser auth. تفعيل manual upload لاحقًا يتطلب اختبار الهوية والملكية والاستخراج والصفحات وsemantic chunks وworker/index مرة واحدة. أبقِ dispatcher/library workers متوقفين ومصفّين خلال مرحلة auth-only، ولا تدّع أن config applied تعني service ready.

## principal والإشعارات

`raven_chat_bridge_lms_sync_principal` هو service principal من النمط المسموح، وليس User طالبًا. الحارس الأصلي يرفض collision مع User بنفس الاسم، ويتحقق من signed native-read owner-only قبل LMS bytes. يجب أن يطابق API `RAVEN_LMS_SYNC_PRINCIPAL` القيمة الأصلية عند تشغيل sync الفعلي.

لا يوجد علم مستقل مفترض لإطفاء native notices: `lms_sync_notify_enabled` يصبح true عند bridge enabled وprincipal صالح وعنوان API صالح. لذلك نافذة اختبار range المحلية مؤقتة ومستقلة بعد fixture commit: لا LMS/File writes، كل workers/scheduler المقصودين متوقفون، API autosync false وwake false، ثم استعادة principal absent بالبصمة الأصلية وإعادة تحميل web. القراءة تُحدث replay nonce؛ لا تصفها بأنها بلا أي أثر. لا تشغّل إعدادًا مؤقتًا على الجامعة.

## حدود القبول

الدليل المحلي الأصلي أثبت OAuth A/B وتبادل tokens وإبطالها وlogout، ثم بروتوكول الربط بـFastAPI. لا يكفي ذلك لقبول Chrome أو full production. يلزم job حقيقي مع callback واحد وreply/message/version IDs مترابطة، مراجع بشرية بصفحات صحيحة، منع التكرار من إعادة document embedding، ودليل LangSmith الفعلي للسؤال والسياق وprompt وsource chunks والرد الخام والنهائي والتقييم وfeedback الصحيح. يلزم حفظ التطبيقات الإنتاجية الأخرى وبصماتها وخطة rollback منفصلة قبل تفعيل أي نشر. لا تنقل أسماء أو قيم fixture المحلية إلى إعداد الجامعة بالتخمين.
