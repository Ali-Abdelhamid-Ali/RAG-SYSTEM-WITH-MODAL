# خطة تنفيذ bridge modular monolith

النطاق المعتمد: الحفاظ على standalone `raven_chat_bridge` وسلوكه الحالي، إضافة
browser token handoff المتفق عليه داخل Raven، وتثبيت حدود الوحدات والتوثيق
والاختبارات وحزمة release. الهدف اللاحق، بعد validation والمراجعة، هو نشر revision
معتمد في `https://github.com/Ali-Abdelhamid-Ali/raven_chat_bridge`.
لا commit أو push في هذه المرحلة؛ لا استبدال history أو force push.

## الخطة والحالة الفعلية

- [x] قراءة تعليمات المشروع وإنشاء detached worktree من
  `c5f3aeef5e1d008bdada2f5fe6727512293340a1` باسم
  `bridge-modular-ready-20261015`؛ إبقاء pilot FROZEN3 وحزمته الأصلية دون تغيير.
- [x] استعادة pilot delta والملفين الجديدين من release artifact ومطابقة hashes
  الملفات الخمسة عشر؛ حفظ النسخ السابقة وMANIFEST وhashes وفق قواعد المشروع.
- [x] إضافة adapter browser مملوك للـbridge، مع access token في memory فقط،
  refresh cookie يملكها backend، وCSRF وsame-origin requests وlogout/refresh fencing.
- [x] إضافة asset opt-in على HTML Raven المؤهل عبر Frappe `after_request`،
  دون auto sign-in أو redirect؛ عدم تعديل HTML غير المؤهل أو compressed/streamed/
  publicly cached أو CSP غير المتوافق. الواجهة المرئية تظل Raven.
- [x] الحفاظ على public dotted endpoints وhooks وqueued-job paths الحالية؛
  إضافة hook مستقل فقط، وتضمين asset في root وnested wheel packaging.
- [x] تثبيت `ARCHITECTURE.md` وboundary contract واختبار dependencies الفعلية.
- [x] تنفيذ consumer لبدء الدخول عبر زر LMS الحالي: fixed assistant_auth_path
  بعد نجاح session/pilot gate، وlegacy path عند opt-out؛ اختباره بالـJS الفعلي.
- [x] native-only activation على own parent/authorized thread مع dormant asset
  وSPA watcher بلا DOM text/history patch/network polling؛ epoch fence عند الخروج.
- [x] display-only `<اسم الطالب> Assistant` بعد explicit click مع bot IDs ثابتة وإبطال native list/document caches بعد commit.
- [x] privacy override ضيق لnative batch retry، مع strict metadata classification
  واختبارات actual pinned functions ومالكين في shared nonpilot policy.
- [x] endpoint inventory39 ومدخلاته/مخرجاته وcontract/boundary mutation tests.
- [x] suite source النهائية بعد privacy delta: **768 passed، 1 skipped**؛
  تشمل root/nested wheel byte checks وNode adapter/button وpinned-function proof.
- [ ] SOURCE review نهائي مستقل للنسخة الجديدة وG2 effective override collision check.
- [ ] root يكمل local external browser-auth simulator وbrowser/HTTP proof مستقلًا،
  ثم تجميع release artifact جديد بـhashes ومحتويات محددة.
- [ ] بعد موافقة validation والمراجعة فقط: تجهيز revision للمستودع المقصود؛
  لا يُعتبر artifact بديلًا commit أو image صالحًا للنشر.

## حدود النطاق

لا Features أخرى أو UI طالب بديلة، ولا نقل شامل للملفات أو تغييرات تطبيقات Raven/
LMS/FastAPI/GPU. لا issuer جديد في bridge؛ OAuth/provider exchange وrefresh-family
وإصدار access token والتحقق منه مسؤولية الخدمة الخارجية. لا اتصال بالجامعة أو قراءة
أسرارها أو تشغيل سيرفراتها من جلسة الكاتب في مرحلة local؛ لا university writes.

pilot يحافظ على `discovery → bootstrap → bound` وعلى exact site/user/course/
parent/thread bindings. optional features المعطلة في pilot تبقى معطلة؛ لا توسيع
scope لتمرير الاختبار. current S2S endpoints ليست كلها مدعومة بالمحاكي؛ يحدد
runbook المحاكي endpoints التي اختبرها فعليًا.

## Acceptance: المحلي مقابل الحي

- [x] pilot frozen: root والكاتب أعادا **714 passed، 1 skipped**؛ g2 منح
  SOURCE-REVIEW GO FROZEN3، دون runtime/deploy/capacity GO.
- [x] adapter الأولي: اختبارات Node للـJS الحقيقي وPython response fixtures؛
  source suite قبل الإضافات النهائية **727 passed، 1 skipped**.
- [x] source suite نهائية بعد boundaries والوثائق والتغليف:768/1skip؛ hash freeze قيد التسليم.
- [x] root أفاد actual Chrome PASS r2 مع external auth fixture محلي، و51 backend
  tests ناجحة؛ JS SHA `de6b53135fb58fcf284df17517fe86b927c62306b91d4f5db67cd34eeee6b7ae`.
  يغطي peer→own→peer وcookie/CSRF/rotation/logout، ولا يثبت live Frappe.
- [ ] native LMS click مع callback داخل Chrome لم يُختبر بعد؛ Node يشغّل callback
  الزر نفسه ويثبت اختيار fixed auth start ورفض injection.
- [ ] مراجعة G2 للنسخة الجديدة وحدود auth/adapter/pilot والتوافق.
- [ ] live Frappe/Raven/LMS validation بإذن وخطة تشغيل منفصلة من المشغّل المعتمد.
- [ ] capacity/backup/rollback وimage rebuild من revision النهائي قبل أي rollout.

زر LMS الحالي يستدعي auth/start الثابت في opt-in بعد النجاح؛ لا UI جديدة ولا
return URL من browser، وcallback الخارجي يثبّت parent DM path الصحيح. SDK وevents
على direct Raven entry تبقى seam بلا auto sign-in؛ React الحالي لا يستهلك كل
context/status methods. لا يُعتبر browser handoff مكتمل acceptance الحي حتى
يثبت redirect/cookie/callback في actual browser والخدمة الخارجية ثم Frappe.


## تحديث النطاق المصرح: المساعد الخاص فقط

`managed_visibility.py` integration boundary يملك أربعة RPC compatibility wrappers، وRaven User/Bot/Channel permission/query hooks وRaven Channel validation. fresh metadata تربط stable bot ID بـstudent_user؛ display name ليس authorization. permission hot path يستعلم exact name/raven_user metadata باستعلامين bounded، دون global cache أو content. ordinary peer/doctor/unmanaged bot behavior يمر native. generic document guard يعيد True للـown/unmanaged كي تستمر role checks الأصلية، ويرفع PermissionError للـforeign managed.

**G2 STOP إلزامي قبل site activation/cutover:** أثبت effective override binding لكل المسارات الخمسة، وeffective has_permission hook order الذي يشغّل guard قبل أي hook يرجع False. Frappe pinned يشغّل reversed hooks ويتوقف عند False ثم قد يسمح share fallback؛ لذلك enabled=false ليس containment لفجوة legacy ACL. اختبار pinned wrong-order يثبت الخطر وSTOP ولا يعد نجاح privacy. لا framework patch ولا before_request عام.

الاختبارات المحلية تستعمل دوال native مقتطفة مثبتة hashes لمسار existing DM ولـpermissions/share؛ ليست Frappe runtime. يلزم G2 native REST/list/read/create validation وexisting shared foreign documents بالترتيب الفعلي. لا حذف للقنوات القديمة ولا mutation خارج explicit assistant click. Browser adapter bytes لم تتغير بعد Chrome fixture proof.


## فرق لاحق معزول: File update notice

بعد Freeze3 أضيف `File.on_update` إلى hook إشعار LMS الموجود، لتغطية تحديث سجل الملف نفسه بعد commit؛ insert duplicate يُتجاهل وrollback لا يرسل. الحدث يحمل IDs/timestamp فقط، وprivate lesson PDF يخضع عند القراءة لقواعد student-visible attachment نفسها؛ private flag ليس إذنًا عامًا. ملفات محادثات الزميل/الدكتور وRaven غير المرتبطة بـCourse Lesson لا تُشعر. هذا وصف مرحلة تجهيز File.on_update التي نُشرت في إصدار `4c2f66c`؛ لا يغيّر Freeze3 التاريخي، ولا يثبت أن تغيير المصدر فُعّل على الخادم.

في إصدار `4c2f66c` بقيت notification معطلة في pilot. أما هذا الامتداد فيبقيها off افتراضيًا مع opt-in محدد بالـmanifest، دون إضافة sync/GPU. full sync الخارجي له debounce/retries وperiodic reconciliation، لكنه ليس جزءًا من monolith ولا دليل تشغيل الجامعة. تعديل bytes خارج Frappe دون حدث لا يُعد trigger مضمونًا؛ الملفات خارج hashing budget قد تحمل digest=None فيعتمد كشف التغيير على metadata/modified.


## تحديث محدد: إشعار trigger تجريبي

أضيفت capability metadata-only محددة بـmanifest من المشغل، وافتراضيها off. يلتقط البريدج parent tuple قبلالحذف، وينتظرcommit ثم يعيد scope/principal/hash checks قبلالإرسال؛ المحاكي يعيدreceipt وdedup فقط، دون استيعاب PDF أوفهرسة أوجواب تعليمي. لا تتغير صلاحيات قراءةالطالب أوالمحادثة، ولا تُقبل إشعارات عامة. راجع [CONTENT_TRIGGER.ar.md](CONTENT_TRIGGER.ar.md) و[notice-contract.json](notice-contract.json) والمثال الصناعي [notice-manifest.example.json](notice-manifest.example.json).

هذا لا يثبت التقاط كل محتوى جديد تلقائيًا: unknown autogenerated IDs وعمليات LMS التي تتجاوز doc_events وdetach/direct-disk writes لها gaps موثقة. الاختبار الحي يتطلب نافذة G2 منفصلة لمحتوى معتمد؛ read-only PDF لا يأذن بالتعديل. اختبارات الحزمة standalone لا تحتاج monorepo أوsimulator checkout، وتُفصل عن اختبارات HTTP/Redis والصورة وFrappe الفعلية. إعداداتmetadata/vendor/license والتحويلات السابقة محفوظة؛ لا تغير هذا تحديث التطبيق بدلاًمنها.
