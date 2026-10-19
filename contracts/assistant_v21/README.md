# assistant-v2.1 / full-r1 — عقود C1

هذه شريحة pure wire جديدة، مستقلة عن A0. قاعدة العمل `1f822064f0a665fa7ccdf12c4197b9ef996600dd`. مرجعها R2 المعمارية وملحق R3 المجمد SHA256 `4e4ba7b324b19593ec3f52b997a91df52a11fec4239139b7aab52458f682f6c1`، مع قرارات Root اللاحقة لتصحيح transport وحدود SDK و staging قبل GPU.

حالة هذه الدفعة: **تأليف source ومراجعة ساكنة فقط؛ لم تُنفذ imports أو generator أو tests أو runtime**. اجتازت الشريحة السابقة 65 اختبارًا، لكن ذلك لا يقبل التغييرات الحالية. العقود ليست تنفيذًا لميزات C2..C7 ولا دليل native ACL أو SQL CAS أو GPU أو جاهزية bench.

## نطاق العقود

| السطح | النماذج والقواعد |
|---|---|
| الهوية والمحادثة | Owner و Conversation و Binding ؛ UUID مستقلة و ownership/conversation revisions ؛ ordinary private DM thread فقط |
| الجلسة والمتصفح | SessionAuthority ؛ bootstrap/PKCE/code digest ؛ access/refresh/rotation/reuse/logout ؛ browser job/history/feedback inputs مقفلة |
| السؤال | NativeJobEnvelope تحمل question bytes مع NativeTurnAuthority داخل jobs control ؛ المتصفح يرسل IDs فقط |
| الموارد | AcademicResource و PrivateResource و QuestionImage ؛ exact tuple و Native File و original SHA ونسخ المصدر |
| المصادر والاستشهادات | spans وصفحات أصلية 1-based و human taxonomy ؛ ancestry graph وشهادات history/summary/memory وربطها بالـ manifest |
| البوابات | checkpoint request/allow-deny decision ؛ permits قصيرة و single use ؛ retry و dead-letter مقيدتان دون إعادة paid call |
| private corpus | upload intent/parts/storage receipt/native ownership ack/ready/reuse/file read/delete ؛ أصل خاص دائم واحد في ownRAG |
| الحوسبة | FullDeploymentManifest منفصلة، min0/max1/buffer0/concurrency1 ؛ required roles و shared physical deployment مع pins مطابقة |
| النقل إلى Gateway | CPU staging مجزأة، complete SHA و decoder certificates قبل compute ؛ fresh generation commit على assembled SHA نفسها |
| النتائج | EncryptedResult و AnswerPayload داخل ciphertext ؛ immutable binding/AAD و ciphertext/manifest digests |
| history و memory | native transcript/version certificates ؛ complete source closure ؛ encrypted derivation receipts و forget/deletion |
| tracing و feedback | full-text owner consent القائمة؛ async queue/drop/uncertain/export receipts ؛ trace retraction ، بلا answer re-export عند rating |

كل concrete Wire model مسجلة في SCHEMA_MODELS ، ولها constructors ذهبية حتمية صالحة و unknown-field negative. الاختبارات تضيف mutations للعلاقات والحدود والإبطال والنقل. المولد ينشئ schemas و valid/negative vectors في evidence معزولة؛ لم تُنقل generated artifacts إلى source في هذه الدفعة.

## الهوية الدائمة مقابل سلطة الجلسة

Owner تحمل `site`, `owner_pseudonym`, `assistant_id`, `ownership_version`, `parent_channel_id`. تستعمل Bridge mapping الحالية `policy.opaque('owner', native_owner)` مع site/key الثابتتين؛ لا خوارزمية جديدة ولا SID في الملكية. Conversation تحمل `conversation_id`, `conversation_version`, `root_message_id`, `channel_id`، حيث channel هي thread وليست DM الأم. حراسة native membership/root/AI flags الفعلية مسؤولية C3.

Binding تحفظ submission_session_epoch كـ provenance. logout تبطل tokens و pending grants/start ، ولا تغير ownership version ولا private fingerprint ولا تمحو corpus/history/Vault keys. بدء job معلقة بعد epoch جديدة مرفوض. العرض التاريخي بعد دخول المالك نفسه يستعمل current SessionAuthority مع original binding/source closure ، دون rewrite AAD. فقد الأهلية يمنع القراءة الحالية؛ forget أو source deletion أو identity retirement حواجز مستقلة لا يحييها login.

SDKPrincipal تعكس claims الفعلية بعد التحقق من SDK: `site`, `purpose.value`, `owner_user_id → owner_pseudonym`, `channel_id`. ليست Owner من الجسم. تُحل Owner المسجلة خادميًا وتُقارن كاملة. first native bootstrap فقط يمكنها تسجيل mapping مجهولة تحت scoped signer وسياسة تسجيل صريحة و fresh window ؛ بقية العمليات ترفض mapping مجهولة. native registration وتعارضاتها تحتاج SQL uniqueness و compare-on-conflict في C2.

## SDK و domain separation

SDK 0.2.1 و RFC9421 تبقيان كما هما. لا browser-auth أو library-private purpose جديدة. تستعمل FullControl الأغراض القائمة: jobs ، chat-metadata ، library ، library-admin ، native-feedback ، result-write. Gateway الداخلية تستعمل purpose القائمة gateway عبر port مستقلة، وليست إضافة إلى FullControl.

FullControl تربط direction و site/purpose/owner/channel و typed domain/profile. library-admin تحمل capabilities و academic catalog/tombstones metadata فقط، بلا grant لمحتوى طالب. library للخاص والصورة مقيدة بالمالك. raw bootstrap code/verifier/access/refresh لا تدخل outbound control. Body IDs من المتصفح لا تتحول إلى principal. التوقيع يتحقق من raw HTTP bytes قبل تفسير JSON ؛ لا يعاد تسلسل الجسم الموقع للتحقق منه.

SDK wheel الحالية تقيد control/library بـ 1MiB ، و native-feedback generic بـ 98304 bytes ، و Gateway chat الحالية بـ 256KiB ، و generic Gateway بـ 98304 bytes. هذه حدود HTTP مستقلة عن حجم payload المجمعة. native PDF/image parts تستخدم 512KiB خامًا مع base64 ، فتظل JSON دون 1MiB. browser private parts يمكنها 1MiB خامًا تحت opaque access ، وليست طلب SDK. Full inference assembled cap25MiB لا تعني السماح بـ signed POST بهذا الحجم.

## Limits والـ GPU

Limits حرفية `full-r1-limits-1` تدخل Binding و DeploymentManifest و capability digest. الحد الحالي: PDF25MiB/200 صفحة، images≤4 ، كل صورة≤8MiB ، الإجمالي≤16MiB ، والصورة≤20MP و frame واحدة. هذه حدود عقد Full غير مفعّل؛ لا ترفع production defaults أوحدود A0 ، ولا تعتمد PDF أكبر قبل preview لأحجام LMS الفعلية. prompt≤512000 UTF-8 bytes ، و assembled inference≤25MiB ، مع budget صريح لـ base64 والـ metadata.

MedMo متعددة الوسائط يمكنها text-generation واحدة تدعم image+text. لا تفرض image answer نموذجين أو GPU ين. aliases لنشر واحدة لا تقبل اختلاف model/tokenizer/processor/image/config pins ، و required physical deployment IDs تُزال منها التكرارات. text answer لا تستدعي vision role زائدة. إثبات actual weights و memory و lazy loading و SDK scaling mapping و scale-zero ينتظر C5 وقبول Root المأذون.

## staging قبل أي GPU

1. Native inference-stage permit قصيرة، single use ، تربط manifest و assembled SHA. تستهلك عند إنشاء staging lease على CPU ؛ لا GPU أو model invocation.
2. Gateway parts خام 64KiB ، و JSON لكل part≤98304 bytes. كل جزء يثبت lease/transfer/fence/owner binding/session epoch/payload SHA/index/count/offset/part SHA. الحد 400 جزء و 25MiB إجمالي. duplicate المطابقة idempotent ؛ اختلاف نفس ordinal يوجب abort/tombstone ، لا overwrite.
3. upload window≤30s تحتاج SessionAuthority الأصلية الحية. storage retention≤300s قبل job deadline فقط؛ لا تمدد access/refresh أو LMS grant. يمكن انتظار cold start مع الاحتفاظ المؤقت، لكن لا قبول أجزاء جديدة بعد upload window.
4. يُجمع كل payload ، ويُثبت complete SHA و canonical JSON و manifest/question/image bytes و source bindings ، ثم bounded CPU decoder تثبت MIME/pixels/frames وأصل كل صورة. لا StagingReceipt موثوقة من browser body. بعدها فقط compute-start جديدة على SHA نفسها، بلا plaintext داخل request الحوسبة.
5. بعد readiness تصدر generation permit جديدة على manifest/assembled SHA نفسها. commit تحتاج family+epoch الأصليتين، و fresh current native authority ، و fence حية، وعدم revocation/expiry ، وتستهلك CAS عند model invoke. لا تمديد permit القديمة عبر cold start ولا اعتماد receipt التخزين كـ ACL grant.
6. abort/expiry/revocation تمنع الأجزاء والـ commit ؛ tombstone لا تُبعث من جديد بنفس lease. cleanup receipt تميز pending من complete وتكشف remaining bytes ؛ لا logs أو image bytes أو paths في receipts.

النقل والحذف والـ CPU decoder في هذه النقاط **ports وعقود**؛ لم تُنفذ خدمة أو cache أو network هنا. passing digest لا تثبت أن decoder فعليًا قرأت صورة؛ يلزم consumer موثوق واختبارات صور فعلية في C5.

## التزامات التنفيذ والقبول التالية

التفاصيل endpoint/control موثقة في PORTS_AR.md. يجب تنفيذ fresh native eligibility/lesson/File/turn/ancestor checks قبل كل business start/read/export ، و SQL replay/code burn/refresh rotation/permit CAS ، و native hooks ، و proxy cookie stripping و Origin/CSRF ، و Vault encryption ، و original PDF validation/index readiness ، و tracing provider reconciliation. pure rules تقارن claims فقط، ولا تصدر grant أو token أو permit ولا تنفذ DB أو network أو GPU.

على C2..C7 استعمال القواعد في composition الفعلية واختبار خلافات المصادر والإبطال و native permissions و durable retries. لا يكفي أن تكون models موجودة أو schemas سليمة. تظل A0 القديمة byte-for-byte ، ولا fallback من Full ناقصة إلى A0 أو legacy callback. تتطلب واجهات Full جميع capabilities المثبتة ونوافذ freshness مستقلة مع تطابق immutable release/contract/deployment/limits claims.

## التوليد والمرايا

`models.py` canonical و Bridge `v21_models.py` نسخة bytes مطابقة. `rules.py` canonical و Bridge `v21_rules.py` تختلف في import محلية واحدة فقط. لا import من Big contracts داخل standalone Bridge. `generate.py --output-root /evidence/generated-r1` ينشئ schemas و goldens والمرايا معزولة، و`--check` يقارنها. Root وحده يشغلها عبر packet R3 بعد source review. تحفظ hashes كل source files ، وتتحقق A0 snapshot33 ملفًا قبل وبعد الاختبارات. أي تعديل بعد freeze/اختبار يحتاج preimage جديدة؛ archive بدء هذه الدفعة موثقة لدى Root.

## تصحيح R4: قبول الملكية وإغلاق الأنساب

`PrivateOwnershipAck.accepted=false` رفض فعلي، ولو تطابقت جميع IDs و hashes. لا تكفي بصمة artifact للسماح: ready و reuse تحتاجان ACK مقبولة وربطًا مطابقًا بإيصال التخزين والنسخة والمالك والملف. `validate_private_fingerprint` مقارنة تقنية فقط وليست إذنًا.

كل HistoryItem تحمل AncestryProof مسطحة محدودة ومغلقة. تُشتق source_bindings و source_closure من manifests السابقة نفسها، ولا تُقبل declarations ناقصة بعد إعادة حساب hashes. روابط history و summary و memory تُحل إلى آباء أسبق في ترتيب DAG؛ ترفض العقد المفقودة وغير المستخدمة والدورات وظهور job الحالية في أي عمق. consumer تقارن كل AncestorNode بسجل سابق موثوق عبر port مستقلة؛ لا تُنشئ trusted map من جسم الطلب. Fresh native closure لكل مصدر ما زالت لازمة.

## تصحيح R4: cold start دون تمديد شهادة history

شهادة history تبقى 30 ثانية. إذا انتهت أثناء cold start، تُجهض lease القديمة ثم تُجدد الشهادات الأصلية وتُنشأ lease CPU جديدة مع SHA و fence جديدتين. المقارنة تسمح بتغيير certificate ID ووقت إصدارها وانتهائها و digests المشتقة فقط؛ المحتوى والأنساب والمالك والمصادر و deployments و deadline الأصلية ثابتة.

CPU readiness-rebind مسموحة مرة واحدة لكل job قبل generation، وبشرط proof حديثة لا تتجاوز ثانية من Gateway allocation registry موثوقة، لنفس job و family و epoch و التخصيص الجاهز و pins. Native compute checkpoint جديدة تصدر `compute_mode=reuse-ready` على SHA الجديدة؛ لا تستعمل permit تخصيص جديدة، ولا prepare أو wake أو allocate أو invoke أو paid fallback. غياب readiness أو تغير المصدر أو الإبطال أو انتهاء المهلة رفض. generation تحتاج permit fresh منفصلة بعد rebind. C5 ملزمة بإثبات origin والـ CAS والعداد الدائم وآثار الفواتير فعليًا؛ اختبارات C1 لا تزعم قياس zero-cost أو GPU calls.

## المصادر الأكاديمية الفعلية

حُذف semester_id من Full فقط: schema الأصلية لـ LMS Course ذات 44 field لا تحتوي semester أو term أو year أو program أو batch. لا تُصنع قيَم لتلبية عقد بلا native authority. تبقى حدود المصدر site/course/chapter/lesson/placement/resource_version/catalog_generation. أي custom term موثقة لاحقًا تحتاج إصدارًا صريحًا؛ A0 ذات 33 ملفًا لم تتغير.

AcademicResource لها source_kind صارمة: `native-pdf` لها native_file_id و page_count و MIME PDF فقط؛ `native-lesson-text` لها public_field من content أو body فقط، و canonicalizer_digest و UTF-8 SHA/bytes وعدد Unicode codepoints. لا instructor_content أو instructor_notes، ولا PDF أو صفحة أو اسم ملف مصطنع. LessonSpan تربط offsets و section بالنص العام canonical والـ canonicalizer، وتحتفظ course/chapter/lesson taxonomy. AcademicCatalog تميز سلطة native file عن public lesson body. الأجزاء 512KiB خامًا داخل signed SDK HTTP cap البالغ 1MiB، ثم يُثبت assembled SHA/length و UTF-8 قبل الفهرسة. native reader و current lesson gate وتطبيع النص العام الفعلي تنفيذ لاحق، وليست type validation إثباتًا لصلاحياته.

PrivateResource تبقى PDF فقط. لا يشمل هذا إصدار Full أنواع DOCX أو PPTX أو video أو OCR غير المجردة فعليًا، ولا يدّعي فهرسة جميع المرفقات غير المدعومة.

## إضافة C1 الأكاديمية فوق C4a المقبولة

تضيف هذه الدفعة خمسة أنواع pure wire فقط: AcademicPartReceipt و NativeImagePartReceipt و AcademicCheckpointRequest و AcademicCheckpointDecision و AcademicServicePermit. لا تغير أنواع الطالب القديمة أو required_features أو SDK أو A0. تأتي مرايا Bridge من المصدر نفسه، مع import rewrite المعروفة فقط، وتبقى standalone بلا Frappe أو backend imports. generation الحالية تلتقط schemas الخمسة تلقائيًا؛ vectors الجديدة additive، والاختبارات القديمة تبقى كاملة.

النقل الكبير خارج ControlPayload، بحد raw canonical JSON قدره 1 MiB تحت purpose library/library-admin الموجودة. receipts لا تعلن native ACK أو اكتمال أصل أو index readiness. أحداث checkpoint الخدمية metadata فقط تحت library-admin ولا تحمل Owner أو SessionAuthority. exact contract_set_digest الجديدة مطلوبة من registry الموثوقة؛ عدم التفاوض رفض ولا fallback إلى peer قديمة.

readiness الخدمية default-closed حتى C5: flags و trusted_ready parameters مصدرها trusted composition المستقبلية، وليست body fields أو إثباتًا توفره C1. الاختبارات الإيجابية تستعمل context اصطناعية معلنة لا تقيس GPU أو فواتير أو صحة native ACL. قيم activation/readiness_origin literals لا تمنح تفعيلًا. لا تنفذ هذه الدفعة outbox أو adapter أو HTTP handler أو replay store أو CAS أو readiness registry أو paid invocation. التنفيذ المستقبلي ملزم بضوابط PORTS_AR وموافقة Root واختبارات integration قبل التفعيل.

اختيار phase-bounded freshness مع race المتبقية قرار مصدر معتمد من Root، وليس ادعاء إلغاء لحظي عبر native writers أو linearizability. خدمة ingestion الأكاديمية تبقى منفصلة تمامًا عن حساب الطالب، بينما history/private ownership تظل دائمة عبر logout وفق العقود الأصلية. لا تعديل لشرائح C2/C3/C4a أو consumers ضمن هذه الإضافة.


## إضافة دورة حياة الموارد — مصدر العقود فقط

تضيف هذه الدفعة `PrivateIngestRequest` و `PrivateIngestPermit` و `PrivateIngestDecision`، و `AcademicCleanupReceipt` و `AcademicIndexReadyReceipt`. تبقى العقود والقواعد السابقة كما هي؛ المستهلك الجديد يستخدم `validate_resource_lifecycle_control` مع بصمة مجموعة عقود متفاوض عليها ومطابقة للنسخة المثبتة، وليس مسار A0 احتياطيًا.

طلب الفهرسة الخاصة مستقل عن أي سؤال أو Job أو Binding. يحمل Owner ومعرّفات الأسرة والعصر والمورد والرفع والفهرسة وبصمات التخزين و ACK الملكية والاستخراج والنشر. إصدار الشهادة يحتاج SessionAuthority حالية من السياق الأصلي الموثوق، لا معرّفات الطلب بوصفها سلطة. نقل الطلب والقرار يستخدم purpose الموجود `library` وقناة المالك الأم؛ الشهادة متداخلة داخل القرار وليست ControlEvent مستقلة. المراحل محصورة في `compute-start` و `embedding`، والدور `embedding` فقط، ولا إذن generation. لا تفترض هذه العقود أن extraction مدفوعة؛ يمكن إنجاز فحص PDF والاستخراج على CPU قبل طلب بدء النموذج.

تبدأ ميزانية المرحلة قبل أول قراءة native وقبل انتظار الأقفال. تستقبل القاعدة `phase_started_ms` من المتحكم الموثوق، وتقيّد الاستخدام بثانية واحدة من تلك البداية، ومن انتهاء الجلسة والموعد الأصلي. تجديد شهادة الجلسة أو تغيير checkpoint أو transport_attempt لا يعيد تشغيل الميزانية ولا يبيح بدءًا مدفوعًا ثانيًا. لا توجد دعوى linearizability أو ضمان معاملة مشتركة بين الجامعة و ownRAG.

الموارد الخاصة دائمة للمالك؛ الجلسة مؤقتة. دخول المالك نفسه من جديد يمكن أن يصدر طلبًا وشهادة جديدين لنفس المورد والموعد الأصلي المسموح، دون تغيير AAD أو الأصل أو سجل الملكية. انتهاء الجلسة يمنع بدءًا جديدًا ولا يحذف corpus أو history. `PrivateReady` الحالية تبقى إيصال الفهرسة الفعلية اللاحق؛ العقد الجديد لا يصدرها تلقائيًا.

الإيصالان الأكاديميان يستخدمان `library-admin` بلا Owner أو قناة، من principal التوقيع الذي تحقّق SDK منه ومن سجل منتج موثوق مستقل. `service_identity` داخل الرسالة وحدها ليست صلاحية. cleanup تربط النسخة القديمة وحدث tombstone وبصمته ومعرّف العملية وجيلها، مع انعدام البقايا المحددة؛ لا تدّعي حذف أصل الجامعة. index-ready تربط النسخة الحالية وحدث catalog وبصمته وبصمات النقل والاستخراج والـ parser/chunker/embedding/tokenizer و artifact. operation_fence هو جيل العملية في المصدر، وليس fence محاولة HTTP محلية.

قواعد الإيصالين تقارن سجل حقائق C5 موثوقًا مستقلًا (`origin`, `receipt`, `checked_at_ms`, `expires_at_ms`) مع المحتوى كاملًا ومع Source/Event/CAS الحاليين. لا يجوز إنشاء trusted_facts من جسم الرسالة أو اعتبار التوقيع دليلًا على Qdrant. يمكن الاحتفاظ بإيصال قديم مطابق، لكن المقارنة تتطلب إعادة تحقق حديثة من حقائقه في سجل المنتج ومن المصدر والسياج، لا تمديد timestamp الرسالة. يجب أن تكون نافذة هذا التحقق ≤ 1 ثانية. duplicate مقبول سابقًا يعيد النتيجة المحفوظة خارج انتقال الحالة؛ receipt_consumed يمنع تنفيذ انتقال ثانٍ.

كل قواعد البدء والجاهزية تبقى مغلقة افتراضيًا: C5 activation و registry authority و current source و CAS يجب أن تأتي من حقائق المستهلك الفعلية، لا من payload أو defaultTrue. لا يوجد SDK جديد أو purpose جديد أو رفع لحدود HTTP. AcademicPartReceipt تبقى `index_ready=False`، و ACK النقل لا يسمح restage أو ready. لا تدّعي اختبارات هذه العقود إثبات GPU أو تنظيف فهرس أو native acceptance؛ تنفيذ المنتج والمستهلك والـ replay/CAS والتشفير والتحقق الفعلي للتوقيع مراحل لاحقة.
