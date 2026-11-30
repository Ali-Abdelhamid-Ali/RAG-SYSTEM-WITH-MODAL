أهلًا، وشكرًا على الأسئلة الواضحة. هنا العقد كامل، والمطلوب من التطبيق، والمطلوب منكم.
(تحديث 2026-11-04: قائمة المقررات، وقائمة الفصول والدروس (2.10) بحالات الخطأ، ونوع مصدر ملف الطالب، وأرقام الفصل والدرس في المصادر.)

**مرجع الإصدار المنشور:** `1cb02628aaea11b1b7c2b532a9793fc096177ede` (`1cb0262`)، اترفع 2026-11-04 الساعة 21:06 UTC.

## 0. الصورة العامة
- **شاشة المساعد في التطبيق بتكلّم خدمتنا مباشرة** عن طريق API واحد: `/v1/assistant/*`.
  - خدمتنا هي اللي بتتأكد من الطالب ومن تسجيله في المقرر عن طريق Frappe.
  - التطبيق مش محتاج يستدعي `eye_college.api.assistant.*`، ولا يحوّل أي سؤال لـRaven.
  - لو الخدمة مش متاحة، **يتمنع الإرسال** وتظهر رسالة إن المساعد مش متاح.
- **البيئة:** الإنتاج `https://motc.albasarcamp.org`. مفيش staging.
- **الـbase URL:** `https://motc.albasarcamp.org/assistant-api`
  - ده مسار proxy على الـBench بيوصل لخدمتنا الداخلية، وهنبلّغكم أول ما يشتغل.
  - كل المسارات تحت `{base}/v1/assistant/` بالظبط، ومش Frappe RPC.

## 1. المصادقة
- كل طلب لازم يكون فيه الهيدر ده: `Authorization: Bearer <access_token>`.
  - ده نفس الـ`access_token` اللي التطبيق بياخده من OAuth بتاع `eye_college_mobile` (code + PKCE).
  - **مفيش أي مفتاح**، ومفيش اسم طالب ولا إيميل في الـbody. الهوية بتتاخد من الـtoken بس.
- لو جه `401`:
  1. التطبيق يعمل refresh مرة واحدة.
  2. يعيد نفس الطلب مرة واحدة.
  3. لو رجع `401` تاني، يطلب من الطالب يسجّل دخول من جديد.
- الـtoken مايتكتبش في أي log.

## 2. العناوين (10)

| العملية | الطلب |
|---|---|
| تفعيل الشاشة | `GET {base}/v1/assistant/status` |
| المقررات المتاحة للطالب | `GET {base}/v1/assistant/courses` |
| فصول ودروس مقرر | `GET {base}/v1/assistant/courses/{course}/lessons` |
| سؤال (نص، أو نص مع صور) | `POST {base}/v1/assistant/ask` |
| متابعة سؤال | `GET {base}/v1/assistant/turns/{request_id}?conversation_id=` |
| السجل | `GET {base}/v1/assistant/turns?course=&conversation_id=&limit=&before=` |
| محادثات المقرر | `GET {base}/v1/assistant/conversations?course=&limit=&before=` |
| رفع ملفات الطالب | `POST {base}/v1/assistant/files` |
| ملفات الطالب | `GET {base}/v1/assistant/files?course=&limit=&before=` |
| حذف ملف | `DELETE {base}/v1/assistant/files/{file_id}` |

### 2.1 `ask` بالنص (JSON)
```json
{"course": "<LMS Course name>", "question": "...", "lesson": "<LMS Lesson name أو احذف الحقل>", "mode": "answer", "request_id": "<UUIDv4>"}
```
- **`course`:** مطلوب. هو `name` بتاع `LMS Course`، وبيتاخد بالظبط من `GET /v1/assistant/courses` (القسم 2.9).
- **`lesson`:** اختياري.
- **`question`:** من 1 لـ4000 حرف.
- **`mode`:** بيتبعت `"answer"`.
- **`request_id`:**
  - UUIDv4 جديد لكل سؤال، والتطبيق بيحفظه مع السؤال. هو مفتاح الـpolling.
  - لو نفس الطلب اتبعت تاني بنفس الـ`request_id`، بيرجّع نفس السؤال، ومابيتحسبش سؤال جديد.
- **أي حقل زيادة بيرجّع `417`.** وأقصى حجم للـbody هو 32KB.
- **الانتظار:** الخدمة بتستنى الإجابة لحد 20 ثانية. لو الإجابة ماخلصتش، بترجع `status = "request_in_progress"`. خلّوا الـtimeout عندكم 60 ثانية.

### 2.1.1 اختيار مادة المحادثة: تاب الاختيار (إضافة اختيارية)
التاب ده في التطبيق، والتطبيق بيبعت **الاختيار الحالي مع كل سؤال**. والطالب يقدر يغيّره في أي وقت، والتغيير بيتطبّق من السؤال اللي بعده. تاريخ المحادثة بيفضل واحد للمحادثة (القسم 2.1.2).
```json
{"course": "...", "question": "...", "mode": "answer", "request_id": "<UUIDv4>",
 "material": "selection", "lessons": ["<LMS Lesson name>", "..."], "files": ["<file_id>", "..."]}
```
| `material` | معناه |
|---|---|
| `course` (الافتراضي لو مااتبعتش) | المقرر كله: كتبه، وملفات الطالب نفسه |
| `selection` | **الدروس والملفات المختارة بس**. لازم يبقى فيه درس أو ملف واحد على الأقل |
| `none` | **الموديل لوحده:** من غير بحث ومن غير مصادر (`citations: []`)، ومن غير صور |

- **`lessons`:** قيم `lesson` من `GET /v1/assistant/courses/{course}/lessons` (القسم 2.10)، وهي أسماء `Course Lesson` الداخلية في الـLMS. لحد 50 اسم.
- **`files`:** قيم `file_id` من `GET /v1/assistant/files`، وبتكون ملفات الطالب نفسه بس. لحد 20 ملف.
- **الطلبات القديمة مابتتأثرش:** الحقل `lesson` (درس واحد) لسه شغال، ولو اتبعت لوحده بيتعامل كأنه `material: selection` بالدرس ده.
- **ملف مش بتاع الطالب، أو ملف مش في المقرر ده:** بيرجّع `417`.
- **إعادة نفس `request_id` باختيار مختلف:** بترجّع `417`.
- **المكتبة متفهرسة من قبل:** الاختيار بيحدد مكان البحث بس، ومفيش أي انتظار إضافي.
- **مع الصور (`multipart`):** `material` حقل عادي، و`lessons` و`files` بيتكرروا (حقل واحد لكل قيمة).

### 2.1.2 محادثات منفصلة في نفس المقرر: `conversation_id` (إضافة اختيارية، 2026-11-05)
زي «الخيوط» (threads) في Raven: الطالب يقدر يفتح **محادثة جديدة** في نفس المقرر، ولكل محادثة تاريخ لوحدها، والموديل مابيشوفش أسئلة المحادثات التانية.
```json
{"course": "...", "question": "...", "mode": "answer", "request_id": "<UUIDv4>", "conversation_id": "<UUIDv4>"}
```
- **`conversation_id`:** UUIDv4 بيعمله التطبيق لما الطالب يضغط «محادثة جديدة»، ويبعته مع كل سؤال في المحادثة دي. أي قيمة مش UUIDv4 بترجّع `417`.
- **من غير `conversation_id`:** السؤال بيروح لمحادثة المقرر الافتراضية، بالظبط زي قبل كده. يعني التطبيق الحالي مش محتاج يغيّر حاجة.
- **السجل لمحادثة واحدة:** `GET {base}/v1/assistant/turns?course=<LMS Course>&conversation_id=<UUIDv4>` (لازم `course` معاه، وإلا `417`). من غير `conversation_id` بيرجع كل أسئلة المقرر (كل المحادثات) زي قبل كده. والرد فيه حقل `conversation_id` (أو `null`).
- **متابعة سؤال جوه محادثة:** `GET {base}/v1/assistant/turns/{request_id}?conversation_id=<UUIDv4>` اختياري؛ لو السؤال مش من المحادثة دي بيرجّع `404`.
- **نفس `request_id` في محادثة تانية:** بيرجّع `417` (ده سؤال تاني، محتاج `request_id` جديد).
- **الخادم مابيحفظش قايمة المحادثات:** التطبيق بيحفظ الـ`conversation_id` بتاع كل محادثة (واسمها لو حابين) عنده.
- **مع الصور (`multipart`):** `conversation_id` حقل عادي.

### 2.2 `ask` مع صور (`multipart/form-data`)
- **الحقول النصية:** نفس اللي فوق (`course`، `question`، `lesson`، `mode`، `request_id`، `conversation_id`)، لكن كـform fields.
- **الصور:** **لحد 4 أجزاء** اسمها `image`، بترتيب الإرسال.
  - **الصيغ:** PNG أو JPEG أو WebP أو BMP أو TIFF أو GIF أو **DICOM** (`.dcm`).
  - **الحجم:** لحد 25MB للصورة الواحدة.
- **خمس صور أو أكتر، أو ملف مش صورة:** بيرجّع `417` قبل ما يتعمل أي سؤال.
- **الصورة بتتمسح من عندنا بعد الإجابة.**
- **مثال (cURL):**
  `curl -H "Authorization: Bearer $T" -F course=... -F question="صف الصورة" -F mode=answer -F request_id=<uuid> -F image=@xray.jpg {base}/v1/assistant/ask`
- **تنبيه:** تفسير الصور «تعليمي»، ومش قراءة طبية. اعرضوا التنبيه اللي بييجي في أول الإجابة زي ما هو.

### 2.3 شكل الرد الناجح (نفس الشكل في `ask` و`turns/{request_id}`)
```json
{"message": {"data": {
  "status": "answered",
  "question": "What makes the cornea transparent?",
  "answer": "The cornea is transparent {{1}} and avascular {{2}}.",
  "citations": [
    {"type": "published_course_lesson", "file_id": null, "number": 1, "course": "...", "lesson": "...",
     "title": "Anatomy and Physiology 2e", "page": "ص 44", "chapter_number": 2, "lesson_number": 3, "excerpt": null},
    {"type": "student_file", "file_id": "6b1f…", "number": 2, "course": "...", "lesson": null,
     "title": "my-notes.pdf", "page": "ص 3–4", "chapter_number": null, "lesson_number": null, "excerpt": null}
  ],
  "course": "...", "lesson": null, "search_truncated": false,
  "message": "تمت الإجابة من مصادر المقرر.",
  "turn_id": "...", "request_id": "...", "created_at": "2026-11-03T11:46:10+00:00", "expires_on": null
}, "meta": {"server_time": "2026-11-03T11:50:02+00:00"}}}
```
- **`question` (إضافة 2026-11-05):** نص سؤال الطالب زي ما اتبعت بالظبط، عشان التطبيق يرسم المحادثة من السجل. موجود في `ask` و`turns/{request_id}` و`turns`، وبييجي `null` بس لو السؤال مش متاح (سؤال اتسجّل والإجابة لسه مااتعملتش).
- **`answer` نص عادي.**
  - `{{n}}` بيشاور على العنصر اللي `number` بتاعه `n` جوه `citations`، وده نفسه `citations[n-1]`.
  - الأرقام بتمشي بترتيب أول استشهاد في النص، والكتاب والصفحة لو اتكرروا بياخدوا نفس الرقم.
  - التطبيق يعرض `{{n}}` زي ما هي، أو يحوّلها لرابط أو رقم صغير.
- **`page`:** مكان المعلومة في الكتاب، زي `"ص 44"` أو `"ص 44–45"` أو `"شريحة 3"`. بتيجي `null` لو الملف نصي ومالوش صفحات.
- **الإجابة العربي** ممكن يكون فيها علامات اتجاه Unicode مش ظاهرة: `U+2066` و`U+2069` و`U+200F`.
  - **ماتشيلوهاش.**
  - اعرضوا النص بـ`TextDirection` حسب اللغة، أو سيبوا الاتجاه تلقائي.
- **`lesson` في المصادر:** هو نفس `Course Lesson.name`، يعني نفس قيمة `lesson` في القسم 2.10. وده اللي بتطابقوا بيه قبل ما تفتحوا الدرس.
- **`type`:** نوعين بس، وكل العناصر ليها نفس الحقول:
  - **`published_course_lesson`:** مصدر من مواد المقرر.
    - `file_id` قيمته `null`.
    - `chapter_number` و`lesson_number` هما ترتيب الفصل والدرس في المقرر (`idx` في الـLMS)، يعني نفس اللي `get_lesson(course, chapter_number, lesson_number)` بياخده لفتح الدرس.
    - ممكن ييجوا `null` لو الكتاب مش مربوط بدرس؛ في الحالة دي اعرضوا `title` و`page` بس.
  - **`student_file`:** ملف رفعه الطالب نفسه.
    - `file_id` هو نفس `file_id` اللي في `GET /v1/assistant/files`، و`title` اسم الملف.
    - `lesson` و`chapter_number` و`lesson_number` قيمتهم `null`.
    - الفتح: افتحوا العنصر ده من قايمة «ملفاتي» بالـ`file_id`. الملف أصلًا عند الطالب، ومفيش endpoint تحميل من عندنا.
    - مابيظهرش أبدًا لأي طالب غير صاحبه.
- **`excerpt`** بيرجع `null` حاليًا. اعرضوا `title` و`page` كحد أدنى.
- **`message`:** جملة ثابتة للطالب، وتنفع تتعرض في أي حالة.

### 2.4 الـ`status` ومعناه
- **`request_in_progress`:** الحالة الوحيدة اللي التطبيق يكمّل فيها الـpolling.
- **أي `status` تاني نهائي:**

| status | يعرض إيه |
|---|---|
| `answered` | `answer` و`citations` |
| `no_sources` | `message`. ولو `answer` مش `null`، تبقى دي إجابة من المعرفة العامة ومش من المقرر، فاعرضوها معاها تنبيه |
| `search_incomplete`, `no_answer`, `provider_unavailable`, `provider_invalid` | `message`، ومعاها زر «حاول تاني»، وده بيبعت سؤال **جديد** بـ`request_id` جديد |
| `invalid_request` | `message` بس |

الحالات `answer_partial` و`privacy_blocked` و`retention_unconfigured` موجودة في العقد، بس مش بتطلع حاليًا.

### 2.5 الـpolling (المطلوب من التطبيق بالظبط)
1. **لو `ask` رجّع `request_in_progress`:** ابعتوا `GET {base}/v1/assistant/turns/{request_id}` كل 3 ثواني.
2. **طلب واحد بس في نفس الوقت.**
3. **وقّفوا الـpolling في الحالات دي:**
   - حالة نهائية؛
   - 9 دقايق من وقت الـ`ask` (الخدمة بتنهي أي سؤال بعد 8 دقايق بحالة نهائية)؛
   - الطالب خرج من الشاشة؛
   - الحساب اتغيّر.
4. **لو الـpolling وقف بسبب المهلة:** اعرضوا «المساعد بياخد وقت أطول من المعتاد، جرّب تاني بعد شوية»، **ومتبعتوش `ask` تاني لوحده**.
5. **التعامل مع الأخطاء:**
   - `429` أو `503`: استنوا عدد الثواني اللي في `Retry-After` وكمّلوا.
   - `401`: refresh مرة واحدة.
   - `404`: وقّفوا.
   - خطأ شبكة: كمّلوا في المحاولة الجاية.
6. **أول سؤال بعد فترة هدوء ممكن ياخد لحد 5 دقايق**، لأن خادم الإجابة بيصحى من النوم. اعرضوا `message` اللي في الرد طول الوقت ده: وهو بيصحى بيبقى «النموذج يستيقظ الآن، وقد يستغرق ذلك حتى 5 دقائق…» (2026-11-05)، وغير كده «جارٍ تجهيز الإجابة. تابع الطلب بنفس request_id.». الـ`status` نفسه بيفضل `request_in_progress` في الحالتين.

### 2.6 السجل
- **الطلب:** `GET {base}/v1/assistant/turns?course=<LMS Course>&limit=20`.
- **الترتيب:** الأحدث بيرجع الأول.
- **`limit`:** من 1 لـ50.
- **`course`:** اختياري.
- **`conversation_id`:** اختياري، ومعاه لازم `course` (القسم 2.1.2).
- **الرد:** `{"turns": [<نفس شكل 2.3>...], "course", "conversation_id", "limit", "before", "next_before"}`.
- **مثال:**
```json
{"message": {"data": {
  "turns": [
    {"status": "answered", "question": "And what about its blood supply?", "answer": "...", "citations": [...],
     "course": "...", "lesson": null, "search_truncated": false, "message": "...", "turn_id": "...",
     "request_id": "...", "created_at": "2026-11-05T10:02:41+00:00", "expires_on": null},
    {"status": "answered", "question": "What makes the cornea transparent?", "answer": "...", "...": "..."}
  ],
  "course": "...", "conversation_id": null, "limit": 20, "before": null, "next_before": null
}, "meta": {"server_time": "2026-11-05T10:03:00+00:00"}}}
```
- **رسم المحادثة:** كل عنصر فيه السؤال (`question`) والإجابة (`answer`). الترتيب من الأحدث للأقدم، فاعكسوه للعرض.
- **الصفحة اللي بعدها:** ابعتوا `before=<next_before>`. لما `next_before` تبقى `null` يبقى مفيش صفحات تانية.

### 2.6.1 محادثات المقرر (2026-11-05)
قايمة المحادثات اللي الطالب فتحها في مقرر واحد (القسم 2.1.2)، علشان التطبيق يعرضها ويرجع لأي واحدة منها.
- **الطلب:** `GET {base}/v1/assistant/conversations?course=<LMS Course>&limit=20`.
- **`course`:** إجباري. من غيره، أو لو مش اسم صالح: `417`.
- **`limit`:** من 1 لـ50 (الافتراضي 20). غير كده: `417`.
- **الترتيب:** آخر نشاط الأول.
- **المحادثة الأساسية** (الأسئلة اللي اتبعتت من غير `conversation_id`) بتظهر بـ`"conversation_id": null`.
- **كل عنصر:**
  - `conversation_id`: نفس الـUUID اللي التطبيق بعته في `ask`، أو `null` للمحادثة الأساسية؛
  - `first_question`: أول سؤال في المحادثة، تقدروا تستخدموه كعنوان ليها (ممكن يبقى `null` لو السؤال لسه ما اتقبلش)؛
  - `last_activity_at`: وقت آخر سؤال فيها؛
  - `turn_count`: عدد الأسئلة فيها.
- **مثال:**
```json
{"message": {"data": {
  "conversations": [
    {"conversation_id": "5d0c6a2e-7f53-4a8e-9a43-6a0f1d2b7c11", "first_question": "Which diuretic is first line?",
     "last_activity_at": "2026-11-05T10:12:03+00:00", "turn_count": 2},
    {"conversation_id": null, "first_question": "What makes the cornea transparent?",
     "last_activity_at": "2026-11-05T09:40:15+00:00", "turn_count": 5}
  ],
  "course": "assistant-canary", "limit": 20, "before": null, "next_before": null
}, "meta": {"server_time": "2026-11-05T10:13:00+00:00"}}}
```
- **الصفحة اللي بعدها:** ابعتوا `before=<next_before>`. قيمته `conversation_id` لآخر عنصر في الصفحة، أو `default` لو آخر عنصر هو المحادثة الأساسية. لما `next_before` تبقى `null` يبقى مفيش صفحات تانية. قيمة `before` مش من محادثات الطالب في المقرر: `417`.
- **فتح محادثة:** `GET {base}/v1/assistant/turns?course=<LMS Course>&conversation_id=<id>` (القسم 2.6)، ومن غير `conversation_id` للمحادثة الأساسية.
- **مفيش طلب بيتحسب على حد الأسئلة.** القايمة قراية بس.

### 2.7 ملفات الطالب
الطالب يقدر يرفع ملفاته في مقرر. الملفات دي بتتفهرس، وبعدها أي سؤال على المقرر كله بيدوّر فيها مع كتب المقرر، وبتظهر في `citations` بعنوانها. **ومحدش غير الطالب صاحبها بيشوفها.**
- **رفع ملفات:**
  - **الطلب:** `POST {base}/v1/assistant/files` بـ`multipart/form-data`.
  - **الحقول:** `course`، و`request_id` (UUIDv4)، و`file` من 1 لـ5 مرات.
  - **الأنواع المقبولة:** PDF أو DOCX أو PPTX أو TXT.
  - **الحجم:** لحد 50MB للملف الواحد.
  - **الرد:** `202` وفيه `{"course", "request_id", "files": [{"file_id", "filename", "content_type", "size_bytes", "status": "processing", "created_at"}]}`.
  - إعادة نفس الطلب بنفس الـ`request_id` مابتفهرسش الملف مرتين.
- **قايمة ملفاتي:**
  - **الطلب:** `GET {base}/v1/assistant/files?course=<LMS Course>&limit=20`.
  - **الترتيب:** الأحدث الأول.
  - **الصفحة اللي بعدها:** ابعتوا `before=<next_before>` زي ما بييجي بالظبط (opaque cursor).
  - **حالة كل ملف:** واحدة من `processing` و`ready` و`failed` و`deleting`. اعملوا refresh للقايمة كل 10 ثواني طول ما فيه ملف حالته `processing`.
- **حذف ملف:**
  - **الطلب:** `DELETE {base}/v1/assistant/files/{file_id}`.
  - **الرد:** `202` ومعاه `status = "deleting"`.
  - **ملف مش بتاع الطالب:** بيرجّع `404`.

### 2.8 الـstatus (تفعيل الشاشة)
- **الطلب:** `GET {base}/v1/assistant/status`، ومحتاج Bearer الطالب.
- **الرد:** `{"message": {"data": {"assistant_grounded": true}, "meta": {...}}}`.
- **التعامل مع الرد:**
  - `true`: الشاشة تبقى مفعّلة.
  - `false`، أو أي خطأ: الشاشة تبقى مقفولة، ويظهر «المساعد غير متاح حاليًا».
- **التوقيت:** اقروه لما الشاشة تتفتح.

### 2.9 المقررات المتاحة (قائمة الاختيار)
- **الطلب:** `GET {base}/v1/assistant/courses`، ومحتاج Bearer الطالب.
- **الرد:**
  ```json
  {"message": {"data": {"courses": [
    {"course": "<LMS Course name>", "title": "طب العيون 1", "chapter_count": 4}
  ]}, "meta": {"server_time": "..."}}}
  ```
- **اللي بيرجع:** المقررات اللي الطالب مسجّل فيها، وفيها مادة جاهزة للبحث، يعني كتب المقرر أو ملف رفعه الطالب وجاهز. الترتيب بالعنوان.
- **`course`:** اسم المقرر في الـLMS بالظبط. ابعتوه زي ما هو في `ask` و`turns` و`files`.
- **`title`:** اللي يتعرض للطالب. إحنا اللي بنحدده، وبيطابق عنوان المقرر في الـLMS، إلا لو إدارة المساعد غيّرت اسم العرض.
- **قايمة فاضية:** لو الطالب مش مسجّل في أي مقرر فيه مادة.
- **التوقيت:** اقروها لما شاشة المساعد تتفتح. المواد الجديدة في الـLMS بتتضاف مرة كل يوم.

### 2.10 فصول ودروس المقرر (لتاب الاختيار)
- **الطلب:** `GET {base}/v1/assistant/courses/{course}/lessons`، و`course` هو قيمة `course` من القسم 2.9 (مع URL encoding).
- **الرد:**
  ```json
  {"message": {"data": {"course": "assistant-canary", "chapters": [
    {"chapter": "1815 Assistant Canary Chapter", "title": "Assistant Canary Chapter", "chapter_number": 1,
     "lessons": [{"lesson": "1816 Assistant Canary Lesson", "title": "Assistant Canary Lesson",
                  "lesson_number": 1, "has_material": true}]}
  ]}, "meta": {"server_time": "..."}}}
  ```
- **الترتيب:** بنفس ترتيب الـLMS. `chapter_number` و`lesson_number` هما `idx` في الـLMS، نفس اللي بيفتح الدرس.
- **`lesson`:** القيمة اللي بتتبعت في `lessons` في `ask`، وهي نفس الاسم المتفهرس عندنا.
- **`title`:** اللي يتعرض للطالب.
- **`has_material`:** `true` لو الدرس فيه مادة جاهزة للبحث. الدرس اللي قيمته `false` اعرضوه مقفول في التاب، لأن اختياره مش هيرجّع مصادر.
- **حالات الخطأ** (بشكل Frappe: `exc_type` و`_server_messages`):

  | HTTP | `exc_type` | متى | التطبيق يعمل إيه |
  |---|---|---|---|
  | `401` | `AuthenticationError` | من غير token، أو token غلط أو منتهي | refresh مرة واحدة، وبعدين يعيد الطلب مرة واحدة |
  | `404` | `DoesNotExistError` | المقرر مش من مقررات الطالب المتاحة، أو مش موجود، أو الحساب مش حساب طالب. الرد واحد في الحالات دي كلها، علشان مايكشفش أي حاجة عن مقرر تاني | يعيد قراية `courses`، ويشيل المقرر من الاختيار |
  | `417` | `ValidationError` | اسم المقرر في الرابط مش اسم صالح، زي حروف تحكم أو أطول من 140 حرف | خطأ برمجي، يتسجّل |
  | `429` | `TooManyRequestsError` | محاولات دخول فاشلة كتير من نفس العنوان | يستنى `Retry-After` |
  | `503` | `ServiceUnavailableError` | المكتبة أو Frappe مش متاحين دلوقتي | يستنى `Retry-After` ويعيد |
- **مفيش طلب بيتحسب على حد الأسئلة.** القايمة قراية بس، ومش بتشغّل الموديل.

## 3. الأخطاء (بشكل Frappe على كل `/v1/assistant/*`)
- **الـbody:** `{"exc_type": "...", "_server_messages": "[\"{\\\"message\\\": \\\"...\\\"}\"]"}`.
- **نص الرسالة بالإنجليزي:** اعرضوا للطالب نص بلغته عندكم حسب `exc_type`.
- **رد مش JSON:** لو جه رد مش JSON (مثلًا من الـproxy)، اعتبروه `503`.

| HTTP | exc_type | المعنى | التطبيق يعمل إيه |
|---|---|---|---|
| 401 | AuthenticationError | الـtoken مش موجود، أو غلط، أو منتهي | refresh مرة واحدة، وبعدين يعيد مرة واحدة |
| 403 | PermissionError | الطالب مش مسجّل في المقرر | يعرض الرسالة |
| 404 | DoesNotExistError | السؤال أو الملف مش موجود للطالب ده، أو مسار غلط | يوقف |
| 405 / 417 | ValidationError | method أو body أو باراميتر أو ملف غلط | خطأ برمجي أو ملف مرفوض. يتسجّل ويعرض «الملف/الطلب غير مقبول» |
| 429 | TooManyRequestsError | أكتر من 10 أسئلة في 5 دقايق (من 2026-11-05 بتتحسب أسئلة الطالب في Raven والتطبيق مع بعض)، أو محاولات دخول فاشلة كتير | يستنى `Retry-After` |
| 500 | ServerError | خطأ غير متوقع عندنا | يعرض «حاول تاني» |
| 503 | ServiceUnavailableError | الخدمة مش متاحة دلوقتي | يستنى `Retry-After` ويعيد |

## 4. المطلوب من مسؤول الـBench (الجامعة)
- **الـproxy:** أي طلب على `/assistant-api/v1/assistant/*` يروح لـ`https://100.84.70.7:8443/v1/assistant/*`.
  - **https** مش http.
  - الشهادة من CA داخلي بتاعنا، وهنبعته ليكم لو هتفعّلوا التحقق منها.
  - البادئة `/assistant-api` تتشال من المسار قبل التوجيه.
  - **أي مسار تاني يترفض.**
- **إعدادات nginx:**
  - `client_max_body_size 260m`، علشان الملفات (5 × 50MB) والصور (4 × 25MB)؛
  - `proxy_read_timeout 120s`؛
  - `proxy_request_buffering off` للرفع، ده اختياري.
- **IP الطالب الحقيقي** يتبعت في `X-Forwarded-For`.

## 5. المطلوب منكم
1. **تأكيد إنكم هتنفذوا الأقسام 1 و2 و3 بالشكل ده.**
2. **موعد متوقع لنسخة اختبار**، وفيها:
   - الـbase URL؛
   - الـpolling؛
   - الـstatus؛
   - الصور؛
   - الملفات.
3. **رقم النسخة ونوع البناء**، وإزاي ننزّله.
4. **الاختبار هيكون على الإنتاج** بحساب الطالب التجريبي، في مقرر منشور. وهنبلّغكم أول ما الـproxy يشتغل.
