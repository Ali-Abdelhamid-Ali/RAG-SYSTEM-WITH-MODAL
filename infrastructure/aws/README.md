# نقل RAG إلى AWS — إعداد offline قابل للمراجعة

هذا المسار ينفّذ الجزء B من خطة 2026-11-29 على فرع `orchestration-on-aws`.
لم يُستخدم حساب AWS، ولم يحدث plan أو apply أو نشر أو رفع صور أو تجهيز GPU فعلي.
القيم `TO-VERIFY`، بما فيها digests غير الصالحة عمدًا، بوابات إقلاع معلّقة وليست قيم إنتاج.
لا يُنشأ SecretVersion؛ الحاويات الإحدى عشرة بلا قيم. لا يُطبع سر ولا يُمرّر في tfvars.

```text
infrastructure/aws/
  terraform/
    stack/              versions/providers/main/variables/outputs/backend.hcl.example
      envs/             staging.tfvars.example، prod.tfvars.example
    modules/            network، eks، karpenter، data، storage، identity، connectivity، observability
  platform/
    bootstrap.yaml      app-of-apps، مزامنة يدوية
    applications/       charts وإعدادات المنصة والتطبيق وCRDs، sync waves
    configuration/      NodeClasses/NodePools، storage، SecretStore، Alloy وOTLP
    crds/               GAIE مثبت + متطلب مراجعة CRDs الخاصة بالـrouter
    versions.lock.md    سجل النسخ والمدخلات المعلّقة
  tools/                validate.sh، tflint.hcl
infrastructure/k8s/components/aws/     patches، NLB، الهوية، Job الأوزان وسياسات الشبكة
infrastructure/k8s/overlays/aws-prod/  التركيب وdigests ECR
scr/gpu_modal/prepare_weights.py      CLI filesystem بلا Modal SDK
```

## المعمارية والحدود

المنطقة الافتراضية `eu-central-1` قابلة للتغيير. اختيار ثلاث AZs مرتّب؛ يحسب
`aws_ec2_instance_type_offerings` تقاطع عروض g6e.2xlarge وg6e.4xlarge فيها،
ويمنع التخطيط إذا لم توجد AZ مناسبة. هذا يثبت العرض فقط؛ لا يضمن السعة أو الحصة.
تُعلّم subnets المناسبة بـ`rag.bdc/gpu-available=true`؛ NodeClass GPU يختارها فقط.
عند تغيير المنطقة يجب تغيير manifests وARNs وصور ECR وSecretStore معها.

VPC ثابت `10.40.0.0/16` بثلاث شبكات تطبيق `/19` تبدأ بـ0 و32 و64،
وثلاث بيانات معزولة `10.40.96.0/24` و97 و98، وثلاث control-plane `/28`
`10.40.100.0/28` و`.16/28` و`.32/28`، وثلاث NAT-only عامة تبدأ104 و105 و106 `/24`.
NAT لكل AZ؛ لا route NAT لشبكات البيانات/control-plane. الموارد ذات عناوين عامة
هي NAT/EIP فقط، والـVPN الاختياري بطبيعته؛ لا تطبيق أو LB أو قاعدة بيانات عامة.
endpoints خاصة لـECR api/dkr، STS، Secrets Manager، KMS، Logs، EC2، ELB،
SSM/SSM Messages، EKS Auth، monitoring، autoscaling، SQS وAMP، وS3 gateway.
Flow logs وcontrol-plane logs بمفاتيح KMS وسياسات خدمة مخصصة.

EKS **1.33** بواجهة خاصة فقط، تشفير secrets، API access entries وكل control-plane logs.
system group ثلاث `m7i.large`، Bottlerocket وtaint `CriticalAddonsOnly` وIMDSv2 hop1.
CNI وPod Identity Agent قبل compute؛ CoreDNS يقبل system taint. يلزم التحقق من
توافق tolerations لكل add-on مع النسخة المختارة قبل الإقلاع.
EBS/EFS/VPC-CNI تستخدم Pod Identity، وMountpoint S3 اختياري وبصلاحية models للقراءة فقط.
لا صلاحية CNI على دور العقدة ولا مفاتيح AWS ثابتة في pods.

RDS **MariaDB 10.11** Multi-AZ، gp3 مشفّر، TLS إجباري، PI ونسخ14 يوم وحماية حذف.
كلمة مرور المدير يديرها RDS؛ يجب إنشاء مستخدم تطبيق محدود مستقل بأداة migrations المعتمدة.
Valkey **8.0** Multi-AZ، TLS/AUTH و`noeviction` ونسخ14 يوم.
تنشئ CloudFormation مجموعة Valkey بمرجع Secrets Manager ديناميكي `auth_token`؛
Terraform لا يقرأ القيمة. تدوير السر يتطلب إجراء تحديث AUTH معتمدًا؛ تغيير القيمة وحده
لا يضمن أن CloudFormation يعيد حل المرجع أو أن Valkey يقبل الرمز الجديد.
يجب التحقق من توافر minor versions وأحجام البيانات في المنطقة قبل أي plan.
**auth-replay يبقى Redis على EBS مع AOF everysec** لأن فحص CONFIG لا يعمل على الخدمة المدارة.
Qdrant يبقى StatefulSet على gp3؛ وجهة snapshots هي bucket backups عبر دور النسخ الاحتياطية.

S3 models/backups/artifacts: KMS، versioning، منع وصول عام ورفض HTTP.
ECR: app/gateway/query-models/vendor، tags immutable وفحص رفع وKMS.
كل صور التطبيق والمورّدين تُنسخ إلى هذه المستودعات وتُراجع وتوقّع بـcosign قبل ضبط digests.
مستودع vendor يمكنه حمل عدة صور بـdigests مختلفة؛ لا تعيد استعمال digest صورة لأخرى.
EFS مشفّر مع access point ثابت uid/gid10001؛ `rag-rwx` ينشئ نقاط وصول مستقلة
لكل PVC بنفس الهوية، وTLS mount. لا تشارك جميع PVCs في نفس مسار البيانات.
StorageClasses تستبقي البيانات؛ gp3 افتراضي مع WaitForFirstConsumer.

## medmo وتجهيز الأوزان

لا تغيير لكود التشغيل. مكوّن llm-d يحتفظ بروابط gateway إلى `https://medmo-epp:8443`،
مع تعطيل `RAVEN_GPU_SCALE_ENABLED` وحذف GPU_SCALE_URL وHTTPS_PROXY.
medmo يطلب GPU واحدًا وCPU6 و48Gi؛ selectors تتبع Karpenter L40S، والأوزان emptyDir.
init أول يسحب إصدار S3 ثابتًا بـs5cmd، وثانٍ يشغّل CLI للتحقق من receipts/sha256 والعقد.
السيرفر يحتفظ بفحص `.prepare2.json` الأصلي، ولا ينزّل أو يعيد quantization عند الإقلاع.
GPU on-demand حده4؛ spot حده0 عمدًا لأن السؤال المنقطع لا يعاد تلقائيًا.
WhenEmpty بعد10 دقائق، budgets وexpireAfter720h وPDB وspread وmaxSurge0.
GPU NodeClass: Bottlerocket NVIDIA **AMI ID مراجع**، RAID0، IMDSv2 hop1 وgp3 مشفّر.
يمكن إضافة snapshotID مراجع إلى `/dev/xvdb` لتخزين صورة مسبقًا؛ لا snapshot مفترض.
المطلوب إثبات disk layout وNVIDIA plugin وemptyDir على NVMe فعليًا قبل قبول النشر.

```sh
python -m scr.gpu_modal.prepare_weights --root /weights
python -m scr.gpu_modal.prepare_weights --root /weights --verify-only
```

CLI يستعمل build_artifacts/prepare_artifact_at/downloader_for/_requantize_medmo كما هي،
ويحافظ على توزيع `/weights/medmo` و`/weights/rag` وسجلات HF وreceipts المجاورة للمجلدات.
يكتب نسخة model_contract.json المطابقة لنسخة الصورة، ويتحقق من كل SHA256 بعد التجهيز.
`--verify-only` لا يصلح أو ينزّل شيئًا؛ أي اختلاف يفشل. لا يستورد Modal، حتى في --help.
الصورة GPU المستخدمة للتجهيز يجب أن تضم حزم quantization المثبتة في prepare2؛
صورة الخدمة الحالية وحدها لا تثبت توافر llmcompressor. تُبنى صورة مراجعة متوافقة بالعقد،
وصورة weights-transfer تضم Python CLI نفسه وAWS CLI، وصورة s5cmd مدققة.

Job `prepare-weights` **معلّق**؛ تشغيله مدفوع ولا يتم ضمن هذا التغيير.
init يجهّز، ثم uploader يتحقق محليًا ويعمل s3 sync، ثم يعيد تنزيل الإصدار إلى `/verify`
ويتحقق من manifest/sha256 مجددًا. يلزم فراغ420Gi؛ يُحجز على g6e.4xlarge.
استخدم prefix جديدًا غير قابل لإعادة الاستخدام لكل إصدار، ولا توجّه medmo إليه إلا بعد نجاح Job.
صلاحية writer لا تتضمن حذف objects؛ لا `sync --delete`. يظل الإصدار السابق مسار الرجوع.
البديل لتطابق البايتات: ينقل المنسّق الأوزان المحضرة نفسها من مخزنها الحالي ثم يتحقق بالـCLI.
اختبار answer_replay والتكافؤ والجودة وS1–S13 وهدف cold-start أقل4 دقائق مؤجلة لحساب/GPU وإذن.
فصل P/D وLWS وprefix-aware routing مؤجل؛ موديل8B على L40S واحد ولا قياس يبررها.

## الاتصال بالجامعة وTLS

Frappe هو `https://motc.albasarcamp.org` على `100.114.37.110:443`.
hostAliases وسياسات egress تفرض نفس الوجهة. لا تستخدم عنوانًا عامًا بديلًا.
Tailscale router افتراضي في subnet خاصة، ASG واحدة، لا SSH، إدارة عبر SSM وIMDSv2.
يقرأ auth key الخام من SecretManager إلى ملف0600 مؤقت ثم يحذفه بلا طباعة.
AMI مسبقة البناء مطلوبة: awscli وtailscaled وSSM وDHCP للـENI الثانوية وrp_filter=0.
ENI بيانات ثابتة وsource/destination checks معطلة؛ تتصل عند كل بديل ASG قبل tailscale up.
route `100.114.37.110/32` في كل app route table، وإعلان عكسي `10.40.0.0/16`.
لا SNAT حتى يصل عنوان الجامعة إلى NLB، ولا Tailscale SSH.
على مسؤول tailnet اعتماد الإعلان وACLs وaccept-routes في ERP، وتقييد tag router
ومراقبة إعادة الارتباط/فقد ENI/انتهاء المفتاح. لا تثبت ملفات Terraform سلامة الاتصال فعليًا.
`connectivity_mode=vpn` يستبدله بـSite-to-Site VPN مع gateway IP وASN يقدمهما المسؤول؛
لا تُخرج PSKs من state إلى تقرير، وراجِع التوجيه وIPsec والتشفير قبل استخدام البديل.

API يعرض **NLB داخلي TCP443 →8443**، IP targets، source preservation وSG من connection_cidr فقط.
TLS تنهيه API، وبروكسي الجامعة يتحقق من سلسلة الثقة وSAN والاسم الفعلي الموقّع والـauthority.
لا شهادة مصطنعة؛ بيانات الشهادة تأتي من rag-api-tls، وgateway/router لهما CA/SAN الصحيحان.
لا ingress-nginx. metrics على ClusterIP مستقل؛ NLB health TCP مسموح من app subnets فقط.
لا listener metrics عام أو TLS termination في NLB.

## الأدوار والأسرار

ESO يقرأ الحاويات الـ11 تحت rag/ فقط؛ medmo قارئ models؛ prepare-weights كاتب models؛
rag-backups في rag-data كاتب backups؛ LBC وKarpenter وCSI أدوار منفصلة؛ Prometheus يكتب AMP.
SA حقن Pod Identity من EKS، بلا IRSA annotations أو مفاتيح؛ agent يحتاج endpoint eks-auth.
السرّان الخاصان بـTailscale وValkey يُنشئهما المسؤول خارج Terraform ويقدّم **ARNs فقط**.
الـ11 حاوية متوافقة مع ExternalSecrets الحالية. staging/prod يجب أن يكونا بحسابين مستقلين
لأن أسماء rag/* وGuardDuty موارد حسابية؛ لا تطبق كليهما في الحساب نفسه بهذه الأسماء.
DSNs في rag-app-env/rag-database/rag-scaler يجب أن تستخدم **اسم RDS/Valkey الحقيقي** وCA
وrediss/AUTH؛ ExternalName alias لا يطابق شهادة الخدمة ولا يضيف TLS تلقائيًا.
ملفات CA وKEDA MySQL TLS وDNS hostnames يجب مراجعتها معًا قبل تفعيل consumers.
هوية GitHub OIDC مقيّدة بـrepository وenvironment اسمه rag-prod/rag-staging، وتسمح ببناء/رفع ECR فقط؛
لا workflow جديد ولا إذن نشر تلقائي. توقيع الصور وIAM OIDC والـenvironment approval مسؤولية المنسّق.

## ترتيب الإقلاع عند توفر الحساب

1. موافقة المالك على المنطقة والتكلفة والحصص والتنزيلات. تأكد من g6e offerings، حصة GPUs
   وRDS/Valkey/AMI NVIDIA وإصدارات EKS. جهّز حسابي staging/prod وIAM federated roles.
2. أنشئ backend منفصلًا: S3 خاص/versioning/KMS/TLS وIAM للـstate وملف `.tflock`.
   لا credentials في backend.hcl؛ state قد يحتوي أسرار VPN حساسة، فلا يُنسخ إلى git.
   راجع نسخ provider وثبّت `.terraform.lock.hcl` الناتج في مراجعة لاحقة، بعد التحقق من checksums.
3. أكمل tfvars من example وAMI router وARNs الأسرار وaddon_versions الفعلية. لا تطبع القيم.
   يشغّل المنسّق `tools/validate.sh` بعد اعتماد التنزيلات، ثم plan بحساب مقيّد وبإذن منفصل.
   **apply خارج نطاق هذه المهمة ولا يُسمح به دون موافقة صريحة.**
4. بعد بنية موافق عليها: runner داخل VPC/SSM وبهوية access-entry؛ لا تفتح EKS للعامة.
   اربط tailnet والجامعة واختبر الذهاب والعودة وTLS قبل أي traffic طلاب.
5. املأ كل TO-VERIFY من outputs: profile وSG وEFS/KMS وbucket وECR وregion وvpcId وrepoURL.
   طبّق gp3/EFS بعد CSI، وهيئات platform/configuration بعد CRDs الخاصة بالمشغلات.
   وجّه namespace على الخصوص: medmo/prepare-weights في rag-assistant، backups في rag-data.
6. جهّز Argo CD من chart مراجع يدويًا، ثم bootstrap.yaml. كل التطبيقات **manual sync**.
   sync waves: namespaces/bootstrap -40، CRDs/Argo -30، Karpenter -25، ESO/KEDA/LBC/Kyverno -20،
   Prometheus/Loki/Tempo -15، Alloy/DCGM -10، configuration -5، التطبيق +10.
   انتظر Ready لكل مرحلة؛ ترتيب Application objects وحده لا يثبت جاهزية children عند manual sync.
   راجِع GAIE1.6.2 checksum ووفّر CRDs الفعلية للـrouter1.0.0 بدل marker؛ لا تنشئ CRDs تخمينية.
   بعد إذن التنزيل يشغّل المنسّق tools/vendor-router-crds.sh؛ يتحقق من OCI digest المراجع
   ويستخرج CRDs فقط، ويفشل إن لم تحتوي الحزمة النوعين المطلوبين. لا يُطبّق شيئًا.
7. أكمل NetworkPolicy: أضف CIDRs الفعلية من `s3_gateway_cidrs` إلى allow-weights-private-aws
   TCP443؛ S3 gateway يستخدم عناوين AWS وليست10.40. لا تفتح egress عام لـmedmo.
   سياسة HTTPS العامة تخص Job التجهيز المعلّق فقط لتنزيل HF/CDNs المراجعة؛ أزلها بعد التجهيز.
   تحقق من Pod Identity link-local `169.254.170.23:80` وسياسات CNI الفعلية بعد DNAT.
8. املأ الأسرار والمستخدمين وTLS/CA وDSNs بأدوات آمنة؛ راجع صلاحيات LBC/CSI/Karpenter مع النسخ المثبتة.
   قوائم السياسات هنا أساس مراجعة؛ لم تثبتها طلبات AWS فعلية. راجع قيم Helm schemas ومواردها وتسامح system taint.
   حدّد default RWO class واحدة فقط، واختبر EFS fsGroup ونسخ/استرجاع Qdrant وauth-replay.
9. بعد إذن GPU: جهّز الأوزان، انشر prefix صالحًا، شغّل Job المراجع، ثم اختبر medmo/EPP والـSQL wake
   وscale0–4 وcold-start والتوزيع وTLS والتكافؤ والفشل. فعّل تطبيق Argo يدويًا بعد قبول النتائج.
   AMP اختياري عبر amp-values.yaml.example؛ Loki/Tempo/Alloy قيم أولية تحتاج helm template ومراجعة TLS/retention.
10. قبل أي كتابة إنتاج: backup حديث واسترجاع متحقق ومسار رجوع للصورة وS3 prefix والإعدادات.
    لا تجرِ تحديث قاعدة أو بيانات حيًا من هذه الملفات. الرجوع للنسخة السابقة بعملية Argo معتمدة.

## البوابات والتكلفة

محليًا بلا شبكة: pytest واختبارات fake download/quantize وkubectl kustomize وlint-ratchet.
validate.sh يثبّت صور أدوات Terraform1.11.4/tflint/checkov وkubeconform/kube-linter، ويفصل logs
ويقرأ ذيلها. لا AWS credentials ولا kubeconfig في الحاويات، وinit -backend=false ثم validate فقط.
الفحص لا يثبت charts غير المحمّلة أو الموارد الحية؛ يجب helm template للقيم مع النسخ المعتمدة
عند توفر التنزيلات، ثم kubeconform/linter للـrender الناتج أيضًا. لا skip عام لغياب CRD schemas.
Checkov findings تُراجع واحدةً واحدة؛ لا suppressions عامة ولا ادعاء بأن فحوص Docker نجحت هنا.

التكلفة الشهرية = ساعات الشهر × (EKS + 3×NAT + 3×system node + RDS Multi-AZ + Valkey HA)
+ مجموع ساعات كل نوع CPU/GPU × سعره المعتمد + GB-month لـEBS/EFS/S3/ECR/backup
+ GB معالجة NAT/endpoints + ساعات endpoints/AZ + طلبات S3/KMS/SecretsManager
+ telemetry ingestion/storage وAMP + data transfer + router/VPN وGuardDuty.
الأسعار والمتغيرات تُملأ من AWS Pricing Calculator الرسمي عند الموافقة؛ لا سعر من الذاكرة.
GPU قد يصل لصفر، بينما system group والبيانات والشبكة تظل ثابتة. Karpenter limits ليست حد فاتورة.

قرارات المسار المسجّلة:

- LANE DECISION: eu-central-1 افتراضي قابل للتغيير — الخطة فوّضت اختيار المنطقة، وofferings تتحقق عند توفر الحساب.
- LANE DECISION: CPU6 و48Gi في AWS فقط — هذا الحجز منصوص عليه في B3 ويستبدل حجز المكوّن الحالي.
- LANE DECISION: Valkey عبر مرجع Secrets Manager ديناميكي في CloudFormation — لمنع قراءة AUTH إلى Terraform state.
- LANE DECISION: charts وAMI وdigests غير المتحققة تبقى TO-VERIFY، وJob معلّق وArgo يدوي — لا حساب ولا إذن تنزيل أو نشر في هذه المهمة.
