# سجل النسخ — لا تنزيل ولا تطبيق في مسار AWS

هذه قائمة مراجعة، وليست Helm lock مولّدًا. القيم `TO-VERIFY` مقصودة وتمنع sync.
لا توجد نسخة chart مستنتجة من الذاكرة. مصدر نسختي GAIE/router هو قسم المصادر
في `infrastructure/k8s/README.md`، بتاريخ 2026-11-25؛ يلزم التحقق مجددًا عند الإقلاع.

| الإضافة | chart / مصدر رسمي | النسخة | يجب التحقق قبل التطبيق |
|---|---|---|---|
| Argo CD | argoproj.github.io/argo-helm / argo-cd | TO-VERIFY | نعم: chart، CRDs، digest وvalues |
| Karpenter | public.ecr.aws/karpenter / karpenter | TO-VERIFY | نعم: v1 APIs وBottlerocket NVIDIA وPod Identity |
| ESO | charts.external-secrets.io / external-secrets | TO-VERIFY | نعم: external-secrets.io/v1 وAWS SDK Pod Identity |
| KEDA | kedacore.github.io/charts / keda | TO-VERIFY | نعم: MySQL TLS وPrometheus trigger |
| LBC | aws.github.io/eks-charts / aws-load-balancer-controller | TO-VERIFY | نعم: IAM وinternal NLB وip targets |
| Kyverno | kyverno.github.io/kyverno / kyverno | TO-VERIFY | نعم: restricted policies وCRDs |
| Prometheus | prometheus-community.github.io/helm-charts / kube-prometheus-stack | TO-VERIFY | نعم: CRDs وPod Identity وremote-write SigV4 |
| Loki | grafana.github.io/helm-charts / loki | TO-VERIFY | نعم: schema_config وfilesystem retention وPVC |
| Tempo | grafana.github.io/helm-charts / tempo | TO-VERIFY | نعم: OTLP receivers وPVC وretention |
| Alloy | grafana.github.io/helm-charts / alloy | TO-VERIFY | نعم: RBAC وreceivers وpod discovery |
| DCGM | nvidia.github.io/dcgm-exporter/helm-charts / dcgm-exporter | TO-VERIFY | نعم: NVIDIA runtime وsecurity وServiceMonitor |
| GAIE CRDs | kubernetes-sigs/gateway-api-inference-extension، release bundle | v1.6.2 | نعم: SHA256 وInferencePool served v1 |
| llm-d router | ghcr.io/llm-d/charts / llm-d-router-standalone | v1.0.0 | نعم: CRDs فقط من chart؛ لا نسخة router ثانية |

الـrouter نفسه موجود في مكوّن llm-d الحالي. لا تُثبّت chart ثانية فوقه.
يجب استبدال marker `crds/required.yaml` بملفّي CRDs الفعليين
InferenceObjective/InferenceModelRewrite من chart المراجع قبل sync.
أداة tools/vendor-router-crds.sh تجهّزها بعد إذن التنزيل، مع رفض أي digest مختلف
عن المسجل في README الخاص بالـk8s؛ لم تُشغّل في هذه المهمة.
GAIE مصدره release URL المثبت؛ `kubectl kustomize platform` لا ينزّله،
لأنه مصدر لتطبيق Argo منفصل. تثبّت checksums محليًا قبل السماح لـArgo بجلبه.

إضافات EKS: Kubernetes 1.33، MariaDB 10.11، Valkey 8.0.
نسخ vpc-cni/coredns/kube-proxy/ebs-csi/efs-csi/pod-identity-agent/
snapshot-controller وmountpoint-s3 الاختياري كلها **TO-VERIFY** في tfvars.
لا `most_recent` ولا alias AMI متحرك؛ AMI IDs وsnapshot اختياري وdigests الصور
كلها **TO-VERIFY**. صور validators مثبتة في tools/validate.sh؛ يلزم مراجعة
دعم Terraform/AWS provider 6 وتوافق tflint/checkov قبل تشغيل بوابة المنسّق.
