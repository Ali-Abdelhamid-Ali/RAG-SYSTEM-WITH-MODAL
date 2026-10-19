# تسليم تقييم الطالب اللاحق إلى LangSmith

هذه وثيقة مرشح محلي؛ ليست إثبات تشغيل الجامعة أو نجاح تسليم SDK فعلي. لا endpoint أو UI جديدة، ولا إعادة توليد أو تصدير trace للجواب. مرجع HTTP الأساسي: [عقود Backend](BACKEND_FASTAPI_CONTRACTS_20261016.ar.md).

## المسار الحالي

native Raven message action المسجل في تطبيق البريدج (`RAG Chat: Rate assistant reply`) يستدعي `ui_actions.set_message_feedback_from_action` ثم `events.set_message_feedback`؛ يثبت المالك والـbot reply قبل S2S PATCH إلى `/v1/chats/{chat_id}/messages/{message_id}/feedback`. هذا يبقى metadata S2S حتى `dispatch_mode=browser`؛ SDK المتصفح ليس بديلًا لهذا المسار. عرض action واستدعاؤه على نسخة Raven المستهدفة يحتاج قبول UI فعليًا؛ emoji reaction لا يثبت استعماله. form الحالية تختار like/dislike؛ دعم clear في API ليس دليلًا على وجود زر clear فعلي.

في Backend: [route](../../scr/integrations/chat_metadata_api.py) → [conversation writer](../../scr/DB/crud/conversation_activity.py) → injected [AnswerReadModel](../../scr/DB/crud/answer_read_model.py) يثبت تحت row lock نفس الجواب المسلم ومحتواه. يعيد binding للـjob الحقيقي؛ لا معرّف job حرًا من browser. نفس `session.begin()` تكتب MessageFeedback وتضيف intent إلى outbox. rollback يلغي الاثنين، و`updated` تعني حفظًا محليًا دائمًا، لا نجاح LangSmith.

## الديمومة والحدود

migration الجديدة `20261020_student_feedback_events` تأتي بعد head الفعلي `20261019_browser_sessions`، ولا تُعدّل أي revision مطبقة. تنشئ جدولين مملوكين:

- `rag_student_feedback_events`: immutable revisions، وحالة التسليم وlease/fence/backoff، وbinding زمني للـjob. الـFK الوحيد إلى `rag_chat_jobs.id` المملوك مع CASCADE؛ لا FK جامعة. لا owner أو question أو reason/detail/suggested_answer أو token في الصف.
- `rag_student_feedback_gate`: صف ثابت `id=1` تسلسله migration، لقفل admission للحد العام. لا أرقام تقييم أو بيانات طالب فيه.

ترتيب producer: verified job lock → gate row → event rows → activity row. consumer يقفل event rows فقط، ولا يأخذ gate أوjob lock، ثم يغلق المعاملة قبل network. إدخال intent لا يعتمد على `RAG_TRACE_EXPORT_ENABLED` في API؛ API قد تكون `false` وتظل تحفظ intents. غلق export في dispatcher يمنع SDK/database maintenance لهذا المستهلك، ولا يسقط الصفوف.

الحد العام 2048 intent غير مُسلّم، بقراءة IDs محدودة `LIMIT 2048 FOR UPDATE` بعد gate؛ لا COUNT أو lockscan غير محدود في admission. تجاوز الحد يرفع خطأ ويفشل نفس feedback transaction؛route الحالية ترجع422 `invalid_feedback`، ولا تعلن حفظًا بلا intent. delivered revisions تحتفظ بها القاعدة لإثبات dedup والترتيب؛ لا حذف تلقائي، ولا ادعاء retention أو purge عن LangSmith. لا إعادة محاولة معاملات تلقائية عند DB lock timeout/deadlock؛المعاملة تُلغى ويظهر الرفض، ولا network قبل commit.

claim واحدة كل دورة maintenance، وlease60 ثانية، و12 محاولة بحد أقصى، وbackoff2..256 ثانية. بعد الاستنفاد أو conflict تنتقل إلى blocked؛revision لاحقة لا تتجاوز سابقتها غير المسلّمة. لا تُحذف الصفوف عند الغموض. الإعدادات أو root binding غير المطابقة تفشل مغلقًا؛لا root بديلة.

## العقد البعيد

المفتاح الوحيد `raven_student_feedback_event`. لا `score` رقمي، ولا comment أو correction أو نصوص طالب. `value` بالشكل التالي:

```json
{"revision":3,"state":"cleared","rating":null,"supersedes":"previous-event-uuid"}
```

`state` إما `set` مع `rating=like|dislike`، أو `cleared` مع `rating=null`. أعلى revision هي الحالة الحالية؛الأقدم audit history. لا تدّعي الوثيقة أن لوحة LangSmith أو تجميع الدرجات يطبق latest-wins تلقائيًا؛هذه events غير رقمية أصلًا. نفس payload المحلي لا ينشئ revision جديدة. clear بعد set ينشئ tombstone،وclear أولي بلا تقييم سابق idempotent بلا intent.

event UUID مشتق حتميًا من actual job UUID وrevision؛تظل الهوية نفسها عبر retry. تتحقق [طبقة LangSmith](../../scr/trace_langsmith.py) من existing project،ثم existing root ID وparent/session/project وjob metadata وحالة delivered. صيغة root هي نفس trace/span/start formula القديمة،مع microsecond timestamp محفوظ؛لا `create_run` أو broad trace re-export،ولا تغيير prompt/raw answer محفوظين.

عند أول claim يُربط الصف ببصمة endpoint/project/API credential/pseudonym key داخل العملية فقط. البصمة تُثبّت داخل claim أولًا،ثم يثبت SDK المشروع والـjob root الفعليين قبل أي create_feedback؛لا يُفترض نجاح remote proof من مجرد claim. ويقرأ worker owner الحالي من owned delivered job عبر port metadata-only،ثم يقارن student_pseudonym المحسوب بالمفتاح الحالي بما في الـroot. غياب pseudonym أو اختلافه يوقف التسليم حتى عند محاولة التسليم الأولى بلا binding سابقة؛لا owner column أو نصوص في outbox. بعد binding،تغيّر أي عنصر يوقف التسليم،وتورث revisions اللاحقة نفس scope حتى لو كانت queued قبل bind. لا إعادة توجيه تلقائية أو operator rebind غير معلن.

يقرأ المستهلك feedback بنفس UUID قبل create. عند عدم وجوده يستدعي SDK `create_feedback` مرة واحدة،ثم readback سواء نجح return أو كانت النتيجة غامضة. لا ack إلا تطابق exact event ID/root/key/value وغياب score. mismatch يوقف الصف؛unknown outcome يعود pending بنفس UUID. لا UUID بديلة أو overwrite لنسخة مختلفة. SDK يستعمل `session_id` للربط بالمشروع مع `run_id`؛الاختبار ينفذ serialization الفعلي للمكتبة المثبتة ويثبت غياب score في wire JSON. تصفية log ضيقة تمنع body استثناء create_feedback من الخروج؛worker يسجل failure code ثابتًا فقط.

## القبول والتشغيل

الاختبارات المحلية تشمل repositories فعلية على SQLite، وactual SDK serialization دون network، وfixtures هوية root محسوبة من AST المصدر السابق، وrollback/fence/clear/scope/cap. لا تعادل SQLite قبول MariaDB أو SDK remote. root يشغّل اختبارات MariaDB المعلّمة على schema الاختبار المحروسة فقط،ومنها concurrent same-job revisions وconcurrent global-cap عبر jobين.

قبل runtime: مراجعة المصدر،ثم migration وcurrent-head postflight على قاعدة RAG المملوكة،ثم تحميل API/dispatcher مع exporter المعتمد. أثناء trace-off تتراكم intents ضمن cap؛لا تجاوز gate أو تشغيل exporter ضمن API. rollback migration يرفض offline SQL وأي صف event،حتى delivered؛لا drop تلقائي لفقد delivery history. العودة إلى source يتطلب head الجديدة أو إجراء downgrade فارغًا ومراجعًا؛لا stamp/reset.

اختبار root اللاحق المطلوب: استعمال route الفعلية على reply مسلم،مع API trace=false وdispatcher trace=true،وقراءة نفس LangSmith root وimmutable events بعد like→dislike→clear. لا SDK testfeedback مباشر بدل route الطالب. قبول native Raven UI يبقى منفصلًا عن هذا الاختبار backend،ولا GPU مطلوب لأي خطوة تقييم.


## إيصال التنفيذ المملوك

Root أثبت 03:25:03 في synthetic raven.localhost revisions1/2/3 وsupersedes exact على نفس root الموجود، وست PATCH دون duplicate events. observer لا ينفذ SDK writes؛ dispatcher أنشأ ثلاثة feedback events فعلية. لم يُعَد تصدير answer trace: metadata الخاصة بالتقييم داخل root تبقى snapshot عند answer export، والحقيقة الحالية للتقييم هي أعلى event revision، والسابق audit history. root inputs/outputs hashes لم تتغير. لا يثبت ذلك native UI أو الجامعة؛ private/native/production acceptance ما زالت معلقة.
