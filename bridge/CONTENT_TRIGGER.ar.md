# إشعارات المحتوى محددة النطاق: candidate محلي

الغرض إثبات الجزء الخاص بالبريدج من trigger المحتوى: hook → after commit → signed notice → receipt ودedup في المحاكي. لا يسحب الإشعار PDF ولا يفهرسه ولا ينتج جوابًا أوcallback تعليميًا. أُعد هذا الامتداد في staging مستقل عن Freeze3 التاريخي. نشر المصدر لاحقًا إجراء منفصل عن نشره على الخادم أوتغيير صور التشغيل؛ لا تثبت هذه الوثيقة حدوث تفعيل على الجامعة.

## صلاحية مختلفة عن قراءة الطالب

تظل قراءة الدرس وPDF بمسارات lms_read الأصلية وبصلاحية الطالب والمقرر الحي المسجل. أما notice فهو invalidation hint يحوي أربعة حقول metadata فقط: doctype/name/event/modified. بعد unpublish أوdelete لا يصح اشتراط أن المصدر ما زال published؛ لذلك تستخدم هذه الإشارة capability مستقلة، دون تخفيف published/enrollment أوownership في أي read/chat endpoint.

المشغل هو مصدر manifest، وليس browser أوteacher أوdoc field. الجلسة التي تعدل المحتوى قد تكون مدرسًا، ولا تُفسر كهوية الطالب. service principal الموقع هو هوية الخدمة للإشعار فقط؛ لا يمنح الطالب أوالخدمة قراءة جديدة. الرد لا يعرض payload أوأسماء ملفات؛ hashes وstatus فقط.

## الإعداد والحدود

`raven_chat_bridge_pilot_notice_enabled` bool دقيق وافتراضيه false؛ malformed/string/int لا يُفعّل المسار. يلزم pilot enabled وphase=bound وsite/course مطابقان وbridge enabled وLMS sync principal صالح. `raven_chat_bridge_pilot_notice_manifest` object بالمفاتيح المحددة فقط، كما في `notice-manifest.example.json` الصناعي:

- version=1، site وcourse مطابقان حرفيًا.
- targets من1 إلى64، وكل target له doctype/name/parent_doctype/parent/events فقط، ماعدا File له field/file_name/file_url إضافية محددة.
- course root موجود؛Chapter.parent هوالمقرر، وLesson.parent فصل مثبت، وFile.parent درس مثبت. لا IDs مكررة أوorphan أوwildcard.
- events مجموعة غير فارغة منinsert/update/delete دون تكرار؛ هي جزء منscope hash.
- PDF File فقط لهذه capability: field يساويcontent أوbody، وfile_name وfile_url identifiers صريحة ومطابقة، URL محلي تحتfiles أوprivate/files. لا fetch أوfollowURL، ولاinstructor/sidebar أوremoteURL. private flag وحده ليسرفضًا أوإذنًا؛المعيارstudent field والـparent chain المثبتة. لا تعرضbytes أوتقرأbody داخلscope.

يُطبّع الترتيب ويحسب SHA256 للـcanonical manifest. يثبت نفسmanifest والبصمة في Config المحاكي تحتnotice_manifest؛ يبقىnotify_enabled=false افتراضيًا، وtrue دونmanifest صالح مرفوض عندConfig. التفعيل الحالي لا يمنح discovery تلقائيًا لأسماء جديدة،ولايمتدلكلدرسأوملففيالمقرر. لذلكinsertحيبـIDمولدتلقائيًايحتاجآليةحجز/معرفةIDمعتمدةضمننافذةالمشغل؛إنلمتثبتفلايُحسبcovered. المثالوالاختباراتالصناعيةمعروفةIDsقبلhook.

## الحذف والتغيير والطابور

hook يطابق native metadata:CourseChapter.course وCourseLesson.course/chapter، وFile attachment/field/name/URL، وسلسلةparents المطابقة. يلتقط stamp داخليًا قبلtrash؛لايقبلstampمنdocfield أوrequest. beforecommit لاHTTP ولاenqueueشبكي؛بعدcommitفقطتعملcallbackالمحمية. rollbackيمسحcallback، وon_updateضمنinsertيُتجاهل. تغييرانبـmodifiedمختلفلهماjobIDsمختلفة،ونفسالتغييرdeduplicated.

stamp يربطnoticehash وmanifesthash وtarget tuple وservice principal وحدثdelete. aftercommit يعيد gate قبلenqueue؛workerيعيدgateوالstampقبلالتوقيع/HTTP. عندinsert/updateيستعلمmetadataالحاليةمنORMبـexactnameويعيدمطابقةfulltuple؛إعادةنقلالملفلـinstructorأومقررآخرقبلworkerتمنعالإرسال. عندdeleteلايستعلمبعدالحذف؛يعتمدtombstoneالملتقطمنhookقبلtrash والمطابقللmanifestالحالي. queuedjobقديمبلاstampأوبـmanifest/principalقديمأوبعدتعطيلpilot/opt-inلايخرجمنهHTTP.

هذايفترضحدالثقةالمعتاد:Redis/الـinternalqueueوكودالخادمموثوقون،والjobfunctionليستwhitelisted. لايتحولstampإلىsignedclientcapability أودليلنفاذشخصيمستقل. تغييرactorالمصرحمنالمشغللايغيربواباتقراءةالطالب.

## receipt والفشل

المحاكي يتحققRFC9421/replay/site/purpose=library-admin وowner=principal بلاchannel، ثمschemaوالtarget/eventالمدرجين. يحفظcanonicalwire notice فيSQLite، بمفتاحSHA256 لـ{scope_sha256,notice}، ويعيد202 معaccepted/test_only/notice_id/scope_sha256/status/duplicate فقط. توقيعجديدلنفسnoticeيعيدنفسID وduplicate=true؛nonceنفسهايرفضهاreplay. تغييرmodifiedأوeventيغيرID. الحذفوunpublishإشاراتmetadataفقط،ولاينشئانjobتعليميًا.

الworkerيفحصreceiptوالـscope/noticehash،ولايسجلhttp_202كنجاحإنكانreceiptغيرمطابق. schemaغيرصالح422؛scope/auth/replay403؛فشلstore/replay صريح503 لاaccepted. أيhook/commit/HTTPfailureلايمنعحفظLMS،ولايسجلمحتوىأوkeys. لايضيفهذاالفرقretryتلقائيًاللnoticeنفسه؛retryعندالمشغللهnonceجديدةويستفيدمنdedup. periodicfullreconciliationخاصبالخدمةالكاملةالمستقبليةوليسفعالًافيهذاالمحاكي؛إنفقدnoticeفلايُدعىأنpilotعوضهتلقائيًا.

## نطاق القبول وما بقي

الاختباراتالمحليةتنفذhook/commit/signer وactualsimulatoroperation/RFCverifier/SQLite؛HTTP/ORM/replay فيهاfakesمحددة،والشبكةممنوعة. يثبتالتفعيلالاختباريوreceiptلاdisabledno-op. لايعنياختبارnotificationاستيعابPDF أوفهرستهأوإجابةمنه. اختباراتliveevent غيرمكتملةحتىنافذةcontentmutationG2،وهيإذنمنفصلعنقراءةPDFلحسابالجامعةالمعتمدومقرره.

تبقىقيودمحددة:Filemoveخارجالنطاقيرفضالإرسال،ولايدعيتغطيةinvalidationللوالدالقديم؛linkedfileبلاattachmentCourseLessonلايغطيههذاhook؛كتابةdiskمباشرةمعثباتmetadataخارجهذاالعقد؛أفعالLMSالتيتستخدمdbwritesبدونdoc_eventsلاتلتقطهابواسطةhook. لايُعالجذلكبتغييركودRaven/LMSأوفتحcatalog؛بلتسجلtestresultكـgapوتعتمدالخدمةالكاملةلاحقًاreconciliationإذاطُلب. لا«PASS كامل»إذاnotifyمعطلأوإذاالطريقةالفعليةلمتستدعالhook.
