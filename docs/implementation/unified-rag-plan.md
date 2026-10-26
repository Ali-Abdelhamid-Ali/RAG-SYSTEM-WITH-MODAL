## آخر تحقق محلي — مرشحv10، دون تشغيل مدفوع جديد

أُغلق عيب اختيار المفتاح الأساسي باختبارات46ناجحة ومراجعة مستقلة. نجحت تهيئةCLIالكاملة تحت حلقة المفتاحين الفعلية مع منعHTTP واستبدال حلقة الاختبار فقط بعد التهيئة؛ صفر استدعاءات وصفر حجوزات. المرشحv10 محلي، وAPIالمشتركة ما زالتv11. هذا ليس قبولًا للإجابات أو الصور أو رحلةRaven. يظل الإجمالي54Embedding و2Rerank وصفر إجابات/مساعد، وحجز$8.30 من السقف الموافق عليه$10.20. دليل التفاصيل فيأعلى`verification-status.md`؛ الجولات الفاشلة وأدلتها أدناه محفوظة.

## الحالة التنفيذية الحالية — تحديث بعد الجولة الفعلية 2026-10-04

هذا التحديث يتقدم على عبارات الحالة التاريخية أدناه، دون تغيير أدلتها:

- نُفذت فهرسة LangChain SemanticChunker الفعلية لثلاثة مصادر معزولة:5/6/5 قطع، وجملة العمر كاملة داخل قطعة242توكن تمتد عبر الصفحتين0/1. التقاطا الاسترجاع014/023 حقيقيان ومطابقان بنيويًا؛ في014 توجد إجابة داعمة بديلة صحيحة في المرتبة1، والمرجع التقليدي في المرتبة2. لا يعني ذلك قبول الجودة العامة أو معايرة العتبة.
- API المشتركة ما زالتv11؛ مرشح الإجاباتv9 اختُبر محليًا. تعديلات الرد المنظم/الوصف البصري والواجهة وخصوصية الأدلة وأداة اقتراح المعايرة محلية، وليست إثباتًا لجودة إجابة مولدة أو رحلة Raven الكاملة.
- آخر تشغيل توقف بعد طلبيEmbedding لاختبار التكافؤ، وقبل الاسترجاع/الإجابة، بسبب تحقق هوية مفتاحGateway المساعد في الإعداد المسلح. الإجمالي52Embedding و2Rerank وصفر إجابات/استدعاءات مساعدة؛ التقدير المحجوز$8.10 وليس فاتورةالمزود. إغلاق الحاوية مؤكدstopped/tasks0 عند17:50:21Z، في`.cache/paid-round-20261004/answer-v3-final-reconciliation.json`. المتبقي النظري$1.90 داخل القيد القديم، دون تمديد المهلة أو إعادة الضبط.
- الترتيب المتبقي: إصلاح وفحص إعداد الهوية محليًا → قبول حالات الإجابة التاريخية الفعلية → بيانات التطوير والمعايرة → فهرسة المصدرين الجديدين وربطهما → التحقق المستقل30حالة → الصور وRaven بستةطلاب ومشرف → استعادة البيئة الكاملة والحمل وحزمة التشغيل. لا استدعاءات إضافية ضمن تحديث الوثائق.
- OCR مستبعد بطلب المستخدم`user_requested_skip`؛ لا يُعد ناجحًا. التفاصيل الحالية في`verification-status.md` و`unified-rag-todos.json`، وتقدير العمل اللاحق في`next-round-cost-proposal-20261004.md` يميز حجز الاستدعاءات عن تكلفة زمن الحوسبة الفعلية.

تصحيح محلي لاحق دون إعادة تشغيل: كانMount المقيّم يحتوي مفتاحًا واحدًا؛ صُحّح إلى حلقة المفتاحين الموجودة دون تغيير هوية الإجابة أو حد الاستدعاءات المساعدة0. نجحت5اختبارات، ثم تهيئةv9 المعزولة وفحص الحالات الثلاث مع منعHTTP وصفر استدعاءات. لا توجد إجابة فعلية بعد؛ تكلفة الحجز المحافظة لإعادة الجولة كاملة$2.10 تتجاوز المتبقي$1.90، فلا إعادة تشغيل تلقائية.

## تحديث اختيار مكتبة التقسيم — 2026-10-04

طلب المستخدم صراحة استخدام `langchain_experimental.text_splitter.SemanticChunker`؛ لذلك التنفيذ الجديد يستدعي المكتبة الفعلية بالإصدار المثبت `0.4.2`، وليس خوارزمية التقسيم الدلالي المحلية السابقة. يحافظ المحوّل على النص الأصلي ونطاق الصفحات، ويحد دفعات Embedding بثمانية مدخلات، ثم يطبق حد التوكنات بصورة مستقلة. `min_tokens=64` معلومة إرشادية وليست حدًا أدنى تفرضه المكتبة.

- إعداد البداية الجديد: `percentile=95` و`buffer_size=1`؛ تجارب المقارنة تستخدم 90/95/97. لا تعادل هذه القيم عتبة المسافة القديمة `0.45`.
- ملفات الاختيار والتقارير القديمة تبقى أدلة تاريخية؛ يرفض المقيّم تمرير سياسة الخوارزمية القديمة إلى المكتبة الجديدة بدل إعادة تفسيرها. خط مقارنة الجمل الجديد معلن باسم `sentence-recursive-exact-token-baseline-v1`، ولا يُدّعى أنه مطابق للتقسيم التاريخي.
- تحقق توافق الاعتماديات محليًا دون شبكة داخل صورة Python 3.12: إضافة المكتبة وحدها دون ترقية LangChain Core أو Community. اختبارات مقيّم المقارنة: 23 ناجحة. حزمة الدمج المحلية المثبتة: 230 ناجحة و3 اختبارات قاعدة بيانات متخطاة صراحة، ثم اختباران مستقلان ناجحان على MariaDB مؤقتة. تحققت بصمات 159 ملفًا من المكتبة داخل صورة المرشح v5 مقابل العجلة الرسمية؛ الصورة بُنيت ولم تُنشر، واختبار استيراد واستدعاء `SemanticChunker` الحقيقي ناجح.
- هذه حالة تنفيذ واختبار محلي، **وليست قبولًا لجودة الاسترجاع أو الصور**. لا تتحول الفهارس القائمة تلقائيًا ولا تُنسب نتائج الخوارزمية السابقة إلى المكتبة الجديدة.
- المكتبة تصف نفسها تجريبية ويشير مستودعها إلى إنهاء صيانتها؛ نعزل استعمال `SemanticChunker` ونثبت الإصدار ونختبره. المصادر الأصلية: [بيانات الإصدار](https://pypi.org/project/langchain-experimental/0.4.2/) و[المصدر الرسمي](https://github.com/langchain-ai/langchain-experimental/blob/main/libs/experimental/langchain_experimental/text_splitter.py).

## قرار التنفيذ المحلي المعتمد — 2026-10-04

هذا القسم يلخّص أحدث خطة وافق عليها المستخدم، ويتقدم على القرارات التاريخية أدناه. التنفيذ جارٍ؛ لا تعني موافقة الخطة اعتماد الميزانية المدفوعة.

- التسليم: قبول MVP في البيئة المحلية المعزولة وحزمة نشر ورجوع؛ لا نشر خارجي أو على الجامعة.
- Semantic هو المسار النهائي المطلوب، مع مقارنة القديم والجمل كخطوط أساس. التراجع يمنع التفعيل إلى أن يُصلح.
- حفظ MariaDB/Redis/Qdrant محليًا وخدمة L4 واحدة. لا إضافة Celery أو RabbitMQ أو مقيّم منافس.
- إغلاق اختلاف الصورة عن المصدر ومتطلبات schema الحالية قبل ترقية البيئة؛ اختبارات الميزة ثم تكاملها ثم regression.
- معايرة Reranker جزء من بصمة التقييم؛ تحديث الحد أو artifact يستلزم receipt جديدًا. التحويل sigmoid درجة ارتباط، وليس احتمال صحة.
- استكمال واجهة المواد 1..8، عزل history عبر epochs، صور فعلية موثقة، وبث النص المنظم فقط حتى الاعتماد النهائي.
- إضافة مراقبة محلية خاصة: Prometheus/Grafana، أربع لوحات للأسئلة/RAG/المكتبة/الموارد، بلا بيانات الطلاب في labels.
- CI بلا GPU افتراضيًا، صورة محددة بالبصمة، مهاجرات إضافية، قبول يتجاوز فتح المنفذ، واختبار استعادة الأصول مع قواعد البيانات.
- الترتيب: baseline والعزل → Semantic والصفحات → قبول الأدلة والرد → الصور والمواد → Raven → الفهرسة والمراقبة → الاستعادة والحمل وحزمة النشر.
- سجل الموازنة المدفوع المعتمد لهذه الجولة لا يُصفّر؛ أوقفت الاستدعاءات الجديدة بعد قرار استبدال التقسيم بـ LangChain حتى تُبنى صورة وسياسة جديدة وتراجع، ولا يعني ذلك قبول جودة أو إطلاق مرحلة مدفوعة جديدة.

> تحديث قرار المستخدم — 2026-10-04: Semantic Chunking أصبح المسار المطلوب للتنفيذ. قرار المقارنة السابق محفوظ أدناه كتاريخ؛ تقسيم الجمل والعناوين يبقى baseline فقط. التفعيل يتم على نسخة فهرسة جديدة بعد اختبار سلامة النص والصفحات والاسترجاع، دون تحويل المجموعات الحالية تلقائيًا. إذا ظهر تراجع، يُسجّل ويُعالج ولا يُخفى أو يُستبدل الاختبار.

# الخطة الموحّدة لمراجعة وإصلاح واستكمال نظام RAG وRaven

## ١. الهدف والقرارات المعتمدة

نجمع خطط المكتبة والتقييم وتشغيل النماذج وتعديلات الاختبارات اليدوية في قائمة واحدة، ثم نعالج الأسباب المثبتة للمشكلات ونختبر كل مرحلة منفصلة، وبعدها الدورة الكاملة.

هذه خطة تنفيذ مبنية على مراجعة الملفات الأساسية والكود والعينات السابقة، **وليست إعلانًا بأن التدقيق الشامل أو الإصلاحات اكتملت**. أثناء إعدادها لم نعدّل الملفات أو نشغّل GPU.

**القرارات المثبتة:**

- الاعتماد على الطريقة الأفضل بالقياس؛ Semantic Chunking مرشح، وليس شرطًا لاعتماد تقسيم متراجع.
- اختيار مادة أو أكثر من التسجيلات الفعلية عند إنشاء الشات، وإمكان تغييرها لاحقًا مع فصل السياق.
- حفظ اختيار الشابترات والملفات للشات؛ كل سؤال يحتفظ بلقطة مستقلة من اختياراته.
- حاوية L4 واحدة أثناء جولة التشغيل، تضم BGE-M3 Hybrid وReranker وMedMo FP8؛ لا تشغيل متزامن لخدمات GPU القديمة.
- حد BGE يبلغ 8192 توكن، وأبعاد Dense تظل 1024. حد الإجابة 512 توكن.
- توحيد الفهرسة على الخدمة نفسها مرحلة مستقلة، مع أولوية للأسئلة وعدم تحويل الفهارس القديمة تلقائيًا.
- بث تدريجي داخل رسالة واحدة، بحالة «جارٍ التحقق» حتى اعتماد النتيجة أو إعلان فشلها.
- تقدير مستقل للاستدعاءات والتكلفة قبل الاختبارات المدفوعة. لا تصفير للسجل السابق أو تجاوز سقفه.
- التنفيذ والاختبارات داخل البيئة المحلية المعزولة؛ لا تعديل لجداول الجامعة أو نشر على خادمها.
- الخطة هنا في الشات؛ عند بدء التنفيذ تُحدّث وثائق المشروع بحيث يصبح لها مرجع واحد واضح.

## ٢. نقطة البداية وما يحتاج تصحيحًا

| الجزء | ما تدعمه الأدلة الحالية | العمل المتبقي |
|---|---|---|
| المكتبة والصلاحيات | تنفيذ موجود واختبارات سابقة | إعادة إثبات المسار المستخدم والنسخ والحذف والعزل على النسخة المعتمدة |
| النماذج على L4 | تشغيل واستدلال فعلي سابق | تثبيت بصمات الأوزان والمعالج والقالب ومطابقة الخدمة المنشورة |
| التقسيم | الحالي 700/200 بعدّاد تقريبي؛ Semantic موجود للمعاينة | المقارنة على أدلة أفضل، وتمرير نطاق الصفحات قبل أي تفعيل |
| جودة Semantic | تحسّن اتصال جملة العمر، دون تحسن عام مثبت في الاسترجاع | لا نعتمده لمجرد نجاح شكل المقاطع |
| المواد داخل الشات | العقد الحالي يقبل مادة واحدة | عقد متعدد المواد وتحديث الواجهة والصلاحيات والسياق |
| ميزانية البرومبت | المسار المقروء يحجز 2000 توكن رغم حد توليد 512 | مصدر إعداد واحد وعدّ مطابق للموديل |
| المراجع والإجابات | حالات صحيحة دون استشهاد، وغموض وخروج عن المصدر فشلا | بوابة أدلة وعقد رد وتحقق مرتبط بالمراجع |
| الصور | وصول الصورة مثبت في تجارب، لكن الجودة غير مقبولة | مقارنة مرجعية مضبوطة؛ السبب النهائي غير محسوم |
| Raven | نجاح نصي سابق مع الحفظ وإعادة الفتح | تتبع البث والصور والأعطال والستة طلاب كاملًا |
| الوثائق والتقييم | خطط وتعديلات متراكمة بنتائج تاريخية مختلفة | إزالة التعارض دون حذف تاريخ المحاولات |

**تنظيم الأدلة:**

لكل بند نسجل: المتطلب المتفق عليه، والتنفيذ الموجود، والسلوك المثبت. ولكل ملاحظة نوع واحد: عيب مثبت، خطر محتمل، متطلب غير منفّذ، أو دليل ناقص.

نسجل بصورة مستقلة حالة الدليل، وشدة الأثر، وهل يمنع القبول. وجود `UNKNOWN` يسمح باستكمال المراجعة، لكنه لا يسمح باعتماد عزل الطلاب أو الحذف دون إثبات.

## ٣. التنفيذ بالترتيب والأولويات

### المرحلة 0 — تجميع الخطط وتثبيت خط الأساس

**تغطي:** T01، وكل بنود المراجعة الأخيرة.

- دمج T01–T14 وR01–R05 وG01–G12 ومراحل الخطة القديمة في سجل واحد؛ لكل بند أصل الطلب، حالته، اعتماده على غيره، واختبار إغلاقه.
- أحدث قرار صريح منك يحل محل القديم؛ نؤرشف القرار القديم بدل محو تاريخه.
- حفظ Git commit والتغييرات غير الملتزم بها دون تنظيفها أو استبدالها.
- مقارنة المصدر المحلي، وصورة Docker، والـmounts، والكود داخل الحاويات المحلية المتاحة. ما يتطلب إيقاظ GPU يبقى غير متحقق.
- إعادة إثبات اختلاف البرومبت المحلي والمنشور بدل توريثه كحقيقة دائمة.
- توثيق أربعة مسارات منفصلة: معالجة الملفات، السؤال، الصورة، والبث والحفظ.
- تثبيت إصدارات النماذج وTokenizer وProcessor والقالب والمكتبات وسياسة البحث والتقسيم.
- كود تجهيز MedMo يشير إلى `MedMO-8B-Next`؛ نثبت أصل الأوزان الموجودة وبصمتها، ولا نستنتج النسخة من اسم المجلد.
- مراجعة الميزانية التاريخية وإعداد تقدير جديد يشمل الإجابات والعناوين وإعادة الصياغة والتقييم وEmbedding وRerank ووقت GPU.

**شرط الانتقال:** تقرير baseline قابل لإعادة الفحص وقائمة اختلافات مرتبة بالأثر. تنتهي المراجعة المقيدة بالقراءة عند هذا التقرير؛ التعديلات تبدأ في مرحلة التنفيذ اللاحقة.

### المرحلة 1 — حماية البيانات وعقود التوافق

**تغطي:** G01، G02، G05، G06، وجوانب الأمان في G07.

- التحقق من البرامج الخمسة والروابط الأكاديمية الأصلية والمفقودة، وفصل المستوى الدراسي عن العام الدراسي.
- إثبات استقلال محتوى المادة المشتركة بين برنامجين.
- مراجعة دور المشرف والتسجيل الفعلي من الباك إند؛ توقيع الخدمة لا يمنح صلاحية المشرف.
- تطبيق فلاتر المالك والمادة والنسخ المنشورة على فرعي Dense وSparse قبل إرجاع المرشحين.
- اختبار أن تغيير الصلاحية أو إلغاء النشر يمنع الطلبات الجديدة، وأن الطلب الجاري يحتفظ بلقطته المصرح بها.
- تحديد نهاية حجز نسخة البحث عند نسخ الأدلة اللازمة إلى لقطة الطلب؛ لا تحرير مبكر إذا بقي اعتماد على الأصل.
- مراجعة آثار الحذف على الملفات والنصوص والمتجهات ونسخ الأدلة وذاكرة الشات والكاش؛ لا يعد حذف صف واحد حذفًا كاملًا.
- الاحتفاظ بالحد الأدنى من سجل التدقيق دون إبقاء نص الطالب المحذوف داخل السجلات التشخيصية.
- عدم تغيير المصدر الفعّال حتى اكتمال فهرسة البديل والتحقق منه؛ فشل البديل لا يعطل السابق.
- رفض حذف قسم له أبناء أو ارتباطات غير معالجة.

**شرط الانتقال:** نجاح اختبارات العزل والنسخ والحذف المطلوبة، وعدم وجود عيب وصول غير مصرح به مفتوح.

### المرحلة 2 — الاستخراج والتقسيم ونطاق الصفحات

**تغطي:** T02–T04، G03، وجزء من G04.

- اختبار كل صيغة منفصلة: TXT، PDF النصي والممسوح، DOCX، PPTX والروابط؛ الصور المرفقة بالشات لها مسار مستقل.
- تثبيت حدود الملفات العامة عند 50 MiB و500 صفحة، مع حدود فك الضغط والذاكرة ومدة الاستخراج. حدود الصور الحالية مستقلة ومعلنة.
- مقارنة الاستخراج بالصفحات الأصلية: ترتيب الأعمدة، الجداول، القوائم، الكلمات المقطوعة، النفي والأرقام والوحدات.
- مقارنة المحرك الحالي بمرشح يفهم تخطيط الوثيقة، مثل Docling، على البيئة المحلية أولًا؛ لا تغيير تلقائي للمحرك. [توثيق Docling](https://docling-project.github.io/docling/reference/pipeline_options/)
- فصل النص الأصلي عن نسخة البحث المنظّفة، مع خريطة تربط التحويلات بالأصل. تطبيع العربية تجربة محددة، وليس تحويلًا شاملًا للحروف.
- قياس التوكنات بالـTokenizer المثبت، وفحص الرفض أو القص لكل مسار مستقلًا.
- مقارنة ثلاث عائلات: الحالي، والجمل والعناوين، وSemantic. تثبيت الاستخراج أثناء مقارنة التقسيم.
- استخدام إعداد Semantic السابق كنقطة تجربة محفوظة، لا إعداد إنتاج معتمد.
- حفظ الجمل العابرة للصفحات حيث تسمح الميزانية، وتوثيق القطع الاضطراري للجمل الطويلة.
- تمرير `pages/source_spans` وإصدار السياسة من manifest إلى Qdrant والبحث والبرومبت وRaven.
- توفير معاينة مصرح بها للمقاطع في Swagger تعرض النص والنطاق والتوكنات وسبب الحد والسياسة.

الأبحاث لا تثبت تفوق Semantic بصورة عامة؛ لذلك قرارنا يعتمد على الاختبار الخاص بمحتوانا. [Qu وآخرون، NAACL 2025](https://aclanthology.org/2025.findings-naacl.114/)

**شرط الانتقال:** عدم فقد النص أو خلط المصادر، وصحة نطاق الصفحات، وعدم تراجع المقاييس المعتمدة على مجموعة تحقق جديدة. عند التعادل نختار الأقل تعقيدًا وتكلفة.

### المرحلة 3 — الاسترجاع والدرجات وفهم السؤال

**تغطي:** T05–T07، R02، R03.

- تثبيت Hybrid وRRF كمسار العمل المستهدف، مع Dense كخط مقارنة. لا استخدام عتبة Dense القديمة على نتيجة Hybrid.
- الاحتفاظ حتى 50 مرشحًا لإعادة الترتيب، ثم حتى 5 مقاطع ضمن ميزانية السياق.
- إزالة التكرار بهوية المصدر والنسخة والمقطع، لا بتشابه النص وحده.
- توثيق معادلة RRF وثابتها الفعلي؛ لا اعتبار RRF احتمال صحة أو تغيير إعدادها لمجرد اختلافه عن مثال منشور. [Qdrant](https://qdrant.tech/documentation/search/hybrid-queries/)
- عرض درجة Reranker المحولة بـSigmoid من 0 إلى 1 مع الخام وطريقة التحويل. تُسمى درجة ارتباط، لا نسبة صحة. [بطاقة BGE Reranker](https://huggingface.co/BAAI/bge-reranker-v2-m3)
- معايرة حد قبول المقاطع على مجموعة تطوير تشمل الأدلة الصحيحة وغير المرتبطة. إذا لم يفصلها حد مناسب، لا نختلق حدًا ناجحًا.
- فصل ثلاثة قرارات: فهم السؤال، وقبول المقطع، وكفاية مجموعة الأدلة. الارتباط وحده لا يثبت الكفاية. [Sufficient Context، ICLR 2025](https://arxiv.org/abs/2411.06037)
- السؤال المبهم بلا مرجع واضح يطلب توضيحًا؛ المتابعة تستخدم تاريخًا مصرحًا ومرتبطًا بالمواد الحالية.
- إعادة الصياغة التوليدية تبقى مغلقة حتى تثبت فائدة قابلة للقياس وتدخل الميزانية.
- فشل Reranker لا يتحول تلقائيًا إلى إجابة من مقاطع غير معايرة؛ الافتراضي خطأ خدمة واضح، والاستثناء يحتاج سياسة fallback مختبرة.
- أي إضافة سياق قسم أو جيران تلتزم بنفس المصدر والنسخة والصلاحيات والميزانية.

**شرط الانتقال:** نجاح حالات الغموض والمتابعة ونقص المصادر والتعارض، مع دليل على تحسن الاسترجاع دون تسريب.

### المرحلة 4 — عقد الإجابة والاستشهاد والبث

**تغطي:** T08–T10.

- عقد مخرجات منظّم يدعم: إجابة، طلب توضيح، أو عدم كفاية مصادر. الفشل التقني حالة منفصلة.
- التحقق في نهاية سلسلة LangChain، دون إنشاء سلسلة توليد إضافية لإصلاح التنسيق تلقائيًا.
- اختبار التوليد المقيد بالمخطط في نسخة SGLang المثبتة؛ دعم الوثائق العامة لا يكفي لإثبات التوافق المحلي. [SGLang Structured Outputs](https://docs.sglang.io/docs/advanced_features/structured_outputs)
- السؤال البسيط يحصل على إجابة مختصرة؛ لا فرض مقدمة وشرح وملخص مكرر على حقيقة من سطر واحد.
- لا اختلاق نقطة سوء فهم؛ التصحيح عندما يثبتها السؤال والأدلة.
- كل استشهاد يشير إلى مصدر أُرسل فعلًا، ثم يُفحص دعم الادعاء بصورة مستقلة عن صحة JSON وصحة المعرّف.
- البيانات مثل التوكنات والتوقيت والنموذج تأتي من الخدمة والسجل، لا من النص الذي يولده الموديل.
- توحيد حد الحجز والتوليد عند 512، وحساب القالب والتاريخ والصورة ضمن السياق الفعلي.
- عدم عرض JSON الخام أثناء البث؛ تعرض الواجهة النص المفكوك في الرسالة نفسها بحالة تحقق معلقة.
- الرد غير الصالح مثل `[` أو المقدمة الناقصة لا يصبح نجاحًا لمجرد `finish_reason=stop`.
- حفظ النتيجة النهائية المطابقة لما تعرضه الواجهة، مع حالة الفشل عند عدم اجتياز التحقق؛ دون إعادة توليد تلقائي لطلب مجهول النتيجة.

**شرط الانتقال:** رد مكتمل بلغة السؤال، ومراجع سليمة، وبيانات فعلية، وتطابق الواجهة مع الحفظ.

### المرحلة 5 — تشخيص الصور وإغلاق عيب الجودة

**تغطي:** T11، T12.

- تثبيت الصورة والسؤال وبصمة الملف وإعدادات التوليد.
- التحقق من الملكية ونوع الملف والحجم والبكسلات، وإرسال بيانات الصورة الفعلية بالصيغة المدعومة؛ لا روابط عشوائية يحددها المتصفح.
- مطابقة طريقة الاستعمال مع **نسخة النموذج والمعالج الفعلية**. المرجع الحالي المناسب للتحقق الأولي هو [MedMO-8B-Next](https://huggingface.co/MBZUAI/MedMO-8B-Next)، ثم تثبيت revision المطابق.
- مقارنة تجهيز المعالج والقالب وتوكنات الصورة ونهاية التوليد قبل اتهام الأوزان أو المحرك.
- تغيير عامل واحد في التجربة: مسار الاستدلال، ثم القالب، ثم الدقة. مقارنة FP8 بالأوزان المرجعية تجربة منفصلة إذا بقي السبب غير محسوم.
- الاختبارات المرجعية تُجدول بالتتابع؛ لا تشغيل GPU ثانية لتسهيل المقارنة.
- مقارنة الصورة وحدها، ثم مع أدلة مناسبة، ثم مع أدلة ضعيفة، وإضافة ضوابط صورة غائبة أو مختلفة.
- عند رفض الأدلة النصية يسمح بالوصف البصري المحدود، دون تحويله إلى تشخيص مستند إلى مصادر غير موجودة.

**شرط الانتقال:** وصف عربي مكتمل ومتوافق مع الصورة، وقراءة التسميات الواضحة دون تخمين، ثم نجاح المسار نفسه عبر Raven. وصول الصورة أو HTTP 200 ليس شرط قبول كافيًا.

### المرحلة 6 — تعدد المواد واستكمال Raven

**تغطي:** T13، T14، G07.

- منع إرسال أول سؤال قبل اختيار مادة أو أكثر من تسجيلات الطالب الفعلية.
- حفظ الشابترات والملفات كاختيار مستمر، وإتاحة تغييره دون إعادة اختياره لكل سؤال.
- إصدار جديد لعقد الاختيار يقبل مجموعة مواد، ولكل مادة شابتراتها وملفاتها.
- عند تغيير مجموعة المواد يبدأ نطاق سياق جديد؛ يبقى التاريخ ظاهرًا، لكن لا يدخل تاريخ النطاق السابق تلقائيًا في الاسترجاع أو الذاكرة الجديدة.
- كل سؤال يحتفظ بإصدار اختيار ثابت. تعديل الاختيار لاحقًا لا يعيد تفسير طلب جارٍ.
- التحقق من كل مادة على حدة قبل البحث، ثم دمج المرشحين المصرح بهم. لا حصة إلزامية لكل مادة تُدخل مقاطع ضعيفة.
- ترقية توافقية للعقود القديمة؛ الشات القديم ذو المادة الواحدة يظل قابلًا للقراءة.
- اختبار تحميل الحساب والرفع وإعادة الفتح وتعديل السؤال وتكرار الإرسال وانقطاع العميل وإعادة تشغيل العامل.
- اختفاء Thinking عند أول محتوى، رسالة مساعد واحدة، ومنع الرد القديم من استبدال رد السؤال المعدل.
- الذاكرة تحت تحكم الطالب، ومقيدة بالمالك ونطاق المواد؛ ردود المساعد السابقة ليست دليلًا علميًا.

**شرط الانتقال:** نجاح سيناريو ستة طلاب ومشرف، مع تغييرات المواد والمصادر، وعدم وجود ردود مكررة أو تسريب أو اختلاف بين العرض والحفظ.

### المرحلة 7 — توحيد معالجة الملفات والتشغيل على L4

**تغطي:** G04، G08، G09.

- توصيل عامل الفهرسة بالخدمة الموحدة عبر Gateway الموقّع بعد تحقق التوافق.
- إبقاء استخراج الملفات وطابورها وMariaDB وQdrant محليًا.
- إعادة استخدام نسخة BGE واحدة؛ لا إنشاء نسخة ثانية داخل عملية أو عامل إضافي.
- فصل طابور الأسئلة عن أعمال الفهرسة؛ أولوية الأسئلة، ودفعة فهرسة واحدة جارية مبدئيًا بحجم يصل إلى 8، ضمن حدود التوكنات والجسم.
- لا إلغاء وهمي لعمل CUDA جارٍ؛ تُوقف الدفعات التالية ويظل المورد محجوزًا حتى تنتهي العملية الفعلية.
- المحافظة على idempotency ومعرّفات المقاطع الثابتة ومحاولات المعالجة المحدودة.
- قياس الذاكرة وKV الفعلي والتزامن؛ 48/32 والـsemaphore إعدادات مرشحة لا ضمان سعة.
- مراجعة `@app.server` حسب نسخة Modal المستخدمة، وعدم نسخ إعدادات `@modal.concurrent` الخاصة بالتشخيص إلى مسار الخدمة بلا تحقق. [Modal Servers](https://modal.com/docs/guide/servers)
- الالتزام بمهلات الاختبار: بدء 900 ثانية، سؤال 600، Modal ‏660، استرجاع حتى 60، lease ‏720، وQdrant ‏3 ثوانٍ مع محاولتين إضافيتين آمنتين.
- إعادة النشر مع سقف GPU واحد قد تتطلب انقطاعًا مخططًا؛ لا نعد بتحديث بلا انقطاع ثم نشغّل حاويتين.
- أي تغيير تقسيم أو تمثيل ينتج نسخة جديدة، والتحويل بعد التحقق مع إمكانية الرجوع. لا مسح للمجموعات القائمة.

**شرط الانتقال:** فهرسة وسؤال فعليان على الخدمة الموحدة دون تكرار أو تجاوز موارد أو تراجع جودة، مع إثبات صحة بيانات التخزين.

## ٤. العقود والاختبارات والتشغيل الموحّد

**التغييرات المتوقعة في العقود:**

- اختيار مصادر متعدد المواد بإصدار جديد وقراءة متوافقة للإصدار القديم.
- نطاق صفحات ومواضع أصلية وسياسة تقسيم موثقة لكل مقطع.
- درجات خام ومحولة، مع اسم طريقة التحويل وإصدار المعايرة.
- قرار إجابة وحالة تحقق واستشهادات وبيانات تشغيل لكل رد.
- أحداث بث تدعم النص الجزئي والاعتماد أو الفشل النهائي.
- معاينة مصرح بها في Swagger للمقاطع والمراحل؛ لا كشف لملفات طالب آخر أو للبرومبت الداخلي عبر واجهة عامة.
- مهاجرات إضافية محدودة في جزء RAG؛ لا إعادة كتابة للهستوري أو إعادة توليد بصمات اللقطات القديمة.

**تشغيل واحد، وتقارير منفصلة لكل مرحلة:**

1. اختبارات الكود والعقود والمحاكاة.
2. تكامل MariaDB وRedis وQdrant معزول وقابل للتنظيف.
3. اختبارات النماذج الفعلية بعد اعتماد الميزانية.
4. سيناريو Raven والطلاب الستة.
5. تقييم الاسترجاع والإجابات.
6. تقرير موحّد وإغلاق الموارد، حتى عند الفشل.

نوسّع المشغّل الموجود بدل إنشاء مشغّل منافس. كل اختبار يسجل: هل نُفّذ، هل يغيّر بيانات، هل يستدعي خدمة مدفوعة؛ مع نتائج كل مرحلة وتوقيتها.

**مجموعة إعادة الاختبار الإلزامية:**

- وضوح القريب والبعيد في myopia.
- عمر التشخيص مع الجملة العابرة للصفحات.
- سؤال cataract surgery مع مصادر myopia فقط.
- `What are its steps?` دون تاريخ.
- متابعة التصحيح بالإنجليزية والعربية.
- صورة العين دون RAG ومع أدلة مناسبة وضعيفة.
- المراجع المفقودة أو غير الداعمة، وتعارض المصادر وحقن التعليمات.
- تعديل السؤال وتكراره والانقطاع وإعادة التشغيل.
- سحب التسجيل، وإلغاء النشر، وتبديل النسخة والحذف أثناء الطلب.
- الملفات الفارغة والتالفة والكبيرة والروابط الداخلية والتحويلات إلى وجهات داخلية.
- نفس الملف مرفوع من طالبين؛ الاشتراك في collection ليس فشل عزل بحد ذاته.
- تعطل Reranker وEmbedding وQdrant وMariaDB، وانتهاء المهلة وقطع البث.

**تقييم الجودة:**

- المجموعة السابقة تصبح regression؛ لا تُسمى اختبارًا مستقلًا جديدًا.
- تطوير ومعايرة على مجموعة منفصلة، ثم تجميد السياسة قبل مجموعة التحقق الجديدة ذات 30 حالة.
- قبول أدلة بديلة صحيحة، بدل الاعتماد على عبارة حرفية واحدة.
- قياس الاسترجاع، وصحة الصفحات، ودعم الادعاءات، واللغة، والاكتمال، والتوضيح والامتناع منفصلة.
- حالات Raven جزء من الجولة المحسوبة.
- لا قبول مع تسريب، أو استشهاد مزيف، أو الحالات الحرجة المعروفة غير المعالجة.
- الطريقة الجديدة لا تُفعّل إذا تراجعت عن baseline في المقاييس الأساسية؛ النتيجة السلبية قرار صالح وليست سببًا لتغيير الاختبار حتى ينجح.
- أي مجموعة تحقق استُخدمت لتعديل الحل تتحول إلى regression، ويُفصح عن ذلك.
- نجاح 30 حالة لا يساوي دقة طبية شاملة أو اعتمادًا سريريًا.

## ٥. شروط التسليم والضبط المستمر

- لكل إصلاح: دليل فشل محفوظ → سبب محدد → تعديل محدود → اختبار الحالة → regression مرتبط → مقارنة → قرار قبول أو إبقاء البند مفتوحًا.
- كل اختيار بحثي يسجل المرجع الأصلي، وتاريخه وإصداره، والفرضية المستفادة، وتجربتنا التي تؤيدها أو ترفضها. الوثائق لا تعوض قياس التطبيق.
- فحص الأسرار والسجلات والأدلة دون طباعة القيم؛ تسريب بيانات الطلاب مسار مختلف عن تدوير مفاتيح.
- مراجعة الصلاحيات وحدود الرفع والـrate limits وCORS ورسائل الأخطاء.
- تتبع الطلب بين الواجهة والعمل والنماذج والحفظ، دون نصوص خاصة في اللوج أو تصدير تلقائي لطرف ثالث.
- اختبار استعادة MariaDB وQdrant والأصول إلى بيئة مؤقتة والتحقق من اتساق النسخ.
- قياس الحمل بعد قبول الجودة: البداية الباردة، أول توكن، p50/p95/p99، الطوابير والتكلفة؛ لا استنتاج سعة الإنتاج من عينة صغيرة.
- لا رفع تلقائي للموارد أو تغيير الكمّية. إذا لم تكفِ L4 تُعرض نتيجة القياس وبدائلها قبل تغيير القيد.
- لا حذف للخدمات والملفات القديمة قبل نجاح تحويل جميع المسارات واختبار الرجوع.
- التسليم يشمل قائمة TODO نهائية بحالاتها، أمثلة Swagger، تقارير كل مرحلة، حدود التشغيل المقاسة، والعيوب المتبقية.
- نشر الجامعة وKubernetes والاعتماد الطبي خارج القبول الحالي. واجهة إدارة المشرف الكاملة تبقى مرحلة لاحقة؛ إدارة المكتبة الحالية عبر FastAPI وSwagger.

**الأولوية التنفيذية:** تثبيت الحقيقة والإصدارات → العزل والعقود → النص والصفحات → قبول الأدلة والإجابة → الصور → Raven متعدد المواد → توحيد الفهرسة → قبول شامل → استعادة وحمل وتنظيف.
## Implementation checkpoint — 2026-10-04, GPU-free local rollout

The isolated API/Bench and schema12 are now actually running; source readback, live auth, browser selection persistence and private monitoring have receipts in `verification-status.md` and `gpu-free-rollout-receipt-20261004.md`. These supersede earlier stopped-runtime observations only. Model workers/gateways remain stopped. The old59/60 ledger has not been reset and this checkpoint does not authorize paid dispatch.

The proposed paid round still requires separate approval. Public Modal prices checked 2026-10-04: L4 $0.000222/second (four hours $3.1968 GPU-only), CPU $0.0000131/core/second and RAM $0.00000222/GiB/second; actual requested/used allocation and any region multiplier must be confirmed. The proposed $10 is an additional compute ceiling, not a guaranteed bill or permission already granted. Source: https://modal.com/pricing. Any approved run must stop at the first call/time/spend cap and stop the fixed-minimum warm container at cleanup. No price estimate substitutes for the runtime ledger.

Exact text accounting uses the pinned chat template with generation prompt, consistent with the original Hugging Face guidance: https://huggingface.co/docs/transformers/main/en/chat_templating. It remains opt-in until the local vocabulary/config/template pins are verified against the deployed model; image expansion is still a separate conservative reserve and needs processor/engine parity evidence.

Latest local merge checkpoint: API v7 deployed with252 matching source hashes, readiness and monitoring verified. See `local-mvp-checkpoint-20261004.md`. Overall acceptance remains OPEN; paid model tests have not started.

## Local follow-up evidence — clarification and extraction

- T07 has a narrow deterministic clarification route after authorized epoch filtering and before retrieval/model dispatch. Local slice: 218 Python contract/orchestration tests and 30 frontend tests; TypeScript and production UI build passed, full seven-patch chain applies. General ambiguity and model quality remain open. See [T07 receipt](t07-clarification-20261004.md). Evaluation propagation and final DB/broad-suite results must be reported separately when complete.
- DOCX extraction now preserves the supported ordered paragraph/table/list subset and rejects unsupported structures; independent review adds further fail-closed guards. This does not imply every DOCX layout is supported.
- Correctly rendered Arabic PDF diagnostics demonstrate clinically relevant Arabic-Indic number reversal in current text extraction. Cached Docling and OCR do not reliably fix it. No blanket Arabic normalization or automatic extractor replacement was enabled; acceptance remains blocked for the affected path. See [extraction evidence](extraction-quality-20261004.md).
- User decision `اعمل سكيب لجزء OCR`: OCR implementation, experiments, and OCR quality acceptance are deferred for this round (`user_requested_skip`), not passed. Existing OCR code, historical evidence, and regression tests remain retained. The text-PDF Arabic quality gate and MedMo image understanding remain in scope and are not closed by this decision.
- Latest source changes are not automatically the running image. Do not reuse earlier image, model, broad-suite or browser receipts as evidence for this source revision. Paid allocation remains unapproved; no model-quality closure is claimed.


## Acceptance File byte reads (2026-10-22)

Canary evidence reads private, lesson-bound Files with
`File.get_content(encodings=[])`. Frappe's default accessor can decode an
ASCII PDF to `str`; hashing a re-encoded string would not establish the
original file's digest. The canary keeps its strict `bytes` check and 1 MiB
bound. A non-bytes accessor result refuses with `file_content_not_bytes`;
check the deployed bridge version and binary accessor compatibility rather
than converting the result back to bytes.

The bridge audit found no other default `File.get_content()` reads. Native
attachment digests (`lms_read._sha256_file`), catalog PDF metadata parsing and
hashing (`files.reconcile`), and resumable uploads (`files._snapshot_part`)
already read binary streams. Text extraction runs downstream of the bridge;
the bench only probes PDF page metadata in an isolated process and uploads
the original bytes.

Regression cases cover a valid PDF that decodes as UTF-8, a valid binary PDF,
UTF-8 text, and a large file. Canary evidence, native SHA-256 and upload bytes
must match the original disk content. Non-bytes payloads and canaries over
1 MiB remain refused. These are offline tests with a disk-backed Frappe
accessor double; production acceptance must be rerun after deployment.

Press redeploy required: yes. No database patch or file rewrite is expected.
Before another GPU-backed acceptance run, call the commissioned
`acceptance_chain(kind=canary)` endpoint and verify HTTP 200 and the original
PDF SHA-256 with the existing authorization and scope checks intact.

## Live path P1 corrections

Generation uses the earlier of the current SQL lease, job deadline and retention
expiry as its signed request deadline. The HTTP client's read/write/pool timeout
uses the remaining deadline budget; connect remains at most two seconds. The
dispatcher's total wall clock bound still applies (including trickled responses).
The existing 30-second claim lease is not extended by this change. A request that
may have started generation remains uncertain after a timeout and is never
automatically sent again. No real provider latency or capacity is claimed here.

The retrieval manifest at `ASSISTANT_RETRIEVAL_MANIFEST_FILE` accepts an optional
`relevance` object:

```json
{"relevance": {"min_dense_score": "0.425", "min_rerank_score": "0.5"}}
```

Decimal strings preserve compatibility with the canonical manifest parser, which
forbids fractional JSON numbers. These values are also the defaults for existing
manifests. Dense is raw cosine,
validated within [-1, 1]; reranker is sigmoid relevance within [0, 1], as emitted
by both the local service and university gateway backend. Invalid types,
non-finite values and unknown relevance
keys refuse startup. Values at the cutoff are retained. The defaults come from
the existing synthetic development fixtures in
`test/scr/stores/library/test_evaluation_calibration.py` (cosine 0.425) and
`test_reranker_calibration.py` (sigmoid 0.5); they are not production calibration.
The manifest SHA already recorded on each job identifies any configured change.

Dense relevance is decided on metadata before text access. A successful search
with no retained candidates selects the negotiated general template, question-only
dependencies and fresh scope/generation gates on an index whose SQL readiness is
confirmed. An unrelated query on an actual non-empty in-memory Qdrant index tests
this path without a text read or reranker call. For dense survivors, the native
text-rerank gate remains mandatory. If reranking removes every candidate, final
mode selection also becomes general; those authorized text/rerank operations
remain honestly counted. Rerank relevance cannot be computed before reading its
input text. Missing general negotiation, unavailable indexes and retrieval errors
remain refusals rather than general answers.

DELETE cleanup waits while any checkpoint is pending, any allowed checkpoint is
unconsumed, or any result lacks a native delivery receipt. The ordinary native
worker must record its held refusal (`decided_at_ms`, observed through
`acceptance_revocation_state`) and commit its deny/receipt outbox first. Only
after that decision reaches the SQL ledger can the writer fence/cancel jobs and
erase result/dependency material. Native held decision evidence and SQL denied
checkpoint timestamps survive cleanup. The regression exercises the actual native
checkpoint handler, SQL exchange and writer in that order; cleanup cannot mint
a refused outcome. If the normal native decision cannot complete, cleanup stays
pending for operator reconciliation, with no cleanup receipt asserting success.

Deploy the RAG runner and operator collector from this revision. RAG roll required:
yes. Press redeploy required: no (this work package changes no Frappe app files).

Local full-suite checks exposed unrelated timing assumptions under contention.
The HTML linear-work test retains a five-second CPU budget, rather than counting
time the process is descheduled. The extraction timeout test captures the real
child PID in the parent, retaining its 0.3-second deadline and actual reaping
assertion. The gateway fault test now issues its one-second permit after app
startup. Authorization windows, production timeouts and refusal assertions remain
unchanged; these fixture changes neither skip nor remove security tests.

## Interrupted acceptance cleanup recovery

Keep `expired_run_id` set to the original creator run, including after an adoption.
Use the existing `tools.acceptance_v2.deploy.orphans` prepare/list/sign/adopt/finish
commands; no new flag or operator image is required. Before transferring, expire
and disarm the current adopter using the existing prepare command with that
adopter as `expired_run_id`, then list/adopt using the original creator ID.
Keep generation, general answers and library push disabled during recovery.
The new run needs its own frozen begin_run baseline and fresh owner approval.

The list output for a transfer includes `adoption_chain` (creator through current
adopter), `previous_run_id`, and `previous_record_sha256`. These are covered by
the inventory digest in the fresh owner signature. Re-list and re-sign after any
change. A live adopter refuses with `orphan_bound_to_live_run`; an expired adopter
without its signed disarm receipt refuses with `orphan_not_disarmed`.

The original adoption row remains unchanged. Each transfer appends a signed row
in a deterministic successor slot linked to the previous record digest. Existing
single-adoption journals remain readable. Repeating the same signed adoption in
the current run returns the saved record without writing. Chains are bounded at
1000 records and refuse loops or broken links. All native File/source/card/Vault
provenance, scope, operator identity, original File bytes, and approval checks
remain mandatory. Cleanup and restore use the latest binding and fresh intents;
old DELETE approvals are never renewed. The existing 30-day journal sweep applies.

Validation is offline; Press must redeploy the app before live recovery. No live
adoption, delete, restore or deployment was performed during implementation.

## Mobile bootstrap — 2026-10-25

Added the read-only `raven_chat_bridge.api_bootstrap.get_assistant_bootstrap` contract (`assistant-bootstrap-v1`) for configured bot discovery, feature flags and caller-only pilot scope. Student authentication supports a session cookie or Frappe user API key/secret; Frappe enforces POST CSRF for cookie sessions. Authorization uses the current session user and student eligibility, without the bridge's signed service facade. Press redeploy required: yes.
