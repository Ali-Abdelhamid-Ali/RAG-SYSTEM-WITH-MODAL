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
