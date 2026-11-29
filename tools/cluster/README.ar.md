# تسليم CLUSTER — ملفات جاهزة، لم يُنشأ كلاستر

هذه الأدوات تخص `local-k3s` و`server-shadow` فقط. لا تستخدم kubeconfig الحالي،
ولا تغيّر Compose `rag-loadtest`. المتطلبات: Python مع PyYAML وcryptography،
وkubectl وhelm وk3d وDocker المتاحة؛ التنزيل والتشغيل الفعلي للمنسّق.

LANE DECISION: CSI NFS وخادم NFSv4 داخل `rag-storage` — يوفر RWX من قرص محلي دون الاعتماد على الجامعة.
LANE DECISION: PSA restricted للتطبيق وmonitoring، واستثناء `rag-storage` و`monitoring-nodes` privileged — NFS وnode-exporter يحتاجان صلاحيات المضيف.
LANE DECISION: الأسرار اصطناعية ومستقلة، signed auth في وضع isolated وTLS حتى إلى fake-modal — كود gateway يرفض HTTP upstream.
LANE DECISION: نسخ fakes محلية مولدة من مسار العقد — Kustomize يمنع قراءة `../../../../tools/load/fakes/*.py` خارج جذر المكوّن في أمر render الافتراضي.
LANE DECISION: ملفات LOAD غائبة في هذا الفرع؛ placeholders تتوقف صراحة — لا نكتب في ملكية LOAD ولا نخترع البروتوكول.

## ترتيب المنسّق على الماك

1. ادمج lane LOAD أولًا، ثم شغّل `"$PY" tools/cluster/sync_fakes.py`؛ ينسخ المصدر كما هو ولا يعدله.
2. راجع `infrastructure/k8s/observability/versions.lock.md` وكل `TO-VERIFY`؛ نزّل charts/صور النظام فقط بإجراءات المنسّق، وتحقق من Helm rendering وAlloy syntax وNFS/arm64 في OrbStack. عرّف `CLUSTER_VERSIONS_VERIFIED=yes` بعد التحقق فقط.
3. صدّر `PY` لمسار Python المحدد في التكليف. اجعل `$CLUSTER_STATE_DIR` دليلًا خاصًا خارج git (الافتراضي `~/.local/state/rag-cluster`، وضع 0700). لا تعرض ملفات الأسرار أو kubeconfig.
4. `make -C tools/cluster PY="$PY" cluster-up` — server وagent اثنان، k3s مثبّت، لا Traefik/ServiceLB، API loopback، استيراد صور التطبيق. يفحص الذاكرة والمعالجات والقرص والإصدار وReady.
5. `make -C tools/cluster PY="$PY" platform` — CRDs ثم Helm controller/operators ثم Prometheus Ready، دون تطبيق موارد التطبيق.
6. `make -C tools/cluster PY="$PY" data` — سياسات الشبكة، Secrets الاصطناعية، NFS ثم StatefulSets والـfakes؛ ينتظر rollout وPVC Bound.
7. `make -C tools/cluster PY="$PY" migrate`؛ ثم `make -C tools/cluster PY="$PY" qdrant-init` — Job ناجح لكل بوابة، والإعادة لا تعيد Job مطابقًا ناجحًا.
8. عرّف `TOKENIZER_FILE` لنسخة bge-m3 الموجودة والمراجعة، SHA256 `21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08`؛ ثم `make -C tools/cluster PY="$PY" app`، ينسخها كملف عادي إلى PVC قبل workers.
9. عرّف `K6_CLUSTER_COMMAND` لمسار wrapper تنفيذي من LOAD يشغّل smoke وcontract-all على الكلاستر وبطلاب وهميين. ثم `make -C tools/cluster PY="$PY" smoke`؛ غياب wrapper يفشل البوابة ولا يُحسب نجاحًا. للسيناريوهات التالية شغّل wrappers الخاصة بـraven-load وbreakpoint وراقب HPA/KEDA. لا يوجد إثبات حمل حي في اختبارات pytest.
10. `make -C tools/cluster PY="$PY" chaos` — حذف dispatcher، drain agent مع احترام PDB وإلغاء cordon دائمًا، ثم قتل Redis. تخزين البيانات مربوط بالـserver حتى لا تنقل بيانات local-path إلى agent.
11. `make -C tools/cluster PY="$PY" backup` — نسختان محليتان كحد أقصى؛ افحص النسخ وجرّب restore في قاعدة/مجموعة مؤقتة مستقلة. نسخة MariaDB تشمل جداول التطبيق وبياناتها فقط، ولا تشمل users/grants/triggers/routines؛ ليست backup للجامعة. صدّر النسخ خارج الكلاستر قبل cluster-down.
12. للتحديث: اكتب receipt خاصًا `restore-verified.json` داخل state: `{"namespace":"rag-assistant","restore_passed":true,"old_image_schema_compatible":true,"backup_id":"<verified-copy>"}` بعد restore فعلي. عرّف `UPGRADE_APP_IMAGE` و`UPGRADE_GATEWAY_IMAGE`، ثم `make -C tools/cluster PY="$PY" upgrade`. يشغّل backup وmigration قبل تبديل الصور، ويسجل الصور القديمة. `make -C tools/cluster PY="$PY" rollback` يعيد صور containers وinitContainers؛ لا يجري downgrade تلقائيًا لقاعدة البيانات.
13. `make -C tools/cluster PY="$PY" cluster-down` يحذف `rag-local` وحده. بيانات الكلاستر التجريبي تزول؛ حزمة الأسرار الخاصة والـreceipts تبقى خارج git.

## المراقبة والسعة

المكوّن `observability-stack` يركب في local/staging/prod وجميع prod-* بالوراثة.
يتطلب Helm controller الخاص بـk3s؛ على Kubernetes آخر على المنسّق تحويل نفس
`chart/repo/version/valuesContent` إلى Helm releases عبر GitOps قبل التطبيق،
وليس تطبيق HelmChart CR بلا controller. لم نغيّر مسارات AWS المملوكة للـlane الآخر.
المكوّن القديم `observability` يبقى مصدر ServiceMonitors والتنبيهات الموجودة؛ لا نكررها.
تضاف ثماني لوحات JSON، وقواعد burn-rate بنافذتين، ومصدّر انتهاء شهادات عامة فقط.
الـSLO المبني على stage generation هو SLO للمرحلة، وليس إثبات زمن الرحلة الكاملة؛
على OBS والمنسّق تثبيت stage الرحلة النهائية ومراجعة المقاييس الجديدة قبل اعتماد SLO إنتاجي.
الـgateway وexporters يحتفظون بمنافذهم الحقيقية؛ التطبيق والـfakes على 9108 مع bearer token.

OTLP إلى `otel-collector.monitoring.svc:4317`، نسخة collector واحدة لضمان اجتماع spans؛
tail sampling يحتفظ بكل الأخطاء والبطيء (>10s)، و10% من traces المعلّمة `load.synthetic="true"`.
غياب هذا attribute لا يصنّف الطلاب تلقائيًا؛ تؤكده lane OBS. سجلات stdout JSON تذهب
إلى Loki عبر API log streaming دون hostPath؛ labels محصورة في namespace/app/service/event/stage/outcome،
وtrace/request/job IDs structured metadata. لا تضف نصوص الطلاب. الاحتفاظ المحلي 24 ساعة.
Alloy DaemonSet يستخدم clustering لتجنب تكرار السجلات بين nodes؛ راجع إعداداته بالإصدار المثبت.

k6 remote write: عبر مسار المنسّق الخاص إلى `/api/v1/write` في Prometheus (9090)،
مع `K6_PROMETHEUS_RW_SERVER_URL` و`K6_PROMETHEUS_RW_TREND_STATS=p(95),p(99),avg,max`،
والمخرج `experimental-prometheus-rw`. لا تعرض Prometheus أو Grafana على عنوان عام.
استخدم port-forward مربوطًا بـ127.0.0.1؛ لا يوجد ingress controller محلي.

12 GiB/10 CPU تكفي لتجربة صغيرة فقط: حدود التطبيق مخفضة، replicas 1، maxima 2،
وأقراص البيانات صغيرة وretention 24h. local-path لا يفرض حصة قرص فعلية؛ 14 GB حرة
هامش ضيق للصور والنسخ، ورفع الحمل متوقف على مراقبة القرص والـOOM وقياس الطلبات الفعلية.
الـHelmChart CR لا يوسّع workloads وقت render؛ نجاح static gates لا يثبت صحة chart أو readiness حي.
التثبيت الإنتاجي يحتاج فحص secrets/retention/storage/digests مستقلًا؛ prod-policy يرفض الصور غير digest.

## تحقق محلي بلا كلاستر

`kubectl kustomize --enable-helm infrastructure/k8s/overlays/local-k3s`
و`server-shadow`، ثم `"$PY" -m pytest test/infrastructure/k8s test/tools/cluster -q -p no:cacheprovider`.
`infrastructure/k8s/tools/validate.sh` هو المسار الموجود فعلًا، ويكتشف جميع overlays تلقائيًا؛
يشمل الملفين الجديدين واختبارات tools/cluster. فحوص Docker/schema قد تحتاج تنزيلًا، لذلك ينفذها المنسّق.
لم ننشئ `tools/validate.sh` خارج نطاق الكتابة المسموح.
