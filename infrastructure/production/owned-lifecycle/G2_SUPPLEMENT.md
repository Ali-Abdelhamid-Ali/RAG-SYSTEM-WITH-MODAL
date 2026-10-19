# ملحق G2 — أدوات تشغيل مشاريعنا وحراسة المنفذين

هذه نسخة محلية للمراجعة، لم تُنفذ على الجامعة. root وحده ينفذ السيرفر والمتصفح. لا تعديل لخدمات Docker أو ufw أو التطبيقات15، ولا SQL أو GPU أو migration أو activation داخل الأدوات. بوابات G1/G2/Phase C وموافقات الجامعة تبقى قائمة.

## النطاق الأمني

`owned_port_guard.py` يملك جدول `inet rag_port_guard` فقط، مع prerouting priority -310. يحمي TCP8443/16379 للوجهة100.84.70.7؛ المصدر100.114.37.110 عبرtailscale0 يواصل قواعد النظام، والبقية DROP. host-local administration استثناء موثوق مقصود؛ لا OUTPUT rule. Direct routing وIPv6 والنشر على أي عنوان إضافي مرفوضة في preflight.

التحقق typed JSON للـtable والـchain والقواعد والـverdicts، مع رفض flags غير الفارغة ومنها dormant. [توثيق nftables المنشور بمصدر Debian](https://sources.debian.org/src/nftables/1.1.3-1/doc/nft.txt/) يبين أن dormant يعطل تسجيل base chains؛ رصد root لهذا المصدر هو أساس شرط الرفض. لا يكفي وجود نص القواعد لإثبات نشاطها. صورة JSON الفعلية واختبار packet مطلوبان في VM قبل readiness.

تحديث جدولنا يتم transaction واحدة بعد --check، مع postcheck. فشل transaction يبقي السابق؛ لا flush ruleset ولا تعديل DOCKER-USER/INPUT الحاليين. guard unit لا يزيل القواعد عند stop. ownstack وحدها Requires guard وAfter Docker/Tailscale؛ لا dependency جديدة في Docker. restart:no مطلوب في resolved Compose وفي الحاويات الفعلية، بما فيها one-shots الموجودة. وحدة ownstack بلا restart loop أو ادعاء HA.

root رصد nftables.service disabled/inactive، لكن `/etc/nftables.conf` يتضمن flush ruleset. تفعيله أو تشغيل هذا الملف لاحقًا ينقض الحماية؛ لا تعدل أدواتنا هذا الملف أو الوحدة. ufw القائم يبقى كما هو. يجب الحفاظ على قيد منع global flush كشرط تشغيل معلوم للمشغل.

## artifact منفصل ومدخلات صريحة

الأدوات ليست ضمن حزمة الخدمات السابقة ذات13file. بعد commit المراجع R، يبني root artifact مستقلًا:

```sh
: "${APPROVED_OPS_COMMIT:?exact reviewed 40-hex commit}"
: "${APPROVED_REPO_PATH:?local worktree path}"
: "${NEW_ARTIFACT_PARENT:?existing output parent with sufficient free space}"
python3 tools/production/build_owned_ops.py \
  --repo "$APPROVED_REPO_PATH" --revision "$APPROVED_OPS_COMMIT" \
  --out "$NEW_ARTIFACT_PARENT"
```

يقرأ builder ملفات committed R ويقارنها بالمحلي، وينتج tar وops-manifest.json وSHA256SUMS. ملفات tar ذات UID/GID0 وmode0644 ودون هوية Mac؛ الوحدتان تشيران إلى `/opt/rag-owned-lifecycle/R/` المحدد. قبل extraction، يتحقق root من digest tar وبصمة SHA256SUMS وكل محتوياته في directory جديد، ويراجع أسماء الأعضاء وغياب symlinks؛ لا overwrite لمسار قائم. صلاحيات directory تكون root-owned0750. بعدها ينسخ الوحدتين فقط إلى systemd ويجري daemon-reload وsystemd-analyze verify؛ لا shared drop-in أو restart.

خطة JSON الخاصة تحتاج مدخلات root التالية:

- ملفات Compose بالترتيب الكامل: base، كل overrides القائمة ومنها trace receipts، ثم restart-no.override.yml أخيرًا. لا تختلق أو تحذف override. receipt يحتفظ بالمسارات والبصمات والـcontainer/image IDs فقط.
- exact image IDs لكل12service في stack وreplay، من artifact المراجع. local tag مقبول مع expected image ID مطابق؛ لا retag أو pull، ولا افتراض RepoDigest لصورة docker-load.
- exact IDs للحاويات المهيأة الموجودة وbind allowlist لكل حاوية: source وtarget وUID/GID وmode وread_only. تشمل trace directory UID10001 وTLS/ACL/health-password UIDRedis بالمسارات المعتمدة فقط. config/Compose/env inputs القائمة تحت /opt/rag-assistant تسمح root أو dedicated ragsvc فقط، بلا group/world write ومع SHA256 لكل input مربوط بخطة root. لا رخصة لمستخدم UID يحدده caller؛ pwd.getpwnam يحدد الحساب الموجود. السماح بملكية leaf لا يرخي بقية الشروط.
- provisioning_receipt خاص، وبصمته، يثبت root فيه preprovisioned وmigration_head_verified وactivation_verified من إيصالات فعلية. لا يكتب generator إثباتاتtrue ولا ينفذ probe DB.
- قائمة env_files المرتبة: `.env.production` أولًا، ثم `release.env` الخاص بالـrelease، ثم أي ملفات إضافية معتمدة، وreceipt directory0700، ومسارات helpers/plan/approval/receipts root-owned بلا symlink ancestors داخل /opt/rag-owned-lifecycle فقط. لا قراءة site_config/common_site_config أو أسرار مشروع آخر.

`render_owned_stack_plan.py` يقبل `--stack-env-file` متكررًا ويحافظ على الترتيب، ويرفض غياب release.env أو عكس الملفين؛ كل استدعاء Compose يحصل على --env-file لكل ملف بنفس الترتيب. لا يقرأ generator قيمها أو يدمجها أو يطبعها. ويطلب بقية المدخلات صراحة ويكتب plan0600 حتى لو umask022. يمكنه التحقق من الشكل، لكنه لا يعرف override حذف عمدًا من المدخلات؛ root يطابق القائمة مع الجرد. إتاحة تشغيل خدماتنا بعد boot تتطلب قبول plan وcontainer IDs الجديدين عند أي إعادة provisioning.

## replay مستقل

المشروع `rag-bridge-replay` وحجمه `rag-bridge-replay-data` وشبكته `rag-bridge-replay-network` بـ172.30.252/24. tailnet16379 فقط؛ Redis داخل الخدمة TLS6379 وplaintext port0. لا مشاركة حجم أو شبكة الجامعة أو API Redis. fresh inventory للمنفذ/subnet والصورة وUID/GID الفعليين شرط قبل الموافقة.

```sh
: "${APPROVED_REPLAY_IMAGE:?exact existing local tag or digest}"
: "${APPROVED_REPLAY_IMAGE_ID:?exact sha256 image ID}"
: "${APPROVED_REPLAY_UID:?verified nonroot image UID}"
: "${APPROVED_REPLAY_GID:?verified nonroot image GID}"
: "${NEW_RENDER_DIRECTORY:?new output directory}"
python3 tools/production/render_owned_replay.py \
  --image "$APPROVED_REPLAY_IMAGE" --expected-image-id "$APPROVED_REPLAY_IMAGE_ID" \
  --uid "$APPROVED_REPLAY_UID" --gid "$APPROVED_REPLAY_GID" \
  --out "$NEW_RENDER_DIRECTORY"
```

الناتج compose.json وredis.conf وhealth.sh غير سرية. الصورة readonly، cap_drop ALL، no-new-privileges، CPU0.5،256MiB، pids64، log rotation، restart:no. root يركبها في `/opt/rag-bridge-replay/` بعد فحص SHA والصورة ومطابقة المستخدم. إنشاء volume وتهيئته وإنشاء container للمرة الأولى خطوات G2 مستقلة يراجعها root؛ wrapper لا تنشئ موارد ولا تصلح ownership عبر chown واسع.

توليد المفاتيح على السيرفر فقط، بعد إثبات root parent آمن وغياب secret directory:

```sh
: "${APPROVED_OPS_ROOT:?exact versioned installed ops directory}"
: "${APPROVED_BENCH_REPLAY_CA_PATH:?approved absolute public CA path in bench}"
python3 "$APPROVED_OPS_ROOT/provision_owned_replay_tls.py" \
  --uid "$APPROVED_REPLAY_UID" --gid "$APPROVED_REPLAY_GID" \
  --bench-ca-path "$APPROVED_BENCH_REPLAY_CA_PATH"
```

CA مستقلة ومفتاح leaf مستقل مع SAN IP100.84.70.7، دون إعادة استخدام API private key. CA private key لا يدخل container أوbench. public CA فقط ينقل إلى bench بإجراء منفصل معتمد. leaf90 يومًا وCA365 يومًا؛ يبدأ التجديد قبل30 يومًا، وhost health يرفض ما دون14 يومًا. خطة التجديد: تحضير ملفات جديدة دون overwrite، تحققSAN/CA/ACL، اعتماد نافذة توقف replay وحده وتحديث mounts ثم TLS/durability tests. تغيير CA يحتاج نشر public CA قبلcutover؛ التجديد لم يُنفذ ولا ادعاء rotation تلقائية.

ACL: default off، المستخدمrag_replay، prefix `raven:service-auth:nonce:v1:*`، وأوامر +ping +set +config|get +info فقط. AOF yes وappendfsync always وnoeviction. Password وrediss URL ملفات خاصة، لا argv أوecho أوcat. health shell يستعمل `IFS= read -r REDISCLI_AUTH < privatefile` ويصدرها للعميل فقط؛ TLS/CA دون insecure. host Python probe يتحقق hostname/IP وexpiry وdurability عبرTLS، ويستعمل credential file مستقلًا لا URL مطبوعًا. لا global REQUESTS_CA_BUNDLE؛ ربط الموقع والـCA scoped يراجعان في نطاق bridge المنفصل.

## تسلسل G2 بعد الموافقة

1. baseline H وجرد المنافذ/subnets/bindings والصور والـrestart policies والمديرين الذين قد ينفذون global flush. Docker/Tailscale active وIP100.84.70.7 مطلوبان. tool يتحقق daemon live-restore/iptables وغياب direct-routing دون تعديله؛ لا يبدأ خدمات مشتركة.
2. artifact ops مثبت ببصماته، وunit graph متحقق. `owned_port_guard.py apply` ثم `check`؛ عند الفشل يتوقف الجزء، ولا fallback أو محاولة توسع allowlist. اختبارات الشبكة الفعلية المأذونة خارج هذه الأدوات.
3. `systemctl enable --now rag-port-guard.service` بعد اعتماد أثر boot. table يبقى عند stop. لا reboot الجامعة للاختبار.
4. تجهيز replay الأسرار والملفات والحجم/container بالخطوات المحددة المراجعة، مع guard active. ترتيب المهام لا يمنح إذن site schema/worker/CA أوbench restart؛ أثر هذه التغييرات يعرض منفصلًا للمالك.
5. تجهيز stack containers وone-shots/migration/activation ضمن إجراء G2 منفصل، ثم provisioning receipt الحقيقي وplan الخاص. كل one-shot موجود يجب أن يكون stopped/exit0؛ لا يبدأ wrapper أيone-shot. لا SQL الجامعة.
6. `owned_stack.py preflight --plan /opt/rag-owned-lifecycle/owned-stack-plan.json`. يتحقق من guard وconfig وexact image IDs وexact container IDs وmount policy؛ inspect يستخدم --format whitelist بلاConfig.Env أوhealth logs. raw stdout/stderr محجوبان وtimeouts محددة.
7. `owned_stack.py up --plan ...` لا ينفذ Composeup أوcreate. يبدأ exact approved IDs بـdocker start بعد إعادة فحص هوياتها: replay، ثمstores/auth/qdrant، ثمgateway، ثمreadonly/networknone/pullnever library gate المطابق لـRUNBOOK242، ثمAPIhealth، ثمdispatcher/libraryworker. كلstage يسبقه actualguardcheck وينتظرhealthy بdeadline90s. هوية تغيرت أوحاوية غابت تعنيrefusal، لاcreate بديل.
8. `owned_stack.py verify --plan ...` ثمH وdurability وsigned round-trip وفق الموافقات. unit ExecStartPre يعيدpreflight؛ enable ownstack لاحقًا بقرارroot بعد full VM proof، لا ضمن بدءguard.

عند startup failure، wrapper يحاول وقف كل approved IDs فقط، writers/API أولًا ثمgateway/stores ثمreplay، ويجمع failures بدل ترك بقية المشاريع عند أول فشل. يفحص هوية كلID قبلstop وحالته بعده. فشلcleanup يرفض ولا يدعيStopped. TimeoutStart3600 وStop900 يغطّيان حدود الأوامر والمراحل؛ لاrestartloop.

## الرجوع والحدود

وقف طلبات bridge المأذون أولًا، ثم `owned_stack.py stop --plan ...`. لاdown/delete/prune/sharedrestart؛ guard وAOF والحجم والأسرار تبقى. لا إزالة schema الجامعة أوrestore أوuninstall تلقائي. إلغاء autoboot لownstack ضمنrollbackالمعتمد؛ حذفguard لاحق فقط بعد إثبات غياب حاوياتنا/listeners وموافقةroot.

الاختبارات المحلية CPU وshellcheck لا تثبت nft JSON الحقيقي أوpacket paths أوhost boot. OrbStack nested machine تعطي userspace/network evidence جزئيًا؛ full VM مطلوبة قبل readiness. لا deployment complete أوG4/G5 أوHA من هذه الأدوات.


المراجعة النهائية: final postchecks وحفظ receipt داخل نطاق up failure cleanup أيضًا. ExecStopPost وحده ينفذ stop المحدود بعد فشل أو timeout بدء الوحدة، بدل ExecStop لتجنب ازدواج الأمر. root تحقق من [مصدر systemd upstream](https://raw.githubusercontent.com/systemd/systemd/main/man/systemd.service.xml): الأسطر403–406 تعالج فشل/timeout ExecStartPre/ExecStart/ExecStartPost بالانتقال إلىExecStopPost؛ والأسطر514–533 توضح failed startup وunexpected exit وإمكان غيابExecStop. هذا دليل semantics فقط؛ SIGTERM/SIGKILL/start-timeout ومسار cleanup الفعلي تحتاج VM، ولا تؤكد معالجة host crash أوglobalflush.


تحديث ordered env inputs مستقل بعد commit P4 الأول: schema يستخدم env_files list بدل env_file المفرد، وreplay قائمتها فارغة. قرار ownership اللاحق موثق أدناه؛ لا chown لمسارات المشروع القائمة.


## توافق ملكية المشروع القائم — قرار root

root رصد /opt root:root0755؛ و/opt/rag-assistant وreleases وops بملكية ragsvc0750، وrelease4d بملكيةragsvc0550. حساب ragsvc UID999/GID987 وعضوdocker988 قائم سابقًا؛ لا grant جديد. config directory0750 و.env.production0600، وcompose/release.env0440، كلها ragsvc. لا chown لهذه الشجرة.

المسار المستقل `/opt/rag-owned-lifecycle` يملكه root، وartifactR يثبت في `/opt/rag-owned-lifecycle/<R>` بعد مراجعة SHA والتار وأسماء أعضائه. فك archive داخل directoryR جديد بـstrip-components1 بعد تحقق member prefix؛ لا استخراج فوق شجرة موجودة. الوحدتان المولدتان تشيران لهذا المسار المحدد. plan وapproval وreceipts تحت newroot فقط وبصلاحيات خاصة. لا helpers أوplan داخل ops المملوك لـragsvc.

project inputs محصورة في /opt/rag-assistant و/opt/rag-bridge-replay؛ السماح بـragsvc للـancestor/input داخل الأول فقط، بعد resolve للحساب الموجود والتحقق UID/GID غيرصفر وhomeمطابق. replay يبقى root-owned. لا symlink أوgroup/world writable. خطة root تحمل input_sha256 map لكل Compose/env file؛ verify يعيد hash قبل كل استدعاءCompose ولا يطبع قيمenv. bind data تسمح root/ragsvc ancestors داخل stack فقط، وleaf policy الدقيقة UID/GID/mode/read_only تبقى صريحة للـtrace وTLS. أي drift يرفض التشغيل بدل تعديل الملفات.

الـplan generator يحتاج --approved-input-sha256 يشير إلى JSON غير سري يحوي project→path→SHA256، من جرد root. لا يستنتج hashes من ملفاتالجامعة أوأسرارها، ولا ينشئ موافقة provisioning. اختبارات provisioning الإضافية تستخدم مفاتيح وشهادات synthetic داخل temp فقط، مع OpenSSL فعلي وmockللـroot/chownpreconditions؛ لا serverkeys أوDocker.


تصحيح final input layout: restart-no.override.yml داخل `/opt/rag-owned-lifecycle/<R>` مقبول كـinput صريح مع root-only ancestors وSHA binding نفسه؛ هذا لا يتيح ragsvc في newroot. أول env `.env.production` يجب أن يبقى private بـmode&077=0؛ release.env غير السري0440 مقبول. root تحقق أن home حسابragsvc هو/opt/rag-assistant وshell/bin/bash، دون تعديل الحساب. SHAcheckقبلComposeيكشفdrift،لكنهليسنسخةimmutableولاlock؛إجراءrootيمنعconcurrentinputmutationفيالنافذة،ويعيدالجردعندأيdrift.
