# قبول الحالات الحية في المشروع الاصطناعي المملوك

هذه أدوات جاهزة للمراجعة والتشغيل الصريح بواسطة root، وليست نتائج تشغيل حي. لا تغيّر المشروع الجاري أو تعيد تشغيل fixture قبل مراجعة الحزمة وإتمام recovery الجاري. لا تبني image جديدة. لا تنفذ هذه الأدوات نشرًا يدويًا في SQL أو Qdrant؛ الرفع أو notice يدخلان API الأصلية، ثم ينفذ library-worker الفهرسة.

## شروط التشغيل

- تفعيل fixture المتغيرة ومفتاح التحكم المخصص كما في `SCENARIOS.ar.md`. يقرأ `VALIDATION_FIXTURE_CONTROL_KEY_ID` مفتاح library-admin مخصصًا؛ يجب أن يختلف عن `VALIDATION_NOTICE_KEY_ID` الذي يوقّع إشعار sync. إذا وُجد مفتاحا library-admin، يجب تسمية كليهما صراحة لتجنب اختيار مفتاح مبهم.
- إعدادات المشروع الخاصة موجودة ولا تُطبع. يلزم `VALIDATION_API_URL=http://api:8000` و`VALIDATION_BRIDGE_URL=http://bridge-fixture:8080` و`RAVEN_LIBRARY_QDRANT_URL=http://qdrant:6333`، وقاعدة `rag_fastapi_modal_20261016` على mariadb. أي عنوان آخر يوقف الأداة.
- `VALIDATION_EXCLUSIVE_GATEWAY=true` مع عدم وجود model work متزامن، و`RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS=0` مضبوط صراحة في API وبيئة التحقق. لا تستبدل هذه القيمة cache التطبيق خفية؛ أي عدم تطابق يحتاج إعادة إعداد واضحة من root قبل التجربة.
- نجاح نماذج answer/dense/hybrid/rerank الفعلية شرط قبل أوامر question والفهرسة. لا تنفذ الأداة warmup أو retry أو sync عند الاستيراد.
- نافذة السؤال الواحدة ترسل initial job مرة واحدة، ثم تستطلع status بحد150 طلبًا وفاصل2ث. بعد انتهاء followups الأصليين بحد90 استطلاعًا، تعيد payload نفسها مرة واحدة لإثبات dedup؛ لا تنشئ سؤالًا ثانيًا ولا تعيد embedding للمستند. أي فشل يوقف دون retry. السؤال الموجود أصلًا يرفض بدء التجربة؛ لا تمحو صفه ولا تغيّر ID لإخفاء محاولة غامضة.

كل الأوامر أدناه داخل validation-runtime، باستثناء `tools.lms_sync` داخل library-worker. مجلد `/var/lib/validation` خاص ومملوك للخدمة؛ كل receipt جديد يكتب حجز STARTING ثم نتيجة منفصلة باللاحقة `.result.json`، ولا يُستبدل أي إيصال.

## الانتقال الأول وقراءة المقارنة

قبل تغيير الحالة الحالية:

```sh
python -m tools.fastapi_modal_validation.scenario_acceptance snapshot --fixture /run/validation/fixture/fixture.json --stage baseline --receipt /var/lib/validation/scenario-baseline-snapshot-1.json --owner-approved-live
python -m tools.fastapi_modal_validation.scenario_control --phase multichunk --expected-revision 0 --receipt /var/lib/validation/scenario-multichunk-control-1.json --owner-approved-live
python -m tools.fastapi_modal_validation.scenario_acceptance notice --fixture /run/validation/fixture/fixture.json --stage multichunk --receipt /var/lib/validation/scenario-multichunk-notice-1.json --owner-approved-live
```

notice يستخدم `LmsSyncNotice` الأصلي وتوقيع library-admin مع principal خدمة sync. الرد202 المقبول حرفيًا `{accepted:true}` يثبت التسجيل الدائم فقط. **هذا إرسال مباشر إلى API، ولا يثبت استدعاء File.on_update أو transaction.after_commit في الجامعة.** تبقى تجربة native hook منفصلة.

اقرأ status الأصلية داخل library-worker، ولا تعاود run إذا كان notice أنشأ العمل بالفعل:

```sh
python -m tools.lms_sync status --json
```

يسجل root معرّف UUID للعمل المكتمل في `VALIDATION_SYNC_JOB_ID` من هذه النتيجة فقط. لا يختلق معرّفًا أو يختار أحدث صف بالحدس. ثم:

```sh
python -m tools.fastapi_modal_validation.scenario_acceptance verify --fixture /run/validation/fixture/fixture.json --stage multichunk --before /var/lib/validation/scenario-baseline-snapshot-1.json.result.json --sync-job-id "$VALIDATION_SYNC_JOB_ID" --receipt /var/lib/validation/scenario-multichunk-verify-1.json --owner-approved-live
python -m tools.fastapi_modal_validation.scenario_acceptance question --fixture /run/validation/fixture/fixture.json --stage multichunk --receipt /var/lib/validation/scenario-multichunk-question-1.json --owner-approved-live
```

verify يقرأ UUID المحدد فقط ويتطلب `lms_sync completed`، ثم انتهاء أعمال الموارد المحددة. يلزم manifest semantic فعلي وخط tokenizer المثبت و2–32 chunks وصفحات0/1/2 ونقاط Qdrant المطابقة، وليس مجرد اسم PDF أو طوله. يقرأ query/qdrant metadata للمقرر الاصطناعي ودرسيه فقط بسقوف8موارد/32نسخة/64عملًا، وبحد32نقطة لكل نسخة. لا يقرأ نص المستندات أو متجهاتها في اللقطة؛ يحتفظ ببصمات manifests وmetadata الصفحات والسياسة.

السؤال الجديد مصدره profile ثابت في fixture، وليس نصًا حرًا يرسله عميل لتجاوز native source validation. aliases مشتقة بالدوال الأصلية وتُقارن بعلاقة course/chapter/lesson من catalog الموقّع. status/citations تحت purpose **jobs**. يستعمل DTOs الأصلية وUUID5 الأصلية؛ لا يفترض وجود projection reply UUID في صف SQL. public citations لا تحمل resource/version، لذلك يثبت الاسترجاع الحالي عبر `RetrievalResult` المحدد بالـsite/owner/channel/question، مع citations البشرية من HTTP. يحفظ الجواب الاصطناعي النهائي المحدد فقط للمراجعة الدلالية؛ هذه ليست بيانات جامعة. تحتفظ نتيجة السؤال كذلك بلقطات before/first/after وعدادات gateway المقاسة قبل السؤال وبعد انتهائه وبعد duplicate، وبـdeltas الفعلية وscope الطالب والقناة والمورد الاصطناعيين. لا تضيف هذه السجلات أي قراءات أو طلبات نموذج جديدة، ولا تستنتج initial baseline غير موجود لتجربة سابقة.

## باقي المراحل

تُطبق أوامر control ثم notice ثم status ثم verify ثم question بالترتيب المحدد في `SCENARIOS.ar.md`، مع receipt جديد لكل أمر ولقطة المرحلة السابقة كـbefore. لا يقدم هذا المستند loop يشغّل GPU تلقائيًا. كل انتقال قرار تنفيذ واضح من root. يمكن حفظ snapshot في أي مرحلة بعد verify ليكون before للمرحلة التالية.

- new_ids يثبت catalog والدرس الجديد والملف الجديد، ثم نسخة منشورة من worker واسترجاع الدرس الجديد.
- changed يشترط نسخة جديدة وdigest جديدًا للملف الجديد فقط، مع ثبات أعمال الموارد الأخرى. النص الجديد يحمل revision1 ورمز **M100** بدل **K100**. يشترط السؤال sources من النسخة النشطة فقط، ويحفظ الجواب ليراجع root الدلالة؛ nonempty أو citation وحدهما لا يثبتان أن النص قال الحقيقة.
- deleted يشترط أن المورد لم يعد published/active، وأن أي مصدر يرسله السؤال إلى النموذج لا يحمل المورد المحذوف؛ لا يشترط محو كل نقطة قديمة فيزيائيًا كي يثبت منع الاسترجاع.
- unpublished يشترط سحب المورد/الدرس، ثم رفض اختيار الدرس قبل أي dispatch للنموذج. revoked يشترط cache0 ورفض المقرر الذي سُحب تسجيله؛ لا يلزم sync جديد لمجرد سحب enrollment، ويمكن استخدام snapshot والمقارنة المنفصلة دون ادعاء notice خاص بـenrollment.

لإثبات reconciliation عند ضياع notice عمدًا، يغيّر root phase ثم ينفذ `tools.lms_sync plan --json` و`run --yes` مرة واحدة بعد مراجعة الحجم، بدل notice. لا تمثل هذه الخطوة اختبار scheduler دوري تلقائي؛ تشغيل الجدولة الفعلي يبقى قبولًا مستقلًا.

لاختبار duplicate notice/reconciliation، احفظ نتيجة verify الناجحة بعد اكتمال المرحلة (وتحوي sync_completed)، ثم أرسل notice نفسها مرة أخرى بتوقيع جديد صريح أو شغّل full sync واحدة بإذن root. بعد اكتمال UUID العمل الثاني، استخدم `verify-repeat --stage <المرحلة>` مع before يشير إلى نتيجة verify السابقة من المرحلة نفسها، وليس snapshot بلا هوية عمل. يشترط UUID عمل مكتمل جديد مختلف عن السابق، وcreated_at له بعد أو عند completed_at السابق. يلزم ثبات الموارد والنسخ والأعمال والنقاط، وصفر delta لعدادات gateway، مع process نفسه وبلا أعمال متزامنة. لا تعتبر قراءة مبكرة قبل اكتمال العمل إثباتًا.

## رفع خاص عبر API الأصلية

قبل مرحلة revoked، وعلى المشروع المملوك، يضبط root manual-upload gate صراحة إن أراد اختبار هذا المسار. رد503 `manual_upload_disabled` يوقف التجربة ولا تستخدم الأداة endpoint بديلًا.

```sh
python -m tools.fastapi_modal_validation.private_upload_probe upload --fixture /run/validation/fixture/fixture.json --receipt /var/lib/validation/private-upload-1.json --owner-approved-live
```

يرسل الملف multipart الفعلي إلى `POST /v1/data/documents` مع signature library تغطي نفس bytes، وcourse_ref canonical وidempotency_key ثابت. ملف private من3صفحات وموضوعات PRIVATE AMBER/SILVER/INDIGO ورموزZ، مختلف عن الملفات العامة؛ لا يوهم الجواب باستعمال ملف خاص بينما أجاب من نسخة عامة مماثلة. تنتظر root العامل الأصلي دون SQL publication، ثم:

```sh
python -m tools.fastapi_modal_validation.private_upload_probe verify --fixture /run/validation/fixture/fixture.json --accepted /var/lib/validation/private-upload-1.json.result.json --receipt /var/lib/validation/private-verify-1.json --owner-approved-live
python -m tools.fastapi_modal_validation.private_upload_probe question --fixture /run/validation/fixture/fixture.json --accepted /var/lib/validation/private-upload-1.json.result.json --receipt /var/lib/validation/private-question-1.json --owner-approved-live
python -m tools.fastapi_modal_validation.private_upload_probe foreign --fixture /run/validation/fixture/fixture.json --accepted /var/lib/validation/private-upload-1.json.result.json --receipt /var/lib/validation/private-foreign-1.json --owner-approved-live
```

يثبت verify publication_state الأصلي **private** وactive version وsemantic chunks والنقاط وصفحاتها. الطالبB هو Student enabled له student record والمقرر العام نفسه canonical وparent/channel مستقلان؛ تتطلب الأداة GET my-files له200 وقائمة لا تحتوي ملفA. بعدها تختبر اختيار ملفA ضمن job خاص بـB، وتقبل403/404 فقط كرفض ملكية؛ 422 لا يعد دليل خصوصية. لا تستعمل DELETE لاختبار منع القراءة ولا تجعل B Guest أو بلا grants لإجبار الرفض.

حدود هذه الحزمة:3ملفات عامة +1خاص، كل PDF≤256KiB، المجموع أقل من1MiB، طالبان، ودرسان. لا تشغّل أكثر من6أسئلة model ناجحة عبر هذه الجولة (السؤال الرقمي الأول وأربع مراحل عامة والرفع الخاص)؛ negative cases وduplicate لا ينبغي أن يضيفا model dispatch. الأوامر مستقلة ولا تفرض هذا العدد تلقائيًا؛ root يراقب العدادات وإيصالات التنفيذ ويوقف أي إخفاق. جميع نتائج الجامعة وnative OAuth وLangSmith تظل منفصلة عن هذه الأدلة الاصطناعية.
