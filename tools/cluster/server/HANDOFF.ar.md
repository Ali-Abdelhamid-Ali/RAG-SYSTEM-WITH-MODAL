# تسليم server-shadow — وثائق وسكربتات فقط، لا تنفيذ

**لا تشغيل على db-server إلا بأمر صريح من المالك** بعد القياس، backup حديث
مجرّب الاسترجاع، وإبلاغ إبراهيم وتحديد نافذة صيانة. السيرفر مشترك مع MariaDB
الجامعة؛ لا طلاب حقيقيون ولا Modal حقيقي ولا مساس ببيانات Compose.

LANE DECISION: API k3s مربوط بـ127.0.0.1، وsocat يفتح socket منفصلًا على عنوان tailnet فقط — لا استماع على 0.0.0.0 ولا تعديل إعدادات Tailscale Serve المشتركة.
LANE DECISION: server-shadow namespace مستقل، قواعد MariaDB/Qdrant وPVCs مستقلة وأسرار اصطناعية — لا استيراد أسرار الجامعة أو ربط مخازن الإنتاج.
LANE DECISION: عند نقص الموارد أو تقاطع CIDR يتوقف preflight وتكون التوصية VM مستقلة — الجامعة لها الأولوية.

## ترتيب المنسّق بعد أمر المالك فقط

1. سجّل موافقة المالك، نافذة الصيانة وإبلاغ إبراهيم. احصل على backup حديث
   للـCompose وقاعدة الجامعة مع دليل restore؛ لا تعدّ نسخ CronJobs المحلية backup للإنتاج.
2. انسخ هذا الفرع بعد دمج LOAD إلى مسار مستقل على السيرفر. افحص أنه لا يربط
   أي `/var/lib/mysql` أو volume/DSN/طالب من إنتاج الجامعة. لا تستخدم أدوات الماك ضد السيرفر.
3. **قراءة فقط:** `sudo python3 tools/cluster/server/preflight.py --compose-project <اسم-compose-الحقيقي> --out /root/rag-preflight-<وقت>.json`.
   يقيس MemAvailable/CPU/load/free disk، مسارات المضيف وDocker وTailscale مقابل
   10.42/16 و10.43/16، منافذ 6443/10250/8472، DOCKER-USER وrag-firewall وCompose health.
   يرفض الحمل >70% من عدد الأنوية أو أقل من 14 GiB RAM متاحة/16 GiB قرص؛ هذه
   بوابة احتياطية محافظة، وليست إذنًا بالتحميل. أرقام القياس يراجعها المالك قبل المتابعة.
4. جهّز بنفسك binary k3s المثبّت `v1.33.6+k3s1` ونسخة installer الرسمية
   وSHA256 لكل منهما، وراجع كل TO-VERIFY. السكربت لا ينزّل شيئًا.
   عرّف `K3S_BINARY` و`K3S_SHA256` و`K3S_INSTALLER` و`INSTALLER_SHA256`،
   و`PREFLIGHT_RECEIPT` و`BACKUP_RECEIPT` (أحدث من ساعة)، و`MAINTENANCE_ACK`،
   و`OWNER_APPROVED_SERVER_SHADOW=YES` و`CLUSTER_VERSIONS_VERIFIED=yes`.
5. بعد مراجعة الأرقام والإذن: `sudo -E bash tools/cluster/server/install.sh`.
   يرفض تبني تثبيت موجود، يخصص system-reserved=1CPU/1GiB وkube-reserved=.5CPU/512MiB،
   يعطّل Traefik/ServiceLB، ويشغّل proxy tailnet باسم `rag-k3s-tailnet-api.service`.
   يفحص Ready واستمرار DOCKER-USER وrag-firewall. أي فشل يوقف التسلسل.
6. أنشئ state خاصًا 0700 خارج git، وانسخ kubeconfig الخاص بهذا التثبيت فقط إلى
   `$CLUSTER_STATE_DIR/shadow.kubeconfig` بصلاحية 0600 دون عرضه. عرّف
   `SHADOW_CONTEXT` (الافتراضي default)، و`SHADOW_API_IP` لعنوان tailnet المقاس.
   أدوات التطبيق تقبل API loopback/tailnet فقط وتستبدل allowlist بـ/32 لهذا العنوان؛
   المانيفست الخام لا يفتح API لكل tailnet. لا تفتح API أو Grafana للعامة.
7. استورد صور التطبيق والـgateway المثبّتة في containerd باستخدام `k3s ctr images import`
   لأرشيفات الصور المراجعة؛ k3d image import خاص بالماك. لا تربط images أو ports بـCompose.
8. شغّل `"$PY" tools/cluster/sync_fakes.py`، ثم بالتتابع:
   `make -C tools/cluster PY="$PY" OVERLAY=server-shadow platform`، ثم `data`،
   ثم `migrate`، ثم `qdrant-init`، ثم `app` بعد تعريف `TOKENIZER_FILE` المراجع.
   ResourceQuota منفصلة للتطبيق والمراقبة والتخزين. بيانات local-path مثبتة على node الموسوم للتخزين.
   لا تشغّل chaos على هذا السيرفر؛ الأداة ترفضه. smoke يحتاج wrapper LOAD بطلاب وهميين فقط.
9. نفّذ `smoke`، وراجع صحة Compose والجامعة والفايرول واستهلاك الموارد بعد كل خطوة.
   نجاح render/pytest لا يثبت صحة charts أو أداء السيرفر أو نجاح e2e حي.

## الرجوع في النافذة نفسها

1. أوقف تحميل shadow، وصدّر أي evidence/نسخ تجريبية مطلوبة خارج الكلاستر.
2. جهّز `PREFLIGHT_RECEIPT` الأصلي و`OWNER_APPROVED_SERVER_SHADOW=YES`،
   و`E2E_COMMAND` لمسار تنفيذي معتمد لا يغيّر الإنتاج ويخرج JSON:
   `{"passed":39,"failed":0,"total":39}` بعد الاختبار الفعلي.
3. `sudo -E bash tools/cluster/server/rollback.sh` يوقف socket tailnet ويشغّل
   `k3s-uninstall.sh`، ثم يتحقق من نفس containers الأصلية وصحتها، ومن التطابق
   الحرفي لقواعد DOCKER-USER واستمرار rag-firewall وe2e 39/39.
4. أي اختلاف firewall/Compose/e2e = فشل واضح يتولاه المنسّق والبشري؛ لا يسترجع
   السكربت iptables عميانيًا ولا يعيد تشغيل Compose أو قاعدة الجامعة تلقائيًا.
   إزالة k3s تفقد بيانات shadow؛ هذا مسار رجوع إلى Compose القائم فقط.
