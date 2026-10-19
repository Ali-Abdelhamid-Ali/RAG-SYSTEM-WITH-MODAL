# RC2 متقاعد — مرجع تاريخي فقط

أوامر mutation/monitor القديمة مرفوضة الآن في CLI قبل Frappe import أو قراءة spec/receipt.
البديل [Press A₀ runbook](../../../infrastructure/production/RUNBOOK.md) و
[أدوات rollout](../../press_rollout/README.md). audit/plan قراءة تاريخية فقط؛ baseline bench
000027 وcommit ebf7743 وعتبة60GiB أدناه قديمة، ليست أدلة أو إعدادات rollout الجديدة.
package/spec digests أدناه تاريخية وغير صالحة بعد تعديل الحزمة. لا تنفذ الأوامر التالية.

# مراجعة نافذة Press RC2 قبل التنفيذ

الحالة: أدوات محلية مختبرة؛ لا موافقة تشغيل إنتاج ولا إثبات build. ينفذ Root وحده بعد مراجعة source والتوقيعات وspec. registration فقط أصبحت spec الخاصة بها concrete من facts؛ source/candidate/build الجديدة غير موجودة بعد ولا تُخمن هوياتها.

## الهويات والأدلة المثبتة

الـtarget المستقل: `https://github.com/Ali-Abdelhamid-Ali/raven_chat_bridge`، branch `mvp-0.0.1`، commit `ebf7743433879729b48bc9ac3fd6cdb69f5aa6d9`. يمنع اختيار Source001 أو monorepo للبناء. يحفظ Source002/main معطلة كما هي. مصدر MVP الجديد disabled واسمه native-generated. installation ID `171816097` مستمد من Source002 في audit، team `p26rlkkd0f` وversion `Version 16` مثبتتان من RG.

مصدر spec: `PRESS_METADATA_READBACK_20261017T172256Z.json` و`PRESS_AUDIT_READBACK_20261017T173134Z.json` في `.cache/m13/rc2-production-20261017`. تثبت الأخيرة zero automation في القوائم السبع وhooks digest `f0ebd3f16f7cb4817c9e5035ffacf98600387be3e2d10c1192c80330a15fdbea` مع rollback/destroy. الـ10 native/framework source hashes مأخوذة من هذه القراءة ويجب مراجعة semantics الفعلية قبل الكتابة.

`source-spec.review.json` غير سرية وتشمل tuples التطبيقات الـ15 الحالية كاملة وRG rows الـ16 والمصدرين المحفوظين. `callback_drain` فارغة عمدًا لأن المصدر لم ينشأ. source registration لا تتطلبها؛ prepare يتوقف دون proof لاحقة مرتبطة بالهوية الحقيقية. قرار Root للـcapacity: free disk≥60GiB وMemAvailable≥8GiB؛ allowed local hostnames `erp` و`erp.taile7a930.ts.net`، ويجب أن يؤكد Root actual FQDN. لا تقرأ الأداة Env أو credentials أو site config.

## البصمات الواجب مراجعتها

| الملف/البند | SHA256 |
|---|---|
| package digest لكل ملفات Python | `08f5464ed9dfb28fb27c05e15f5b75b8f91f1dbdc8f93f07369dcf6c79e83476` |
| `packet.py` | `34981bb9456036ccd9a174f222a9107e305d567136ff0f91ee0f17b69dcbf142` |
| `audit.py` | `5f92223db1b2a92abd6f7182dc34b11be44a023947d798b1e7a5503c515c31e3` |
| `receipts.py` | `4455e4b6dde3a9a83737ab65c960a59bbc38e32ebf2a74171c7e8e8f5c826a97` |
| `reader.py` | `6eae1a61eaf7db32e9fd9ea432c45c685b950651f24a3ca7b84934a6523cbb36` |
| `__init__.py` | `3b03429f877e2c3147045d66d6c0f6058234c97419cd6bf1b8b5b84b2e7f8e4a` |
| `source-spec.review.json` file bytes | `1779df66e885e5ab66b410e7e0b5b3d1c6bf40a4058776b0a757109e1506c699` |
| source spec canonical digest للـCLI | `2b441b46689a56e8ffebd449f28a0ee1cf06c35a95f575c179ec7aa474cc6cb7` |

لا تحتوي package digest على docs/JSON؛ الـspec لها digest مستقلة. canonical JSON: sort_keys true وseparators comma/colon دون spaces، UTF8. أي تعديل Python يغير package digest ويستلزم مراجعة جديدة لكل phases. أي تعديل spec يغير full spec digest؛ يسمح receipt identity فقط بإضافة callback_drain proof بعد التسجيل دون تغيير target/baseline/pins/native hashes.

## الأوامر المقترحة لـRoot

المسار `/PRIVATE` placeholder لمجلد دائم يختاره Root، owned0700 وملفات receipts0600. يجب نقل الحزمة كاملة ضمن module path صحيح من بيئة Press sites الحالية والتحقق من hashes. لا يُعاد نفس receipt ولا تحذف receipt لمعالجة الغموض. تبقى baseline services والموقع العامل دون نقل أو تثبيت أو bench جديد في هذه النافذة.

```sh
python -m tools.production.press_rc2.packet

python -m tools.production.press_rc2.packet --phase register-source --root-reviewed \
  --approved-package-sha256 08f5464ed9dfb28fb27c05e15f5b75b8f91f1dbdc8f93f07369dcf6c79e83476 \
  --spec /PRIVATE/source-spec.review.json \
  --spec-sha256 2b441b46689a56e8ffebd449f28a0ee1cf06c35a95f575c179ec7aa474cc6cb7 \
  --receipt /PRIVATE/rc2-source-registration.json
```

قبل registration: verify fixed native files وhooks metadata وzero automations؛ preserve exact baseline15/RG16/source001+002؛ رفض source مطابق repo+branch+app+team؛ رفض Published Marketplace App. ثم إنشاء native AppSource object disabled، native `poll_github()` للتحقق من branch HEAD=ebf قبل insert. source native before_save تفحص hooks.py، after_insert/on_update تستدعي create_release؛ هذا أثر mutation window المقصود ولا يحدث في reader. لا force ولا explicit release injection. يلزم release واحد مطابقebf بعد hooks، بلا RG reference للمصدر الجديد، ثم commit مع receipt COMMITTING_UNKNOWN قبل استدعاء commit. تحفظ source وrelease الحقيقيتين وcallback pending بعد النجاح.

بعد registration يجمع Root دليل تصريف callbacks الأصلية دون ربط المصدر بأي RG حتى ذلك الحين. `AppRelease.auto_deploy` قد يستعمل commit marker؛ source غير مرجعي يمنع `_deploy_bench_group` من إنشاء deploy. لا يُعتبر disabled0 وحده مانعًا لجميع hooks. يُنشئ Root build spec من source spec بإضافة `callback_drain.approved/source/release/evidence_sha256` الحقيقية فقط ويحسب BUILD_SPEC_SHA256؛ لا قيمة مخترعة أو proof افتراضية في الحزمة.

```sh
python -m tools.production.press_rc2.packet --phase prepare-build --root-reviewed \
  --approved-package-sha256 08f5464ed9dfb28fb27c05e15f5b75b8f91f1dbdc8f93f07369dcf6c79e83476 \
  --spec /PRIVATE/build-spec.review.json --spec-sha256 BUILD_SPEC_SHA256 \
  --source-receipt /PRIVATE/rc2-source-registration.json \
  --receipt /PRIVATE/rc2-build-preparation.json

python -m tools.production.press_rc2.packet --phase start --root-reviewed \
  --approved-package-sha256 08f5464ed9dfb28fb27c05e15f5b75b8f91f1dbdc8f93f07369dcf6c79e83476 \
  --spec /PRIVATE/build-spec.review.json --spec-sha256 BUILD_SPEC_SHA256 \
  --prepared-receipt /PRIVATE/rc2-build-preparation.json \
  --receipt /PRIVATE/rc2-build-start.json

python -m tools.production.press_rc2.packet --phase monitor --root-reviewed \
  --approved-package-sha256 08f5464ed9dfb28fb27c05e15f5b75b8f91f1dbdc8f93f07369dcf6c79e83476 \
  --spec /PRIVATE/build-spec.review.json --spec-sha256 BUILD_SPEC_SHA256 \
  --prepared-receipt /PRIVATE/rc2-build-preparation.json

python -m tools.production.press_rc2.packet --phase cancel --root-reviewed \
  --approved-package-sha256 08f5464ed9dfb28fb27c05e15f5b75b8f91f1dbdc8f93f07369dcf6c79e83476 \
  --spec /PRIVATE/build-spec.review.json --spec-sha256 BUILD_SPEC_SHA256 \
  --prepared-receipt /PRIVATE/rc2-build-preparation.json \
  --receipt /PRIVATE/rc2-build-cancel.json
```

## الآثار وحدود الرجوع

| المرحلة | الأثر المحصور | شرط التوقف/الرجوع |
|---|---|---|
| audit | metadata فقط، rollback/destroy | أي automation فعالة STOP؛ لا تعطيل |
| register-source | source جديد disabled وnative release ثم commit | قبل commit rollback للـtransaction؛ بعده source disabled غير مرجعي محفوظ، لا delete/retry |
| prepare-build | RG bridge source فقط، candidate16 وinert build | exact15+bridge قبل commit؛ comparison private لكامل RG سوى timestamps بعد save ومن DB؛ أي فرق STOP |
| start | native pre_build مرة واحدة، internal commits/remote dispatch | Draft فقط، لا Agent Job سابق، capacity/identity/hooks؛ STARTING_UNKNOWN لا تكرار |
| monitor | owned status/job metadata، بلا logs | أي Bench/Deploy للمُرشح أو foreign pins/job STOP |
| cancel | native fail_remote_job لوظيفة واحدة مملوكة وقابلة للإلغاء | لا termination proof من return؛ يتحقق Root لاحقًا من actual process |

prepare يمرر explicit releases للتطبيقات الـ16 كلها حتى لا تتقدم التطبيقات الـ3 غير pinned، مع native storage/autoscale checks مفعلة. build flags: run_build0/patch_build0/deploy_after_build0/deploy_on_serverNone/no_build0/no_push0/no_cache0، platformx86_64، buildererp، retry_count3 لمنع native DCB build retry الذي ينشئ build بديلًا. لا Site أو Bench أو Deploy تُنشأ.

يقارن كامل RG document في الذاكرة الخاصة دون طباعة أو hashing config values أو تخزينها؛ الاستثناء timestamps/runtime markers فقط. هذا مطلوب لاستدعاء native RG.save/create API ولا يوسع قارئ audit إلى get_doc. تبقى metadata العامة محددة الطول والعمق والحقول.

COMMITTING_UNKNOWN/STARTING_UNKNOWN/CANCELLING_UNKNOWN هي حدود لا يمكن إثبات undo لها بـrollback. يحتفظ Root بكل receipts ويثبت metadata/remote outcome قبل أي قرار جديد؛ لا retry أو حذف أو force. بعد commit لا تعيد الأداة source/reference تلقائيًا إلىmain؛ تتطلب أي إعادة نافذة مستقلة تثبت عدم استخدام candidate/build/bench. لا انتقال للجامعة حتى buildSuccess وقبول الصورة ثم نافذة native backup/createbench/testsite منفصلة. بعد تثبيت bridge، الرجوع الأول تعطيل التطبيق على bench متوافق، لا نقل أعمى لbench قديم.

## ملاحظات المراجعة الحالية قبل start

مراجعة الملفات العشرة التي جلبها Root وطابقت audit أثبتت أن DCB retry_count3 لا تمنع Agent Job transport retry أو retry رفع build context. تلك آليات native مستقلة، ولا تقرأ الأداة إعداداتها أو تغيرها. لا يُسمح باستنتاج no-native-retry مطلقًا؛ يحسم Root هذا الجزء قبل start بقرار صريح ومراجعة metadata محدودة إذا لزمت، دون تعديل global settings ضمنيًا. كذلك Native RG.before_save تعيد توليد config preview داخليًا؛ private full-document guard يوقف أي اختلاف إضافي قبل candidate/commit، دون إخراج config values.

مهلة Python signal ليست ضمان kill خارجيًا إذا ابتلعت native methods exception؛ يستخدم Root outer process deadline مناسبة ويحفظ receipts/outcome unknown عند الانقطاع. source registration لا تحتاج resource measurement ولا Agent Job dispatch؛ prepare/start تقيس builder وتطبق60GiB/8GiB كما في spec.

التحقق النهائي: 40 اختبارًا فريدًا ناجحة عبر Compose، وليس suite الإنتاج الكاملة. شمل ذلك private RG mutation stop وpublic metadata bounds وCLI ambiguous commit وautomation STOP وbranch/source identity وexact16/owned jobs. لا source/build mutation نُفذت محليًا.

## حدود المرحلة الحالية وschemas الإضافية

قرار Root الحالي يسمح بمراجعة وتنفيذ register-source مستقلة فقط؛ RG association وprepare/start في HOLD حتى تصحيح full suite وقبول model المحدد. أوامر تلك المراحل أعلاه للمراجعة اللاحقة، وليست GO. source spec الحالية لا تحتوي callback proof؛ لذلك prepare تتوقف قبل RG.save.

تأكد المؤلف من JSONs الحالية التي جلبها Root تحت native-source، وليس من تخمين أسماء حقول. spec تحمل extra_schema_sha256 لستة ملفات محددة وتتحقق الأداة منها قبل الاتصال؛ أي schema drift يوقف بلا توسيع ORM أو discovery.

| DocType | الحقول المستخدمة المثبتة في schema الحالية | ملاحظات |
|---|---|---|
| Marketplace App | app Link(App)، status Select | Published موجودة ضمن enum؛ لا script fields تُقرأ |
| Yanked App Release | hash Data | استعلام hash exact فقط وname standard |
| App Source Version | version Link(Frappe Version) | idx/parent/parenttype/parentfield framework standard للـchild |
| Release Group Server | server Link(Server) | idx/parent metadata standard |
| Auto Scale Record | primary_server Link(Server)، status Select | Running/Pending مثبتتان ومتوافقتان مع RG.check_auto_scales |
| Site Group Deploy | release_group Link(RG)، site Link(Site)، bench Link(Bench) | تستخدم في build phases فقط؛ name standard |

لا يستعلم register-source عن Site Group Deploy. build guard لا يضيف status filter لأنه يطابق بالضبط DC._fail_site_group_deploy_if_exists الذي قد يعدل أي صف مطابق حتى المكتمل. enum الحالية تتضمن Site Created ولا تتضمن Success؛ يحمي guard السجل المكتمل أيضًا بدل عرضه على native failure mutation. وجود تاريخ مطابق قد يمنع build عمدًا ويحتاج قرار معالجة مستقل؛ لا يمنع تسجيل المصدر.

قرار Root للـtransport: build منطقي واحد وDCB مملوكة واحدة، no tool retry/no DCB auto-creation؛ يُسمح native redelivery لنفس Agent Job دون تعديل global settings أو عمل الآخرين. هذا ليس وعدًا HTTP execution واحدة؛ لا start قبل إثبات receiver dedup semantics من agent code. التسجيل الحالي لا ينتظر هذا الإثبات لأنه لا يرسل build job.
