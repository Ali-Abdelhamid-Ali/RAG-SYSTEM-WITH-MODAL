# النقل المباشر من Raven إلى FastAPI

مرشح محلي غير منشور. هذا الملف يصف التنفيذ المكتوب، ولا يثبت قبول Frappe أوSocket.IO أوChrome على الجامعة. الكود والاختبارات لا تستدعي GPU.

## اختيار النقل

`raven_chat_bridge_dispatch_mode` يقبل `server` افتراضياً أو`browser` فقط. `browser` يشترط `raven_chat_bridge_browser_auth_enabled=true` JSON boolean. mode غيرصالح يفشل مغلقاً؛ لا يتحول إلى server. مع browser:

- hook native يحفظ revision والselection snapshot وpending داخل transaction، ثم ينشر event IDs فقط إلى owner باستخدام native `publish_realtime(...,user=owner,after_commit=True)`.
- `_enqueue_handoff` والـqueued `call_chat_service` و`reconcile_pending_handoffs` تشترك في نفس البوابة؛ لا إرسال S2S مخفي للسؤال. callbacks وnative trusted reads تظل S2S.
- browser داخل مساعده فقط ينقل `{channel_id,question_message_id,source_revision}` إلى `POST /assistant-api/v1/jobs` بـopaque Bearer و`credentials:omit`. النص وowner وsite وselection/image لا تأتي منbrowser.
- API يعيد live native context ثم يطلب signed owner/channel/source/revision envelope. يقبل job عبر نفس application use case الذي يستعمله `/v1/raven/jobs`، دون ServicePrincipal مزيف أوHTTP إلى نفسه. native source يعاد التحقق منه قبل DB acceptance.
- بعد القبول الدائم فقط يوقع API `acknowledge_browser_acceptance` بـRESULT_WRITE؛ deterministic job ID يثبت المصدر، وCAS الحالية لا تخفض delivered إلىaccepted. فشل ack لا يلغي durable job؛ تكرار source نفسه يعود إلى نفس job.

## المنافذ

| المنفذ | التفويض | البيانات |
|---|---|---|
| `raven_chat_bridge.api.native_browser_submit_envelope` | signed NATIVE_READ owner+channel | current question/saved selection/native image ID، مع exact owner/channel/message/revision |
| `raven_chat_bridge.api.native_browser_pending_handoffs` | signed NATIVE_READ owner+channel | metadata فقط؛ page32،native name cursor،لاtext |
| `raven_chat_bridge.api.acknowledge_browser_acceptance` | signed RESULT_WRITE owner+channel | current source + deterministic accepted job ID؛existingCAS |
| `POST /assistant-api/v1/jobs` | opaque Bearer +fresh current context | source IDs/revision فقط؛202 بعد durable acceptance وack |
| `POST /assistant-api/v1/jobs/pending` | opaque Bearer +fresh current context | exact channel/cursor فقط؛لاowner منclient |

## Socket وSPA

Raven a732 يستعمل React `FrappeContext.socket`، ولا يثبت global `window.frappe`. لذلك لا نستعمل global مفترضاً. المصدر المثبت Frappe c1f1 يحدد native namespace بـ`location.origin + '/' + sitename` و`withCredentials:true`،reconnectionAttempts3. client4.7.2 vendored منpublic bytes SHA256 `83df4abc7eec941f1d29ae254e80bac0bb82d398fbe2e8ee4ea2a7efc8e704f1`،MIT في`public/js/SOCKET_IO_LICENSE.txt`. wrapper CommonJS يعزل export باسم خاص ولا يستبدل`window.io`؛HTMLasset يحملcontenthash.

تحميل client والاتصال lazy بعد currentcontext على own route فقط. native Frappe session تصادق socket user room؛opaque Bearer لا يمر إلىsocket. علىالخروج إلىpeer/doctor يفصلsocket وتبطلepoch كلنتيجةمتأخرة. reconnect يعيد pending metadata، ولا يوجدnetwork polling.

سباق أولthread: إذا parent سبق إثباته بنفس session منcurrentcontext، يمكن طلب metadata context واحد لكل unknown canonical thread تحتparentنفسه. لاsocket/submit/pending قبلأن تثبت الاستجابةcurrent thread. foreign/غيرموجود يبقىخاملاً، والـparentالمختلف أوmalformedID لاcalls. logout/auth loss يمسحparentproof؛لا إعادةإحياءinitialThread المحذوف منcontext.

recovery محدود256source فيactivation واحدة،page32 لكلchannel. overflow خطأصريح`handoff-unavailable` وليس توسعةcatalog أوS2S fallback. وصولevent مجردhint؛التحقق المستقل يعادبالخادم. التبويب المغلق أوالبقاءخارجالمساعد لا يشغل browser dispatch؛pending يبقىحتىعودةالطالب. هذا فرق تشغيلي مقصود عنservermode،لاوعدبتشغيل browser فيالخلفية.

## حدود قبول هذه المرحلة

اختبارات المصدر وASGI وNode تستخدم doubles صريحة؛لا تثبت native room authentication أوnginx/socket deployment أوRaven DOM/assets الفعلية. native OAuth/context وSocket.IO/callback داخل fresh native bench تحتاج تشغيلroot ومراجعة مستقلة. `selection` وprivate PDF consumer داخلRaven مازالتا قيداستكمال منفصل؛وجود snapshot port أوlibraryservice لايعدواجهةمكتملة. لايُنشرهذاالمرشح كاكتمالكلالمتطلبات حتىقبولهما.
