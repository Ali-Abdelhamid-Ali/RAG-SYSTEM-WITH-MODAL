# التحقق من أسباب مشكلات الـeval (الإنتاج `45c297b`، 2026-11-08)

قراءة فقط: سجلات `dispatcher`/`gateway`/`api`، و`rag_chat_jobs` و`rag_mobile_assistant_turns` بـSQL للقراءة فقط، والكود المحلي. لم نستدعِ أي model.
ملاحظة: `request_id` في الـeval هو الخاص بالموبايل، ويربطه بالـjob `rag_mobile_assistant_turns.job_id`. ولا `a34decc` ولا الـregeneration منشوران على أي remote ولا على الإنتاج (`/opt/rag-assistant/current` → `45c297b`).
التصنيف: (أ) ميزة ناقصة، (ب) bug، (ج) سلوك الموديل، (د) إعداد أو تشغيل.

## 1. صورة مخترعة: `65672de0` (job `fbbd23c6`) — التصنيف (ج) ومعه (أ)
- السجل: `turn_analyzed_study_question`، أي أن التحليل نجح (`raven_job_service.py:2641`). الـselection بلا `images`، فـ`images_attached=0`.
- `_turn_route` (`raven_job_service.py:862-877`) يرجع `attachment_missing` فقط لو `refers_to_attachment=true`. والرد خرج من الموديل (`outcome=outside_sources`، `prompt_version=…-v9`، `source_count=0`)، **فالموديل أرجع `refers_to_attachment=false`**.
- القيمة نفسها غير مسجّلة: الـmetric يسجّل `turn_type` فقط. هذه فجوة في الـobservability (أ).
- في نفس المحادثة، الدوران 1 و2 («بص على الصورة دي…» و«What do you see in this X-ray?») وصلا لـ`IMAGE_NOT_ATTACHED` صح. الصياغة «الأشعة اللي بعتها» فلتت من الـclassifier.
- خط الدفاع الثاني فشل كذلك: الـsystem كان `STUDY_INTENT+GENERAL+STYLE` (`retrieval_context.py:2051-2053`)، و`STYLE` فيه بالفعل «لو الصورة مش مرفقة قول إنها ما وصلتش» (`style.py:19-21`). رغم ذلك رد الموديل «لا، الأشعة غير طبيعية». هذا يطابق ما عرفناه في 2026-11-05: MedMO يتجاهل الـsystem prompt.

## 2. الوقف بعد المقدمة — التصنيف (ج)، والـdetector فيه فجوة (أ)
| request | الإجابة | finish_reason | completion_tokens | prompt |
|---|---|---|---|---|
| `acc480c9` | «…وهي كالتالي:» | stop | 19 | `raven-native-answer-v2` (plain) |
| `c5b77336` | «عضلات العين الخارجية هي:» | stop | 8 | plain، أول دور بلا history |
| `cd5aa519` | «…pupil control are:» | stop | 14 | plain |
| `11795cfd` | «…can regenerate are» | stop | 11 | plain |
- الموديل أصدر EOS بنفسه. لا يوجد post-processing قصّ النص:
  - `answer_content` = نص الموديل + footer فقط.
  - `truncate_loop` يحتاج 3 تكرارات لـ8-gram (`compose.yml`: `LOOP_NGRAM_WORDS=8`، `MIN_REPEATS=3`)، وهذا مستحيل في ≤19 token.
  - الـbidi يضيف علامات اتجاه فقط.
  - لا regeneration في الإنتاج: موجود فقط في الـworking tree غير الـcommitted، وغير موجود حتى في `a34decc`.
- الـsampling الفعلي، من `env` الـdispatcher في الإنتاج:
  - `temperature=0` (قيمة الكود الافتراضية، `raven_chat_service.py:523`)؛
  - `repetition_penalty=1.1` (`compose.yml:145`)؛
  - `top_p` و`top_k` و`presence_penalty` و`frequency_penalty` فارغة فلا تُرسَل (`sampling_extras`، `raven_chat_service.py:490-500`)؛
  - `max_tokens=2048`.
- الـdetector المحلي لا يكشف هذه الحالات. شغّلت `degenerate_answer` و`degenerate_history_answer` محليًا على الإجابات الأربع، فرجعت `None` للأربع، لأن `new_word_count` = 7 و1 و4 و1 وكلها ≥ `min_new_words=1`. الإجابة الناقصة ليست empty ولا repetitive ولا echo، ولا يوجد مقياس "مقدمة بلا محتوى".
- فرضية غير مثبتة تحتاج replay مدفوعًا: الـbaseline `1cb0262` (قبل `repetition_penalty=1.1`) فيه early_stop 2 من 43، و`45c297b` فيه 5 من 43.

## 3. نسخ الإجابة المقطوعة: `148bf2a7` («ok»، job `7de65787`) — التصنيف (ج) ومعه (أ)
- «ok» **لم يُحلَّل كسؤال**: السجل `turn_analyzed_social` → `raven-native-social-v1`، وهو مثال social صريح في `turn.py`.
- مسار social يضع `SOCIAL` قبل الـhistory الكامل (`raven_job_service.py:1702-1708`)، فنسخ الموديل آخر رد له حرفيًا («The layers of the cornea that can regenerate are»، 11 tokens).
- في `45c297b` لا يوجد `degenerate_history_answer` أصلًا: العدد صفر في الملف، والفلتر موجود فقط في `a34decc` غير المنشور.
- ولو نُشر `a34decc` لما حذفها، لأن `new_word_count`=4 مقابل سؤالها، والنتيجة `None` بالقياس المحلي. السبب نفس فجوة البند 2.

## 4. الرد بالإنجليزي على «يعني ايه ؟» و«لول وجه مين» — التصنيف (ج) ومعه (أ)
- `c07a8257`: `turn_analyzed_unclear` → `raven-native-clarify-v1`، والرد «What do you mean?». كان أول دور (prompt 135 token، بلا history).
- `e7e7967b`: `turn_analyzed_social` → `raven-native-social-v1`، والرد «Who is the face?». كان في الـhistory رد إنجليزي سابق.
- تعليمة اللغة موجودة: «in the language of that message» (`social.py:17-18` و`:25-26`). لكنها في الـsystem فقط، ولا يُمرَّر في الـuser turn أي حقيقة لغة.
- بالمقارنة، مسار v9 يمرّر `answer_language` في الـuser turn من الكود (`retrieval_context.py:2139`).

## 5. المصطلحات الطبية بالإنجليزي — موجودة في كل مسار نصي، لكن في الـsystem فقط. التصنيف (ج) ومعه (أ)
- مصدر التعليمة: `STYLE` = `STYLE_INSTRUCTION` (`style.py:13-14`).
- مسار plain: `PLAIN_SYSTEM` يضم `STYLE` (`style.py:29-41`)، فالتعليمة تصل.
- مسار v9 بالمصادر وبلا مصادر: `STYLE` يُلحَق كـ`additional_instruction` (`raven_job_service.py:1521-1525`) بالـsystem (`retrieval_context.py:2052-2053`). و`outside.GENERAL` يكررها أيضًا (`outside.py:25-26`).
- تعليمات مشابهة موجودة في `image.SOURCE_FREE_SYSTEM` (`image.py:95-96`) وفي v10 (`answer.py:159-162`).
- `SOURCED_AR` نفسه لا يذكرها، وسطر الـuser يقول فقط «in Arabic» (`answer.py:115`، `retrieval_context.py:2139`). والموديل يتبع الـuser turn.
- لا توجد في social/clarify.
- ملاحظة جانبية: `SOURCED_AR` نص عربي، وهذا يخالف ما في CLAUDE.md من أن «Prompts are English only».

## 6. الزمن 125–190 ثانية — **ليس GPU ولا تزاحم**. التصنيف (د): حد المعدل لطالب الاختبار
- زمن الـjobs نفسها 0.5–3 ثوانٍ لكل الأسئلة. أمثلة (accepted → completed):
  - `734bc0dd` (job `b860921a`): 14:04:04.1 → 14:04:06.9؛
  - `6cad2114`: 14:07:15.0 → 14:07:17.1؛
  - `11795cfd`: 14:09:46.0 → 14:09:47.5؛
  - `99856beb`: 14:18:31.2 → 14:18:32.8.
- التأخير كله قبل إنشاء الـjob: الـapi أعاد **15 × HTTP 429** بين 14:01:58 و14:17:28.
- `assistant_eval.py:56,164-173` ينتظر `Retry-After` ويعيد الطلب، ويحسب الانتظار داخل `seconds`.
- الحد 10 أسئلة لكل 300 ثانية لكل طالب. والـaccepts جاءت دفعات من 10 تمامًا: 13:58–14:01:52، ثم 14:04–14:07:36، ثم 14:09:45–14:13:14، ثم 14:15:21–14:18:54.
- السؤال الأول وحده (`207b5bda`، 186 ثانية، job `57585f1d`، `attempts=10`) كان cold start حقيقيًا:
  - 8 claims بحالة `pending` بين 13:58:22 و14:00:50، بفواصل backoff 5، 7، 15، 30، 30… ثانية (`answer_queue_wait.py:175-196`)؛
  - claim في 14:01:20.9 بـ`queue_delay_ms=179835`؛
  - الـGPU كان جاهزًا بين 14:01:04 و14:01:20، فالـbackoff بحد 30 ثانية أضاف حتى 30 ثانية.

## 7. الـ503 قبل جاهزية الـGPU (13:55–14:40) — الـdispatcher لا يرسل embeddings قبل الـreadiness. التصنيف (د): أداة تشخيص
- `query_embedding` في الـdispatcher: 14 بداية و14 نجاحًا و**0 فشل**.
- `HybridEmbeddingUnavailable` اليوم ظهر مرة واحدة فقط: library-worker في 11:21:05Z (job `063ebf2a`)، خارج الفترة.
- الـgateway سجّل 11 × 503 و1 × 504 بين 13:58 و14:01:
  - 8 منها readiness probes من الـdispatcher، وتوقيتها يطابق claims الـjob `57585f1d` بفارق ≤16 ms؛
  - 4 (مدة كل منها ~20 ثانية: 13:59:12، 13:59:48، 14:00:29، و14:01:04 بـ504) من **`QUALITY-WHO-PROBE-20261108.py`**. السكربت يستدعي `assembler.prepare` مباشرة دون readiness، ويعيد بعد `sleep(15)` (`:72-85`)؛ في الـjsonl 4 أسطر `{"waiting": "LibraryRetrievalUnavailable"}`، ودورة 15 + 20 ثانية تساوي الفارق ~35 ثانية بين الأخطاء.
- 14:28–14:30: 26 × 503 و4 readiness `ReadTimeout`، والـGPU كان قد نام. آخر طلب كان 14:18:55، و`scaledown` = 300 ثانية. لم يكن هناك أي job طالب، والأرجح أنها محاولة `EARLY-STOP-REPLAY` (أُنشئ ملفها فارغًا في 14:27:45Z).
- سلوك الكود:
  - `_defer_for_cold_model` (`raven_job_service.py:3802-3833`) يسأل الـreadiness قبل أي history أو retrieval أو model (`:1419-1425`، `:1505`)، ويؤجل الـjob فقط عند `starting`.
  - أي حالة غير `starting` (`unknown` أو `unreachable`) تمر. لو ردّ الـembedding بعدها بـ503 يُعامَل كـ`model_cold_start` وينتظر (`answer_queue_wait.py:18-22`، `raven_job_service.py:4661-4695`).
  - الـgateway يعيد المحاولة على 503 حتى 20 ثانية (`app.py:496-580`، `compose.yml:478` `GATEWAY_COLD_START_RETRY_BUDGET_SECONDS="20"`).
