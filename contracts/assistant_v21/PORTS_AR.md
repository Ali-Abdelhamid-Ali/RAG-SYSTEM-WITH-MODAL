# حدود النقل المقترحة في Full r1

هذه عقود للتنفيذ في C2..C7 ، وليست routes منشورة أو دليل runtime. تبقى A0 و SDK0.2.1 دون تعديل.

## حدود المتصفح

| العملية | input | response | الضابط |
|---|---|---|---|
| `/assistant-api/v2/auth/start` | BrowserAuthStart | AuthStartReceipt | Origin و CSRF و transaction cookie و PKCE |
| `/assistant-api/v2/auth/exchange` | BrowserAuthExchange | BrowserTokenReceipt أو RefusalResponse | fresh native bootstrap ، state/cookie ، durable code burn ، PKCE |
| `/assistant-api/v2/auth/refresh` | BrowserRefreshRequest مع HttpOnly cookie | BrowserTokenReceipt أو RefreshReuseReceipt | fresh native renewal و rotation CAS ؛ family expiry الأصلية ثابتة |
| `/assistant-api/v2/auth/logout` | BrowserLogoutRequest | BrowserLogoutReceipt | family/CSRF ؛ إبطال tokens والبدء المعلق وحفظ البيانات الدائمة |
| `/assistant-api/v2/jobs` | BrowserJobSubmit | JobStatus أو RefusalResponse | IDs فقط؛ authority مطابقة غير مستهلكة؛ لا 202 قبل SQL admission |
| `/assistant-api/v2/jobs/{job_id}` | job_id | JobStatus | account binding و fresh native authority ؛ metadata دون answer plaintext |
| `/assistant-api/v2/history` | BrowserHistoryQuery | metadata HistoryCertificate | transcript/version/source closure ؛ نص history في native UI |
| `/assistant-api/v2/private/uploads/parts` | PrivateFilePart | receipt IDs | access و stored PrivateUploadIntent و exact bytes/hash/offset |
| `/assistant-api/v2/private/files/{resource_id}` | resource/version IDs | original PDF bytes | FileReadAuthority حديثة و ownership و deletion fences |
| `/assistant-api/v2/feedback` | BrowserFeedbackSubmit | feedback ack metadata | IDs/rating فقط و native gate مطابقة للجواب والـ trace |

لا يحصل المتصفح على FrappeSID أو service keys. refresh token في HttpOnly Secure SameSiteStrict `__Host-` cookie مع Path=/ ودون Domain ، وليست JSON. raw code/verifier تخص auth exchange فقط؛ outbound تحمل digest. تفصل proxy بين native cookies و assistant cookies ، وتحمي Origin/CSRF ، ولا تسجل authorization أو cookies أوالمحتوى.

## دورة outbound control

تسجل Native UI المساعد الشخصي و ordinary thread ، ثم ترسل browser.bootstrap تحت chat-metadata. المصدر هو Frappe login القائمة؛ لا OAuth provider إضافية. تُشتق هوية المالك والمساعد وروابط parent/root/thread خادميًا.

عند السؤال، تحمل NativeJobEnvelope نصه و NativeTurnAuthority عبر jobs. تحفظ ownRAG النسخة للتحقق، ولا تعتبر وصولها admission آلية. يقارن browser IDs submit بالـ envelope والـ session والـ selection ثم SQL CAS. تنقل NativeImagePart الصور المرتبطة بنسخة السؤال عبر library owner-bound ، و AcademicFilePart عبر library-admin. كلاهما أجزاء 512KiB خامًا تحتحد SDK1MiB بعد base64. لا image bytes داخل control.

تحمل FullResponse لاتصال native outbound طلب CheckpointRequest من ownRAG. يتضمن manifest و CertificateBundle ، ومع compute/generation يحمل staging/compute receipts و assembled SHA. تفحص Bridge الصلاحيات والمصادر والأسلاف الحالية ثم ترد CheckpointDecision. allow تحمل permit جديدة؛ deny لا تحمل permit. لا يكفي digest مجهول دون بيانات closure.

تربط control الطلب والرد بـ site/purpose/owner/channel/poll nonce و SHA raw request. acks تطابق مجموعة event_id/idempotency_key ؛ لا يشترط تساوي الحقلين. اتجاه event مقفل لكل domain. تعكس SDKPrincipal نتيجة verify الفعلية: site و purpose.value و owner_user_id و channel_id. لا يُنسخ body Owner لصنع principal. أول native bootstrap فقط يمكنها تسجيل mapping مجهولة، بسياسة صريحة و fresh window و SQL compare-on-conflict.

## staging قبل GPU

تُستهلك inference-stage permit قصيرة عند إنشاء CPU lease. تثبت lease المالك والـ binding و epoch و payload SHA و fence/count/TTL. أجزاء Gateway خام 64KiB و JSON لكلجزء دون 98304B. بعد جميع الأجزاء، تُفحص SHA الكاملة و canonical JSON و prompt/images/source bindings و bounded decoder. لا تُقبل StagingReceipt من browser body ؛ مصدرها Gateway CPU الموثوقة.

بعد الفحص فقط، تحمل compute-start IDs/pins و receipt و assembled SHA دون plaintext. تُحمّل required physical deployments فقط. بعد readiness تحتاج generation commit جديدة على SHA نفسها وبسلطة native حديثة. expiry/revocation/fence/logout تمنع invoke.

upload window≤30s مستقلة عن retention≤300s قبل job deadline. لا يسمح retention بأجزاء جديدة بعد upload window ، ولا يمدد token أو LMS grant. بعد cold start يلزم current SessionAuthority حديثة لنفس family/epoch ؛ الجلسة القديمة المنتهية ليست grant. abort/tombstone يغلق lease نهائيًا، و cleanup receipt لا تعلن complete مع remaining bytes.

## المصادر الدائمة والتاريخ والتتبع

private.upload ثم browser parts ثم server PDF validation/encrypted original ثم storage receipt ثم native ownership ack ثم ready. الأصل الخاص الدائم في ownRAG فقط؛ تحتفظ native بالملكية والـ metadata. reuse لا تعيد embedding للنسخة المطابقة. تبقى A0 library push دون تعديل.

تربط HistoryCertificate نسخة transcript والمحادثة والـ source closure. تحمل summary/memory receipts ancestry digest ومراجعالنتائج المشفرة. تدخل CertificateBundle digest في PromptManifest وتنتقل مع InferenceRequest. كل dependency تاريخية تحتاج certificate مطابقة، وكل ancestor resource ضمن selection الحالية. لا cross-owner history أو self-job ancestry.

تستعمل trace.export موافقة full-text القائمة و fresh permit و async queue محدودة. تميز trace.receipt بين exported و dropped-before-export و remote-uncertain. لا تعلن retraction receipt حالة provider-confirmed إلا مع remaining=0. feedback لا تعيد تصدير answer.

logout لا تغير ownership أو fingerprint أو AAD القديمة. دخول المالك نفسه مجددًا يستعمل fresh ViewAuthority مع original binding. فقد الأهلية يمنع القراءة الحالية؛ forget/delete/identity retirement حواجز مستقلة.

## إعادة النقل والإخفاق

لا تتجاوز retry-identical-transport ثلاث محاولات، وبنفس body digest وأصل deadline ؛ لا تعيد paid invocation. expired permit تحتاج checkpoint جديدة. not-authorized/revoked/tombstoned/conflict لا تتحول إلى retry تلقائية. running/uncertain لا تعاد مدفوعتها. dead-letter receipt metadata فقط دون raw exception. يبقى SQL replay و CAS و provider reconciliation والتنفيذ الفعلي لشرائح C2..C7.

## إضافات R4 الملزمة للمحولات

- PriorAncestryRecords: تسليم AncestorNode أصلية موثقة بهوية manifest digest من السجلات السابقة. لا body-derived trust. يُحل DAG ويقارن الاشتقاق الكامل قبل rerank أو LLM أو trace.
- PrivateReadyAuthority: ACK مقبولة وربط exact storage receipt ثم fingerprint. rejected ACK تمنع ready و reuse مهما كانت hashes صحيحة.
- CpuReadinessRebind: recorded abort للـ lease القديمة + counter دائم بقيمة صفر + trusted owned-ready proof من registry حية + CPU decoder receipt للـ lease الجديدة + fresh native compute permit بنمط reuse-ready. CAS على العداد والـ permit والـ fence، بلا wake/prepare/invoke أو fallback. C5 تقيس origin والفواتير؛ لا تدعي C1 ذلك. إعادة التجهيز مرة واحدة قبل generation فقط، ولا تمدد original deadline أو session/LMS authority.
- AcademicPublicLessonReader: مصدر public field content أو body فقط من Course Lesson بعد current lesson gate. canonical plain-text UTF-8 bytes عبر canonicalizer مثبتة؛ لا instructor_content أو instructor_notes. نقل الأجزاء وحده ليس إذنًا ولا إثبات native ACK. PDF لها ملف وصفحات أصلية، والنص له LessonSpan دون صفحة أو file display name.

لا semester_id في Full لأن LMS Course native لا توفره؛ لا fallback من tuple A0 أو mapping يدوية مصطنعة. course/chapter/lesson/placement/version/generation هي حدود المصدر الحالية. تظل A0 و SDK و native apps دون تعديل.

## إضافة academic service و receipts — عقود فقط

الإضافة لا تغيّر SDK 0.2.1 أو A0 أو Capabilities القديمة. يثبت الطرفان `contract_set_digest` الجديدة كما هي؛ جميع قواعد الإضافة ترفض غياب digest المتوقعة من registry أو اختلاف negotiated digest. لا تُقبل digest متوقعة مشتقة من body. تعني إضافة schema set أن peer قديمة لا تستطيع معالجة domains الجديدة؛ لا fallback. تظل required_features القديمة كما هي دون default جديد.

| Extension route المقترحة، غير منفذة | input الحالية | response الجديدة | SDK principal |
|---|---|---|---|
| `PUT /v2/bridge/files/full-r1/academic/{transfer_id}/parts/{part_index}` | AcademicFilePart | AcademicPartReceipt | library-admin، site مطابقة، owner/channel فارغتان |
| `PUT /v2/bridge/files/full-r1/images/{transfer_id}/parts/{part_index}` | NativeImagePart | NativeImagePartReceipt | library، owner_pseudonym و child channel من Binding المسجلة |

هذه dedicated ports وليست ControlEvent. AcademicServicePermit كذلك لا تُرسل كحدث منفرد؛ تتداخل فقط داخل AcademicCheckpointDecision. لا تُضاف أجزاء bytes أو receipts إلى ControlPayload. حدود الأجزاء الحالية تبقى 512 KiB خامًا، و raw signed canonical JSON يجب ألا يتجاوز 1 MiB، وفق SDK library/library-admin الحالية. لا jobs generic cap أو purpose جديدة أو SDK تعديل.

receipts تردد site/transfer/index/count/resource digest/part SHA/byte length، و SHA للـ raw canonical request و nonce الموثقة من SDK. يقارن المحول method و path كاملتين، و request/response principals الحقيقية، و Binding الصورة المسجلة. تأتي principal والـ nonce من تحقق SDK الناجح، لا من body. replay store و signature verification يظلان تنفيذًا لاحقًا. لا تكفي أرقام متشابهة في receipt لاعتبارها مصادقة.

accepted و duplicate تتطلبان persisted=true و refusal_code=None و retry=never. refused تتطلب persisted=false و refusal code؛ unavailable فقط تتيح retry-identical-transport، و expired/source-changed فقط تتيح new-checkpoint. تظل original_complete و native_ack و index_ready جميعها false في كل النتائج. receipt جزء ليست assembly receipt أو cleanup proof أو source grant أو student read أو vector readiness. Future receiver ينفذ unique exact compare-on-conflict للأجزاء و durable response replay و final assembly؛ هذه pure rules لا تنفذها.

AcademicCheckpointRequest من ownRAG إلى native، و AcademicCheckpointDecision من native إلى ownRAG، تحت POST `/v2/bridge/control` و library-admin، owner/channel فارغتان. service_identity ثابتة academic-library-worker، لكنها ليست principal وحدها: يجب أن تقارن بقواعد registry من composition موثوقة. تتطلب الطلبات resource/catalog/observation/transfer manifest و deployment manifest المطابقين لسجلات المصدر والتجميع والـ registry. لا Owner أو Conversation أو Binding أو SessionAuthority أو fake student في أي نوع خدمة جديد.

stage إما compute-start أو embedding، و required_roles تساوي ['embedding'] و consumer=gateway. الحد الأعلى لـ original deadline هو 300 ثانية عند إنشاء الطلب، ويجب مقارنته بالمهلة الأصلية الثابتة المسجلة لكل ingest؛ لا يصح تمديده مع request جديدة. نافذة الطلب حتى 30 ثانية، لكن القرار/start يتطلب فحص الطلب بحد عمر ثانية، و permit single-use تبدأ خلال ثانية واحدة ولا تتجاوز deadline الأصلية. كل retry هنا نقل فقط، transport_attempt حتى 3 و automatic_paid_dispatch=false؛ لا إعادة فعل مدفوع بسبب retry أو checkpoint ID جديدة.

الـ embedding تتطلب ready receipt digest و allocation handle digest و compute permit ID سابقة معًا. compute-start تمنعها كلها. حقل readiness_origin ثابت `requires-C5-trusted-ready-registry` و activation ثابتة `requires-C5-activation`؛ كلاهما وصف عقد وليس إثبات جاهزية أو موافقة تشغيل. validate_academic_checkpoint_request و validate_academic_service_start مغلقتان افتراضيًا إذا غابت أي من source_current أو service_registry_authorized أو c5_activation_authorized. لا يُضبط أي منها من body أو browser.

عند embedding، تتطلب القاعدة context داخلية منفصلة trusted_ready ذات exact keys، بهوية ingest/resource/transfer/deployment/compute permit/allocation handle/receipt المطابقة، و origin=C5-trusted-owned-ready-registry و state=ready-owned-before-embedding و paid_invocation_started=False حرفيًا، ونافذة إثبات لا تتجاوز ثانية. هذه ليست نوع wire سادسًا أو readiness producer؛ C5 فقط ستوفر registry الفعلية وإثبات origin و lease/fence/billing. لا تقبل digest منفردة أو قاموسًا من body كـ trusted context. لا تفتح هذه الدفعة compute endpoint أو GPU.

قبل أي فعل مستقبلي، يعيد consumer مقارنة native source الحالية والـ registry و permits ثم يستهلك CAS دائمًا على `(site, ingest_id, stage)` وهوية permit/fence. used_checkpoint و paid_started تقرآن من السجل، لا من الطلب؛ paid_started تعني بدء فعل المرحلة الحالية، وليست عدد HTTP ولا وجود تخصيص المرحلة السابقة. بعد compute-start، تسمح embedding فقط بنفس تخصيص جاهز مملوك، ولا تعيد allocate/prepare. تغيير transport_attempt أو permit/checkpoint IDs لا يصنع ميزانية ثانية. pure rules لا تستهلك permit ولا تثبت single invocation أو scale-to-zero؛ ذلك قبول C5 مستقل.

Root قبل source decision نموذج phase-bounded fresh checks مع residual race معلنة تحت READ COMMITTED؛ لا linearizability أو منع phantom inserts شامل. الفحوص الحالية ملاحظات وليست authority مستقلة. كل business boundary و bytes و generation و callback/view يحتاج fresh native authority مناسبة للطالب أو service publication مناسبة للأكاديمي. لا تغيير native writers أو isolation العام ولا SQL جامعة يدويًا. يبقى التفعيل مشروطًا باختبارات native والـ consumers؛ إضافة schemas ليست تفعيلًا.


## إضافة دورة حياة الموارد — مصدر العقود فقط

تضيف هذه الدفعة `PrivateIngestRequest` و `PrivateIngestPermit` و `PrivateIngestDecision`، و `AcademicCleanupReceipt` و `AcademicIndexReadyReceipt`. تبقى العقود والقواعد السابقة كما هي؛ المستهلك الجديد يستخدم `validate_resource_lifecycle_control` مع بصمة مجموعة عقود متفاوض عليها ومطابقة للنسخة المثبتة، وليس مسار A0 احتياطيًا.

طلب الفهرسة الخاصة مستقل عن أي سؤال أو Job أو Binding. يحمل Owner ومعرّفات الأسرة والعصر والمورد والرفع والفهرسة وبصمات التخزين و ACK الملكية والاستخراج والنشر. إصدار الشهادة يحتاج SessionAuthority حالية من السياق الأصلي الموثوق، لا معرّفات الطلب بوصفها سلطة. نقل الطلب والقرار يستخدم purpose الموجود `library` وقناة المالك الأم؛ الشهادة متداخلة داخل القرار وليست ControlEvent مستقلة. المراحل محصورة في `compute-start` و `embedding`، والدور `embedding` فقط، ولا إذن generation. لا تفترض هذه العقود أن extraction مدفوعة؛ يمكن إنجاز فحص PDF والاستخراج على CPU قبل طلب بدء النموذج.

تبدأ ميزانية المرحلة قبل أول قراءة native وقبل انتظار الأقفال. تستقبل القاعدة `phase_started_ms` من المتحكم الموثوق، وتقيّد الاستخدام بثانية واحدة من تلك البداية، ومن انتهاء الجلسة والموعد الأصلي. تجديد شهادة الجلسة أو تغيير checkpoint أو transport_attempt لا يعيد تشغيل الميزانية ولا يبيح بدءًا مدفوعًا ثانيًا. لا توجد دعوى linearizability أو ضمان معاملة مشتركة بين الجامعة و ownRAG.

الموارد الخاصة دائمة للمالك؛ الجلسة مؤقتة. دخول المالك نفسه من جديد يمكن أن يصدر طلبًا وشهادة جديدين لنفس المورد والموعد الأصلي المسموح، دون تغيير AAD أو الأصل أو سجل الملكية. انتهاء الجلسة يمنع بدءًا جديدًا ولا يحذف corpus أو history. `PrivateReady` الحالية تبقى إيصال الفهرسة الفعلية اللاحق؛ العقد الجديد لا يصدرها تلقائيًا.

الإيصالان الأكاديميان يستخدمان `library-admin` بلا Owner أو قناة، من principal التوقيع الذي تحقّق SDK منه ومن سجل منتج موثوق مستقل. `service_identity` داخل الرسالة وحدها ليست صلاحية. cleanup تربط النسخة القديمة وحدث tombstone وبصمته ومعرّف العملية وجيلها، مع انعدام البقايا المحددة؛ لا تدّعي حذف أصل الجامعة. index-ready تربط النسخة الحالية وحدث catalog وبصمته وبصمات النقل والاستخراج والـ parser/chunker/embedding/tokenizer و artifact. operation_fence هو جيل العملية في المصدر، وليس fence محاولة HTTP محلية.

قواعد الإيصالين تقارن سجل حقائق C5 موثوقًا مستقلًا (`origin`, `receipt`, `checked_at_ms`, `expires_at_ms`) مع المحتوى كاملًا ومع Source/Event/CAS الحاليين. لا يجوز إنشاء trusted_facts من جسم الرسالة أو اعتبار التوقيع دليلًا على Qdrant. يمكن الاحتفاظ بإيصال قديم مطابق، لكن المقارنة تتطلب إعادة تحقق حديثة من حقائقه في سجل المنتج ومن المصدر والسياج، لا تمديد timestamp الرسالة. يجب أن تكون نافذة هذا التحقق ≤ 1 ثانية. duplicate مقبول سابقًا يعيد النتيجة المحفوظة خارج انتقال الحالة؛ receipt_consumed يمنع تنفيذ انتقال ثانٍ.

كل قواعد البدء والجاهزية تبقى مغلقة افتراضيًا: C5 activation و registry authority و current source و CAS يجب أن تأتي من حقائق المستهلك الفعلية، لا من payload أو defaultTrue. لا يوجد SDK جديد أو purpose جديد أو رفع لحدود HTTP. AcademicPartReceipt تبقى `index_ready=False`، و ACK النقل لا يسمح restage أو ready. لا تدّعي اختبارات هذه العقود إثبات GPU أو تنظيف فهرس أو native acceptance؛ تنفيذ المنتج والمستهلك والـ replay/CAS والتشفير والتحقق الفعلي للتوقيع مراحل لاحقة.
