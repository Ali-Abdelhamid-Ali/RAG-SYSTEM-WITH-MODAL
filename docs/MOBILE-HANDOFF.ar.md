# تسليم وكيل الموبايل — ما يفعله التطبيق بعد انتهاء أعمالنا (25 أكتوبر 2026)

**القرار المعتمد (المالك، 25 أكتوبر):** اسم البوت يُقرأ من الجسر عبر نقطة القراءة؛ لا تعديل في `eye_college` ولا تثبيت للاسم في التطبيق.
**تصحيح:** توجد بيئة staging فعلية: الموقع `motc-staging.albasarcamp.org` (فريق Press منفصل «MOTC Staging»، bench-staging) بطلاب اصطناعيين ومقرر `bridge-staging-canary` ودرس PDF اصطناعي؛ لكن **التوليد والفهرسة الحقيقية غير مفعّلين عليه** (الخلفية مرتبطة بموقع الإنتاج وحده). لذلك: اختبار نقطة القراءة وتسلسل الواجهة على staging، واختبار السؤال الحقيقي مع عبدالله على موقع الجامعة داخل النطاق التجريبي.

## 1. ما ننجزه نحن قبل النافذة (جارٍ)
| البند | الحالة |
|---|---|
| نقطة القراءة `raven_chat_bridge.api_bootstrap.get_assistant_bootstrap` (جلسة طالب؛ تعيد `service_bot`، `enabled{generation,general_answer,view,wake}`، `pilot{in_scope}`، `status_protocol`، `reference_card_fields`، `viewer_method`، `contract_version`) | موجودة في كود الجسر؛ تحقق من النشر على staging ثم الإنتاج تشغيليًا |
| نشرها على staging ثم الإنتاج (in-place) | سلسلة مسلّحة تنتظر الدمج |
| تأكيد حساب عبدالله والمقرر والدرس المفهرس (قراءة فقط) | بعد النشر |
| إضافة عبدالله إلى `assistant_pilot_principals` وتفعيل الأعلام الثلاثة وتسخين الخادم | عند فتح النافذة فقط، بعد بوابة جاهزية الإنتاج |

## 2. ما يفعله التطبيق (تسلسل الطالب)
كل النداءات بجلسة الطالب نفسها: إمّا كوكي Frappe (`sid`) مع ترويسة `X-Frappe-CSRF-Token` للطلبات POST، أو مفتاح/سر API الخاص بالطالب في ترويسة `Authorization: token <api_key>:<api_secret>` (لا يحتاج CSRF). **لا رموز خدمة، ولا ترويسات ادعاء** (الجسر يرفض أي claims من العميل: `config.reject_client_claims()`).

1. **Bootstrap:** `POST /api/method/raven_chat_bridge.api_bootstrap.get_assistant_bootstrap` → خذ `service_bot` و`enabled` و`pilot.in_scope`. إن كان `enabled.generation=false` أو `pilot.in_scope=false` فاعرض «المساعد غير متاح لحسابك الآن» ولا تتابع.
2. **فتح المساعد:** `POST /api/method/raven_chat_bridge.lms_entry.open_assistant` (بلا معاملات) → يعيد binding يحوي `parent_channel_id` (قناة DM بين الطالب وبوت الخدمة) ويطلق نية التسخين. استخدم هذه القناة دائمًا؛ لا تنشئ قناة بنفسك.
3. **المقررات المتاحة:** `POST raven_chat_bridge.library_actions.library_tree` مع `channel_id` → `{courses:[{course_id, lesson_ids}], display_label, statuses}`. القائمة محصورة بمقررات النطاق التجريبي التي للطالب صلاحية عليها.
4. **اختيار المقرر:** `POST raven_chat_bridge.library_actions.save_library_selection` مع `channel_id` و`course_id`. **تنبيه:** يُثبَّت المقرر على القناة عند أول معالجة للسؤال لا لحظة الإرسال؛ لا تغيّر الاختيار بين الإرسال وظهور بطاقة `received`.
5. **إرسال السؤال:** رسالة Raven نصية عادية من الطالب في `parent_channel_id` (واجهة Raven القياسية لإرسال رسالة). لا مرفقات، لا تنسيق خاص، حد الحجم كما في Raven. لا تعِد الإرسال تلقائيًا عند تأخر الرد.
6. **متابعة الحالة:** راقب رسائل البوت في القناة نفسها (`is_bot_message=1`). كل بطاقة JSON في الحقلين `text` و`content` معًا:
   - `{"type":"assistant_question_reference", ..., "status": <state>}` بالحالات: `received` → `searching` → `generating` (وقد تظهر `warming` إن كان الخادم يُسخَّن، أو `deferred` إن تعذّر upstream مؤقتًا، أو `refused`). إن وُجد مفتاح `warning` فالإجابة ستكون عامة لا من المقرر.
   - عند الجاهزية تُستبدل البطاقة بـ `{"type":"assistant_answer_reference","answer_id":"<vault_id>","job_id":"...","status":"ready"}`. **لا يُرسل نص الإجابة في Raven أبدًا.**
   - البطاقة تُحدَّث في المكان (نفس `name`/`message_batch_id`)؛ اعرض آخر حالة ولا تراكم بطاقات.
7. **فتح الإجابة:** `POST /api/method/raven_chat_bridge.vault.view_answer` مع `vault_id = answer_id` → `{"message": {"vault_id","status","answer","answer_mode","citations":[{"label":"S1","dependency_id","attribution"}],"warning"}}` مع `Cache-Control: no-store`. اعرض `answer` وقائمة `citations` (العلامات S1..Sn تطابق العلامات داخل النص). إن كان `answer_mode="general"` فاعرض `warning` بوضوح.
8. **قواعد العرض والتخزين:** لا تخزّن نص الإجابة محليًا بعد إغلاق الشاشة؛ أعد نداء `view_answer` عند كل فتح (الصلاحية تُعاد المراجعة في كل مرة). 403 عام يعني: سُحبت الصلاحية أو انتهت المدة (30 يومًا) أو ليست إجابتك؛ اعرض رسالة واحدة محايدة.
9. **الأخطاء:** `refused` = رُفض السؤال أو أنهته الخلفية بـ`failed`/`expired`/`cancelled` (تُسقِطها طبقة الجسر إلى `refused`)؛ `deferred` = الخادم غير متاح مؤقتًا، أعد المحاولة بعد دقيقة دون إعادة الإرسال؛ عدم ظهور `received` خلال 30 ثانية = أبلغ المستخدم ولا تكرر الإرسال (التكرار يُرفض بالـidempotency ويضيع الوقت).
10. **المهلة:** للسؤال موعد نهائي 120 ثانية من الاستلام؛ لا تظهر `expired` أو `failed` كبطاقات عميل؛ حالات الخلفية النهائية هذه تتحول إلى `refused`. الزمن المقاس حاليًا للإجابة الجاهزة ≈ 21 ثانية (سؤال طالب حقيقي، 23 أكتوبر) وسيُخفَّض لاحقًا من جهة مسار التحكم.

## 3. نافذة الاختبار (ما نحتاجه منكم وما ترسلونه)
- أرسلوا: إصدار التطبيق، طريقة الجلسة (كوكي أم مفتاح API)، وموعدين مقترحين بالتوقيت العالمي.
- أثناء النافذة: سؤالان من التطبيق بحساب عبدالله، وتسجيل الشاشة أو لقطات لكل حالة بطاقة ولشاشة الإجابة والمصادر.
- نرسل بعدها: أزمنة المراحل من الأحداث المسجلة (استلام، تصريح النطاق، البحث، تصريح النص، التوليد، الختم، الإيصال) وحالة `view_answer` من سجل الخادم.

## 4. ما لا نوفّره الآن (قرار منتج لاحق)
محادثات متعددة/Threads، اختيار فصل أو درس بعينه (المقرر فقط)، صور في السؤال، ذاكرة الطالب، feedback داخل التطبيق، بث تدريجي للإجابة. هذه مسجلة في تدقيق الفرعين كوحدات نقل مرتبة.

## 5. أمثلة طلبات جاهزة (بعد نشر Press 27)
```bash
# 1) bootstrap (مفتاح API للطالب)
curl -sS -X POST "https://<site>/api/method/raven_chat_bridge.api_bootstrap.get_assistant_bootstrap" \
  -H "Authorization: token <api_key>:<api_secret>" -H "Content-Type: application/json" -d '{}'
# → {"message":{"service_bot":"University Study Assistant","enabled":{"generation":true,"general_answer":true,"view":true,"wake":true},
#    "pilot":{"in_scope":true},"status_protocol":"question-card-v1","reference_card_fields":["text","content"],
#    "viewer_method":"raven_chat_bridge.vault.view_answer","contract_version":"assistant-bootstrap-v1"}}

# 2) فتح المساعد → parent_channel_id
curl -sS -X POST "https://<site>/api/method/raven_chat_bridge.lms_entry.open_assistant" -H "Authorization: token <k>:<s>" -d '{}'

# 3) المقررات المتاحة ثم حفظ الاختيار
curl -sS -X POST ".../raven_chat_bridge.library_actions.library_tree" -H "Authorization: token <k>:<s>" -d '{"channel_id":"<parent_channel_id>"}'
curl -sS -X POST ".../raven_chat_bridge.library_actions.save_library_selection" -H "Authorization: token <k>:<s>" -d '{"channel_id":"<parent_channel_id>","course_id":"<course_id>"}'

# 4) إرسال السؤال = رسالة Raven عادية في القناة (واجهة Raven القياسية لإرسال رسالة نصية)

# 5) بعد بطاقة ready: فتح الإجابة
curl -sS -X POST ".../raven_chat_bridge.vault.view_answer" -H "Authorization: token <k>:<s>" -d '{"vault_id":"<answer_id>"}'
```
القيم الفعلية (`<site>` staging أو الإنتاج، ومفاتيح الطالب الاصطناعي على staging) تُسلَّم خارج هذه الوثيقة.
