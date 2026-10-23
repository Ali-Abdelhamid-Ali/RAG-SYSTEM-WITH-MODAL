# تشغيل A₀: Press ثم إطلاق محدود لمساعد الجامعة

هذا دليل WP8 للتوثيق والسكريبتات؛ التنفيذ لاحقًا من المنسّق في نافذة التشغيل المنسقة.
المسار أدناه يحل محل وصفة النشر القديمة في هذا الملف. لا تشغّل وصفات callback أو
native-reader أو browser-auth أو streaming أو LangSmith القديمة من تاريخ Git.
التفويض التشغيلي القائم باقٍ؛ أدلة البوابات ليست طلب موافقة جديدًا.

## RAG permit-window release: migrate before serving (redeploy19)

`20261023_permit_window` replaces the legacy one-second SQL CHECK. The contract
in `contracts/assistant_v2/models.py` permits **30 seconds for scope/text-rerank**
and **one second for generation/delivery/view**. These are single-use start
windows, never renewed grants. Code/schema drift aborts startup with
`permit_window_schema_incompatible` and the required migration revision.

1. Keep native generation/general OFF and Modal STOPPED. Stop RAG API, runner,
   gateway and library writers; obtain the existing backup/deployment coordination
   lock and capture an encrypted RAG backup plus `SHOW CREATE TABLE rag_stage_permits`.
   Work only on the RAG database; never connect the migrator to University MariaDB.
2. Build/pin all RAG images from the reviewed release SHA, including its migration.
   Run the release migrator with its existing private RAG credentials:
   `alembic upgrade head`. Require the single head `20261023_permit_window` before
   starting any serving image. Never stamp the head or apply an ad-hoc ALTER.
3. Verify the actual `v2_permit_max_window` clause: `TIMESTAMPDIFF(MICROSECOND,
   issued_at, start_before) <= CASE WHEN stage IN ('scope', 'text-rerank') THEN
   30000000 ELSE 1000000 END`. The positive-window CHECK, binding/fence/single-use
   constraints and every ledger row must remain intact. API readiness and DR
   schema proofs must report the new head; startup independently inspects the CHECK.
4. Start the pinned RAG services. Prove signed 30-second scope and text-rerank
   decisions remain consumable after five seconds, expired permits are refused,
   generation/delivery/view remain capped at one second, and readiness, receipts,
   hooks and delete-completion checks pass. Generation/general remain closed
   until the separate live rollout acceptance completes.

Rollback: reverting images alone does not shrink the SQL window. With writers
stopped, `alembic downgrade 20261022_assistant_v2` restores the original ceiling
only if **all retained permits**, including consumed/expired rows, fit one second.
Otherwise it refuses *before DDL*. Keep the expanded schema and compatible images
until normal retention removes those rows; never delete/rewrite ledger or audit
rows, rewind grants, or disable CHECK enforcement to force rollback. Recover a
failed migration under the same deployment lock before admitting writers.

## الحقائق وحدود النشر

- ERP هو مضيف Press متعدد المستأجرين، وليس مضيف RAG. موقع الجامعة `motc.albasarcamp.org`
  على `bench-0004-000030-erp` في group `bench-0004` وقت الجرد 2026-10-18.
  لا تستخدم هذه الأسماء كمعرّفات مكتشفة تلقائيًا: أعد ربط Site→Bench→Release Group قبل العمل.
- Press commit `0b13540b847efbb9fa671b846832e20ea9c628d4`؛ Frappe16.34.0، Raven3.0.0،
  LMS2.63.0، Python3.14.8. التطبيق غير مثبت وقت الجرد. registry محلية على ERP.
- DB الجامعة على مضيف مستقل. RAG على VM ثالثة مستقلة عن ERP وDB، بقرص وحصص منفصلة.
  مواصفات WP6 وصورها وشبكاتها واستعادة بياناتها تبقى بوابة مستقلة؛ نجاح Press لا يثبت جاهزيتها.
- Frappe تبدأ كل اتصال إلى RAG؛ الردود عبر control poll. لا inbound S2S إلى Frappe،
  ولا مفاتيح native أو وصول DB الجامعة من RAG. لا upstream/location جديدًا إلى الجامعة.
- BGE/rerank محليان على host3؛ generation على Modal الجامعة للفئات المعتمدة: MedMo8B FP8،
  L4، min1/max4/buffer0، concurrency1، مع pins للصورة/weights/tokenizer والإقليم والتوجيه.
  لا fallback خارجي. Modal Server وretention وحساب الجامعة تثبت من WP5 قبل pilot.
- Answer Vault مشفرة + Raven reference card فقط؛ فحص إذن حي قبل كل مرحلة وكل view.
  facade/stream/shared answer cache/traces/feedback export وhistory/images/private uploads OFF.
  مشتقات AI وVault تحت سياسة 30 يومًا؛ لا حذف جماعي لرسائل Raven الأصلية.

تقرير التحصين 2026-10-18 ليس تصريح بناء: القرص انخفض من88% إلى84% (~66GiB حرة)،
والـbuffer pool الفعلية بقيت128MiB رغم إعداد8G للإقلاع القادم، وتدقيق S3 يفشل لاعتمادات مرفوضة.
Redis فُحص خارجيًا وحُجب؛ يلزم إعادة فحص مستقل IPv4/IPv6 واستمرار الحماية بعد rebuild.
لا تفترض أن SSH أو backup/restore أو DB baseline أُغلقت دون تقرير وأدلة حديثة.

## 1. حزمة المصدر والمراجعة قبل أي كتابة

WP7 تسلّم **app repo مُصدَّر ماديًا** من commit الإصدار مع export/provenance manifest وSHA256،
وwheel/sdist/SBOM/pins للصور. [دليل تغليف Press](../../bridge/PRESS_INSTALL.md).
المسار والاسم النهائيان للأثر من WP7؛ لا نختلق اسم أداة أو manifest غير مسلّمة.
App Source تشير إلى مستودع هذا الأثر، لا monorepo أو symlink أو مرآة الإصدار القديمة.
لا `scr/` أو FastAPI أو torch/weights/Modal deploy credentials داخل bench. لا `get-app`
ولا pip overlay داخل الحاوية الحية. لا تثبيت backend على ERP أو DB الجامعة.

احفظ baseline منقحة: app/source/release/full hash لكل التطبيقات الـ15، App Sources الحالية،
Release Group apps/flags، candidate/build/image digest الحالية والسابقة، site binding،
worker counts الفعلية، gunicorn command، caps، hashes لمصدر Press/agent وقوالبها.
لا تحفظ site_config/common_site_config كاملة، كلمات السر أو prompts في Git أو journal.
لا تطبع `bench show-config` أو environment dump؛ لا SQL أو DB ping على قاعدة الجامعة.

السكريبتات Python standard library فقط. المثال التالي **fixture صناعية** مبنية على أشكال
استجابات المصدر المحفوظ، وليست تسجيلًا لإنتاج حي ولا إثباتًا لعمل API على حساب حقيقي:

```bash
python -m tools.press_rollout.plan --dry-run \
  --plan test/tools/press_rollout/fixtures/plan.json \
  --fixture test/tools/press_rollout/fixtures/responses.json \
  --evidence test/tools/press_rollout/fixtures/evidence.json
python -m tools.press_rollout.rollback --dry-run \
  --plan test/tools/press_rollout/fixtures/rollback.json
```

تاريخ fixture ثابت عمدًا: preflight تعرض evidence stale حتى تُجمع أدلة حديثة؛ لا تغير التاريخ
لتمرير evidence قديمة. الـplan الكاملة تُطبع حتى لو كانت بوابات التنفيذ حمراء.

للتشغيل انسخ هيكل fixture إلى مجلد عمليات خاص خارج Git ثم استبدل كل `fixture-*` وexample repo
بالمعرّفات المكتشفة. راجع schemas الفعلية وpermissions وحالات النجاح؛ أغلب IDs يولدها Press.
خطوات `gate` تعرض العمل الأصلي المطلوب في Press ولا تنفذه HTTP؛ لا تعدها ناجحة قبل إرفاق دليلها.
كل gate تحتاج `passed=true` وSHA256 لتقرير خاص ومؤرخ مرتبط بالـexport commit.
الأداة تتحقق من الربط والبصمة والتاريخ؛ صحة التقرير ومحتواه مسؤولية المشغّل.
عند اكتشاف ID جديد، أعد إصدار plan مُراجعة وجournal جديدة؛ لا تعدّل plan تحت journal قائمة.
قبل إعادة الخطوة افحص آثار العملية السابقة؛ لا تعاود POST لإنشاء Source أو build موجودة.

اعتماد REST من متغير `PRESS_API_TOKEN` بقيمة `api_key:api_secret`، أو ملف0600 يملكه المشغّل
بـ`--token-file`. لا token في CLI أو plan أو history. عنوان `PRESS_URL` هو origin HTTPS لمنصة
Press فقط، وليس موقع الجامعة؛ TLS افتراضية موثقة، لا تعطيل verify ولا اتباع redirects.

```bash
umask 077
python -m tools.press_rollout.preflight --dry-run \
  --url "$PRESS_URL" --token-file "$PRESS_TOKEN_FILE" \
  --plan "$ROLLOUT_PLAN" --evidence "$ROLLOUT_EVIDENCE"
python -m tools.press_rollout.plan --dry-run --plan "$ROLLOUT_PLAN"
```

preflight تقرأ Press REST للموقع والـbench وApp Sources وworkers؛ تخرج booleans فقط.
وجود queue ناقصة أو key قديمة معلومة إصلاح في configure-bench؛ نقص control أو disk أو binding
أو inventory حديثة يمنع التنفيذ. `--dry-run` لا يكتب حتى lock/journal؛ preflight GET فقط دائمًا.
الأدلة أقل من5 دقائق، و`subject` يطابق export commit. disk تستخدم host `df` حديثة: Press
`press.api.server.usage(name)` تعرض used GiB، لكن `total_resource` ليست whitelisted في هذه
النسخة؛ لا نستنتج free bytes من telemetry ناقصة ولا نخترع API للقرص.

## 2. backup-baseline → AI-off → عزل القديم

**backup-baseline أول خطوة:** قبل تغيير الإعدادات احفظ baseline السابق ونسخة site database +
public/private files + encryption keys في مخزن جامعة مشفر. اطلب backup من Press وأثبت Agent Job
Success ووجود الملفات والبصمات ونسخة off-host وتجربة restore على site معزول بأسماء منفصلة.
تعطل تدقيق S3 مانع اعتماد النسخة الخارجية؛ لا تكفي رسالة HTTP200 أو backup محلية.
لا تعرض روابط backup الموقعة أو config الملف في مخرجات الأداة.

بعد backup، AI-off يضبط `raven_chat_bridge_enabled=false` و`assistant_generation_enabled=false`
و`assistant_library_push_enabled=false` و`assistant_view_enabled=false` عبر إعدادات الموقع في Press؛
تحقق من القراء الفعليين في WP2، لا من وجود JSON فقط. لا تمرر tokens بـ`set-config`.
Raven native AI لهذا المسار تظل OFF، وإعداد bot/DM والتحقق منها من WP9.

اعزل `motc_web_chat` دون uninstall: احفظ بياناتها وإعداداتها المنقحة، ثم عطّل public entry وAI
 dispatch **بمفاتيحها الفعلية من الجرد**. لا نخترع أسماء flags؛ إذا لا يوجد switch آمن فالإطلاق
يتوقف حتى يضيفه مالكها. لا تعطها bot أو credentials المساعد الجديدة. أثبت أن رابطها العام وطلب AI
قديمًا يرفضان، وأن LMS/Raven العاديين وبقية المستأجرين يعملون. تقرير WP9/inventory يغلق gate
`isolate-legacy`؛ لا تشغّل pipeline ثانية بجانب A₀.

## 3. configure-bench: إعداد دائم عبر Press/agent

مصادر راجعتها WP8 محليًا: snapshot `preserved/press-platform-press/source/` و
`preserved/press-agent-code/source/`؛ أعد مطابقة hashes مع الإنتاج قبل الكتابة:

| المصدر | ما يثبته |
|---|---|
| `press/press/doctype/bench/bench.py`: `update_config_with_rg_config`, `add_limits`, `update_bench_config` | Bench.gunicorn_workers مستقل عن background_workers؛ group overrides تدمج بعد limits |
| `press/press/doctype/release_group/release_group.py`: `update_bench_config_with_rg_config` في Bench و`update_config_in_release_group` في group | group bench_config تنسخ إلى bench جديدة؛ dashboard config تعيد بناء JSON وقد تمسح override |
| `agent/bench.py`: `generate_supervisor_config`, `update_runtime_limits` | gunicorn_workers من bench_config؛ caps بوحدة MiB وتطبق عبر docker update داخل agent |
| `agent/templates/bench/supervisor.conf` | يستهلك **no_of_wokers** فعليًا ويستعمل background_workers fallback |
| `agent/build_configs/config/supervisor.conf` | numprocs=1 ثابتة وقت بناء الصورة؛ لا تثبت صحة regenerate |

ابدأ gunicorn=2 وvcpu=3 وmemory_high=5120 وmemory_max=6144 وmemory_swap=6144
(6GiB سقف، swap إضافية صفر). احتفظ short/default وlong pools الحالية x4 دون تغيير.
سقف container ليس برهان budget المساعد≤1vCPU/1GiB؛ أثبته بقياس/حدود subprocess معتمدة.
راجع baseline RSS والضغط وميزانية الأربعة benches قبل caps، ولا تنزل تحت الذروة المقاسة.
لا تغير `agent config.json gunicorn_workers` العام: يؤثر في منصة agent أو default لبقية benches.

المسار المستمر: احفظ group.common_site_config/table كاملة في snapshot خاص ثم **ادمج** workers
فقط مع الحفاظ على باقي المفاتيح. احفظ group.bench_config JSON ثم ادمج overrides المذكورة عبر
Press administrator DocType/native controller workflow؛ لا تكتب ملف supervisor المولّد ولا
تستخدم docker update يدويًا. dashboard `press.api.bench.update_config` تسمح فقط http_timeout
كـbench config وتعيد بناء الجدولين؛ ليست API آمنة لضبط gunicorn/caps. لا تستخدمها لهذه المهمة.
طابق النسخة والـhooks، راجع diff، ثم اجعل Press تولد configuration وتنتظر Agent Job Success.
تغيير Bench fields فقط لا يضمن بقاءها مع candidate جديدة؛ overrides الخاصة بالجامعة في group
هي المطلوبة وتفحص من bench الجديدة. راقب أن تعديل dashboard لاحقًا لا يمحوها.

**إصلاح typo مشروط بقالب agent:** لا تستبدل `no_of_wokers` بإملاء صحيح في JSON وحدها.
مالك تشغيل Press يصلح قارئ **قالب regenerate** ليدعم `no_of_workers` أولًا مع fallback مؤقت
للقديم، ويجربه على rehearsal ويثبت digest؛ يشمل قالب البناء إن لم يعد عددًا ثابتًا.
هذا تغيير مصدر agent خارج WP8، ولا تنفذه هذه السكريبتات. بعدها ادمج:

```json
{"workers":{"ai_chat":{"no_of_workers":1,"timeout":45},"assistant_files":{"no_of_workers":1,"timeout":120}}}
```

احذف legacy key من queue الجامعة بعد نجاح القارئ الجديد فقط؛ لا تعدّل background_workers
العامة لتغطية typo. إن تعذر إصلاح المصدر، أبقِ المفتاح المستهلك حاليًا بقيمة1 مع التقرير، لكن
**بوابة الإطلاق غير مكتملة** حتى إصلاحه. ملفا `bridge/deploy/*.conf` مرجع rehearsal فقط؛ لا
ينسخان إلى live supervisor ولا يضيفان عاملًا ثانيًا فوق برنامج Press.

الإثبات بعد config، وبعد deploy، ثم بعد rebuild ثانية: من command الفعلية gunicorn `--workers 2`؛
برنامج واحد RUNNING لكل `ai_chat` و`assistant_files`؛ لا assistant tasks في short/default/long؛
control≤30s/timeout45s وfile parts≤1MiB/timeout120s. اقرأ Docker HostConfig fields المنتقاة:
NanoCpus=3000000000، Memory=6442450944، MemorySwap=6442450944، MemoryReservation=5368709120.
تحقق cgroup effective limits وRSS؛ قد يبلع agent فشل docker update ويسجل فقط، فلا تكفي Success.
قارن apps/limits/worker commands لبقية benches مع baseline دون تغييرها.

## 4. App Source → App Release pin → group → candidate → build

من WP7: اربط App Source جديدة بمعرّف app `raven_chat_bridge` ومستودع export وbranch محددة؛
احفظ المصادر الموجودة كما هي ولا تعد استخدام Source monorepo. ابدأ disabled أو أوقف polling/
auto-deploy حسب semantics النسخة بعد مراجعة hooks، ولا تغيّر المصدر العامل لبقية groups.
قد يفعل إنشاء App Source callbacks؛ راجع inventory Server Scripts/webhooks/automations وأوقف
المسار عند أي side effect مجهول. native App Source.create_release(commit_hash=FULL_EXPORT_SHA)
تنتج App Release؛ اقرأ app/source/hash/status وأثبت approved/full pin قبل أي build.
لا branch HEAD متحركة ولا pin إلى monorepo SHA بدل commit الـexport.

أضف app إلى **Release Group الجامعة فقط**؛ membership كاملة يجب أن تكون فقط الموقع المستهدف.
إذا احتوت group مواقع أخرى، أنشئ group خاصة بالجامعة عبر Press أولًا وأعد إصدار plan.
احفظ release/hash/source لكل التطبيقات القائمة وflags؛ لا تحديث ضمني لـFrappe/Raven/LMS أو
Insights. عطّل auto deploy للتطبيق الجديد وثبت release. راجع candidate apps بالكامل مع baseline؛
delta الوحيدة bridge. `press.api.bench.create_deploy_candidate(name, apps_to_ignore)` اسم argument
مضلل في المصدر المحفوظ: تمرر إلى apps_to_update؛ لا تستعمله دون اختبار pin كامل لكل app.
الـfixture تجعل candidate gate أصلية بدل الادعاء بأن هذا الاستدعاء آمن بلا pins.

أنشئ Deploy Candidate Build مرتبطة candidate/group وبـbuild_server صريح وplatform=x86_64،
`deploy_after_build=false`, `patch_build=false`. اجعل build-only؛ راجع default run_build وhooks
قبل POST لأنها قد تبدأ العمل في after_insert. لا deploy_and_update أو deploy شامل كاختصار.
الـgeneric `press.api.client.run_doc_method` تشترط dashboard_whitelist؛ ليست منفذًا لكل
frappe.whitelist، ولا تستعمل لتجاوز سياسة هذه النسخة. native release/candidate gates في plan
تنجز من Press admin workflow مع تقرير؛ لا تسجّلها كـHTTP نفذته الأداة.

**بوابة القرص قبل أي image build** على ERP/registry host وعلى builder إن كان منفصلًا:
used≤75% **و** free≥max(100GiB, 2×measured-build-peak+20GiB). لا تساوي طبقات مشتركة بمساحة
مضمونة. غياب peak قياس/ميزانية محافظة blocker تشغيلي. اجمع df حديثة دون secrets:

```bash
df -B1 --output=size,avail,pcent,target /
docker system df
docker image ls --digests --no-trunc
```

أرفق bytes/server/peak وتاريخ جمعها في evidence (و`builder_disk` إن كان builder مستقلًا). inventory الأقراص والـbuilder/registry
مسؤولية التحصين؛ الأفضل builder مستقل. لا تنظيف تلقائي؛ لا prune للـvolumes ولا حذف registry
blobs أو backups أو صور rollback، ولا update شامل. registry GC لها إجراء مستقل مع digests
النشطة والسابقة ونسخة قابلة للاستعادة. لا build حتى يغلق هذا الشرط.
بعد build: Success وcandidate pins وimage digest في registry وWP7 provenance؛ لا يعني ذلك
أن الموقع ثبّت التطبيق أو أن migration حدثت.

## 5. rehearsal → backup-site → deploy → install → migrate

rehearsal على pattern الصورة المحفوظة `rag-rehearsal/bench-base` مرتبطة digest الجامعة السابقة؛
تقرير التحصين حذف tag `localhost/rag-rehearsal/bench-base:47291c251cf3` إذا لم يعد مستخدمًا.
لا تفترض وجودها: تحقق من rollback image المحفوظة ثم أعد tag/تحميلها عبر workflow معتمد، بعد
بوابة القرص؛ لا تنزيل أو docker commit لحاوية حية. صورة candidate الجديدة لها digest منفصلة.

أنشئ bench/site معزولين من Press staging بنفس Python3.14.8 وFrappe/Raven/LMS المثبتة، بأسماء
DB/Redis/volumes/networks مميزة، بلا نشر عام ولا mount إلى مواقع الإنتاج ولا أسرار حقيقية.
قبل أي إعادة بناء أو تغيير staging احفظ backup لها أيضًا. اختبر install ومرة migrate وpip check
والـDM/Vault/revoke والـqueues/caps ثم rebuild ثانية؛ قارن dependency graph قبل/بعد.
لا يثبت smoke import أو fake ORM نجاح lifecycle؛ فشل أي نسخة/worker/persistence يمنع deploy.
احفظ تقرير rehearsal وdigests والتوقيت ونتائج الاختبارات بلا prompts.

**backup-site ثانية مباشرة قبل deploy/install/migrate:** عبر `press.api.site.backup(name=motc,
with_files=true)`؛ تحقق Success والملفات وبصماتها/off-host وrestore معزولة، مع إيقاف قبول AI
وتفريغ claims/receipts. احفظ Vault keyring وtombstone journal الحالية مستقلين خارج rollback.
قفل نافذة الصيانة/الكتابة في workflow الموقع يمنع فجوة backup→migration؛ لا تفتح workers بينهما.

انشر candidate السابقة الاختبار عبر Press Deploy/agent workflow، وحدد **الموقع الجامعي فقط**؛
بناء bench جديدة وحده لا ينقل site. gate `deploy` تتطلب Site.bench الجديدة وgroup الصحيحة
وAgent Jobs ناجحة وimage digest الصحيحة. لا تعمل على الأربعة benches ولا update-all.
ثم استدعاء Press `press.api.site.install_app(name=motc, app=raven_chat_bridge)` ينفذ داخل agent
`bench --site motc.albasarcamp.org install-app raven_chat_bridge`. لا تشغله docker exec يدويًا.
تحقق Site App inventory والـAgent Job فعليًا قبل التقدم.

`press.api.site.migrate(name=motc, skip_failing_patches=false)` يشغّل migrate داخل agent؛ مرة
واحدة في workflow مُسجّل. إذا deploy/site-update أجرت migrate المطلوبة بالفعل، اربط خطوة
migrate بذلك الـAgent Job المكتمل (after assertion صحيحة) ولا ترسل طلبًا ثانيًا. إذا لا، نفذ
الخطوة المخصصة مرة واحدة. لا skip-failing-patches ولا install success بديلًا عن schema head.
الـREST تعيد قبول async؛ لا تتقدم قبل verification query ناجحة. IDs من المصدر الحي، لا fixture.

بعد مراجعة plan SHA256 من plan.py، التنفيذ المحلي للأداة من مجلد العمليات الخاص:

```bash
# backup-baseline متحققة قبل أي mutation؛ تبقى backup-site إلزامية قبل deploy.
python -m tools.press_rollout.apply --yes --plan "$ROLLOUT_PLAN" \
  --plan-sha256 "$ROLLOUT_PLAN_SHA256" --evidence "$ROLLOUT_EVIDENCE" \
  --url "$PRESS_URL" --token-file "$PRESS_TOKEN_FILE" --journal "$ROLLOUT_JOURNAL" \
  --through backup-site
```

احذف `--through` لإكمال plan نفسها بعد جمع الأدلة التالية؛ لا تغير digest تحت journal.
كل خطوة تقرأ after أولًا؛ إن كانت صحيحة تتخطى POST، وإلا تفحص before ثم تكتب sending في journal
0600 مع fsync، ثم ترسل مرة واحدة وتتحقق. pending تستأنف verification فقط؛ sending/unknown
لا يعاد إرسالها تلقائيًا، حتى لو كان السبب timeout. راجع Press jobs/مواردها، وأغلق الأثر
بـafter الصحيح أو plan جديدة بعد مصالحة يدوية؛ لا تمسح journal لتجربة الحظ. لا automatic retry
للـbuild أو install/migrate. flock يمنع عمليتين على journal نفسها؛ المشغّل يسلسل كل writers
للموقع، فليست lock موزعة ولا transaction مقارنة/كتابة في Press.

## 6. postflight وإتاحة pilot منفصلة

أثبت بعد deploy/rebuild: app مثبتة + schema/patch ledger سليمة؛ gunicorn2؛ queue واحدة لكل عامل؛
limits فعلية وpersistent؛ نجاح LMS/Raven/ping بHost الصحيح؛ لا تغيير لباقي groups/apps؛ شهادة
TLS وتجديدها قبل2026-11-26؛ لا منافذ Redis عامة بعد rebuild. لا SSHD FATAL القديمة أو مؤقتات
الموقع تُصلح بإعادة تشغيل شامل ضمن هذا الإصدار.

WP9 تثبت bot واحدة وDM خاصة وWebsite User والسجلات العامة القديمة مغلقة. WP10 تربط رسالة
طالب باستخراج مفوض وModal deployment/model digest وreceipt وRaven card وview ناجحة ثم revoke
يرفضها. فشل Modal لا يفتح fallback؛ outage RAG لا يوقف LMS. راقب hook p95<5ms/p99<15ms،
LMS p95≤+5% وp99≤+10% مقابل baseline بعد التحصين. هذه أهداف قبول لا نتائج نشر.

تظل AI-off بعد انتهاء apply وpostflight؛ فتح allowlist صغيرة (20–50 طالبًا) من WP9/10 بعد
جميع البوابات، لا toggle آليًا من نجاح HTTP. secrets purpose منفصلة RO mounts؛ لا tokens
نشر Modal في bench. لا prompts/chunks/PII في logs/errors/metrics/journal.

## 7. rollback إلى candidate السابقة مع بيانات حديثة

أولًا AI-off من القراء الحقيقية وإيقاف قبول/generation/library/delivery/view، وتصفية الأعمال
والـleases دون خسارة receipts. ثم **backup-site حديثة** ونسخة خارجية من Vault/tombstones.
بوابة `schema-compatible`: تقرير يقارن schema/patch head الجديدة والقديمة ويثبت أن النسخة
السابقة تقرأ schema الحالية وتبقي guards وقارئ tombstones. لا rollback إلى مسار callback أو
plaintext القديم؛ إذا previous candidate لا تحمل bridge (الحالة الأصلية)، اترك app وDocTypes
مثبتة والـAI مغلقة ولا تشغّل كود غير متوافق؛ عند عدم إثبات التوافق **ابقَ AI-off وأصلح للأمام**.

أعد نشر **صورة candidate السابقة المحفوظة** من registry عبر Press workflow موثق، مع pin
جميع apps وتوجيه motc وحده إليها. لا تستخدم `press.api.bench.redeploy` دون فحص؛ قد يعيد build.
الـfixture تترك rollback-candidate gate لهذه النسخة؛ يمكن ربط REST فقط بعد إثبات مسار إعادة
النشر وتحريك site دون migration تلقائية غير متوافقة. تحقق site binding وimage digest والـqueues
والـcaps وLMS، واحفظ إعداد group الدائم كي لا تفقد العمال عند إعادة بناء لاحقة.

لا alembic/SQL downgrade تلقائية، ولا drop لـVault أو tombstones، ولا uninstall-app، ولا restore
قديمة فوق بيانات الجامعة الحديثة. تغيير schema الإتلافي يحتاج خطة إصلاح للأمام منفصلة.
في DR الضرورية على host3: readers/writers مغلقة، restore مخازن WP6 مع المفاتيح، ثم إعادة تطبيق
**أحدث tombstone journal خارج rollback** وrevocations قبل أي reader/writer/index؛ native
LMS synchronization وحدها لا تثبت أن المحذوف لن يعود. لا توليد/إعادة فهرسة أثناء الاستعادة.

```bash
python -m tools.press_rollout.rollback --dry-run --plan "$ROLLBACK_PLAN"
# backup-site وschema-compatible مثبتتان قبل rollback-candidate؛ AI تبقى مغلقة.
python -m tools.press_rollout.rollback --yes --plan "$ROLLBACK_PLAN" \
  --plan-sha256 "$ROLLBACK_PLAN_SHA256" --evidence "$ROLLBACK_EVIDENCE" \
  --url "$PRESS_URL" --token-file "$PRESS_TOKEN_FILE" --journal "$ROLLBACK_JOURNAL"
```

## 8. تقاعد rag-chat القديمة بعد الجرد فقط

لا توقف stack بناء على حالة unhealthy وحدها. inventory agent يثبت no consumers المعتمدين
من routes/config/jobs وaccess metadata دون bodies، بما فيها motc_web_chat وبقية الخدمات؛
WP9 تعزل entry/dispatch ثم تراقب فترة متفقًا عليها. قبل تغييرها خذ backup بياناتها/مصدرها/
إعدادها وimage digests وsecrets إلى مخزن مشفر واختبر restore معزولة؛ لا تلصق الأسرار بالتقرير.
بعد ذلك فقط: عبر المالك أوقف الخدمات المسماة rag-chat-api/gateway/redis في مشروعها الدقيق،
عطّل restart policy وsystemd/cron القديمة، اسحب credentials القديمة بعد إثبات عدم مشاركتها،
وقارن LMS/Press وبقية stacks بالـbaseline. لا wildcard stop ولا volumes delete ولا registry
GC عامة. احتفظ بصورة rollback والبيانات حسب سياسة مالكها؛ retention30 يومًا للمشتقات الجديدة
لا يبيح حذف بيانات legacy بالجملة. لا تنفذ هذه الخطوة apply.py تلقائيًا.

## 9. التحقق المحلي وتسليم التشغيل

```bash
python -m pytest test/tools/production test/infrastructure/production/test_runbook_safety.py test/tools/press_rollout -q
```

التسليم المطلوب: export WP7 وprovenance، خطة pinned وjournal خاصة، تقارير التحصين والجرد،
قالب agent المصحح، persistence/rehearsal/backup/restore/schema-compatibility، ثم postflight
WP9/10. لا ادعاء تشغيل حي أو قبول fixture كدليل إنتاج. لا commit من implementer WP8.
