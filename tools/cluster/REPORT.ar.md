تسليم CLUSTER — الفرع lane/CLUSTER-20261129، بلا commit أو تشغيل/تنزيل أو مساس بـCompose.
الملفات: overlays/{local-k3s,server-shadow}، components/{local,observability-stack}، observability/versions.lock.md وHelmChart schema محلي معلن الحدود.
السكربتات: tools/cluster/{Makefile,cluster.py,local_secrets.py,sync_fakes.py}، وأدوات server/{preflight.py,install.sh,rollback.sh} ووثيقتا التسليم.
التحقق: test/infrastructure/k8s/test_cluster_profiles.py وtest/tools/cluster/test_orchestration.py؛ إضافات evidence فقط في inventory؛ README وvalidate.sh الموجود داخل infrastructure/k8s/tools.
LANE DECISION: CSI NFS + local-path، مع استثناءَي PSA للبنية فقط — NFS وnode-exporter يحتاجان صلاحيات المضيف؛ التطبيق restricted.
LANE DECISION: أسرار اصطناعية مستقلة وTLS للـfake-modal — signed auth يتطلب isolated والـgateway يرفض HTTP upstream.
LANE DECISION: مزامنة LOAD إلى ملفات محلية للمولّد — Kustomize الافتراضي يمنع مصادر خارج جذر المكوّن؛ ملفات LOAD غير موجودة هنا والـplaceholders تتوقف صراحة.
نتائج البوابات حرفيًا:
RENDER local-k3s: PASS (163 resources)
RENDER server-shadow: PASS (167 resources)
136 passed in 7.60s
15 passed in 22.91s
2 passed in 7.56s
improved  deep_relative_import: 22 -> 21
total violations: 287 (baseline 288)
git diff --check: exit 0، بلا مخرجات.
رُندرت التركيبات العشر: dev=114 دون تغيير؛ كل تركيب قديم آخر +23 لحزمة المراقبة: prod=127، staging/prod-stateful=147، prod-policy/prod-request-rate=128، prod-vpa=131، gpu-llm-d=154.
لم تُشغّل بوابات Docker/schema الخارجية أو readiness/e2e حي؛ نجاح HelmChart CR render لا يثبت chart reconciliation. schema الجديد عقد offline محدود وليس CRD upstream موثّقًا.
أوامر المنسّق بالترتيب، بعد دمج LOAD ومراجعة النسخ وإعداد TOKENIZER_FILE وK6_CLUSTER_COMMAND التنفيذي الخاص بالكلاستر:
```bash
export PY="/Users/bdc/Desktop/ali's file/RAG-SYSTEM-MVP-UNI/.venv/bin/python"
"$PY" tools/cluster/sync_fakes.py
# عرّف CLUSTER_VERSIONS_VERIFIED=yes بعد التحقق من lock فقط.
make -C tools/cluster PY="$PY" cluster-up platform data migrate qdrant-init app smoke
make -C tools/cluster PY="$PY" chaos backup
# بعد restore receipt وصور التحديث المراجعة: make ... upgrade؛ وللرجوع: make ... rollback.
# بعد تصدير النسخ خارج الكلاستر وإنهاء التجربة:
make -C tools/cluster PY="$PY" cluster-down
```
السيرفر لا يُنفّذ إلا بأمر المالك: تسلسل preflight → backup/نافذة وإبلاغ إبراهيم → install → platform/data/migrate/qdrant-init/app/smoke؛ الرجوع وفق tools/cluster/server/HANDOFF.ar.md مع Compose health وe2e 39/39.
TO-VERIFY: k3s v1.33.6+k3s1 وصورته؛ kube-prometheus-stack 69.8.2؛ Loki 6.29.0؛ Tempo 1.18.2؛ Alloy 0.12.5؛ OTel chart 0.117.3/image 0.120.0؛ KEDA 2.16.1؛ CSI NFS v4.9.0؛ NFS server :12/arm64؛ SHA256/Helm 4/القيم والصور التابعة.
حدود معلنة: SLO generation للمرحلة؛ تثبيت SLO الرحلة وload.synthetic ونافذة tail sampling مع OBS؛ backup محلي تجريبي وليس نسخًا للجامعة؛ 14GB قرص هامش ضيق.
التفاصيل التنفيذية: tools/cluster/README.ar.md وinfrastructure/k8s/observability/versions.lock.md.
