# الخطة التقنية التفصيلية للنسخة الجاية، من البداية لحد ما كل حاجة تشتغل على السيرفر

**التاريخ:** 2026-11-08
**الحالة:** خطة بس، مستنية موافقة المالك.
**الفرع:** `mvp-0.0.2`.
**الإنتاج دلوقتي:** `45c297b`.

**المدخلات:**
- قايمة الاكتشاف (42 بند).
- `design/review/eval/QUALITY-REPORT-20261108.ar.md`
- `VALIDATION-20261108.ar.md`
- `RESEARCH-GENERATION-20261108.ar.md`
- `RESEARCH-RETRIEVAL-20261108.ar.md`
- `EARLY-STOP-*.jsonl`
- `design/review/lms-content/{PLAN-LMS-CONTENT,SOURCES-SUMMARY}-20261108.ar.md`
- تصميم تفصيلي من 3 وكلاء (G وL وO).

**القواعد الثابتة:**
- **CLAUDE.md §11:**
  - modular monolith؛
  - ports؛
  - إعداد typed لكل رقم، وليه اسم env؛
  - schemas؛
  - اختبارات جنب الكود؛
  - من غير أي hard-coding على كلام الطالب.
- **CLAUDE.md §9:** نسخة احتياطية قبل أي تعديل.
- **الإصدار والرفع:** مفيش commit ولا push من غير طلب المالك، ومفيش deploy ولا نداء مدفوع غير في المراحل اللي المالك يحددها.
- **الوكلاء:** ممنوع التحكم في المتصفح، وممنوع `gpt-6-astra`.

---

## الفهرس
- **المرحلة 0:** القرارات والتحضير
- **المرحلة 1:** تثبيت نقطة البداية
- **المرحلة 2:** التنفيذ المحلي (المسارات A وB وC بالتوازي)
- **المرحلة 3:** المسار D (حذف الـdense، وتنضيف الإعدادات، وأداة Qdrant)
- **المرحلة 4:** الدمج والتحقق المحلي الكامل
- **المرحلة 5:** القياس المدفوع قبل الـdeploy
- **المرحلة 6:** المحتوى (محلي، بالتوازي من المرحلة 2)
- **المرحلة 7:** الـdeploy على السيرفر
- **المرحلة 8:** التحقق على السيرفر
- **المرحلة 9:** بعد النجاح
- **الملاحق:** ملكية الملفات، والـmigrations، والإعدادات، والمخاطر، والرجوع، ومعايير القبول

---

## المرحلة 0: القرارات والتحضير
### 0.1 قرارات المالك
كل قرار ليه **افتراضي** بيخلّي الشغل يمشي لحد ما المالك يقرر.

| # | القرار | الافتراضي لو مااتقررش | بيوقف إيه |
|---|---|---|---|
| D1 | صياغة السؤال بالإنجليزي للبحث والـrerank (`search_query_en`)، وده بيعكس قرار 11-02 | بيتبني، والإعداد `question` (الحالي). التفعيل بالقياس وموافقة المالك | تفعيل G7a بس |
| D2 | نداءات GPU وقت الفهرسة: ملخصات (L8) وتصنيف الصفحات الملتبسة بالـLLM (L7) | بيتبنوا مقفولين. التصنيف الهيكلي على الـCPU مفتوح | تفعيل L8، وL7-LLM |
| D3 | OCR للـPDF الممسوح في الـLMS (عكس ق-J) | بيتبني مقفول | تفعيل L9د |
| D4 | ملفاتنا في الـLMS: تتربط بالدرس بس، ولا نعدّل `content` عشان تظهر للطالب؟ | ربط بس (المساعد بيشوفها، والواجهة لأ) | O4 `apply` |
| D5 | حساب كتابة في الـLMS من الجامعة | — | المرحلة 7.8 |
| D6 | استبدال ملف الطالب تلقائيًا بالاسم | استبدال صريح بس | — |
| D7 | تأكيد ترخيص StatPearls بشريًا (وWikipedia مقبول، وCEHJ يدوي) | StatPearls مستبعد لحد ما يتأكد | تنزيل StatPearls |
| D8 | تشغيل «إنجليزي وبعدين عربي» (G6) | مقفول | تفعيل G6 |
| D9 | ميزات 👍/👎، ومسح السجل، وأكتر من مقرر، وفلتر المقررات، والتشغيل الدافي | **خارج النسخة دي** | — |
| D10 | مصدر أشعة تشخيصها معروف | قراية الصور بتفضل من غير قياس | قياس البند 14 |

### 0.2 التحضير
1. **مجلد النسخ الاحتياطي:** `.cache/deleted-archive-20261005/release-20261108/` ومعاه `MANIFEST.tsv`.
2. **نقطة الأساس:**
   ```bash
   make lint-ratchet
   ```
   ونسجّل الرقم (265 دلوقتي).
3. **الحزمة على MariaDB (الأساس):**
   ```bash
   python tools/dev/provision_non_rag_mariadb.py up
   ```
   ```bash
   eval "$(python tools/dev/provision_non_rag_mariadb.py env)"
   ```
   ```bash
   NON_RAG_MARIADB_CONFIRM=synthetic-only make test-mariadb
   ```
   المتوقع: الـ8 أعطال المعروفة بس.

---

## المرحلة 1: تثبيت نقطة البداية (بطلب المالك)
**الهدف:** نبدأ من نقطة مستقرة قبل التغييرات الكبيرة، لأن فيه شغل كتير مش committed.
- **الموجود:** `a34decc` (committed محليًا)، والدفعة 3 (إعادة التوليد) والدفعة 4 (السد الأمني والـguard و`profiles.py`)، ودول مش committed.
- **الخطوة:** commit محلي واحد للدفعتين 3 و4 (من غير `design/review/` ولا `image.png`)، بعد ما الحزمة تعدّي.
- **ليه:** كل مسار متوازي بعد كده بيلمس نفس الملفات (`raven_job_service.py` و`raven_chat_service.py`)، والـcommit بيخلّي الرجوع لأي مسار سهل.

**معيار القبول:** `git status` نضيف من تعديلات الكود، والحزمة على MariaDB = الأساس.

---

## المرحلة 2: التنفيذ المحلي (3 مسارات متوازية)
**التنظيم:**
- **العدد:** 3 وكلاء بحد أقصى في نفس الوقت (سياسة BDC)، ومعاهم المنسّق.
- **الملفات:** كل مسار بيملك ملفاته (الملحق أ). وأي ملف مشترك ليه مالك واحد، والمسارات التانية بتستنى.
- **مكان الشغل:** في نفس الـcheckout (من غير worktrees، لأن الـcommits بطلب المالك)، **ومن غير تداخل في الملفات**.
- **كل بند:** نسخ احتياطي §9، وبعدين التعديل، وبعدين اختبارات الوحدة جنب الكود، وبعدين `make lint-ratchet`.
- **آخر كل مسار:** الحزمة الخاصة بيه، وبعدين تقرير قصير.

### المسار A: التوليد وتحليل الرسالة
**الهدف:** نصلّح الوقف بعد المقدمة، والصور المخترعة، واللغة والمصطلحات، والنسخ من التاريخ، ونجهّز الحقول الجديدة.

#### A1 = G1: `min_tokens` للأسئلة الدراسية
- **الدليل:** `EARLY-STOP-FIX-20261108.jsonl`.
  - بـ`min_tokens=48`: e4 اتحول من 14 لـ57 token، وe3 من 8 لـ129، وe6 من 13 لـ69، وe2 من 14 لـ288.
  - الإجابة القصيرة s1 فضلت زي ما هي (52 و53).
  - التحية s3 طولت (8 لـ49)، **فالإعداد للمسارات الدراسية بس**.
- **الكود:**
  - `scr/integrations/raven_chat_service.py`:
    - إعداد جديد في `RavenChatServiceSettings`: `answer_min_tokens: int`، env `RAVEN_CHAT_ANSWER_MIN_TOKENS`، الافتراضي 0 (مقفول)، والمدى `0..min(512, max_new_tokens-1)`.
    - بارامتر `min_tokens: int | None = None` في `_generate` و`generate_with_telemetry` و`_generate_with_telemetry` و`stream_chat_answer`. لما يبقى > 0 بيضيف `payload["min_tokens"]`. **مش** في `sampling_extras()`، لأنها بتتطبق على كل حاجة.
  - `scr/stores/llm/medmo_chat_model.py`: بيعدّي البارامتر في `_astream` (مسار plain بيبث).
  - `scr/integrations/raven_job_service.py`:
    - في بناء `generation_arguments` (حوالي :1801)، الشرط: `turn_route == "answer"` و`turn_outcome.turn_type ∈ {study_question, follow_up}` و`selected_image is None`.
    - إعادة التوليد وv10 بيورثوه.
    - النداءات المنظمة (التحليل والخطة والملخص) مش بتاخده.
  - `scr/model_telemetry.py`: `RequestParametersSnapshot.min_tokens` بيتسجل.
  - `infrastructure/production/compose.yml`: `RAVEN_CHAT_ANSWER_MIN_TOKENS: ${RAG_CHAT_ANSWER_MIN_TOKENS:-48}`.
- **الاختبارات:**
  - `test/scr/integrations/test_raven_chat_sampling.py`: الحقل بيتبعت بس لما يتمرر، ومش بيوصل `complete_turn_analysis`.
  - `test_raven_job_service.py`: مش بيتبعت في social ولا clarify ولا الصورة، وبيتبعت في study وfollow_up.
  - `test/scr/stores/llm/test_medmo_chat_model.py`: بيعدّي في الـstream.
- **Modal:** مش محتاج. الـgateway والسيرفر بيعدّوه، واتجرب على الإنتاج.
- **القبول:** الاختبارات، وبعدين في المرحلة 5 صفر وقف بعد المقدمة على `EARLY-STOP` والـeval.

#### A2 = G4: الصور والمرفقات
- **الدليل:** `65672de0` («الأشعة اللي بعتها طبيعية ولا لأ؟») رجّع `refers_to_attachment=false`.
- **الكود:**
  - `scr/shared/prompts/turn.py`:
    - تعريف `refers_to_attachment` يتوسّع: «بتتكلم عن صورة أو أشعة أو تقرير الطالب بيقول إنه بعته أو أرفقه، حتى لو FACTS بتقول `images_attached=0`».
    - أمثلة جديدة: «الأشعة اللي بعتها طبيعية ولا لأ؟»، و«Is the scan I sent normal?»، ومثال سلبي «ما هي الأشعة السينية؟».
    - `VERSION` من v2 لـv3 (اسم الـschema نفسه مابيتغيرش، فمش محتاج Modal).
  - `raven_job_service.py` `_analyze_turn` (حوالي :2637): بنسجّل `refers_to_attachment` و`refers_to_selected_material` في الـmetric.
  - `scr/observability.py`: الحقلين يدخلوا `_BOOLEAN_FIELDS` و`_SAFE_FIELDS`.
  - `native_library._PROMPT_VERSIONS`: نضيف v3.
- **ملف قياس:** `tools/dev/turn_analysis_cases.json`، فيه الـ43 من الـeval، ومعاهم 10 صيغ «بعتها»، ومعاهم أمثلة سلبية، ولكل واحد الإجابة المتوقعة.
- **الاختبارات:** `test/scr/shared/prompts/test_turn.py`، و`test_observability.py`، و`test_raven_job_service.py`.
- **القبول:** 10/10 من صيغ «بعتها» بتروح للرد الثابت في المرحلة 5، ومن غير زيادة في التصنيف الغلط.

#### A3 = G2: كشف «الإجابة الناقصة»
- **الكود:**
  - `scr/shared/answer_quality.py`:
    - `DegenerateReason` بياخد `"incomplete"`.
    - `incomplete_answer(finish_reason, output_tokens, settings) -> str | None`: بترجع `incomplete` لما `finish_reason=="stop"` و`output_tokens` معروف وأقل من الحد. **مابتقراش النص.**
    - `degenerate_answer(...)` بياخد `finish_reason` و`output_tokens` اختياري.
    - إعداد `answer_min_complete_tokens`، env `RAVEN_ANSWER_MIN_COMPLETE_TOKENS`، الافتراضي 20، المدى 0..256 (0 = مقفول). القياس: الناقص كان 8 و11 و14 و19، والقصير السليم 20–21.
  - `raven_job_service.py` `_regenerate_degenerate_answer`: بيعدّي `outcome.finish_reason` و`output_tokens`. و«الأحسن» في حالة incomplete: التانية مش ناقصة، أو عدد tokens أكتر. والتشغيل للمسارات الدراسية بس.
  - `scr/DB/schemas/native_library.py`:
    - `REGENERATION_REASONS` بياخد `incomplete`.
    - حقل جديد `answer_incomplete: bool | None` في `NativeAnswerDecision`، اختياري في `canonical_json` و`from_canonical_json`.
  - `scr/trace_redaction.py`: نفس الـenum.
- **الاختبارات:** `test_answer_quality.py` (الـ4 حالات من VALIDATION §2، و`length` مش ناقص، و`None` مش ناقص)، و`test_answer_regeneration.py`، واختبار المرآة بين الـschema والـredaction.

#### A4 = G5: تاريخ الـsocial والـclarify
- **الدليل:** `148bf2a7` («ok» نسخ إجابة مقطوعة)، لأن الـsocial بيبعت التاريخ كله.
- **الكود:**
  - `raven_job_service.py`: builder اسمه `_short_route_messages(route, history, source)`.
    - social: `[system, current user]`.
    - clarify: system، وآخر رسالة طالب قبلها، والرسالة الحالية. ومن غير أي رد للمساعد.
  - `scr/shared/prompts/settings.py`: `RAVEN_SOCIAL_HISTORY` (`none|last_student`، الافتراضي none)، و`RAVEN_CLARIFY_HISTORY` (الافتراضي `last_student`).
  - **شيل الإجابات الناقصة من التاريخ:**
    - crud جديد `incomplete_answer_reply_message_ids` في `scr/DB/crud/jobs.py`، بنفس نمط `failure_notice_reply_message_ids` (حوالي :1258)، وبيقرا `answer_incomplete` من آخر N job في القناة.
    - وبيدخل في الـunion (حوالي :1304 و:3174).
- **الاختبارات:** رسايل الـsocial من غير assistant، واختبار الـcrud، وإعادة حالة `148bf2a7`.

#### A5 = G3: اللغة والمصطلحات في رسالة المستخدم
- **الدليل:**
  - التعليمة موجودة في الـsystem بس، وسطر السؤال بيقول «in Arabic» بس.
  - «يعني ايه ؟» اترد عليه بالإنجليزي.
  - الإجابات العربي فيها صفر مصطلح إنجليزي.
- **الكود:**
  - جديد `scr/shared/language.py`: `question_language(text) -> Literal["ar","en"]` (بالـscript، بنية مش كلمات). وبيحل محل 3 نسخ:
    - `raven_job_service._reply_language` (:831)؛
    - `retrieval_context._ARABIC` (:155)؛
    - regex في `raven_job_service.py:2095`.
  - `scr/shared/prompts/style.py`: `LANGUAGE_RULE`، وفيه: «Reply in {language}. In an Arabic reply keep every medical term and name in English».
  - **مسار v9 بالمصادر والـoutside:** `answer.CURRENT_QUESTION` بياخد `{language_rule}` عن طريق `_current_question_block` (`retrieval_context.py:2138`).
  - **plain وsocial وclarify:** helper بيلف آخر رسالة user في `model_messages` (حوالي `raven_job_service.py:1702-1717`).
  - **v10:** متساب عن قصد.
  - **ترقيم الإصدارات:** answer v9 ← `raven-native-library-answer-v11`، و`style.VERSION` v3، وsocial-v2، وclarify-v2. وبتتضاف لـ`_PROMPT_VERSIONS`، والـmanifest بتاع الـprompts بيتحدّث (`retrieval_context.py:3106-3164`)، ومعاه `golden_prompts.json`.
  - `tools/dev/answer_replay.build_messages`: بيستعمل نفس الـbuilders.
- **الاختبارات:** `test_retrieval_context.py`، و`test_raven_job_service.py` (آخر رسالة user فيها القاعدة في كل مسار)، و`test_prompts.py`، والـgolden.
- **القبول في المرحلة 5:**
  - متوسط المصطلحات الإنجليزي في الإجابات العربي الطبية ≥ 2.
  - صفر رد إنجليزي على رسالة عربي.

#### A6 = G8: فحص دعم الاستشهاد (تسجيل بس)
- **الكود:**
  - جديد `scr/shared/citation_support.py`: بيقسّم الإجابة لأزواج (جملة، [Sn]) بنفس الـsplitter (`_TRAILING_CITATION`، اللي بيتشال من `raven_job_service.py:4447` ويتحط هنا).
  - الـassembler: `score_citation_support` عن طريق `LibraryRerankerPort.score`، وفي thread.
  - النداء قبل `_native_answer_decision` بس لما `citation_valid_count > 0`. وأي فشل = `unavailable`، **ومن غير ما يغيّر الإجابة**.
  - **في `NativeAnswerDecision` والـtrace والـredaction:** `citation_support_status` (`off|scored|unavailable`)، و`citation_supported_count`، و`citation_low_support_count`.
  - **الإعدادات:** `RAVEN_CITATION_SUPPORT_ENABLED` (false)، و`_MIN_SCORE` (0.1، 0..1)، و`_MAX_SENTENCES` (8، 1..20)، و`_TIMEOUT_SECONDS` (5، 1..30).
- **الاختبارات:** دوال pure، وفشل الـreranker مابيغيّرش الإجابة، وround-trip للـdecision.

#### A7 = G7: حقول جديدة في تحليل الرسالة (محتاجة Modal)
- **الـschema** (`turn.py`):
  - `search_query_en: str` (maxLength ثابت)؛
  - `question_scope: Literal["passage","whole_document","whole_course"]`؛
  - `sub_questions: list[str]` (maxItems ثابت)؛
  - `RESPONSE_FORMAT_NAME` = `raven_turn_analysis_v2`.
- **الـGPU:** `http_server` بيقارن الـschema حرفيًا. **v1 وv2 مع بعض** في الـallowlist (`http_server.py:1038-1074`)، والـdeploy على Modal **قبل** الـdispatcher.
- **الإعدادات** (`TurnAnalysisSettings`):
  - `RAVEN_TURN_ANALYSIS_MAX_TOKENS`: 64 بيبقى 384 (16..768)؛
  - `RAVEN_TURN_SEARCH_QUERY_MAX_CHARS`: 300؛
  - `RAVEN_TURN_SUB_QUESTIONS_MAX`: 3 (0..4)؛
  - `RAVEN_LIBRARY_SEARCH_QUERY_SOURCE`: `question|rewrite|both`، والافتراضي `question` (D1)؛
  - `RAVEN_LIBRARY_DECOMPOSITION_ENABLED`: false؛
  - `RAVEN_LIBRARY_SUB_QUESTION_KEEP`: 2 (1..5)؛
  - `RAVEN_LIBRARY_DECOMPOSED_KEEP_MAX`: 8.
- **G7a، استعمال `search_query_en`:**
  - `NativeLibraryContextAssembler.prepare` (`retrieval_context.py:729`) بياخد `search_query`.
  - لو صالح (مش فاضي، وجوه الحد، و`script=latin`):
    - `rewrite`: الـquery = الصياغة، و`build_native_rerank_query(rewritten_query=…)`.
    - `both`: rerank بالاتنين وناخد الأعلى.
  - `query_rewrite_status="rewrite_used"`.
- **G7b، الـscope:**
  - `whole_course`: port جديد `CourseOutlinePort` في `library_access.py`، بيقرا `rag_library_nodes` بعد `authorize_lms_lessons`. وprompt جديد `raven-native-course-outline-v1` من غير مصادر، و`citation_status=not_applicable`، وسطر مصدر خاص.
  - `whole_document`: `DocumentSummaryPort` (L8). ولو مفيش ملخص، بيرجع للبحث العادي ومعاه أول مقاطع الملف بالترتيب.
- **G7c، التقسيم:**
  - `retrieve` بياخد `sub_queries`، والـlease بيتحجز مرة واحدة.
  - بحث لكل جزء، وdedupe بالـpoint id، وrerank لكل جزء بنصه، وkeep لكل جزء.
  - اتحاد مع الأساسي، وترتيب بالدرجة، وسقف.
- **الـmetrics:** `question_scope` و`sub_question_count`.
- **الاختبارات:**
  - `test_turn.py`: تطابق الـpydantic والـGPU.
  - `test_http_server.py`: v1 وv2 مقبولين.
  - `test_retrieval_context.py`: صياغة صالحة وغير صالحة، والحصص، والـdedupe.
- **الجهد:** L. **الترتيب:** بعد A1–A6.

#### A8 = G6: «إنجليزي وبعدين عربي» (مقفول، D8)
- **ملفات جديدة:**
  - `scr/shared/prompts/pivot.py`: `TRANSLATE_SYSTEM` و`TRANSLATE_USER` و`VERSION`.
  - `scr/integrations/raven_answer_pivot.py`: port بنمط `raven_turn_analysis.py`.
- **الربط:** بعد إعادة التوليد وقبل `truncate_loop` والتحقق من الاستشهادات. وبيشتغل بس لو `question_language=="ar"`، ومسار answer، ومفيش صورة، ومش v10.
- **الـdraft:** بالإنجليزي، من غير بث (`on_delta=None`).
  - plain: قاعدة اللغة (A5) بتقول English.
  - المصادر: `prepare(answer_language="en")`، و`prompt.language` بيفضل `ar` عشان سطر المصدر.
- **فحص الترجمة:** نفس الـlabels، ومش ناقصة، ومش متدهورة. لو فشل الفحص، الإنجليزي بيفضل، وبيتسجل `pivot_status`.
- **الإعدادات:** `RAVEN_ANSWER_PIVOT_LANGUAGE` (off|en)، و`_TIMEOUT_SECONDS` (120، 5..420)، و`_MAX_TOKENS`.
- **العقود:** `pivot_status` في الـdecision والـtrace، والـprompt version في `_PROMPT_VERSIONS`.
- **الاختبارات:** الـmodule، وlabels مختلفة، والـtimeout.

### المسار B: المكتبة والفهرسة
**الهدف:** نشيل حد الـ100 ملف، ونمنع التكرار والسباق، ونخلّي السؤال يستنى ملفه، ونحسّن الفهرسة، ونجهّز إعادة الفهرسة الكاملة.

#### B1 = L1 ⚠️: حد الـ100 ملف (حاجز قبل رفع المحتوى)
- **الأماكن:**
  - `scr/stores/library/management.py:757-764` (`.limit(101)` وبعده `LibraryConflict`)؛
  - `hybrid_qdrant.py:365` (أكتر من 100 version)؛
  - `management.py:194-198` (`max_courses=100`).
- **التصميم** (قايمة النسخ المسموحة بتفضل من SQL، لأنها مصدر الحقيقة):
  1. `_search_candidates`: استعلام واحد بيجيب الـresource والنسخة النشطة وعنوان الفصل ومعرّفات الـLMS، بدل N+1.
  2. `core.acquire_search_leases(actor, pairs, holder, seconds)`: leases بالجملة بقفل مشترك (`with_for_update(read=True)`) على النسخ. وترتيب الأقفال متوافق مع التنضيف (version الأول، وبعدين lease).
  3. `core.release_search_leases(holder)`: حذف بالجملة بدل الحلقة (`retrieval_context.py:1558`).
  4. `search_authorized_versions`: `MatchAny` على دفعات، ودمج أعلى k من كل دفعة. **النتيجة مطابقة بالظبط.**
  5. `has_search_candidates`: بيقف عند أول ملف متاح.
- **الإعدادات:** `RAVEN_LIBRARY_SEARCH_MAX_RESOURCES` (1000، 1..5000)، و`RAVEN_LIBRARY_QDRANT_VERSION_BATCH` (500، 50..1000)، و`RAVEN_LIBRARY_CATALOG_MAX_COURSES` (100، 1..500).
- **Migration:** فهرس `ix_rag_library_search_leases_holder (holder, id)`.
- **الاختبارات (MariaDB):** `test_management.py` بـ150 و1200 ملف، و`test_hybrid_qdrant.py` (الدفعات ومطابقة أعلى k)، و`test_capture_lease_mariadb.py` (lease مع تنضيف في نفس الوقت).
- **القبول:** مقرر فيه 1200 ملف بيرجّع إجابة، وزمن الترشيح أقل من ثانية على MariaDB المحلي.

#### B2 = L3ب: سباق أول رفع (503)
- `core.create_resource` و`stage_source_version`: `begin_nested()`، وبعد `IntegrityError` إعادة قراية بـ`FOR UPDATE`، وبعدين replay لو `request_digest` مطابق. نفس نمط `core.py:346`.
- **الاختبار:** رفعين في نفس اللحظة على MariaDB حقيقي، والاتنين بيرجعوا نفس الـresource.

#### B3 = L3أ: نفس الملف مرتين
- **عمود:** `rag_library_resources.private_content_key CHAR(64) NULL UNIQUE`، وقيمته `sha256(owner|course|original_digest)`، وبيتصفّر عند `deletion_pending`.
- **جدول:** `rag_library_resource_key_aliases(owner_user_id, scope, idempotency_key, resource_id)`، عشان `state_by_key` يلاقي المفتاح التاني.
- **`library_api._staged_resource`:** بيرجّع الموجود من غير كتابة bytes ومن غير GPU.
- **الاختبارات:** نفس المحتوى بمفتاحين، وحذف وبعدين إعادة رفع.

#### B4 = L9ب: أكواد أخطاء واضحة
- `LibraryConflict(message, code=...)` من `Literal LibraryConflictCode` في `contracts.py`.
- الـworker بيستعمل `error.code` بدل `library_contract` الثابت (`worker.py:631-637`).
- الأماكن: حوالي 10 أماكن raise في الفهرسة، و`_STATE_REASONS` في `inbox_runtime.py`.

#### B5 = L5: «؟» و«؛»
- ثابت واحد `SENTENCE_TERMINATORS = ".?!؟؛"` في `semantic_chunker.py`، ومنه `_SENTENCE_SPLIT_REGEX` و`_last_sentence_boundary`.
- `"sentence_split": "latin-arabic-v2"` في الـprovenance. و`chunk_provenance._validate_langchain` بيقبله اختياري.
- **الاختبارات:** نص عربي، ومانيفست قديم وجديد.

#### B6 = L4: اسم المقرر والفصل والدرس في الـembedding بس
- **جديد:** `scr/stores/library/embedding_text.py`: `embedding_text(chunk, context, enabled) -> str` = `"<course> — <chapter> — <lesson> — <book>\n" + chunk.text`. ملف الطالب مالوش «book».
- **`pipeline._embed_chunks`:** بيبعت نص الـembedding. والـ`payload.text` و`text_digest` مابيتغيروش.
- **`build_*_points`:** `embedding_text_version` (`chunk-only-v1|context-header-v1`).
- **`ClaimedIndexContext.chapter_title`**، ومعاه `core._chapter_title`.
- **قص العناوين:** `_MAX_HEADER_TITLE_CHARS` بيتنقل لمكان واحد مشترك.
- **الإعدادات:** `RAVEN_LIBRARY_EMBED_CONTEXT_HEADER` (`off|on`؛ الإنتاج on مع إعادة الفهرسة)، و`RAVEN_LIBRARY_RERANK_CONTEXT_HEADER` (off لحد القياس).
- **الاختبارات:** النص المبعوت مختلف والـpayload ثابت.

#### B7 = L9هـ: الـPDF يبقى `document`
- `lms_sync._COMPONENT_BY_TYPE`: الـPDF يبقى `document`.
- data migration بيحوّل `component` لمرفقات الـPDF الموجودة (عشان `create_resource` مايرفضش «different placement»)، وبيتطبق مع B8.

#### B8 = L6: إعادة فهرسة كاملة مرة واحدة
- `lms_sync.LESSON_NOTES_INDEX_REVISION = "notes-index-v3"`.
- `LMS_ATTACHMENT_INDEX_REVISION = "attachments-index-v1"` بيدخل في فرعين `_attachment_digest`.
- **الملفات الخاصة:**
  - `core.stage_reextract_version`: من غير `extracted_text` ولا manifest، والسياسة `strict`.
  - `storage.copy_private_original`: نسخة للنسخة الجديدة، مع التحقق من الـdigest.
  - **أداة:** `tools/library_restage_private.py --yes [--batch N]`، بـactor صيانة من الـCLI بس.
- **الإعدادات:** `RAVEN_LIBRARY_RESTAGE_BATCH` (20، 1..200).
- **ملاحظة:** O3 (`--restage-all`) بيعمل نفس الحاجة للـLMS من غير ما نغيّر الـrevision. **الاتنين بيتبنوا**: الـrevision للتغيير الدائم، والـflag للتشغيل.

#### B9 = L2: السؤال يستنى ملفه
- **الـinbox:** `_batch_files` (بنمط `_batch_image`، `inbox.py:1046`) بتجمّع ملفات نفس `message_batch_id` المقبولة أو المستنية، وبعدين `InboxQuestion.file_message_ids`، وبعدين `RavenJobRequest.pending_file_keys`.
- **القبول:** مقرر واحد مختار، والمفاتيح بتتخزن في `rag_chat_jobs.pending_file_keys_json TEXT NULL` (migration).
- **الـdispatcher:** `_await_pending_files` قبل الـchannel lease، بيسأل `StudentFiles.state_by_key` (ومعاه `resource_id`):
  - **processing:** `next_wait` بـ`failure_kind="file_staging"`، تحت نفس الـ480 ثانية.
  - **ready:** الـid بيتضاف لـ`rag_library_selection_json` بكتابة محمية بالـfence، وبيتعاد حساب الـdigest.
  - **failed:** بيفشل بـ`file_staging_failed` ومعاه رسالة ثابتة.
- **`jobs.py`:** `QUEUE_WAIT_FAILURE_KINDS` جديدة، عشان `file_staging` **مايطلبش** جاهزية الـGPU. و`trace_export.py:726`.
- **الإعدادات:** `RAVEN_INBOX_MAX_BATCH_FILES` (3، 1..10).
- **الاختبارات:** `test_inbox.py`، و`test_answer_queue_wait.py`، والـdispatcher (انتظار ثم ready ثم توسيع)، والمهلة، والملف المرفوض.
- **ملكية الملف:** الجزء ده في `raven_job_service.py` **بيتعمل بعد ما المسار A يخلص الملف ده**.

#### B10 = L3ج: حساب جديد بنفس الإيميل
- `identity.py` بيقرا `User.creation`، وده بيبقى `LibraryActor.identity_epoch`.
- عمود `owner_identity_epoch CHAR(64) NULL`، وكل القراءات الخاصة بتشترط إنه يطابق.
- أداة ملء مرة واحدة من Frappe: `tools/library_backfill_identity_epoch.py`.
- **المخاطرة:** ملء غلط بيخبّي ملفات طالب حقيقي. الأداة بتطبع الفرق وبتطلب `--yes`.

#### B11 = L3د: استبدال الملف
- `StudentFiles.stage(replace_file_id=…)` اختياري، والـcore بيستبدل النسخة وقت التفعيل (D6 = صريح بس).

#### B12 = L9أ: استكمال الفهرسة بعد crash
- embed وupsert لكل دفعة. وفي إعادة المحاولة: `retrieve` للـpoint ids الثابتة، ونتخطى اللي `text_digest` و`embedding_text_version` والـrevision بتوعه متطابقين.
- `compose.yml`: `RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT` على volume.

#### B13 = L9ج: embedding الجمل مرتين
- cache للـembedding بالمحتوى: `sha256(text)` والـmodel revision، في الـworker (حد في الذاكرة، وده إعداد).
- قياس `RAVEN_LIBRARY_SEMANTIC_BUFFER_SIZE=0` قدام 1، على إعادة الفهرسة.

#### B14 = L7: نوع الصفحة
- **مصنّف هيكلي على الـCPU** وقت الاستخراج، من غير كلمات، بإشارات:
  - مكان الصفحة، وكثافة النص؛
  - سطور بتخلص برقم صفحة أو بنقط؛
  - ترتيب أبجدي (فهرس)؛
  - كثافة `[n]` أو `(سنة)` (مراجع)؛
  - مجموعات اختيارات (MCQ).
- **`page_kind`** في الـextraction manifest وفي payload الـchunk، وفهرس KEYWORD في Qdrant.
- **الفلتر:** `must_not` وقت البحث بـ`RAVEN_LIBRARY_SEARCH_EXCLUDED_PAGE_KINDS` (`cover,title,copyright,toc,index`). والـMCQ بيتوسم ومابيتستبعدش.
- **LLM للصفحات الملتبسة:** `RAVEN_LIBRARY_PAGE_KIND_LLM` (off، D2).
- **الاختبارات:** fixtures عربي وإنجليزي.

#### B15 = L8: ملخصات الملفات (مقفولة، D2)
- job جديد `summarize` بعد التفعيل.
- **مستويين:** نافذة ~3000 token، وبعدين ملخص للملف كله.
- **جدول** `rag_library_version_summaries(version_id, level, ordinal, text, text_digest, chunk_start, chunk_end, model_revision, prompt_version)`.
- **النقط:** نفس الـcollection، بـ`chunk_kind ∈ {section_summary, document_summary}`. والبحث العادي والجيران بيشترطوا `body`.
- **الاسترجاع:** `whole_document` بيجيب الملخصات بالترتيب (scroll من غير vector)، وبيتوسم «ملخص آلي».
- **port:** `IndexTimeLanguageModel`.
- **الإعدادات:** `RAVEN_LIBRARY_SUMMARIES_ENABLED` (off)، و`_SUMMARY_SCOPES` (`public`)، و`_SUMMARY_WINDOW_TOKENS` (3000).

#### B16 = L9د: OCR للـLMS (مقفول، D3)
- `RAVEN_LMS_TOLERANT_OCR_ENABLED` (off). للصفحات اللي مافيهاش نص بس، وبنفس الـtesseract الموجود.

### المسار C: التشغيل والأدوات
#### C1 = O1: بوابة الجاهزية
- **`model_wait.ModelWaitGate`:** `gpu_claim_allowed(has_due_gpu_job)`. بيرجّع True لو آخر `ready` طازة (أقل من الـTTL)، أو المهلة خلصت.
  - **لو فيه شغل GPU مستني والجاهزية مش طازة:** فحص كل `poll_seconds`.
  - **لو مفيش شغل GPU:** **مفيش فحص** (لأن الفحص بيصحّي الـGPU).
- **`worker._claim`:** `include_index = local_gpu_ready() and gate.gpu_claim_allowed(...)`. فالـcleanup والـlms_sync بيكمّلوا.
- **`core.due_gpu_job_exists(now)`:** استعلام سطر واحد.
- **الإعدادات:** `RAVEN_LIBRARY_MODEL_READY_TTL_SECONDS` (120، 10..290، أقل من scaledown 300)، و`RAVEN_LIBRARY_MODEL_WAIT_PROACTIVE` (true).
- **الأدوات:** `tools/dev/model_ready.py wait_until_ready()` عن طريق `ModelGatewayReadiness.state(require_verified=True)`، في `answer_replay_runner` وسكربتات الـprobe.
- **الاختبارات:** `test_model_wait.py` و`test_worker.py`.

#### C2 = O3: خيارات المزامنة
- **Migration:** `rag_library_jobs.lms_sync_options TEXT NULL`.
- **`contracts.LmsSyncOptions(confirm_mass_withdrawal, force_restage)`**، ومعاه `to_json`/`from_json` صارمين.
- **`core.request_lms_sync(options=)`**، والدمج OR على الـjob المستني.
- **`worker`:** بيعدّي الخيارات لـ`LmsSync.run`.
- **`lms_sync.run`:** `force_restage` بيتخطى فرع «unchanged».
- **CLI:** `tools/lms_sync run --confirm-mass-withdrawal --yes` و`--restage-all --yes`.
- **حدث `lms_sync_failed`:**
  - `LOGGER.error` و`log_metric` في `_failure_result`.
  - تنبيه اختياري: `LmsSyncAlertSink`، ومعاه `RavenDmAlert` (قناة DM موجودة بين الأدمن والبوت، بنص ثابت). والإعدادات `RAG_LMS_SYNC_ALERT_RAVEN_CHANNEL` (فاضي) و`_MIN_INTERVAL_SECONDS` (3600).

#### C3 = O4: أداة رفع محتوانا للـLMS
- **المكان:** `tools/lms_content/{__main__.py, manifest.py, frappe_upload.py}`، بـhttpx، ومش متوصّلة بأي service.
- **المفتاح:** `--key-file` (مثلًا `secrets/files/frappe-content-writer.key`، 0600، عن طريق `credentials.load_api_credential`).
- **الأوامر:**
  - **`plan`** (الافتراضي، من غير كتابة): بيتأكد من الـmanifest والترخيص والـsha256 والدرس، ومن إن الـreader هيقبل الملف (`lms_text.attachment_fields`)، ومن إنه مش موجود.
  - **`apply --stage S --yes`:** `POST /api/method/upload_file` (multipart: `doctype=Course Lesson`، `docname`، `fieldname=content`، `is_private=0`)، وبيسجّل `File.name` و`file_url` في الـmanifest بكتابة atomic. وidempotent.
  - **`verify`:** GET لكل File، وبعدين `tools.lms_sync plan`، ومقارنة العدد لكل درس.
  - **`remove --yes`:** بيحذف اللي في الـmanifest بس (لما محتوى الجامعة ييجي).
- **الحواجز:**
  - D4 وD5.
  - تجربة على `assistant-canary` الأول للتأكد إن `content` (EditorJS) سليم.
  - backup للموقع.
- **الاختبارات:** `test/tools/lms_content/test_upload.py` بـMockTransport.

#### C4 = O6: الـeval على قد الحد
- `assistant_eval._Pacer` قبل `mobile.ask`، و`rate_wait_seconds` منفصل، و`server_seconds`، و`cold_wait`، وp50 وp95.
- `--rate-limit` (10) و`--rate-window` (300) و`--pace-margin` (2).

---

## المرحلة 3: المسار D (بعد دمج A وB وC، لأنه بيلمس ملفاتهم)
### D1 = O2: حذف كود dense-v1 بالكامل
- **قبلها:** قراية على الإنتاج:
  ```sql
  SELECT index_profile, state, COUNT(*) FROM rag_library_versions GROUP BY 1,2
  ```
  اللي اتعمل النهارده: **0 نشطة dense-v1**، و1189 نشطة hybrid-v1.
- **اللي بيتحذف:**
  - **`qdrant.py`:** `LibraryQdrantStore` (516-870)، و`UNIVERSITY/STUDENT_COLLECTION`. واللي بيستعمله `hybrid_qdrant` بيتنقل لـ`qdrant_common.py`: الضبط، و`build_library_qdrant_client`، و`LibraryAdjacentChunk`، و`LibrarySearchHit`، و`validate_lms_payload_fields`.
  - **البحث:**
    - `search_pipeline.py:422-470`.
    - `neighbors.py:130-170`.
    - `retrieval_context.py` (27 مرجع).
    - `pipeline.py` (21 مرجع، منهم `count_unstamped_dense_points`).
    - `evaluation_calibration.py` كله.
  - **الـworker:**
    - `worker.py:791`: تنضيف النسخة القديمة بيبقى no-op على Qdrant.
    - `worker.py:936` و`:1022`.
    - `lms_sync.py:521`.
  - **الـcomposition root:**
    - `main.py:61` و`:217` (`dense_readiness`).
    - `raven_job_service.py:5686` و`:5752`، والاستيرادات جوه الدوال.
  - **العقود:**
    - `IndexProfile = Literal["hybrid-v1"]`، و`dense-v1` بيتقبل **للقراية بس** (صفوف قديمة).
    - `RAVEN_LIBRARY_INGEST_INDEX_PROFILE` بيتشال من الكود ومن `compose.yml:186` ومن ملفات activate.
  - **أدوات وأماكن تانية:** `evaluation.py:37`، و`tools/dev_console/chunks.py`، و`trace_redaction.py:189`، و`observability.py:51`، و`tools/activate_isolated_hybrid_fixture.py`، و`tools/fastapi_modal_validation/*`.
- **الاختبارات:** حوالي 37 ملف بتتعدّل أو تتحذف (القايمة في تقرير O2)، و`test/inventory/non_rag_inventory.*`.
- **lint-ratchet:** بيقل. والـbaseline بيتولّد من جديد بعد المراجعة، و`unmapped_path=0`.

### D2: أداة إعادة بناء Qdrant
- **`tools/production/qdrant_rebuild.sh --backup DIR --yes`:**
  1. بتتأكد إن الـmanifest فيه الـ4 collections، وإن `SHA256SUMS` سليم، وإن عدد النقط مطابق للحالي.
  2. `DELETE /collections/<c>` للأربعة.
  3. `dc --profile init run --rm qdrant-init`.
  4. hybrid موجودة و0 نقطة، وdense مش موجودة.
- **الرجوع:** `restore.sh --replace-collections`.

### D3 = O5: تنضيف الإعدادات (§11)
- **`LibraryQdrantSettings`** (frozen dataclass): بنفس أسماء env والقيم الافتراضية، وبتتبني مرة في الـentry points وبتتمرر للـstores.
- **`SemanticIngestionSettings`:** أنواع typed مع `__post_init__`.
- **من غير تغيير أسماء env.** helper اسمه `read_aliased` للمستقبل.

---

## المرحلة 4: الدمج والتحقق المحلي الكامل
1. **سلسلة Alembic واحدة بالترتيب:** L1 (فهرس)، وL3أ (عمود وجدول)، وL3ج (عمود)، وL2 (عمود)، وO3 (عمود)، وL9هـ (data migration). وبعدين نتأكد إن فيه head واحد.
2. **التسجيل:** `test/inventory/non_rag_inventory.py` لكل ملف جديد.
3. **`make lint-ratchet`:** لازم يكون ≤ الأساس.
4. **`make test-mariadb`:** الـ8 المعروفين بس.
5. **`make ci`.**
6. **`api_flow` على MariaDB للقناتين:**
   - السؤال مع ملف بيستنى؛
   - مقرر فيه 1200 ملف؛
   - رفع متكرر؛
   - السباق.
7. **الـbackend المحلي** (`tools/dev/local_backend.py`): smoke test من غير GPU.
8. **commit** (بطلب المالك).

**معيار القبول:** كل اللي فوق نجح، ومعاه تقرير `design/review/RELEASE-LOCAL-VERIFY-<date>.ar.md`.

---

## المرحلة 5: القياس المدفوع قبل الـdeploy (بطلب المالك)
**الطريقة:** على **الإنتاج الحالي بنفس الموديل**. الـbundle بيتبعت للـdispatcher، والإعدادات الجديدة بتتمرر كـsampling أو prompts بأداة `answer_replay`، من غير deploy.

| القياس | الأداة | شرط القبول |
|---|---|---|
| `min_tokens` + الإجابة الناقصة | `answer_replay` على `EARLY-STOP` و`eval_questions` | صفر وقف بعد المقدمة، والتحيات ماطولتش، والإجابات القصيرة الصحيحة مااتغيرتش |
| اللغة والمصطلحات (A5) | replay بالـbuilders الجديدة | متوسط المصطلحات الإنجليزي في العربي ≥ 2، وصفر رد بلغة غلط |
| الصور (A2) | `turn_analysis_cases.json` | 10/10 صيغ «بعتها»، ومن غير زيادة في التصنيف الغلط |
| D1 (`question` / `rewrite` / `both`) | probe WHO بالـ30 + العامية | العامية ≥ 0.1، ومن غير تراجع في الإنجليزي والفصحى |
| «إنجليزي وبعدين عربي» (A8) | 15 سؤال علمي عربي + مراجعة بشرية | أخطاء أقل، ومن غير تراجع في الزمن أكتر من الضعف |

**الناتج:** `design/review/eval/PRE-DEPLOY-MEASURE-<date>.ar.md`، وفيه قرار تشغيل كل إعداد.

---

## المرحلة 6: المحتوى (محلي، بالتوازي من المرحلة 2)
1. **4 وكلاء تنزيل** (L1–L4) من `ALL-sources.json`، وبيكتبوا في:
   ```text
   .cache/lms-content-20261108/files/<course_id>/<ch>-<l>/<اسم الملف زي ما هو>
   ```
   - ممنوع المتصفح.
   - CEHJ يدوي.
   - StatPearls بعد D7.
   - صفحات HTML بتتحفظ PDF أو TXT نضيف، ومعاها سطر المصدر والترخيص.
   - ملفات ND من غير تعديل.
2. **التحقق:** `verify_files.py` (محمّل الـLMS نفسه، من غير OCR)، وبعده `MANIFEST-20261108.csv` (المقرر، والفصل، والدرس، والملف، والـsha256، والمصدر، والترخيص، والحجم، والصفحات، والحروف، والنتيجة)، وبعده `VERIFY-20261108.ar.md`.
3. **الحدود:** 64 ملف للدرس، و50 MB، و500 صفحة، و2M حرف. ومفيش تكرار في نفس المقرر.
4. **قايمة الفجوات للكلية.**

**القبول:**
- كل ملف في الـmanifest نجح في التحقق.
- كل ملف مكانه درس موجود (`Course Contents` / `Course Content` / `Objectives` حسب القاعدة).
- حوالي 85% تغطية.

---

## المرحلة 7: الـdeploy على السيرفر (لما المالك يحدد)
**قبل البدء:**
- موافقة المالك على المرحلة.
- إبلاغ إبراهيم قبلها بساعة.
- D4 وD5 جاهزين لو هنرفع المحتوى.

| # | الخطوة | الأمر / التفاصيل | التحقق |
|---|---|---|---|
| 7.1 | بناء الـrelease | `tools/production/build_release.sh <commit> --platform linux/amd64`، وبعدين `rsync` لـ`/opt/rag-assistant/incoming/` | `sha256(SHA256SUMS)` مسجّل |
| 7.2 | تثبيت من غير تفعيل | `install_release.sh "$PWD" --expect-sums-sha256 "$sums"` | الـimage اتعمله load |
| 7.3 | وقف المزامنة | `RAG_LMS_SYNC_ENABLED=false` في `.env.production`، وبعدين `dc up -d api library-worker` (RUNBOOK §11.5) | `tools.lms_sync status`: مفيش job شغال |
| 7.4 | Modal | `RAG_QUERY_MODAL_GPU=L40S MODAL_PROFILE=bdcenter-ai python -m scr.gpu_modal.prepare2 run --yes --profile production` (فيه الدفعة 4، وv1 وv2 في الـallowlist لـG7) | `/readyz` = ready |
| 7.4أ | قياس FP8 (O7) | أول تشغيل بارد: `kv_pool_tokens`، و`gpu_free_bytes_after_load`، و`requests_at_context_length`. وبعدين deploy بـ`fp8_e4m3` وقياس تاني | FP8 بيتعتمد بس لو الطلبات الطويلة ضعف أو أكتر، ومفيش تراجع في replay، ومفيش OOM. وبيتكتب في `profiles.py` |
| 7.5 | backup | `dc stop api dispatcher library-worker`، وبعدين `current/tools/production/backup.sh --stop-writers --label pre-rebuild-<commit>`، ونسخة برّه السيرفر | الـ4 collections وعدد نقطها في الـmanifest |
| 7.6 | migrate | `dcr "$R" --profile migrate run --rm migrate` | head واحد |
| 7.7 | قراية قبل الحذف | dense-v1 النشطة = 0 | — |
| 7.8 | تفعيل | `install_release.sh "$R" --activate`، والـworker متوقف | — |
| 7.9 | **مسح الـembedding** | `tools/production/qdrant_rebuild.sh --backup <dir> --yes` | hybrid فاضية، وdense مش موجودة |
| 7.10 | **رفع محتوانا للـLMS** | backup للموقع، وبعدين `tools/lms_content plan`، وبعدين `apply --stage canary --yes` (`assistant-canary`)، وبعدين نتأكد إن `content` سليم، وبعدين `apply --stage all --yes`، وبعدين `verify` | الأعداد لكل درس مطابقة |
| 7.11 | تشغيل وإعادة فهرسة | `RAG_LMS_SYNC_ENABLED=true`، وبعدين `library_gate_ready && dc up -d`، وبعدين `tools.lms_sync plan`، وبعدين `run --restage-all --yes`، وبعدين `tools/library_restage_private.py --yes`. والـworker بيستنى `ready` (C1) | مفيش 503 من الـworker في سجل Modal |
| 7.12 | المتابعة | `tools.lms_sync status` لحد ما الـjobs تخلص | `index failed = 0` |

---

## المرحلة 8: التحقق على السيرفر
1. **Qdrant:**
   - نقط `university_materials_hybrid_v1` = مجموع chunks النسخ العامة النشطة.
   - نقط `student_materials_hybrid_v1` = مجموع chunks النسخ الخاصة النشطة.
   - مفيش dense.
2. **التقسيم:**
   - كل نقطة خاصة فيها `owner_user_id` وموجودة في `student_*` بس.
   - مفيش ولا نقطة فيها `owner_user_id` في `university_*`.
   - `embedding_text_version=context-header-v1`.
   - مفيش `slides` لملف PDF.
3. **رفع ملف طالب:**
   - `POST /v1/assistant/files` بالطالب التجريبي، ولحد ما يبقى `ready` تحت 10 دقايق.
   - `ask material=selection files=[id]` بيرجّع استشهاد بيه.
   - طالب تاني بياخد 404.
   - نفس الملف مرتين = resource واحد (B3).
   - نفس الملف ومعاه سؤال في Raven بيستنى وبيجاوب منه (B9).
4. **e2e:** `tools/dev/assistant_e2e.py --images --raven`، والمرجع 39/39 وبعده البنود الجديدة.
5. **الجودة:** `assistant_eval.py --isolate` (بالـpacing) وprobe WHO **قبل وبعد**:
   - صفر وقف بعد المقدمة؛
   - صفر صورة مخترعة؛
   - العامية ≥ 0.1 (لو D1 اتفعّل)؛
   - المصطلحات الإنجليزي ≥ 2.
6. **التكلفة:** `.venv/bin/python tools/check_modal_runtime_cost.py` (exit 2 = ماقدرش يتحقق)، والـcontainer بينزل صفر بعد 300 ثانية.
7. **التقرير:** `design/review/PRODUCTION-TEST-RESULTS-<date>.ar.md`.

---

## المرحلة 9: بعد النجاح
- **CLAUDE.md:** كل قرار جديد، والإصدار المنشور، والإعدادات الجديدة.
- **المطوّر:** العقد (لو اتغيّر حاجة في `/v1/assistant/*`)، ورسالة الإصدار.
- **إبراهيم:** إشعار الإصدار، وطلب البوت القديم.
- **الـpush** لـ`dev` وبعدين `main` (bdcbiz) بطلب المالك، وبعدين مقارنة الكود الشغال بـ`main`.

---

## الملحق أ: ملكية الملفات (عشان المسارات المتوازية)
| الملف | المسار المالك | ملاحظة |
|---|---|---|
| `raven_job_service.py` | A | B9 (جزء الـdispatcher) بيتعمل بعد A، وD1 بعد الكل |
| `raven_chat_service.py`، `medmo_chat_model.py`، `prompts/*`، `answer_quality.py`، `native_library.py`، `observability.py`، `trace_*`، `language.py`، `citation_support.py` | A | |
| `management.py`، `core.py`، `pipeline.py`، `semantic_chunker.py`، `chunk_provenance.py`، `lms_sync.py`، `library_api.py`، `frappe_rest/inbox*.py`، `identity.py`، `contracts.py`، `hybrid_qdrant.py` (الدفعات)، `storage.py`، `embedding_text.py` | B | `contracts.py` بيشاركه C2: B يملكه، وC2 بعد B4 |
| `model_wait.py`، `worker.py`، `tools/lms_sync/*`، `tools/lms_content/*`، `tools/dev/assistant_eval.py`، `tools/dev/model_ready.py`، `answer_replay_runner.py` | C | `worker.py` بيلمسه B4 (أكواد)، فـC يملكه وB4 بيطلب منه |
| `qdrant.py`، `search_pipeline.py`، `neighbors.py`، `evaluation*.py`، `main.py`، `tools/production/*` | D | بعد الدمج |
| `alembic/versions/*` | المنسّق | بيرتّب السلسلة وقت الدمج |

## الملحق ب: الـmigrations
| الاسم المقترح | المحتوى |
|---|---|
| `20261109_library_search_leases_holder` | فهرس `(holder, id)` |
| `20261109_library_private_content_key` | `private_content_key CHAR(64) NULL UNIQUE`، وجدول `rag_library_resource_key_aliases` |
| `20261109_library_owner_identity_epoch` | `owner_identity_epoch CHAR(64) NULL` |
| `20261109_chat_jobs_pending_file_keys` | `rag_chat_jobs.pending_file_keys_json TEXT NULL` |
| `20261109_library_lms_sync_options` | `rag_library_jobs.lms_sync_options TEXT NULL` |
| `20261109_library_pdf_component_document` | data: `component='document'` لمرفقات الـPDF |
| (لو L8 اتفعّل) `…_library_version_summaries` | جدول الملخصات |

## الملحق ج: الإعدادات الجديدة وقيمة الإنتاج
| الإعداد | الافتراضي في الكود | الإنتاج |
|---|---|---|
| `RAVEN_CHAT_ANSWER_MIN_TOKENS` | 0 | 48 |
| `RAVEN_ANSWER_MIN_COMPLETE_TOKENS` | 20 | 20 |
| `RAVEN_SOCIAL_HISTORY` / `RAVEN_CLARIFY_HISTORY` | none / last_student | زيه |
| `RAVEN_CITATION_SUPPORT_ENABLED` | false | true بعد القياس (تسجيل بس) |
| `RAVEN_TURN_ANALYSIS_MAX_TOKENS` | 384 | 384 |
| `RAVEN_LIBRARY_SEARCH_QUERY_SOURCE` | question | حسب D1 والقياس |
| `RAVEN_LIBRARY_DECOMPOSITION_ENABLED` | false | حسب القياس |
| `RAVEN_ANSWER_PIVOT_LANGUAGE` | off | حسب D8 |
| `RAVEN_LIBRARY_SEARCH_MAX_RESOURCES` / `_QDRANT_VERSION_BATCH` | 1000 / 500 | زيه |
| `RAVEN_LIBRARY_EMBED_CONTEXT_HEADER` | off | **on** (مع إعادة الفهرسة) |
| `RAVEN_LIBRARY_RERANK_CONTEXT_HEADER` | off | off |
| `RAVEN_LIBRARY_SEARCH_EXCLUDED_PAGE_KINDS` | cover,title,copyright,toc,index | زيه |
| `RAVEN_LIBRARY_SUMMARIES_ENABLED` / `_PAGE_KIND_LLM` / `RAVEN_LMS_TOLERANT_OCR_ENABLED` | off | حسب D2 وD3 |
| `RAVEN_INBOX_MAX_BATCH_FILES` | 3 | 3 |
| `RAVEN_LIBRARY_MODEL_READY_TTL_SECONDS` / `_MODEL_WAIT_PROACTIVE` | 120 / true | زيه |
| `RAVEN_LIBRARY_RESTAGE_BATCH` | 20 | 20 |
| `RAG_LMS_SYNC_ALERT_RAVEN_CHANNEL` | فاضي | قناة الأدمن (اختياري) |
| `RAG_QUERY_SGLANG_KV_CACHE_DTYPE` / `_MEM_FRACTION_STATIC` | auto / 0.75 | حسب قياس 7.4أ |

## الملحق د: المخاطر الكبيرة ومعالجتها
| المخاطرة | المعالجة |
|---|---|
| تغيير schema تحليل الرسالة بيكسر التوجيه بصمت (400، وبعدين `study_question`) | v1 وv2 مع بعض على الـGPU، والـModal deploy قبل الـdispatcher، واختبار تطابق |
| `min_tokens` بيطوّل التحيات | للمسارات الدراسية بس (مقاس)، ومعاه اختبار |
| مسح Qdrant بيسيب فترة من غير مصادر | في وقت هادي، والفهرسة بتبدأ على طول بعد `ready`، والـbackup بيرجّع |
| رفع الـLMS بيبوّظ `content` الدرس | تجربة على `assistant-canary` الأول، وbackup للموقع، و`remove` من الـmanifest |
| `identity_epoch` بيخبّي ملفات طالب | أداة ملء بتطبع الفرق، و`--yes`، وبنقيس قبلها |
| حذف الـdense بيكسر اختبارات كتير | مسار D لوحده بعد الدمج، ومعاه الحزمة كاملة |
| تكلفة GPU لإعادة الفهرسة وللمحتوى | `lms_sync plan` بيدي تقدير قبل `run`، والبوابة بتمنع النداءات الضايعة، و`check_modal_runtime_cost` |
| الـreranker أضعف مع العربي، فدرجات فحص الاستشهاد العربي واطية | تسجيل بس، ومعايرة لكل script قبل أي استعمال |

## الملحق هـ: الرجوع
1. **Qdrant والـDB:** `restore.sh --replace-collections <backup>`، ومعاه DB من نفس الـbackup.
2. **الكود:** `current` بيرجع للـrelease اللي قبله (`install_release.sh <prev> --activate`).
3. **الـGPU:** `prepare2 run --yes` على الـcommit اللي قبله.
4. **الـLMS:** `tools/lms_content remove --yes`.
5. **التكلفة:** `check_modal_runtime_cost.py`.

## الملحق و: معايير القبول النهائية (يعني «كل حاجة تمت»)
- [ ] كل بنود A وB وC وD المتفق عليها اتبنت، باختبارات، وبالحزمة على MariaDB (الـ8 المعروفين بس)، وبـratchet ≤ الأساس.
- [ ] القياس المدفوع اتعمل، وفيه قرار تشغيل كل إعداد.
- [ ] المحتوى (~85%) اتحقق منه محليًا واترفع في أماكنه في الـLMS، والبنية والأسماء مااتغيرتش (مقارنة الشجرة بـ`LMS-TREE-20261108.tsv`).
- [ ] Qdrant اتمسح واتبنى من جديد: الأعداد مطابقة، والتقسيم عام/خاص سليم، ومفيش dense.
- [ ] رفع ملف طالب اشتغل (عزل، وتكرار، وسؤال بيستنى ملفه).
- [ ] e2e 39/39 ومعاه البنود الجديدة، والـeval بعد ≥ قبل في كل المقاييس.
- [ ] الـGPU رجع صفر، ومفيش 503 من الـworker.
- [ ] CLAUDE.md اتحدّث، والتقارير اتكتبت، والـpush اتعمل بطلب المالك.
