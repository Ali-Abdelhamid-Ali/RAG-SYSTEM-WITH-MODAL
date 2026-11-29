# Fakes محلية لاختبار الحمل

LANE DECISION: عامل uvicorn واحد لكل fake — الحالة والطابور مشتركان داخل العملية فقط.
مشتقان من fixtures المحلية بتاريخ 2026-11-17؛ لا يتصلان بجامعة أو Modal.
لا تضع بيانات أو مفاتيح حقيقية أمامهما: واجهة التحكم غير مصادق عليها ومخصصة لشبكة معزولة.

`python -m uvicorn tools.load.fakes.fake_frappe:app --host 127.0.0.1 --port 18081 --workers 1 --no-access-log`

- `lt-N` يثبت `sN@load-test.invalid` وينشئ المستخدم والتسجيل والـDM كسولًا.
- `lt-moderator` يثبت `moderator@load-test.invalid`؛ تفعيل صلاحيات المنصة يحتاج إعداد LoadTestIdentity صريحًا.
- `POST /_load/raven/dm/{N}/messages`: `{text}` أو `{message_type:"Image"|"File",filename,base64}` أو `{batch:[...]}`.
  بدون base64 تُقرأ fixture باسم image.png/image.jpg/sample.txt/sample.pdf/sample.docx/sample.pptx من الريبو.
  `thread:true` يفتح thread على الرسالة، و`thread_id` يرسل داخل thread موجود.
- `PUT /_load/raven/dm/{N}/messages/{id}`: `{text}` (طالب مالك الرسالة فقط).
- `GET /_load/raven/dm/{N}/messages?after=CURSOR`: أحداث إنشاء الرسائل وتعديلها، بما فيها تعديل نفس id؛ كل حدث يحمل `modified` و`is_edited` و`edited` و`load_sequence`. cursor تسلسلي، ويقبل after أيضًا id رسالة قديمًا فيعيد تعديلاتها بعد الإنشاء.
- `GET /_load/raven/messages/{id}`: `{message: ...}` لآخر نسخة من الرسالة، لانتظار تعديل placeholder مباشرةً.
- `POST /_load/reset`: يمسح الحالة؛ `GET /stats`: عدادات وrunning/saturated، لا نصوص أو tokens.
- Raven methods وموارد Frappe ترجع أشكال Raven 3، وغير المعروف 404.
- `FAKE_FRAPPE_MS=40`, `FAKE_FRAPPE_429_RATE=0`, `FAKE_FRAPPE_503_RATE=0` (نسب 0..1 مجموعها ≤1)، `FAKE_FRAPPE_MAX_RUNNING=200`.
- `FAKE_FRAPPE_COURSES=anatomy`؛ أسماء chapter/lesson: `anatomy-chapter-1` و`anatomy-lesson-1`.
- `FAKE_FRAPPE_ASSISTANT=assistant@load-test.invalid` و`FAKE_FRAPPE_CLIENT_ID=eye_college_mobile` يطابقان إعداد الـAPI.

GPU: `FAKE_LATENCY=zero|prod|modelled`. zero يقيس كود التطبيق، prod يحتفظ بتأخيرات fixture القديمة، modelled يحجز سعة فعلية ويشارك ميزانيات الرموز.

| env | الافتراضي | المعنى |
|---|---:|---|
| FAKE_MAX_RUNNING | 45 | حد KV، شامل مراحل embedding/rerank/chat |
| FAKE_QUEUE_LIMIT | 400 | منتظرون FIFO، بعدها 503 + Retry-After |
| FAKE_PREFILL_TPS | 10000 | إجمالي input tokens/s |
| FAKE_DECODE_TPS | 2304 | إجمالي output tokens/s |
| FAKE_SEQUENCE_DECODE_TPS | 48 | سقف decode لكل طلب |
| FAKE_INPUT_TOKENS | 2222 | حد أدنى لطول سياق chat |
| FAKE_OUTPUT_TOKENS | 512 | سقف الرموز المحاكاة؛ max_tokens الأصغر مقدّم |
| FAKE_COLD_SECONDS | 0 | كل العمليات سوى health/stats ترجع 503 حتى الصحو |

معايرة حسابية مرجعية لقياس L40S بتاريخ 2026-11-24: prefill≈10k، KV≈45، `2304/512=4.5 q/s` عند التشبع، وزمن sequence≈10.67ث قبل الانتظار. قرب 2.8 q/s يمكن أن يبقى p95 قرب 12ث؛ عند تجاوز التفريغ يتراكم الانتظار (وقد يصل 255ث). هذا نموذج قابل للضبط، وليس إعادة إثبات للقياس الحقيقي؛ طول المدخلات وعدد نداءات GPU لكل سؤال يغيّران نقطة الركبة. `/stats` يعلن mode/running/queue/rejected/completed و`/readyz` يعلن السعة والصحو.
