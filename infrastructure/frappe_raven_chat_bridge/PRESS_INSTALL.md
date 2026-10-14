# تغليف المشروع الأصلي للنشر عبر Press

المصدر هو مستودع `bdcbiz/RAG-SYSTEM-MVP-UNI`. يجب أن يبني Press نسخة محددة
ومراجعة من المستودع؛ وجود فرع متحرك لا يعني اعتماد كل تحديث فيه للنشر.
هذه الوثيقة تصف التغليف، ولا تمنح إذن تثبيت أو مهاجرة أو نشر أو إعادة تشغيل موقع الجامعة.

مسار النسخة المدعوم هو `/home/frappe/frappe-bench/apps/raven_chat_bridge`.
يستخدم `pyproject.toml` الجذري الاسم `raven_chat_bridge` لأن Bench 5.31 يقرأ
`project.name` لتسمية مجلد التطبيق. الدليل الجذري `raven_chat_bridge` دليل Git حقيقي،
وكل ملف أو دليل مباشر داخله رابط نسبي إلى الحزمة الأصلية القائمة داخل
`infrastructure/frappe_raven_chat_bridge/raven_chat_bridge`. يكتشف Press بذلك
`hooks.py` و`patches.txt` في GitHub tree؛ وتعيد GitHub Contents محتوى هدف رابط
`hooks.py` عندما يكون ملفًا داخل المستودع. أما رابط دليل الجذر وحده فلا يكفي
لخوارزمية اكتشاف Press. يرى Bench الحزمة كاملة دون نسخ كود التشغيل إلى حزمة
ثانية. يظل setuptools يحزم المجلد الداخلي الأصلي.

عند إضافة entry مباشر للحزمة الأصلية، أضف رابطه الجذري كذلك وشغّل فحص التغليف.
لا تجعل دليل الجذر مجرد metadata؛ يجب أن يظل عرضًا كاملًا لنفس الحزمة كي لا
يختلف import من جذر المستودع عن الحزمة المثبتة.

تعتمد الحزمة الجذرية على wheel مستقل باسم `raven-service-auth` داخل `vendor/`،
برابط مباشر يبدأ بـ
`file:///home/frappe/frappe-bench/apps/raven_chat_bridge/vendor/`
ومثبت ببصمة SHA-256. يتطلب هذا الاعتماد مسار Press المحدد أعلاه عمدًا؛
تشغيل `pip install .` من جذر المشروع في مسار آخر ليس طريقة تثبيت مدعومة.
الـwheel توزيع مستقل، وليس وحدات Python منسوخة داخل حزمة البريدج.

يبقى bootstrap المحلي المعزول كما هو: يثبت `scr/shared` وتوزيع البريدج الداخلي
كلًّا على حدة. لا يغير تغليف Press بيانات الحزمة الداخلية، وتحتفظ صور API
بطريقة تثبيت اعتمادياتها الحالية.

نقل المصدر المدعوم يكون عبر Git checkout أو Git archive يحفظ روابط الملفات والأدلة
النسبية ووجهاتها داخل المستودع. يحتوي wheel المبني على `modules.txt` و`patches.txt`.
لا نعتمد هنا أن أي sdist يحفظ هذا العرض الجذري أو يدعم تثبيت Bench.
فحوص بناء wheel واكتشاف Bench الصناعية لا تثبت نجاح بناء Press أو حل اعتمادياته،
ولا مصادقة الجامعة أو تشغيل الطابور أو تسليم رد المحادثة.

قبل النشر الفعلي، تُراجع نتيجة بناء Press مع الحفاظ على إصدارات التطبيقات القائمة،
ويُتحقق من إصدار البريدج والاعتماد المثبت، ثم تُتبع خطة النشر والرجوع المعتمدة
على حدة. لا يُستبدل التغليف الدائم في Press بتثبيت يدوي مؤقت داخل بيئة التشغيل.

سلوك GitHub Contents للروابط موثق رسميًا: https://docs.github.com/en/rest/repos/contents#get-repository-content .


### ثقة CA خاصة بالبريدج

عند استخدام API بشهادة CA داخلية، اضبط إعداد تطبيقنا `raven_chat_bridge_ca_bundle` على مسار absolute لملف PEM صالح ومقروء داخل bench. يُستخدم فقط في طلبات HTTP الخاصة بالبريدج؛ لا تضبط `REQUESTS_CA_BUNDLE` للـbench أو تغيّر trust settings لتطبيق آخر. عند غياب الإعداد أو `None` تبقى TLS verification الافتراضية مفعلة. إعداد غير صالح أو فشل TLS يرفض الطلب، ولا يوجد fallback إلى `verify=False`. الطلبات الموقعة لا تتبع redirects.

Streaming يبقى disabled؛ هذا الإعداد لا يغيّر WebSocket trust. Replay Redis يستخدم إعداد تطبيقنا الموجود `raven_service_auth_replay_redis_url` مع `rediss://` وCA path خاص به وcertificate/hostname verification؛ CA الخاصة بـHTTP لا تضبط Redis.
