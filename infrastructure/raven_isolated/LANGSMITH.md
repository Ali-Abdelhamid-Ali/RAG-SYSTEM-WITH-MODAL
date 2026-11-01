# تتبّع LangSmith بالنص الكامل (M8.1)

الدليل ده بيشرح إزاي تشغّل تتبّع LangSmith للـRAG في الـstack المعزول
(`api.compose.yml` + `library.activate.compose.yml`). التتبّع **مقفول افتراضيًا**،
ومش بيشتغل غير لما إنت تكتب ملف الإعدادات بنفسك.

## القرار

- **التاريخ:** 2026-10-12.
- **صاحب القرار:** صاحب المشروع (صاحب البيانات).
- **نص الموافقة:** على سؤال «LangSmith السحابي بالنص الكامل؟» كان الرد:
  «LangSmith السحابي بالنص الكامل … انا سامح بيه»، وقبلها اختار «النص كامل في كل مكان» (حتى الإنتاج).
- القرار ده بيلغي القرار القديم ق-ش («معرّفات بس»).
- التنفيذ **opt-in صريح**، مش ثغرة: الكود لسه بيرفض `RAG_TRACE_REDACTION_MODE=full` مع
  endpoint سحابي، **إلا** لو `RAG_TRACE_CLOUD_FULL_TEXT` قيمته بالظبط
  `student-text-to-langsmith-approved`. أي قيمة تانية (`true` أو `1` أو `yes` أو غلطة إملائية
  أو مسافة زيادة) بتوقّف الخدمة عند الإقلاع.

## الخطوة 1: مفتاح الـpseudonym

هوية الطالب (اسم المستخدم في الـERP، والمحادثة، والرسالة) **مش بتطلع كنص أبدًا**، حتى في
الوضع الكامل. بتطلع بس كـHMAC بمفتاح خاص. الموافقة تخص نص الطالب، مش هويته.

من جذر الريبو:

```bash
mkdir -p .cache/langsmith
openssl rand -hex 32 > .cache/langsmith/trace-pseudonym-key
chmod 600 .cache/langsmith/trace-pseudonym-key
```

الـdispatcher والـworker بيشوفوا المجلد ده read-only على `/run/raven-langsmith`.
`.cache/` كلها gitignored.

## الخطوة 2: ملف الإعدادات (إنت اللي تكتبه)

اعمل الملف `infrastructure/raven_isolated/.langsmith.runtime.env` بنفسك، واقفله
`chmod 600`. الملف ده gitignored بنمط `*.runtime.env`. ما تحطّش قيمته في أي ملف تاني، وما
تبعتهوش لحد.

```dotenv
RAG_TRACE_EXPORT_ENABLED=true
RAG_TRACE_REDACTION_MODE=full
RAG_TRACE_CLOUD_FULL_TEXT=student-text-to-langsmith-approved
RAG_TRACE_PSEUDONYM_KEY_FILE=/run/raven-langsmith/trace-pseudonym-key
LANGSMITH_API_KEY=<مفتاح LangSmith بتاعك>
LANGSMITH_PROJECT=raven-rag
```

متغيرات اختيارية:

| المتغير | الافتراضي | المعنى |
|---|---|---|
| `LANGSMITH_ENDPOINT` | `https://api.smith.langchain.com` | لو حسابك في أوروبا: `https://eu.api.smith.langchain.com` |
| `RAG_TRACE_ENDPOINT` | (فاضي) | لو اتحدد لازم يساوي `LANGSMITH_ENDPOINT`، وإلا الخدمة بترفض تقوم |
| `RAG_TRACE_QUEUE_CAPACITY` | `256` | حجم الطابور. لو اتملا، الـtrace الجديد بيتشال (drop) ومش بيستنّى |
| `RAG_TRACE_MAX_AGE_SECONDS` | `300` | أي trace أقدم من كده في الطابور بيتشال |

**ممنوع** تحط `LANGSMITH_TRACING` أو `LANGSMITH_TRACING_V2` أو `LANGCHAIN_TRACING` أو
`LANGCHAIN_TRACING_V2` بقيمة `true`. دول بيشغّلوا تتبّع LangChain التلقائي، وده بيلفّ حوالين
حد الـredaction. الخدمة بترفض تقوم لو لقتهم شغّالين.

بعد كده أعد تشغيل `rag-chat-native-dispatcher` و`raven-library-worker` بنفس أوامر التشغيل
اللي بتستعملها عادة (`start.sh`). الـAPI نفسه مش بيقرا المتغيرات دي النهارده: الملف متوصّل
بيه بس عشان التلات خدمات يشتركوا في ملف واحد.

## اللي هتشوفه في LangSmith

### سؤال واحد = trace واحد

```text
rag_answer_job            السؤال -> الإجابة (outcome، الـcitations، الـfeedback لو موجود)
│                         + request_channel (raven / mobile)، وقت رسالة الطالب، وقت القبول،
│                           message_to_accept_ms، message_to_complete_ms،
│                           pre_generation_wait_ms (من أول قبول لبداية التوليد)، reschedule_count
├── queue_wait            من القبول لأول claim
├── model_cold_start_wait الوقت اللي الـjob قضّاه متأجّل عشان الموديل بارد:
│                         cold_start_wait_ms وcold_start_reschedules
├── retrieval             الـsearch query -> documents
│   ├── embedding         وقت embedding السؤال
│   ├── qdrant_search     كل candidate قبل الـrerank (لحد RAVEN_LIBRARY_RERANK_CANDIDATES، افتراضي 20):
│   │                     النص، الصفحة، resource/version/point id، chunk_index، dense/sparse/RRF
│   │                     + search_candidate_count (العدد الحقيقي كله)
│   ├── rerank            كل candidate: درجة الـreranker، ترتيبه بعد الـrerank، kept/dropped
│   │                     والسبب (keep_limit / threshold / duplicate / other)، ورقم S لو اتختار
│   └── neighbor_lookup   لكل مصدر مختار: الـchunk indexes اللي اتدمجت فيه
├── query_rewrite         الـmodel run المساعد: السؤال -> الصياغة الجديدة
├── prompt_build          الـprompt النهائي (الرسائل كاملة)
├── generation            الـprompt -> الإجابة، finish_reason، التوكنات، الموديل، الـlatency
└── delivery              وقت التسليم لـRaven
```

كل document في `retrieval` فيه نص الـchunk الكامل بالظبط زي ما اتبعت للموديل (من
`extraction_manifest`)، و`S1`/`S2`...، والـrank، و`cited`، والـdense/sparse/RRF/rerank
scores، والصفحة، وعنوان المصدر، واسم الملف، و`resource_id`/`version_id` (الرابط للملف
المرفوع)، و`point_id` و`chunk_index` (حتى في `identifiers_only`: الـchunk_index بييجي من
الـcandidate اللي اتلقط في نفس الـprocess لو الـmanifest ما اتقراش).

**تنبيه (M13 T18):** النص اللي في الـdocument هو نص الـchunk المحفوظ نفسه (الـseed) بس،
من `extraction_manifest`. الموديل بيشوف الـchunk ده مدموج مع الـchunk اللي قبله واللي بعده
تحت نفس الـlabel. أرقام الـchunks المدموجة بقت بتظهر في `neighbor_lookup` (لو الـjob
اتولّد واتسلّم في نفس الـprocess)، لكن الـtrace مش بيعيد بناء النص المدموج.
الـprompt الكامل اللي اتبعت فعلاً موجود في `prompt_build`.

**تنبيه (cold start):** الـ`model_cold_start_wait` بيتبني من الـrequeues اللي الـdispatcher
شافها في نفس الـprocess. لو الـjob اتأجّل في dispatcher واتكمّل في dispatcher تاني (أو بعد
restart)، الـspan ده بيغيب، لكن `pre_generation_wait_ms` و`reschedule_count` على الـroot
محسوبين من الـDB (`accepted_at` و`generation_started_at` و`attempts`) فبيفضلوا ظاهرين.

### job فهرسة واحد = trace واحد

```text
library_ingestion_job     اسم الملف، النوع، عدد الـchunks، النتيجة أو كود الفشل
│                         + source_byte_size، source_page_count (للرفع كمان مش LMS بس)،
│                           upload_channel (admin_upload / student_upload / lms_sync)،
│                           course_ref / chapter_ref / lesson_ref، resource_title
├── queue_wait            من available_at (أو created_at) في rag_library_jobs لحد الـclaim
│                         + job_age_ms (من created_at للـclaim)
├── extraction            استخراج النص (الـchunking بيحصل جوّا نفس الخطوة)
│   ├── ocr               لو الـOCR اشتغل: ocr_page_count والمدة
│   └── chunking          كل chunk كـdocument: النص (أول 2000 حرف)، الطول، التوكنات، الصفحات
├── embeddings
├── qdrant_upsert
└── publish               التحقق والتفعيل في الـDB
```

أول 500 chunk بس بيظهروا كـdocuments، لكن `chunk_count` بيقول العدد الحقيقي كله.
الـroot بيبدأ من بداية `queue_wait` لما يكون موجود.

### `identifiers_only`

كل الأرقام والـids والقيم المغلقة الجديدة بتطلع (الأزمنة، الأعداد، الدرجات،
`request_channel`، `upload_channel`، kept/dropped والسبب). النصوص لأ: نص الـcandidates،
و`course_ref`/`chapter_ref`/`lesson_ref` (ممكن تبقى اسم مستند LMS فيه عنوان)،
و`resource_title`، بتطلع في `full` بس.

## ضمانات

- **الـDB هي المصدر:** التتبّع نسخة للعرض بس. ما فيش أي كتابة في الـDB اتشالت عشانه، وهو
  نفسه مش بيكتب حاجة في الـDB.
- **مش بيعطّل الطالب:** التسليم بيعمل `put_nowait` واحد ويكمّل. لو LangSmith واقع أو بطيء،
  الـtrace بيتعدّ كفشل أو بيتشال، والتسليم والفهرسة مش بيتأثروا.
- **المفتاح:** `LANGSMITH_API_KEY` عمره ما بيتطبع، ولا بيظهر في أي `repr` أو log أو رسالة
  خطأ.
- **الأزمنة لكل stage** (embedding/qdrant/rerank/delivery) بتتلقط من نفس الـprocess. لو
  الـjob اتولّد في process واتسلّم في process تاني (restart مثلًا)، الأزمنة دي بتغيب من
  الـtrace، وده مقبول ومش بيخترع قيم. نفس الكلام للـcandidates، والـcold-start requeues،
  ووقت رسالة الطالب.
- **مش بيغيّر الترتيب:** الـcandidates قبل وبعد الـrerank projection للقراءة بس من قيم
  الـretrieval اتحسبت خلاص؛ لو بناؤها فشل بتبقى `None` والـretrieval بيكمّل زي ما هو.

## الإيقاف

اعمل `RAG_TRACE_EXPORT_ENABLED=false`، أو امسح `.langsmith.runtime.env`، وبعدين أعد تشغيل
الخدمتين. من غير الملف، التتبّع مقفول (ده الافتراضي في الكود).

## الكود

- `scr/trace_redaction.py`: حد الـredaction الوحيد، وقاعدة الموافقة، وتحديد الـendpoint.
- `scr/trace_export.py`: الطابور (drop-when-full)، والأزمنة جوّا الـprocess، وtrace الفهرسة.
- `scr/trace_langsmith.py`: تحويل الـtrace لـrun tree في LangSmith (`langsmith==0.14.4`).
- `scr/integrations/raven_job_trace_loader.py`: قراءة الـjob من الـDB (composition root).
- `scr/integrations/raven_job_dispatcher.py`: توصيل الـloader والـexporter للـdispatcher.
- `scr/stores/library/worker.py`: trace الفهرسة.
- `scr/stores/library/retrieval_context.py` (`retrieval_trace_facts`): الـcandidates قبل وبعد الـrerank.
- `scr/stores/documents/extraction.py` (`observe_extraction`): حجم الملف وعدد الصفحات والـOCR.
