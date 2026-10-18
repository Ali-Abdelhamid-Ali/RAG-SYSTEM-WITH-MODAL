# توافق البريدج مع FastAPI: candidate محلي

الأساس المنشور6e8f61bc9bd1565882440f55733bd476b682c007 محفوظ. هذا candidate مستقل غير منشور، ولا يثبت وجود التطبيق أو إعداد OAuth أو middleware على الجامعة.

## context المباشر

POST /api/method/raven_chat_bridge.api.native_browser_context يستقبل owner_user_id فقط من عميل الخدمة. OAuth backend هو الذي يحدد owner، ولا يقبله browser endpoint من body. الـ facade لا يثق بجلسة Frappe ولا يُنشئ حسابًا أو bot أو DM. يرفض mode غير signed، ثم يتحقق الغلاف الرسمي native-read وsite/owner وغياب channel وfreshness/replay قبل أول قراءة User أو Raven أو LMS. الاستثناء owner-only لهذا method؛ لم يتغير defaults channel-required أو كود readers الحاليين. WSGI method allowlist تضيف الاسم المحدد فقط، ولا تستبدل signature verification داخل endpoint.

الرد داخل Frappe message wrapper هو بالضبط schema_version=1 وowner_user_id وparent_channel وthread_channels. يعتمد Student enabled/record/roles من helpers الأصلية، وDM الخاص الموجود وmembership ومصدر thread_message وbot والـparent. سقف64 thread؛ query يطلب65 ثم يرفض overflow أو ambiguous scope. لا silent truncation أو peer/doctor fallback. pilot يجب أن يكون bound وexact owner/course/enrollment وconfigured native thread scope. production يعيد قراءة LMS، لكن الطالب بلا مقررات يستطيع فتح مساعده الخاص؛ استخدام مقرر في الاسترجاع يحتاج إعادة grants وcatalog authorization ولا يُمنح من هذا الرد.

FastAPI browser response المتفق عليه يحذف owner أيضًا: schema_version/parent_channel/thread_channels فقط. JS يفرض هذا الشكل و64 unique bounded IDs، بلا course أو test_only أو tokens في output؛ تبقى route privacy gates وSPA fencing كما هي. توقيع S2S ليس Bearer browser، ولا يتحول Bearer إلى credential signed endpoint.

## اختيار الدرس

prepare_library_selection يقبل lesson_refs bounded aliases؛ single أوmulti-course snapshot تحفظها وتمررها كما هي لإعادة التحقق في FastAPI. لا يعيد bridge تسمية raw LMS lesson إلى alias مخترع؛ القيم هي catalog aliases، وFastAPI يتحقق من course grant وparent/course وactive published resource SQL قبل Qdrant. course_ref يقبل course/ وlms-course/ مع64hex فقط. درس فارغ لا يضيف key إلى snapshot القديم. لا جامعة schema أو indexing في هذا التغيير.

## receipt الخاص بالمحتوى

production يقبل202 مع exact {accepted:true} فقط؛ معناه قبول queued durable لدىالخدمة، وليس نجاح sync أو استخراج أو embedding. لا يزعم bridge نفسه أنRequesterأتمsync. simulation receipt القديم ذوtest_only/scope/digest/duplicate محصور في JSONtrue لإعداد raven_chat_bridge_notice_simulation_enabled معpilot وsiteمحجوز localhost أو .localhost أو .test أو .invalid. flag malformed أوdomainproduction يرفض؛ لا fake test_only على الإنتاج. simulators/صور6e8 السابقة لم تتغير.

## التحقق وحدوده

226 PASS في1.22 ثانية، تشمل Node adapter الفعلي ضمن pytest وPython portable tests. conftest يحظر sockets وDNS؛ هذه ليست Chrome/Frappe runtime أوOAuthحقيقيًا. اختبارات context تشغل helpers الأصلية علىORM synthetic وتستبدل verifier port لاختبار ترتيب الرفض؛ لا تُنسب لها cryptographic أوRedis proof. مكتبةالتوقيع الأصلية وكودservice_auth/events/native_reader لم تتغير؛يلزم لاحقًا signedHTTPintegration إلىFrappe معreplay/owner/site/channel/purpose وتأكيدmappingOAuth. تغطيunit tests signed-only/no-sessionfallback/disabledstudent/peerthread/overflow/emptyproductionenrollment/revokedpilot/bootstrap،واختيارaliasesوالreceiptproductionvsreservedtestsimulation.

لا SSH أو جامعة أو GPU أو Docker أو credentials أو commit/add. لا تمكين أو بناء أو نشر من هذه الحزمة. bytecode وprivate evidence ليست payload نشر. MANIFEST محلي للمراجعة يثبت الملفات المتغيرة فقط؛license/vendor/metadata الأصلية محفوظة.

## إصلاح consumer الدخول المباشر

أضيف consumer فعلي داخل bootstrap للـown assistant route، بدلاً من الاكتفاء بإطلاق auth-required بلا مستهلك. يبدأ OAuth مرة واحدة فقط عند غياب session الصريح؛ لا يبدأ على peer/doctor أو أخطاء الخدمة. callback marker ثابت غير سري يمنع loops ويُنظف محلياً؛ optional thread intent لا تمنح صلاحية ويقيدها FastAPI بـsigned native context بعد OAuth. route.accept لا يعيد initialThread المسحوب بعد context جديد. 22 حالة Node ناجحة تشمل هذه الحواجز؛ هذه ليست إثبات Chrome أو Frappe حي.
