# حزمة Press RC2 للمراجعة

هذه حزمة جديدة لا تستعير identities تنفيذية من أدوات G2 التاريخية. تشمل قارئ metadata، ونافذة native source/build قابلة للمراجعة قبل تنفيذها بواسطة Root. لا تحتوي إجراءات site/bench/move/install/enable ولا تقرأ University DB. يظل كل تنفيذ محلي للاختبارات عبر Compose. الاختبارات الاصطناعية تثبت شروط الأدوات فقط؛ لا تثبت بناء صورة حقيقية أو قبول الإنتاج.

عرض الحقول والحدود دون استيراد Frappe:

```sh
python -m tools.production.press_rc2.reader
```

الاختبارات الاصطناعية المعزولة دون شبكة أو dependencies خارج المكتبة القياسية:

```sh
docker compose -f tools/production/press_rc2/tests.compose.yml run --rm tests
```

التشغيل الحي المقترح بعد مراجعة Root فقط، من `/home/frappe/press-platform/sites` وبـPython البيئة الحالية لـPress، بعد نقل الحزمة والتحقق من SHA256:

```sh
python -m tools.production.press_rc2.reader --execute-readonly --reviewed-spec
```

يحصر reader اتصاله بـ`press.albasarcamp.org` مستخدمًا framework init/connect الحالي، ثم rollback وdestroy حتى عند فشل القراءة. مهلة 60 ثانية. لا يستدعي get_doc أو hooks أو controller methods، ولا SQL يدويًا ولا إعدادات الموقع. fields غير معروفة توقف القراءة؛ لا فحص schema موسع أو توسعة تلقائية. الحد الممتلئ يوقف لأن اكتمال الصفحة لا يثبت اكتمال النتائج؛ لا يُحسب STOP قبولًا. يستخرج App Source وreleases الحالية دون افتراض branch لـSource002. يعرض identifiers وصور candidate الجاري فقط، بلا logs أو credentials.

تحديث حدود الصفحات: عدد apps المقبول حتى 16، وquery ثابت حتى 17 مع sentinel؛ sources حتى 4 وquery حتى 5؛ active builds وeligible servers حتى 12 وquery حتى 13. تتوقف القراءة إذا تجاوز العدد المقبول. Releases حالة مختلفة: أحدث 5 فقط مرتبة بـcreation desc؛ وجود 5 ليس خطأ ولا ادعاء حصر كامل التاريخ. لم تُضف resource fields غير مثبتة في schema؛ يلزم تأكيدها من source قبل توسيع spec، ولا يُفترض توفر موارد builder من اسمه.

## التسلسل التنفيذي الذي يلزم استكماله بالحقائق

1. تثبيت canonical source: `Ali-Abdelhamid-Ali/raven_chat_bridge` وفرع `mvp-0.0.1` وcommit مستقل مثبت من الجولة الحالية. لا يستخدم Press الريبو الكبير ولا historical release/build/image. مقارنة app/source/release/hash للتطبيقات الـ15 قبل البناء، ثم hook/automation metadata ضمن scope يعتمدها Root؛ لا scripts texts ولا mutation hooks أثناء القراءة.
2. بناء Press الأصلي: مراجعة native methods وتواقيعها والآثار الجانبية من source الحالي قبل صياغة أوامر mutation. تثبيت builder AMD64 المتاح وموارده من الحقائق، وإنشاء candidate واحد وصورة تضم التطبيقات الـ15 والبريدج. يراجع Root كل command ومفاتيحه وحدود إعادة المحاولة قبل التنفيذ.
3. القبول: bench مرشح واحد وموقع `rag-acceptance.albasarcamp.org` مع synthetic LMS fixtures موسومة، 10 مستخدمين للحمل ومستخدمين للخصوصية. يثبت native create/test-site وقيود التسجيل والـDNS/TLS من runtime؛ لا إنشاء من reader.
4. النسخ والنافذة: native Press backup للموقع وقاعدة بياناته وملفاته، مع فحص الاستعادة، ونسخ بيانات خدماتنا. preflight للأرشفة ولـbench العامل وصور الرجوع؛ لا حذف تلقائي. نقل موقع الجامعة والتثبيت بإجراءات Press الأصلية بعد القبول.
5. التثبيت والتفعيل: الموقع يحمل 14 تطبيقًا دون insights؛ صورة bench تحفظ 15 تطبيقًا والبريدج. أثر التثبيت يشمل feedback بستة حقول وindex وselection بخمسة حقول. يبقى البريدج معطلًا أولًا ثم pilot حتى القبول قبل الإتاحة العامة.
6. التوجيه: مولد Nginx الحالي `/usr/local/sbin/press-bench-vhost` يحتاج مراجعة وتعديلًا مستقلًا يحفظ `/assistant-api` prefix وTLS الداخلي وعزل cookies. لا Raven patch. helper الحالي custom وليس native Press proxy. يلزم حفظ نسخة موثقة وفحص nginx ثم reload مع rollback محدد.
7. الرجوع الأول بعد التثبيت: تعطيل البريدج والإبقاء على bench متوافق. لا نقل آلي إلى bench بلا كود التطبيق المثبت؛ الرجوع الأقدم أو استعادة DB يحتاج إثبات توافق.

لا تعني هذه القائمة اكتمال جميع مراحل النشر. تمنع الحزمة التنفيذ قبل تثبيت الحقائق والتواقيع وrelease pins وbackup evidence. لا يتضمن reader إعداد config أو install أو move أو enable ضمنيًا. الحساب الحقيقي والجرد والفهرسة بعد نجاح القبول المعزول وتفعيل pilot المعتمد فقط.

## نافذة native source/build الجديدة

`packet.py` يعرض خطة افتراضيًا بلا Frappe. ثبت Root إنشاء source جديد واحد disabled لفرع `mvp-0.0.1` من `Ali-Abdelhamid-Ali/raven_chat_bridge` عند `ebf7743433879729b48bc9ac3fd6cdb69f5aa6d9`، مع حفظ Source002/main وSource001/dev كما هما. اسم المصدر الجديد وrelease وcandidate وbuild تصدر عن Press وتنتقل عبر receipts؛ لا يُفترض اسم Source003 ولا تُستخدم هويات تاريخية للبناء.

```sh
python -m tools.production.press_rc2.packet
python -m tools.production.press_rc2.packet --phase audit --root-reviewed \
  --approved-package-sha256 PACKAGE_SHA256
```

`PACKAGE_SHA256` هو digest قاموس أسماء وبصمات جميع ملفات Python المباشرة في الحزمة، ويظهر في plan. النقل يتضمن الحزمة كلها ويتحقق Root من كل بصمة قبل التشغيل. التشغيل الحي من Press sites والبيئة القائمة؛ لا نسخ إعدادات ولا أسرار. `audit` قراءة فقط بلا `get_doc`؛ يفحص hooks وسبع قوائم automation، كل قائمة name+doctype فقط وبحد 20 وquery21. وجود automation فعالة يوقف النافذة، ولا تُعطلها الأداة. URL لا يخرج إلا إذا طابق حرفيًا GitHub canonical أو monorepo المعروف دون userinfo/query/fragment. أسماء handlers المعروضة metadata وليست scripts sources.

تعطي audit كذلك App title وRG team/version وsource installation ID وversion؛ installation ID metadata وليس token. تطبع SHA256 فقط للملفات المحددة من Press/Frappe، لا محتواها. يراجع Root source الحالي ويثبت semantics وhooks digest قبل أي mutation. digest hooks وحده لا يحل محل مراجعة source؛ أدوات G2 التاريخية استُخدمت مرجع patterns فقط.

تُجهّز spec خاصة بالمرحلة من حقائق metadata وaudit، وفيها:

- `target`: app وrepository وbranch وhash بالقيم المحددة أعلاه، و`source_policy: CREATE_ONE_DISABLED_PRESERVE_EXISTING`.
- `group` و`baseline_bench` و`baseline_candidate` و`baseline_build` الحالية، و`baseline` قائمة tuples التطبيقات الـ15 بترتيبها دون تغيير، و`group_apps` صفوف الـ16 الحالية بحقول reader نفسها.
- `preserved_sources`: قائمة المصادر الحالية بحقول `name/app/repository_url/repository_owner/repository/branch/enabled/team` فقط. تُشتق من audit مع إسقاط الحقول الإضافية؛ لا تمرر source document كاملًا.
- `team/version/installation_id/app_title` من audit، و`builder` من eligible metadata، و`hooks_sha256` الذي راجعه Root.
- `native_sha256`: mapping مطابقة تمامًا لقائمة `native_files` تحت Press root و`framework_files` تحت Frappe root اللتين يعرضهما plan؛ لا مسارات إضافية. يلزم تطابق الملفات قبل التنفيذ.
- `capacity`: `min_free_bytes/min_available_ram_bytes/allowed_local_hostnames` من مراجعة Root للموارد الحالية؛ لا حد مستعار من الجولة القديمة. يفحص القياس المحلي actual builder hostname ومسار `.docker-builds` و`MemAvailable`؛ mismatch يوقف ولا يفترض أن coordinator هو builder.
- `callback_drain`: قبل source registration يمكن أن تكون `{}`؛ قبل prepare يجب أن تحتوي `approved: true/source/release/evidence_sha256` مثبتة بمراجعة Root بعد تصريف callbacks. إضافة proof هذه فقط تحفظ receipt identity؛ full spec digest يختلف وتجب مراجعته من جديد.

تُحسب `SPEC_SHA256` بـSHA256 للـJSON canonical: `json.dumps(spec,sort_keys=True,separators=(',',':')).encode()`. كل invocation mutation يحتاج مجلد receipts موجودًا owned وبصلاحية0700 وملفًا جديدًا لا يوجد سابقًا؛ الملف0600 وO_EXCL وfsync. لا تستخدم `/tmp` لحفظ evidence الدائم. وجود أي receipt سابق لنفس العملية يوقف إعادة المحاولة تلقائيًا، حتى لو لم تنتهِ العملية.

```sh
python -m tools.production.press_rc2.packet --phase register-source --root-reviewed \
  --approved-package-sha256 PACKAGE_SHA256 --spec /PRIVATE/source-spec.json \
  --spec-sha256 SOURCE_SPEC_SHA256 --receipt /PRIVATE/source-registration.json

python -m tools.production.press_rc2.packet --phase prepare-build --root-reviewed \
  --approved-package-sha256 PACKAGE_SHA256 --spec /PRIVATE/build-spec.json \
  --spec-sha256 BUILD_SPEC_SHA256 --source-receipt /PRIVATE/source-registration.json \
  --receipt /PRIVATE/build-preparation.json

python -m tools.production.press_rc2.packet --phase start --root-reviewed \
  --approved-package-sha256 PACKAGE_SHA256 --spec /PRIVATE/build-spec.json \
  --spec-sha256 BUILD_SPEC_SHA256 --prepared-receipt /PRIVATE/build-preparation.json \
  --receipt /PRIVATE/build-start.json

python -m tools.production.press_rc2.packet --phase monitor --root-reviewed \
  --approved-package-sha256 PACKAGE_SHA256 --spec /PRIVATE/build-spec.json \
  --spec-sha256 BUILD_SPEC_SHA256 --prepared-receipt /PRIVATE/build-preparation.json

python -m tools.production.press_rc2.packet --phase cancel --root-reviewed \
  --approved-package-sha256 PACKAGE_SHA256 --spec /PRIVATE/build-spec.json \
  --spec-sha256 BUILD_SPEC_SHA256 --prepared-receipt /PRIVATE/build-preparation.json \
  --receipt /PRIVATE/build-cancel.json
```

`register-source` يرفض أي source مطابق مسبقًا بالتوقيع الكامل repo+branch+app+team، ثم native `poll_github()` واحد للتحقق من branch HEAD قبل insert. native after_insert/on_update ينشئ release بنفسه؛ لا `force` ولا explicit second release call. يجب وجود release واحد فقط للمصدر الجديد عند commit مطابق للـpin؛ وجود HEAD مختلف أو release إضافي يوقف transaction. callbacks الأصلية قد تتطلب native poll إضافيًا أثناء insert، والنافذة محددة بمهلة180 ثانية دون loop. المصدر الجديد يظل دون أي RG reference حتى مراجعة تصريف callback. لا يتجاهل enabled0 إمكانية create_release/after_commit.

`prepare-build` يغيّر source في RG bridge row وحدها، ويحفظ auto-deploy0 وpin1. يمرر explicit release لكل التطبيقات الـ16 إلى native `create_deploy_candidate(validate_pre_candidate_checks=True)` لأن ثلاثة تطبيقات حالية unpinned؛ أي اختلاف في app/source/release/hash للـ15 يوقف قبل build ثم يعاد التحقق قبل commit. native `create_build` ثم insert ينتجان build inert: run_build0/patch_build0/deploy_after_build0/deploy_on_serverNone، x86_64، retry_count3 لمنع إنشاء DCB جديد عبر native automatic build retry. لا ينشئ bench ولا Deploy ولا يغير الموقع.

`start` يقبل Draft مملوكًا فقط دون أي Agent Job، ثم `pre_build()` مرة واحدة بعد capacity/pins/hooks checks. native method قد يعمل commits وإرسالًا بعيدًا؛ تحفظ receipt حالة STARTING_UNKNOWN قبل الاستدعاء ولا يُعاد تلقائيًا. `monitor` metadata فقط بلا logs أو scripts أو خروج صور/أسرار. `cancel` يحتاج Agent Job واحدًا يطابق reference/build/server/type/job_type وحالة قابلة للإلغاء، ثم native `fail_remote_job`؛ رجوع الدالة ليس إثبات توقف الـprocess، ويجب إثباته مستقلًا.

عند خطأ commit تظل receipt COMMITTING_UNKNOWN أو STARTING_UNKNOWN؛ rollback في finally يخص transaction المتبقية ولا يثبت undo للـcommit أو الآثار البعيدة. لا تكرار ولا حذف receipt ولا إنشاء source بديل لمعالجة الغموض؛ يجمع Root metadata bounded ويثبت النتيجة أولًا. قبل commit يمكن rollback التغييرات المحلية بعد التحقق من آثار hooks. بعد commit يُحفظ المصدر disabled وrecords المرشحة للمراجعة؛ لا حذف تلقائي. إعادة RG bridge reference إلى002/main تتطلب نافذة مراجعة منفصلة بعد إثبات عدم الاستخدام؛ ليست fallback ضمنية. الرجوع بعد تثبيت التطبيق على الجامعة يبقى التعطيل على bench متوافق.

تحقق محلي: 36 اختبارًا فريدًا نجحت عبر Compose، تشمل overflow وcleanup وURL credential fence وbranch drift وduplicate source وambiguous commit وreceipt exclusivity وexact16/حفظflags وstart مرة واحدة ورفض foreign jobs. لا تُعد هذه النتائج إثبات source registration أو build فعلي أو قبول الصورة.

مراجعة native الحالية تميّز DCB build retry عن Agent Job transport retry: retry_count3 تمنع الأولى فقط. Agent Job retry_undelivered_jobs وآلية upload context لها retry مستقل؛ لا تغير الأداة هذه الإعدادات ولا تقرأها. يلزم قرار Root قبل start حول native transport retries ومراجعة metadata محددة إذا احتاجها؛ لا يصح وصف المسار بأنه يمنع جميع native retries. تسجيل المصدر لا يطلق Agent Job للبناء. signal deadline داخل Python لا يحل محل outer process deadline لأن native code قد يمسك exceptions؛ يضبط Root deadline الخارجية عند التشغيل ويحفظ outcome unknown إذا انقطعت النافذة.
