# تركيب الحماية عبر Press وGunicorn23

مدخل التفعيل: `GUNICORN_CMD_ARGS=--config python:raven_chat_bridge.gunicorn_config` في بيئة bench المرشح التي يديرها Press. هذا إعداد اختياري؛ لا يفعّل بمجرد وجود التطبيق أو تركيبه. يظل default application في الأمر `frappe.app:application`.

## دليل المسار

Press Agent@5566b542022aa39387ec646ee43e605bf3943c53 يمرر environment_variables إلى قالب supervisor؛ Release Group@Press0b13540 ينسخها إلى candidate ثم Bench. Gunicorn23 يستدعي post_worker_init بعد load_wsgi وقبل booted/run. الـhook في تطبيقنا يلف callable في worker فقط، دون تعديل تطبيق Frappe أو بقية إعدادات الويب.

المصادر الرسمية: [الإعداد والـhook](https://docs.gunicorn.org/en/stable/settings.html)، [ترتيب worker initialization](https://github.com/benoitc/gunicorn/blob/23.0.0/gunicorn/workers/base.py)، [أسبقية config](https://github.com/benoitc/gunicorn/blob/23.0.0/gunicorn/app/base.py).

## شروط التفعيل

1. لا تُستبدل قيمة GUNICORN_CMD_ARGS أو hook/config موجودة دون مراجعة؛ هذه الوحدة لا تدمج ملفات config تلقائيًا. CLI --config يسبق اختيار البيئة. فحص الأمر الفعلي والملف الافتراضي مطلوب، والتحقق من وجود المفتاح في Press يكون محدودًا بهذا المفتاح دون طباعة بقية البيئة.
2. يطبق الإعداد على المرشح الجديد فقط بعد توفر module في الصورة؛ لا يُفعّل فوق صورة27ab084 القديمة التي لا تحتويه. تحفظ القيمة السابقة سرًا للرجوع.
3. تُقارن إعدادات الويب قبل/بعد: application URI/bind/workers/threads/preload/timeouts يجب أن تبقى كما هي. لا نشر إذا اختلف شيء غير config وpost_worker_init دون قصد.
4. قبل فتح runtime: رفض جسم أكبر من98304 ورفض POST غير مؤطر قبل دخول Frappe، قبول جسم صغير مؤطر، ومرور رفع native أكبر من السقف خارج المسارات الموقعة. اختبارات TLS/HMAC/replay تأتي فوق هذا السقف ولا تستبدله.
5. rollback يعيد إعداد البيئة السابق عبر Press مع الصورة المتوافقة. إزالة الإعداد وحده من صورة مفعلة تجعل guard غير مركبة؛ يبقى runtime مغلقًا أثناء الرجوع.

## الاختبارات وحدود الدليل

اختبار HTTP المحلي يستخدم Gunicorn23 وعينة WSGI تسجل الدخول قبل قراءة الجسم: أربع حالات sync/gthread ×preload، ورفض oversized declared/chunked وmissing length، وقبول signed small requests، ومرور native upload كبير. أربع حالات أخرى تثبت فشل worker boot إذا تعذر تركيب الحماية. اختبارات أخرى تثبت idempotence وثبات إعدادات الويب. هذه عينة محلية وليست بيانات جامعة أو اختبارًا حيًا لـFrappe.

تشغيل اختبارات هذه الجولة يعتمد wheelSDK0.1.2 الخاص بالمرشح وGunicorn23.0.0 وWerkzeug3.1.6 مثل metadata السيرفر الحالية. لا تُعدل بيئة الجهاز المشتركة أو nativebench.
