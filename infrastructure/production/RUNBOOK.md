# Runbook الإنتاج: مساعد Raven على سيرفر الجامعة

الدليل ده لصاحب المشروع ومدير المشروع. بيشرح إزاي نرفع الـstack على سيرفر الجامعة `72.60.94.29`،
وإزاي نرجع لنسخة سابقة، ونعمل backup وrestore، ونوقف Modal في الطوارئ، ونغيّر المفاتيح، ونشغّل مزامنة الـLMS (§11).

- **الملف اللي بيتشغّل:** `infrastructure/production/compose.yml` (compose واحد، project اسمه `rag-assistant`).
- **القيم:** `infrastructure/production/.env.production.example` (عناوين وأسماء بس، **مفيش ولا سر**).
- **أسماء الأسرار:** `infrastructure/production/secrets.example/*.env.example` (أسماء من غير قيم).
- **الاختبار اللي بيثبّت القواعد:** `test/infrastructure/production/test_compose.py`.
- **الـrelease:** `tools/production/build_release.sh` بيبني bundle على جهاز البناء من commit محدد، و
  `tools/production/install_release.sh` بيثبّته على السيرفر (§2.2). **السيرفر عمره ما بيبني ولا بيسحب
  الـimages بتاعتنا**: `compose.yml` مفيهوش build، وفيه `pull_policy: never`. الـbuild المحلي في
  `compose.build.yml` بس، وده مش بيتنقل للسيرفر. والاختبار بتاعهم: `test/tools/production/test_release_scripts.py`.
- **الأسرار والـbackup:** `tools/production/prepare_secrets.py` (§2.3) و`tools/production/{backup,restore}.sh` (§5.0)
  بيتنقلوا جوه الـbundle، وبيشتغلوا من الـrelease المتثبّت (`$R` أو `current`).

> كل أمر هنا بيتنفّذ **بإيد اللي عنده الصلاحية على السيرفر**، خطوة خطوة، ومعاه الفحص اللي بعده.
> لو أي فحص فشل: **وقّف، وارجع للخطوة اللي قبلها** (§6)، وما تكمّلش.
>
> 🔴 **تحذير: المستند خطة تنفيذ، وليس إذنًا بتغيير الجامعة.** السيرفران قراءة فقط حتى اعتماد G2: الأوامر الدقيقة،
> النتائج المتوقعة، والرجوع لكل خطوة. أي تغيير على الجامعة يحتاج موافقة صريحة ونافذة متفقًا عليها.
> أوامر `sudo` يطبقها حساب الأدمن؛ أدوات releases وsecrets و`dc` وbackup/restore يشغّلها `ragsvc`
> (`sudo -iu ragsvc`). لا تنفّذ أوامر `sudo` من جلسة `ragsvc`.
> مجلد الـbaseline الموحد هو `/root/rag-baseline-<date>/`؛ يتحدد في G2، ونستخدمه في كل الخطوات.

---

## 0. حاجات لازم تتحل قبل أول تشغيل (مفتوحة)

| # | البند | ليه بيوقّف التشغيل | الحل المقترح |
|---|---|---|---|
| O3 | **شهادة TLS للـAPI لازم الـbench يثق فيها.** الـbridge بيستخدم `requests` بالـCA الافتراضي | `production` بيرفض HTTP العادي في الاتجاهين (`scr/shared/service_auth.py`)، فالـbench لازم يكلّمنا `https` | **الأداة جاهزة للطريقتين (P1)، والقرار لسه مفتوح.** **الأفضل:** شهادة عامة (Let's Encrypt بـDNS-01) لاسم زي `rag-api.<domain>`، بتتدّي للأداة بـ`--api-cert`/`--api-key` (§2.3)، ومفيش أي تعديل على الـbench. **البديل:** شهادة من الـCA الداخلي (الافتراضي في الأداة) + `REQUESTS_CA_BUNDLE` على الـbench بـ`bench/ca.crt` (§2.4). ده **تعديل على بيئة الـbench** (بيأثّر على كل طلبات `requests` في الـbench)، ومحتاج موافقة |
| O4 | **عنوان الـbench ووصول ليه** | الـcallback والـidentity بيروحوا لـ`RAG_BENCH_BASE_URL` | من المستخدم (مكتوب في البلان) |
| O5 | **تثبيت Docker** | الفحص بتاريخ 2026-10-13: Docker غير مثبت؛ ufw active وunattended-upgrades يعمل | إجراء §2.0 بعد G2 وموافقة التثبيت؛ needrestart list mode وتثبيت نسخ محددة ثم hold؛ لا restart لـMariaDB |
| O6 | **شهادة HTTPS بتاعة الـbench لازم الـAPI يثق فيها** (اتلقى في بروفة P5) | الـcallback والـidentity وقراءة الـLMS كلها `https` لـ`RAG_BENCH_BASE_URL`، والـAPI بيثق في الـCAs العامة + الـCA الداخلي بتاعنا بس (`ca-bundle.pem` بيتعمل في `keys-init`) | شهادة عامة على الـbench (Let's Encrypt): مفيش حاجة تتعمل. لو شهادة الـbench من CA داخلي عند الجامعة: **مفيش طريقة مدعومة دلوقتي** تضيف الـCA ده لـ`ca-bundle.pem` (البروفة ضافته بإيدها بعد `keys-init`، وده مش مسار إنتاج). يتقرر قبل التثبيت |
| O7 | **الـbench لازم يعرف إن الطلب جاله `https`** (اتلقى في بروفة P5) | الـbridge بيحسب الـscheme من `request.is_secure`، والتوقيع مربوط بالـscheme. لو الـnginx قدّام الـgunicorn بيفك الـTLS والـgunicorn مش بيصدّق `X-Forwarded-Proto`، كل نداء من الـAPI للـbench بيترفض (callback وidentity وLMS) | اتأكد إن nginx الـbench بيبعت `X-Forwarded-Proto $scheme` وإن الـgunicorn بيصدّقه (`forwarded_allow_ips` بيشمل الـnginx؛ الافتراضي `127.0.0.1` بيكفي لو على نفس الجهاز، ومش بيكفي لو في container تاني). الفحص: نداء `deliver_job_result` من الـAPI بيرجع 2xx مش 401/403 |
| O8 | **ملكية نشر الـbench (Press)** | الـbench داخل Docker، واسمه يوحي بإدارة Frappe Press؛ لم يُحسم هذا بعد | قبل G2: تحقق قرائي من agent/labels واسأل المالك عن مشغّل Press. لو مُدار، تضاف app/dependencies/worker عبر Press bench group/image؛ لا `get-app` يدوي داخل container مؤقت. §7 بوابة إلزامية |

> **O2 اتقفل (P1، 2026-10-13):** `tools/production/prepare_secrets.py` بيولّد keyrings الإنتاج على السيرفر
> نفسه، بنفس `LAYOUT` بتاع `infrastructure/raven_isolated/prepare_service_auth_keyrings.py` (نفس الـpurposes
> والملفات، والاختبار بيثبّت إنهم متطابقين)، ومربوطة بـ`--site` (= `RAG_FRAPPE_SITE`)، والـkey ids
> `prod-<purpose>-v<n>`. والأداة بتكتب `RAG_GATEWAY_KEY_ID` في `.env.production` بنفس الـkey id النشط بتاع
> الـpurpose `gateway`. الخطوات في §2.3 و§2.4، والتدوير في §8.

> **O1 اتقفل (B5، 2026-10-12):** بوابة المكتبة بقت `require_library_deployment_environment`
> (`scr/integrations/library_access.py`)، والـAPI (`initialize_isolated_library_runtime`) والـdispatcher
> (`compose_native_library_context`) بيندهوا نفس الدالة. بتقبل `isolated` زي ما كان، وبتقبل `production` بس لو:
> `RAVEN_SERVICE_AUTH_MODE=signed` مكتوب صراحة، و`RAVEN_SERVICE_AUTH_AUTHORITY` و`RAVEN_SERVICE_AUTH_KEYRING_FILE`
> و`RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL` موجودين، و`RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP` فاضي أو
> `false` بالظبط، و`RAVEN_BRIDGE_CALLBACK_URL` و`RAVEN_LIBRARY_IDENTITY_URL` الاتنين `https`. أي environment تاني
> (`development` مثلًا) مرفوض. الحل **مش** إن الـenvironment يبقى `isolated`، ولا إن الـswitch يبقى `true`، ولا إن
> `RAG_LIBRARY_ENABLED` يتقفل. الاختبار `test_the_library_gate_accepts_this_production_environment` بيثبّت إن
> البيئة دي بتعدّي البوابة، و§2.7 فيه preflight (`library_gate_ready`) بيرفض `up -d` لو الـrelease اللي في
> `current` أقدم من البوابة دي (مثلًا وقت الرجوع في §6)، لأن الكود القديم كان بيعمل crash-loop في `production`.

الـstreaming (المعاينة وقت الكتابة) مقفول افتراضيًا (`RAG_STREAM_ENABLED=false`): محتاج الـstream relay على
الـbench وpatches على Raven، والـMVP من غير patches. الإجابة بتوصل كاملة بالـcallback.

**مخاطر مؤجلة بقرار MVP (لا تُعد مغلقة، وتراجع قبل التوسع):**

| Finding | سبب التأجيل وحدوده | الإصلاح المقترح |
|---|---|---|
| M1 | فصل purposes/keyrings تغيير تعاقدي متعدد الخدمات، خارج إصلاحات ما قبل النشر؛ worker حاليًا يحمل أكثر من صلاحيات LMS | purpose مستقل `lms-read` وkeyring بأقل صلاحيات لكل service |
| M3 | egress allow-list يحتاج حسم وجهات Modal/LangSmith/bench وشبكة الجامعة ضمن خطة مستقلة؛ INPUT firewall لا يقيد الخروج إلى LAN | allow-list أو egress proxy، وفصل parsing عن network |
| L3 | تعديل hook ترقية أدوار الجامعة يحتاج مراجعة مستقلة؛ لا نغيّر قرارات صلاحيات الجامعة في X2 | عدم التراجع عن ترقية admin عند فشل lookup، وتسجيل الخطأ |
| L4 | تشفير وتوقيع backup تلقائيًا يحتاج إدارة مفاتيح واستعادة معتمدة؛ SHA256SUMS يكشف التلف ولا يثبت المصدر | `age` بمفتاح offline وتوقيع manifest أو حفظ digest خارج السيرفر |
| L6 | Redis authentication يتطلب تغيير secrets وURLs والـclients معًا | requirepass/ACL أو فصل شبكة replay، واختبار rotation |

§5.4 لا يزال يفرض تشفير أرشيف الأسرار قبل نقله؛ تأجيل L4 لا يسمح بنقله مكشوفًا.
L5 مغلق محليًا: backup/restore يرفضان أي symlink في volume tar قبل لمس هدف الاستعادة، حتى مع checksum صحيح.

---

## 1. قواعد الأمان (شرط صاحب المشروع، ما فيهاش استثناء)

1. **ممنوع لمس MariaDB الجامعة** (على `3306`) **أو قواعد العملاء التانيين.** إحنا عندنا MariaDB خاصة بينا
   (`mariadb-rag`) جوه شبكة `backend` الداخلية، **ومن غير ولا port منشور**. ما فيش أي `DATABASE_URL` بيشاور
   على حاجة غير `mariadb-rag`.
2. **ممنوع:** `reboot`، و`apt upgrade`/`apt dist-upgrade`، وrestart لأي خدمة مش بتاعتنا،
   و`docker system prune` أو `docker volume prune` أو `docker image prune`، و`rm -rf` برّه `/opt/rag-assistant`.
   وأي أمر `docker` بيتكتب بالـproject بتاعنا بس (`dc ...` تحت).
3. **backup قبل كل خطوة** (§5)، ومعاه أمر الرجوع جاهز ومكتوب قبل التنفيذ.
4. **الفايروول برجوع تلقائي:** أي تعديل بيتعمل ومعاه timer بيرجّع الحالة القديمة بعد **300 ثانية**، إلا لو
   اتلغى بإيدك بعد ما اتأكدت إن الوصول شغّال (§3).
5. **فحص صحة المواقع بعد كل خطوة** (§1.1). لو أي موقع اتغيّر من 200: ارجع فورًا.
6. **حدود الموارد:** كل container ليه `mem_limit` و`cpus` و`pids_limit`، والـlogs `json-file` بحد 50m × 5.
   مجموع حدود الذاكرة للـlong-running هو **13.0 GB** من 31 GB (2 + 1 + 3 + 0.5 + 2 + 0.25 + 0.25 + 4).
7. **الأسرار عمرها ما بتتطبع.** ما تعملش `cat` لأي ملف تحت `secrets/`، ولا `docker compose config` على
   الشاشة (بيعرض الـenvironment). اتحقق من وجود مفتاح بالاسم بس: `grep -c '^NAME=' file`.

### 1.1 فحص صحة المواقع (قبل وبعد كل خطوة)

**H = حالة الخدمة على مستوى النظام + HTTP + صحة خدماتنا. لا اتصال SQL بقاعدة الجامعة أو قواعد العملاء،
ولا SELECT/SHOW أو database ping أو فحص TCP لمنفذ قاعدة الجامعة.** لا نقرأ `site_config.json` أو
`common_site_config.json` ولا نستخدم `bench show-config`، ولا نعيد نقل قيم سبق قراءتها منهما.
الاستعلامات في هذا المستند تخص container `mariadb-rag` الخاص بنا فقط، ولا تستخدم credentials الجامعة.

قبل أي تغيير، يحدد G2 لستة URLs للمواقع، محفوظة في `sites.txt` تحت مجلد الـbaseline. الفحص كأدمن:

```bash
BASELINE=/root/rag-baseline-<date>
while read -r url; do
  printf '%s %s\n' "$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$url")" "$url"
done < "$BASELINE/sites.txt"
systemctl is-active mariadb
systemctl show mariadb -p ActiveEnterTimestamp
if command -v docker >/dev/null; then docker ps --format '{{.Names}} {{.Status}}'; fi
df -h /; free -g
```

احفظ أول نتيجة في `$BASELINE/health-baseline.txt`، وقارن بعد كل خطوة: المواقع بنفس HTTP 200، وMariaDB
`active` و`ActiveEnterTimestamp` لم يتغير (أي restart غير متوقع = توقف وبلّغ). بعد §2.1 انسخ `sites.txt`
و`health-baseline.txt` فقط إلى `ops/` كـ`ragsvc` بوضع 0640. وبعد تشغيل stack أضف `dc ps` من جلسة `ragsvc`:
كل خدماتنا healthy؛ dispatcher/worker liveness فقط. لا تعالج فشل H بتغيير خدمة للجامعة.

---

## 2. التثبيت خطوة بخطوة

### 2.0 تثبيت Docker على DB server (بعد G2 فقط)

🔴 **تحذير:** apt وDocker يعدّلان النظام والشبكة. هذه الخطوات خاصة بسيرفر ثبت أن Docker **غير مثبت عليه**؛
ليست لترقية Docker قائم أو لسيرفر الـbench. المصدر: بحث R3 بتاريخ 2026-10-12،
[Docker Ubuntu install](https://docs.docker.com/engine/install/ubuntu/)،
[daemon options](https://docs.docker.com/reference/cli/dockerd/)،
[Ubuntu needrestart](https://discourse.ubuntu.com/t/needrestart-changes-in-ubuntu-24-04-service-restarts/44671).

1. **قراءة وبوابة توقف:** سجّل `command -v docker` و`dpkg-query -W` للحزم المتعارضة (`docker.io`,
   `docker-compose`, `docker-compose-v2`, `docker-doc`, `docker-buildx`, `podman-docker`, `containerd`, `runc`)
   وحالة `needrestart` والشبكات (`ip -4 route`, `ip -6 route`, `ip addr`, `iptables-save`, `ufw status verbose`).
   سجل غياب Docker في `$BASELINE/docker-preexisting.txt`. وجود package/daemon متعارض أو شبكة عميل تُستخدم
   يوقف الخطة؛ لا إزالة تلقائية. يجب أن تكون `curl` و`ca-certificates` مثبتتين؛ لا ترقيهما ضمن هذه الخطوة.
   راجع نسخة needrestart: يلزم إصلاح Noble الموجود من `3.6-8ubuntu3`؛ إن كانت أقدم، توقف لخطة منفصلة.
2. بعد الموافقة، احفظ أي ملف سنغيّره تحت baseline قبل الكتابة. لا تستبدل `daemon.json` أو repository/drop-in
   موجودًا: عند وجوده توقف وراجع الدمج في G2. أنشئ وضع list **قبل أي apt install**:

```bash
sudo install -d -m 0755 /etc/needrestart/conf.d
printf '%s\n' "\$nrconf{restart} = 'l';" | sudo tee /etc/needrestart/conf.d/99-rag-list-only.conf >/dev/null
sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
printf '%s\n' 'Types: deb' 'URIs: https://download.docker.com/linux/ubuntu' \
  "Suites: ${UBUNTU_CODENAME:-$VERSION_CODENAME}" 'Components: stable' \
  "Architectures: $(dpkg --print-architecture)" 'Signed-By: /etc/apt/keyrings/docker.asc' \
  | sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null
sudo apt-get update
apt-cache madison docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

3. يسجّل G2 **نسخة محددة لكل حزمة** من المخرجات، ولا يستخدم latest. قبل التثبيت: `apt-get -s` بالأسماء نفسها.
   المسموح Docker وdependencies جديدة فقط؛ أي removal أو ترقية library/service قائم = توقف. لا `apt upgrade`.

```bash
DOCKER_VERSION=<approved-exact-version>
CONTAINERD_VERSION=<approved-exact-version>
BUILDX_VERSION=<approved-exact-version>
COMPOSE_VERSION=<approved-exact-version>
DOCKER_PACKAGES=("docker-ce=$DOCKER_VERSION" "docker-ce-cli=$DOCKER_VERSION"
  "containerd.io=$CONTAINERD_VERSION" "docker-buildx-plugin=$BUILDX_VERSION"
  "docker-compose-plugin=$COMPOSE_VERSION")
sudo apt-get -s install --no-install-recommends "${DOCKER_PACKAGES[@]}"
```

4. G2 يختار `RAG_DOCKER_POOL` و`RAG_EGRESS_SUBNET` و`RAG_BACKEND_SUBNET` بعد مقارنة **كل** routes والشبكات
   (ومنها `100.64.0.0/10`): لا overlap بينها أو مع شبكات الجامعة. اكتب إعداد daemon قبل تثبيت الحزم؛
   `ip-forward-no-drop` يمنع تغيير FORWARD policy إلى DROP؛ لا تعطّل إدارة Docker للـiptables.

```bash
RAG_DOCKER_POOL=<approved-non-overlapping-cidr>
sudo install -d -m 0755 /etc/docker
printf '{"log-driver":"local","live-restore":true,"ip":"127.0.0.1","ip-forward-no-drop":true,"default-address-pools":[{"base":"%s","size":24}]}\n' \
  "$RAG_DOCKER_POOL" | sudo tee /etc/docker/daemon.json >/dev/null
sudo install -d -m 0755 /etc/systemd/system/docker.service.d
printf '%s\n' '[Unit]' 'After=tailscaled.service' 'Wants=tailscaled.service' \
  | sudo tee /etc/systemd/system/docker.service.d/10-rag-tailscale.conf >/dev/null
sudo systemctl daemon-reload
sudo env NEEDRESTART_MODE=l apt-get install --no-install-recommends "${DOCKER_PACKAGES[@]}"
sudo apt-mark hold docker-ce docker-ce-cli containerd.io docker-compose-plugin docker-buildx-plugin
sudo dockerd --validate --config-file=/etc/docker/daemon.json
systemctl is-active docker
```

Docker قد يبدأ تلقائيًا أثناء apt؛ لذلك إعداداته وneedrestart list mode يسبقان التثبيت. افحص H مباشرة ثم
`docker version` و`docker compose version`، وحالة hold، وMariaDB ActiveEnterTimestamp مطابق للـbaseline.
لا restart لـMariaDB أو ufw أو Tailscale؛ لا reboot.

**الرجوع الذي يكتبه G2:** purge مسموح **فقط إذا أثبت baseline أن Docker كان غائبًا**، وكل containers لاحقة تخصنا.
قبل وجود stack أو بياناتنا: `apt-get -s purge` للحزم الخمس نفسها، ثم unhold وpurge بعد مراجعة النتائج؛
لا `autoremove` ولا prune ولا حذف `/var/lib/docker`. أعد/أزل فقط ملفاتنا المذكورة أعلاه حسب baseline،
و`daemon-reload` ثم H. لو ظهر Docker سابق أو عميل آخر يستخدمه، توقف ولا تنفّذ purge.

### 2.0.1 النشر على Tailscale

الخيار الموصى به: `RAG_API_BIND_IP=100.84.70.7`، و`BENCH_IP=100.114.37.110` حسب المصدر الذي شاهده DB server.
يثبت G2 أن container الـbench نفسه يستطيع الوصول لعنوان API، لا host الـbench فقط. `--api-host` يطابق عنوان
TLS المستخدم؛ عنوان tailnet الخاص يحتاج CA داخليًا أو اسم DNS بشهادة عامة موثوقة، ويُعتمد اختيار TLS مسبقًا.
`After=`/`Wants=tailscaled.service` في §2.0 يضبط ترتيب بدء Docker؛ لا يعفي من فحص وجود IP قبل تشغيل API.
تحقق أيضًا من وصول containers عندنا إلى **HTTPS URL للـbench** (callback/identity/LMS)، بلا SQL.
أي تغيير لثقة TLS أو routing على الـbench يحتاج موافقة الجامعة في G2.

### 2.1 المستخدم والمجلدات

```bash
sudo useradd --system --create-home --home-dir /opt/rag-assistant --shell /bin/bash ragsvc
sudo usermod -aG docker ragsvc          # ملاحظة: جروب docker = صلاحيات root على الـhost
sudo -u ragsvc install -d -m 0750 /opt/rag-assistant/{releases,incoming,config,ops,backups}
sudo chmod 0750 /opt/rag-assistant
sudo -u ragsvc install -d -m 0700 /opt/rag-assistant/secrets /opt/rag-assistant/secrets/files /opt/rag-assistant/secrets/optional /opt/rag-assistant/tls-in
```

الهيكل:

| المسار | المحتوى |
|---|---|
| `/opt/rag-assistant/incoming/release-<commit>` | الـbundle زي ما اتنقل من جهاز البناء (`images.tar` وmanifest وSHA256SUMS)، §2.2 |
| `/opt/rag-assistant/releases/<commit>` | الـrelease متثبّت بـ`install_release.sh`: الـcompose والـRUNBOOK والأمثلة والسكربتات و`release.env` (tags الـimages) و`release-manifest.json`. read-only، **ومن غير source code** (الكود جوه الـimages) |
| `/opt/rag-assistant/current` | symlink لآخر release شغّال؛ مابيتغيّرش إلا بـ`install_release.sh --activate` (بعد الـpreflight) |
| `/opt/rag-assistant/ops/image-ids.txt` و`activations.log` | سجل الـimage IDs لكل release، وسجل كل تفعيل (من كان ← لمين)، للرجوع (§6) |
| `/opt/rag-assistant/config/.env.production` | بتعمله أداة §2.3 من `.env.production.example` بالقيم الحقيقية (مفيهاش أسرار) |
| `/opt/rag-assistant/secrets/*.env` | `app.env`، و`gateway.env`، و`qdrant.env`، و`langsmith.env` (اختياري)، كلها `0600` |
| `/opt/rag-assistant/secrets/files/` | ملفات الـCompose secrets (كلمات سر MariaDB، والـkeyrings، والشهادات) |
| `/opt/rag-assistant/secrets/optional/` | `trace-pseudonym.key` لو LangSmith شغّال |
| `/opt/rag-assistant/backups/` | الـbackups (§5) |

اختصار بنستخدمه في كل الأوامر (حطّه في `~ragsvc/.bashrc`):

```bash
# dcr <release-dir> ...: الـcompose بتاع release معيّن. بيقرا .env.production الأول، وبعده release.env
# بتاع الـrelease ده (tags الـimages اللي install_release.sh كتبها)، فالـtags دايمًا بتاعة الـrelease نفسه.
dcr() { local r=$1; shift
  docker compose --project-directory "$r/infrastructure/production" \
    --env-file /opt/rag-assistant/config/.env.production \
    --env-file "$r/infrastructure/production/release.env" \
    -f "$r/infrastructure/production/compose.yml" "$@"; }
dc() { dcr /opt/rag-assistant/current "$@"; }
# قيمة من .env.production (مفيهوش أسرار، فالقراءة دي آمنة)
env_value() { grep -m1 "^$1=" /opt/rag-assistant/config/.env.production | cut -d= -f2-; }
# tag image من الـrelease اللي في current (مفيهوش أسرار)
release_value() { grep -m1 "^$1=" /opt/rag-assistant/current/infrastructure/production/release.env | cut -d= -f2-; }
library_gate_ready() {
  local img; img=$(release_value RAG_APP_IMAGE)
  # من غير release.env = مش متأكدين = وقّف
  [ -n "$img" ] || { echo 'بوابة المكتبة: مفيش release.env في current: وقّف' >&2; return 1; }
  docker run --rm --pull never --network none --read-only --entrypoint grep "$img" \
      -qF 'def require_library_deployment_environment' /app/scr/integrations/library_access.py &&
    docker run --rm --pull never --network none --read-only --entrypoint grep "$img" \
      -qF 'require_library_deployment_environment()' /app/scr/integrations/raven_job_service.py ||
    { echo 'الـrelease ده أقدم من بوابة production للمكتبة (RUNBOOK §0): وقّف' >&2; return 1; }
}
```

### 2.2 الـrelease (bundle من commit، من غير registry)

**على جهاز البناء** (مش السيرفر؛ محتاج Docker 28 أو أحدث، وbuildx وgit وmake وpython3):

```bash
git checkout --detach <commit>                  # السكربت لازم يكون نسخة الـcommit نفسه (بيرفض غير كده، 2026-11-29)
tools/production/build_release.sh <commit>      # الناتج: dist/release-<commit>/ (dist متجاهَل في git)
```

السكربت بياخد الـcommit بـ`git archive` (مش الـworking tree، فمفيش أي ملف مش committed بيدخل)، وبيبني
image الـAPI والـgateway لـ`linux/amd64` بـtag ثابت `rag-assistant-{app,gateway}:<YYYY.MM.DD>-<أول 12 حرف من الـcommit>`،
وبيشغّل `make image-smoke` بتاع الـcommit نفسه وsmoke للـgateway، وبيقرا الـAlembic head من الـimage، وبيتأكد إن
الـimage فيه بوابة المكتبة (§0). وبعدين بيسحب الـthird-party images (MariaDB وRedis وQdrant وAlpine) **بالـdigest
اللي في `compose.yml`**، وبيديهم tag محلي `localhost/rag-assistant-vendor/...` (لأن `docker load` مش بيرجّع الـdigest)،
وبيتأكد إن الـconfig digest هو اللي الـdigest المثبّت بيشاور عليه. وفي الآخر بيحط كل الـimages في `images.tar` واحد،
ومعاه `release-manifest.json` (الـcommit، والـimages والـdigests، والـAlembic head، والتاريخ) و`SHA256SUMS`.
**مفيش push لأي registry، ومفيش deploy** (ق-س). سطر الـlog `build_release: sha256(SHA256SUMS) = <hex>` بيطبع الرقم: سجّله. آخر سطر stdout هو مسار المجلد.

> **جهاز البناء (اتلقى في بروفة P5):** containerd image store قد يحتفظ بـmanifest دون layers، فتفشل
> `docker save --platform`. إصلاح A1 يجعل السكربت يسحب vendor images للـplatform المطلوب ويتحقق منها قبل الحفظ؛
> أي فشل يرفض bundle ناقصًا. لا تعديل images يدويًا ولا إزالة tags لتجاوز رفض installer. عند تعارض tags
> البناء مع الـmanifest المحمّل، استخدم daemon بناء معزولًا أو جهاز بناء منفصلًا، من **نفس commit**.

انقل المجلد كله لـ`/opt/rag-assistant/incoming/` (مثلًا `rsync -a`)، وبعدين **على السيرفر**:

```bash
cd /opt/rag-assistant/incoming/release-<commit>
sums=<الرقم اللي build_release.sh طبعه>
# (1) SHA256SUMS هو اللي اتبنى، (2) كل ملف بيطابقه، والسكربت نفسه منهم، **قبل** ما السكربت يتشغّل،
# (3) السكربت بيعيد فحص (1) وبيكمّل باقي الفحوصات. أي فشل بيوقّف السلسلة.
printf '%s  SHA256SUMS\n' "$sums" | sha256sum --check --strict - &&
  sha256sum --check --strict --quiet SHA256SUMS &&
  bash files/tools/production/install_release.sh "$PWD" --expect-sums-sha256 "$sums"
```

`install_release.sh` من غير `--activate`: بيتحقق من كل الـchecksums (وبيرفض أي ملف مش متسجّل)، وبيرفض `images.tar` فيه tag مش في الـmanifest أو tag بيشاور على image تاني موجود على السيرفر (عشان `docker load` مايكتبش فوقه)، وبعدين `docker load`،
وبيتأكد إن كل image موجود بالـdigest بتاعه، وبينسخ الـrelease لـ`/opt/rag-assistant/releases/<commit>/` (read-only)
ومعاه `release.env`، وبيسجّل الـIDs في `ops/image-ids.txt`. **مش بيلمس `current`، ولا بيشغّل أو يوقّف أي container،
ولا بيمسح أي حاجة.** لو وقف في النص، الـstaging بيفضل في `releases/.incoming-<commit>` عشان تشوفه بإيدك.

`R` من هنا ورايح هو الـrelease اللي اتثبّت دلوقتي (§2.3 بيشغّل الأداة منه، و§2.5–§2.7 بيستخدموه):

```bash
R=/opt/rag-assistant/releases/<commit>
```

`/opt/rag-assistant/config/.env.production` **بتعمله أداة §2.3** من `$R/infrastructure/production/.env.production.example`
(ما تنسخوش بإيدك): القيم اللي الأداة عارفاها بتتكتب (`RAG_SECRETS_DIR`، و`RAG_FRAPPE_SITE`، و`RAG_API_PORT`،
و`RAG_API_AUTHORITY`، و`RAG_GATEWAY_KEY_ID`)، والقيم اللي لازم تيجي منك (`RAG_APP_IMAGE`/`RAG_GATEWAY_IMAGE` بـ`--release-tag`،
و`RAG_API_BIND_IP` بـ`--bind-ip`، و`RAG_BENCH_BASE_URL` بـ`--bench-url`) بتفضل فاضية لحد ما تدّيها للأداة، و`--final`
بيرفض وهي فاضية أو لسه قيمة المثال. `<release-tag>` هو الـtag اللي `build_release.sh` عمله (`<YYYY.MM.DD>-<أول 12 حرف من الـcommit>`،
موجود في `$R/infrastructure/production/release.env`)؛ وعلى أي حال `release.env` بتاع كل release بيغلب `RAG_APP_IMAGE`/`RAG_GATEWAY_IMAGE`
في `dcr`، فالقيمة اللي في `.env.production` ما بتحددش الـimage اللي بيشتغل.
راجع بعدها باقي القيم (مفيهاش أسرار): `RAG_API_BIND_IP` (عنوان الـinterface اللي الـbench بيوصله، مش `0.0.0.0`)، و`RAG_API_PORT`، و`RAG_API_AUTHORITY`،
و`RAG_FRAPPE_SITE`، و`RAG_BENCH_BASE_URL`، و`RAG_GATEWAY_KEY_ID`، و`RAG_EGRESS_SUBNET` و`RAG_BACKEND_SUBNET` (الاتنين
ما يتعارضوش مع `docker network ls` و`ip route`، ولا مع بعض).

### 2.3 الأسرار (بتتولّد على السيرفر بالأداة، ومحدش بيشوفها)

`tools/production/prepare_secrets.py` بيشتغل **على السيرفر نفسه** بـ`python3` بتاع النظام (standard library +
`openssl` بس، من غير `pip install`)، كمستخدم `ragsvc`، فالأسرار عمرها ما بتطلع من السيرفر. بيطبع اسم الملف واسم
المتغير وحالته بس (`created` / `kept` / `rotated` / `imported` / `pending`)، **وعمره ما بيطبع قيمة** (فيه اختبار
بيتأكد إن مفيش ولا 12 حرف من أي سر في الـstdout أو الـstderr). وتقدر تشغّله كذا مرة: أي سر موجود بيفضل زي ما هو
(`kept`)، ومفيش سر بيتغيّر إلا بـ`--rotate` صريح (§8). كل ملف بيطلع `0600`، وكل مجلد `0700`. ولو لقى ملف
مفتوح لحد تاني، أو symlink، أو أسرار مش متطابقة، أو `--site` مختلف عن اللي الـkeyrings مربوطة بيه، أو
`--db-user`/`--db-name` غير اللي `DATABASE_URL` اتبنى بيه، أو شهادة محفوظة منتهية، بيرفض (exit 2) من غير ما يكتب
حاجة: كل تغييرات التشغيل بتتجهّز في الذاكرة وبتتكتب مرة واحدة في الآخر بعد ما كل الفحوص تعدّي، حتى لو فيه
`--rotate`. والشهادة المحفوظة اللي فاضل لها أقل من 30 يوم بتطلع `pending <file>:expiry` (و`--final` بيرجع exit 3).

```bash
P="$R/tools/production/prepare_secrets.py"      # بعد التفعيل (§2.7) نفس الملف موجود في /opt/rag-assistant/current
ARGS=(--site <RAG_FRAPPE_SITE> --api-host <rag-api.example.edu> --out-dir /opt/rag-assistant/secrets
      --env-file /opt/rag-assistant/config/.env.production
      --bench-url https://<bench-host> --bind-ip <RAG_API_BIND_IP> --release-tag <release-tag>)
python3 "$P" "${ARGS[@]}"
```

- `--api-host`: الاسم (أو الـIP) اللي الـbench هيكلّم عليه الـAPI. منه بيتعمل `RAG_API_AUTHORITY`
  (`<api-host>:<--api-port، افتراضي 8443>`)، و`raven_chat_service_url` للـbench، والـSAN بتاع شهادة الـAPI.
- **شهادة الـAPI (O3):** من غير خيارات، الأداة بتعمل CA داخلي وبتوقّع بيه شهادة الـAPI (SAN = `--api-host`)
  وشهادة الـgateway (SAN = `gateway`). ولو عندك شهادة عامة (Let's Encrypt): ضيف
  `--api-cert <fullchain.pem> --api-key <privkey.pem>`، والأداة بتتأكد إن المفتاح بتاعها، وإنها بتغطي
  `--api-host`، وإنها مش منتهية، وبعدين بتستخدمها بدل الداخلية. الـgateway بيفضل على الـCA الداخلي في الحالتين.
  مفتاح Let's Encrypt (`/etc/letsencrypt/live/<host>/privkey.pem`) بيبقى root بس، و`ragsvc` مش هيقدر يقراه
  (الأداة بترفض وبتقول `unreadable by this user`). انسخ الاتنين الأول من غير ما تفتحهم:
  `sudo install -o ragsvc -m 0600 /etc/letsencrypt/live/<host>/{fullchain,privkey}.pem /opt/rag-assistant/tls-in/`
  (مجلد `0700` ملك `ragsvc`)، ومرّر النسخ دي، وامسحها بـ`shred -u` بعد التشغيل. certbot بيجدّد في مكانه بس، مش
  في `files/`: كل تجديد (كل 90 يوم) لازم يتعمل له نفس النسخ و`--api-cert ... --rotate api-tls` (§8).
- **قيم Modal** (`MODAL_PROXY_TOKEN` والـURLs الأربعة في `gateway.env`): من ملفات `prepare2` على جهاز الإدارة
  (`.modal-endpoints.runtime.env` و`.modal-proxy-token.runtime.env`، §9). انقلهم للسيرفر من غير ما تفتحهم، وبعدين:

```bash
python3 "$P" "${ARGS[@]}" --import-env /path/.modal-endpoints.runtime.env --import-env /path/.modal-proxy-token.runtime.env
shred -u /path/.modal-endpoints.runtime.env /path/.modal-proxy-token.runtime.env
```

  الأداة بتاخد الأسماء الخمسة دول بس من الملفات (أي اسم تاني بيتساب)، ومش بتكتب فوق قيمة موجودة إلا بـ`--rotate modal`.
- **التأكيد قبل أي `dc`:** `--final` بيرجع exit 3 ويطبع اسم كل حاجة لسه ناقصة (`pending <file>:<NAME>`) لو أي
  قيمة لازمة فاضية أو لسه قيمة المثال، وexit 0 و`final: ok` لو كله موجود:

```bash
python3 "$P" "${ARGS[@]}" --final
# الـentrypoint بتاع MariaDB بيقرا ملفين الباسورد بعد ما يبقى المستخدم mysql (UID 999). الأداة بتكون كتبت
# DATABASE_URL في app.env قبلها (هي اللي بتقرا الملف)، فالـchown بييجي بعدها. بعد السطر ده أي قراية أو تعديل
# للملفين محتاج sudo (§8)، والأداة نفسها بتشوف إنهم موجودين من غير ما تقراهم.
cd /opt/rag-assistant/secrets
sudo chown 999:999 files/mariadb-root-password files/mariadb-app-password
```

اللي الأداة بتعمله في `/opt/rag-assistant/secrets` (= `RAG_SECRETS_DIR`):

| المسار | المحتوى |
|---|---|
| `app.env`، `gateway.env`، `qdrant.env` | نفس أسماء `secrets.example/` بالظبط (الاختبار بيثبّت ده). passwords وtokens عشوائية (`token_urlsafe(48)`)، و`DATABASE_URL` مبني من `RAG_DB_USER`/`RAG_DB_NAME` ونفس `files/mariadb-app-password`، و`RAVEN_LIBRARY_QDRANT_API_KEY` = `QDRANT__SERVICE__API_KEY`، و`MODEL_GATEWAY_API_KEY` واحد من `GATEWAY_API_KEYS` |
| `files/` | الـCompose secrets: باسوردين MariaDB، و`api-runtime.json` (الـaggregate بتاع الـAPI)، و`gateway-inbound.json`، و`internal-ca.crt`، و`api-tls.{crt,key}`، و`gateway-tls.{crt,key}` |
| `keyrings/` | مصدر الـkeyrings بتوع سيرفرنا (`api-*.json` و`gateway-inbound.json`)؛ `files/` و`bench/` بيتعملوا منه |
| `bench/` | اللي الـbench محتاجه بس (§2.4): `bridge-*.json`، و`site-config.json`، و`ca.crt` (لو شهادة الـAPI داخلية بس) |
| `ca/ca.key` | مفتاح الـCA الداخلي. انقله offline بعد أول تشغيل (§2.4) |
| `optional/` | فاضي؛ `trace-pseudonym.key` بيتحط هنا لو LangSmith شغّال (§11.7) |
| `prepare-secrets.json` | الـsite والـhost ونوع شهادة الـAPI (مفيهوش سر)، عشان التشغيل الجاي يرفض لو اتغيّروا من غير `--rotate` |

**Redis من غير password عن قصد:** `redis` و`auth-replay` على شبكة `backend` الـ`internal` بس، ومن غير ولا port
منشور، والفايروول (§3) بيقفل الـsubnet بتاعها. إضافة `requirepass` محتاجة تعديل في `compose.yml` (الأمر بتاع
الاتنين والـURLs اللي في `x-app-environment` وفي الـgateway) وده برّه P1؛ متسجّل كتحسين.

التحقق من غير طباعة:

```bash
cd /opt/rag-assistant/secrets
for n in DATABASE_URL RAVEN_CHAT_SERVICE_TOKEN RAVEN_CHAT_CURSOR_SECRET RAVEN_BRIDGE_CALLBACK_TOKEN \
         MODEL_GATEWAY_API_KEY RAVEN_LIBRARY_QDRANT_API_KEY; do
  printf '%s %s\n' "$(grep -c "^$n=." app.env)" "$n"; done      # لازم كله 1
stat -c '%a %U %n' *.env files/* keyrings/*                       # 600، ومالكها ragsvc (أو 999 لملفين MariaDB)
```

### 2.4 الـkeyrings والشهادات

🔴 **بوابة الجامعة:** نقل ملفات bench أو دمج الإعدادات أدناه ينتظر §7/G2 وطريقة النشر المعتمدة.
الحظر الحالي على قراءة إعدادات الجامعة ما زال قائمًا؛ كود الدمج التالي للبروفة المحلية أو إجراء لاحق معتمد فقط.
لـPress لا تنسخ إلى filesystem مؤقت؛ المشغّل يحدد التخزين الدائم وطريقة حقن الإعدادات عبر Press أولًا.

- **الـkeyrings (O2 اتقفل):** أداة §2.3 بتعملهم بنفس تقسيمة الـpurposes بتاعة `prepare_service_auth_keyrings.py`،
  مربوطين بـ`--site`، والـkey ids `prod-<purpose>-v<n>`. سيرفرنا بيستخدم `files/api-runtime.json`
  و`files/gateway-inbound.json` بس (`keys-init` بينقلهم للـvolumes، §2.5).
- **ملفات الـbench (`bench/`)** بتتنقل للـbench بس، بقناة آمنة (`scp` لمستخدم الـbench مثلًا)، وما بتفضلش على
  سيرفرنا. بعد النقل: `shred -u /opt/rag-assistant/secrets/bench/*`، وكل تشغيل بعد كده للأداة بـ`--no-bench`
  (من غيره الأداة بتكتبها تاني من `keyrings/`، ودي الطريقة لو احتجتها تاني). عشان كده من هنا ورايح استخدم
  `ARGS_NB` لأي تشغيل مش بيغيّر حاجة على الـbench (`--import-env`، و`--final`، والتدويرات اللي في §8):

```bash
ARGS_NB=("${ARGS[@]}" --no-bench)
```

  **بعد بوابة §7 فقط**، على الـbench غير المُدار (أو stand-in المحلي) كمستخدم الـbench:

```bash
install -d -m 0700 /tmp/rag-bench
```

  ومن جلسة `ragsvc` على DB server، نقل مجموعة bench فقط إلى الوجهة المعتمدة، دون عرض محتواها:

```bash
scp -p /opt/rag-assistant/secrets/bench/* <bench-user>@<bench-host>:/tmp/rag-bench/
```

  بعد backup الـsite (§7 خطوة 1)، كمستخدم الـbench:

```bash
cd <bench-root>
install -d -m 0700 sites/<site>/private/service-auth
install -m 0600 /tmp/rag-bench/bridge-*.json sites/<site>/private/service-auth/
# شهادة عامة فقط، إن اختير CA الداخلي؛ المسار دائم قبل تنظيف الملفات المؤقتة.
if [ -f /tmp/rag-bench/ca.crt ]; then
  install -d -m 0750 config
  install -m 0644 /tmp/rag-bench/ca.crt config/rag-api-ca.crt
fi
# بيدمج القيم في site_config.json من غير ما يطبعها (نفس اللي set-config بيعمله، بس القيم ما بتظهرش في ps)
./env/bin/python - sites/<site>/site_config.json /tmp/rag-bench/site-config.json <<'EOF'
import json, os, sys, tempfile
target, source = sys.argv[1], sys.argv[2]
with open(target) as f: config = json.load(f)
with open(source) as f: update = json.load(f)
config.update(update)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target))
os.fchmod(fd, os.stat(target).st_mode & 0o777)
with os.fdopen(fd, "w") as f: json.dump(config, f, indent=1, sort_keys=True); f.write("\n")
os.replace(tmp, target); print("merged", len(update), "keys")
EOF
shred -u /tmp/rag-bench/*
```

  `site-config.json` فيه: `raven_chat_service_url` و`raven_service_auth_api_authority` (من `--api-host`)،
  و`raven_chat_service_token` و`raven_chat_callback_token` (نفس قيم `app.env`)، و`raven_service_auth_mode signed`،
  و`raven_service_auth_environment production`، و`raven_service_auth_bridge_authority` (من `--bench-url`)، ومسارات
  الـkeyrings الخمسة (الافتراضي `<bench-root>/sites/<site>/private/service-auth/`، بيتغيّر بـ`--bench-root` أو
  `--bench-keyring-dir`). **مش فيه:** `raven_service_auth_replay_redis_url` (Redis مخصّص على الـbench)،
  و`raven_chat_bridge_enabled`؛ ده في §7. المولد يضيف principal العشوائي وسياسة Student record (§11.1). و`bridge-admin.json` بيتنقل بس مش متضبط: الـidentity
  retirement opt-in لوحده (`docs/env-contract.md` §8.1). وبعدها restart لعمليات الـbench (§11.1).
- **CA داخلي:** `ca/ca.key` اتعمل مع الشهادات. بعد أول تشغيل ناجح انقله لمكان offline آمن (مش على السيرفر):
  الأداة مش محتاجاه غير وهي بتوقّع شهادة جديدة (`--rotate gateway-tls`/`api-tls`، §8)، ولو مش موجود ساعتها بترفض
  وبتقول ترجّعه. الشهادات: الـCA 5 سنين، والـleaf 397 يوم (P-256، `serverAuth`).
  **الـCA مقيّد بالأسماء** (`nameConstraints` critical): يقدر يوقّع لـ`gateway` و`--api-host` بس (ولو `--api-host`
  عنوان IP، للعنوان ده بالظبط)، وأي IP تاني ممنوع. يعني حتى لو `ca.key` اتسرق، الشهادة اللي تتعمل بيه لأي اسم
  تاني بيرفضها أي client بيثق في الـCA ده، ومنهم الـbench. الأسماء محفوظة في `prepare-secrets.json` (`ca_names`)،
  فتغيير `--api-host` بعد كده محتاج `--rotate internal-ca` (و`bench/ca.crt` الجديد للـbench).
- **لو شهادة الـAPI داخلية (O3، البديل):** الـbench لازم يثق في `bench/ca.crt`. `REQUESTS_CA_BUNDLE` بيستبدل
  الـCAs كلها لكل طلبات `requests` في الـbench، فالملف لازم يبقى الـroots العامة + الـCA بتاعنا:
  من `<bench-root>` وبعد التأكد من وجود `config/rag-api-ca.crt` المنسوخ أعلاه:
  `test -f config/rag-api-ca.crt && (umask 022; cat "$(./env/bin/python -m certifi)" config/rag-api-ca.crt > config/rag-ca-bundle.pem)`، والمتغير بيتحط في environment
  عمليات الـweb والـworkers (supervisor). **ده تعديل على بيئة الـbench نفسها، ومحتاج موافقة صاحب المشروع قبله**؛
  الشهادة العامة مش محتاجاه.

### 2.5 التجهيز (من غير بناء: الـimages اتعملها load في §2.2)

السيرفر مابيبنيش أي image: الـimages جت من `images.tar`، و`install_release.sh` سجّل الـIDs بتاعتها في
`ops/image-ids.txt` (§6). في **أول تثبيت** `current` لسه مش موجود (بيتعمل في §2.7 بعد الـpreflight)، فـ`dc`
بيشاور مؤقتًا على الـrelease اللي اتثبّت في §2.2 لحد §2.7:

```bash
dc() { dcr "$R" "$@"; }                       # مؤقت؛ §2.7 بيرجّعه لـcurrent
# .env.production عملته أداة §2.3، و--final رجّع final: ok
dc config --quiet && echo compose-ok          # بيتأكد من القيم من غير ما يطبع حاجة
df -h /var/lib/docker                         # لو أقل من 10 GB متاح، وقّف
dc --profile init run --rm keys-init && dc --profile init run --rm originals-init  # كل واحد يخرج 0
dc up -d mariadb-rag redis auth-replay qdrant
dc ps                                                        # الأربعة healthy
dc run --rm qdrant-init                                     # collections وindexes؛ exit code لازم 0
```

### 2.6 الـmigration (أول مرة وكل release فيه revision جديدة)

1. backup بـ`backup.sh --stop-writers --label pre-upgrade` (§5.0؛ أو يدوي §5.1). الـ`--label` بيخلّي الـretention
   ما يمسحهاش أبدًا، لأنها نقطة الرجوع في §6. (أول مرة القاعدة فاضية، وبرضه بنعمله عشان نثبت إن الأمر شغّال.)
   أول مرة `current` لسه مش موجود (§2.7)، فالسكربت بيتشغّل من الـrelease نفسه ومعاه الـcompose بتاعه
   (`release.env` اللي جنبه بيتقري لوحده):
   `RAG_COMPOSE_FILE="$R/infrastructure/production/compose.yml" "$R/tools/production/backup.sh" --stop-writers --label pre-upgrade`.
2. `dc --profile migrate run --rm migrate` (= `alembic upgrade head`).
3. الفحص. Alembic عندنا بيكتب في `rag_alembic_version` (`alembic/env.py` `VERSION_TABLE`)، مش `alembic_version`،
   واسم القاعدة بيتقري من `$MARIADB_DATABASE` جوه الـcontainer (= `RAG_DB_NAME`)، مش مكتوب ثابت:

   ```bash
   dc exec -T mariadb-rag sh -c 'set -eu
umask 077
d=$(mktemp -d)
trap "rm -rf \"$d\"" EXIT
trap "exit 130" HUP INT TERM
pw=$(cat /run/secrets/mariadb_root_password)
case "$pw" in
  ""|*[!A-Za-z0-9_.~+/=-]*) echo "invalid password file" >&2; exit 3 ;;
esac
printf "[client]\nuser=root\npassword=\"%s\"\n" "$pw" > "$d/client.cnf"
pw=
mariadb --defaults-extra-file="$d/client.cnf" -N \
  -e "SELECT version_num FROM \`$MARIADB_DATABASE\`.rag_alembic_version"'
   dc --profile migrate run --rm --no-deps migrate alembic heads     # الاتنين لازم يطلعوا نفس الـrevision
   ```
4. الـAPI عمره ما بيعمل DDL وهو بيقوم؛ الـmigration بتتعمل بالأمر ده بس.

### 2.7 التشغيل

المتغيرات اللي الفحص هنا والفايروول في §3 محتاجينها، من `.env.production` ومن Docker نفسه (مش من الذاكرة).
`BENCH_IP` بيتكتب بإيد صاحب الصلاحية (من T0.7/O4):

```bash
RAG_API_BIND_IP=$(env_value RAG_API_BIND_IP)
RAG_API_PORT=$(env_value RAG_API_PORT)
BENCH_IP=<عنوان سيرفر الـbench>
: "${RAG_API_BIND_IP:?}" "${RAG_API_PORT:?}" "${BENCH_IP:?}"
```

**التفعيل (`current`):** `install_release.sh --activate` بيغيّر `current` بس بعد الـpreflight: إن image الـAPI فيه
بوابة المكتبة (نفس الفحص اللي تحت)، وإن الـAlembic head بتاع الـimage هو اللي في `release-manifest.json`، وإن
`mariadb-rag` الشغّال واقف على نفس الـrevision بالظبط (يعني §2.6 اتعملت). أي فحص يفشل: `current` مابيتغيّرش.
التغيير نفسه rename واحد لـsymlink جديد (atomic)، وبيتسجّل في `ops/activations.log`.

```bash
bash "$R/tools/production/install_release.sh" "$R" --activate
unset -f dc; source ~/.bashrc          # dc يرجع يشاور على current (§2.1)
```

**preflight البوابة (§0، متعرّفة في §2.1):** `library_gate_ready` بيتأكد إن image الـAPI بتاع الـrelease اللي في `current` فيه
بوابة المكتبة اللي بتقبل `production` (B5). release أقدم منها بيعمل crash-loop للـ`api` والـ`dispatcher`، فـ`dc up -d`
مش بيتنفّذ. الكود مش على السيرفر، فالفحص بيتعمل جوه الـimage نفسه (من غير network، وread-only).
ما تشغّلش `dc up -d` لوحده.

```bash
dc up -d gateway                # ينشئ شبكة egress من غير نشر API
```

الآن §3.0–§3.2: timer 300 ثانية ثم firewall **قبل** فتح الـAPI. بعدها مباشرة:

```bash
library_gate_ready && dc up -d   # الـlong-running + qdrant-init (الـapi والـdispatcher والـworker بيستنّوه يخلص بـ0)؛ باقي الـone-shots في profiles
dc ps                   # كله healthy (الـdispatcher والـworker: liveness للـprocess بس)
curl -sk -o /dev/null -w '%{http_code}\n' "https://${RAG_API_BIND_IP}:${RAG_API_PORT}/v1/health/live"   # من السيرفر
```

أكمل §3.3 والتحقق من SSH وH **قبل** إلغاء timer 300 ثانية، ثم §3.4، و§7 في النافذة المعتمدة.

---

## 3. الفايروول (برجوع تلقائي)

الـport بتاع الـAPI منشور على `RAG_API_BIND_IP` بس. Docker بينشر الـports قبل `ufw`، فـ`ufw allow/deny`
**مش كفاية** للـport ده؛ القاعدة بتتحط في chain `DOCKER-USER`. وحماية الـhost من الـcontainers بتاعتنا (MariaDB
الجامعة على `3306` وأي خدمة تانية للعملاء) بتتحط في أول `INPUT`، عشان ما يسبقهاش أي `allow` موجود.

### 3.0 المتغيرات

من **جلسة الأدمن**: أعد تعيين القيم غير السرية المعتمدة في §2.7؛ متغيرات جلسة `ragsvc` لا تنتقل تلقائيًا.
والـsubnets تتقرأ من Docker نفسه، أي الشبكات التي اتعملت فعلًا:

```bash
RAG_API_BIND_IP=<approved-bind-ip>
RAG_API_PORT=<approved-api-port>
BENCH_IP=<approved-bench-source-ip>
BASELINE=/root/rag-baseline-<date>
RAG_EGRESS_SUBNET=$(docker network inspect rag-assistant-egress --format '{{(index .IPAM.Config 0).Subnet}}')
RAG_BACKEND_SUBNET=$(docker network inspect rag-assistant-backend --format '{{(index .IPAM.Config 0).Subnet}}')
: "${RAG_API_BIND_IP:?}" "${RAG_API_PORT:?}" "${BENCH_IP:?}" "${RAG_EGRESS_SUBNET:?}" "${RAG_BACKEND_SUBNET:?}"
# القواعد التلاتة، مكتوبة مرة واحدة: نفس النص بيتضاف في §3.2 وبيتشال في timer الرجوع
API_MATCH="-p tcp -m conntrack --ctdir ORIGINAL --ctorigdst $RAG_API_BIND_IP --ctorigdstport $RAG_API_PORT ! -s $BENCH_IP -j DROP"
EGRESS_MATCH="-s $RAG_EGRESS_SUBNET -m conntrack --ctstate NEW -j DROP"
BACKEND_MATCH="-s $RAG_BACKEND_SUBNET -m conntrack --ctstate NEW -j DROP"
```

- `--ctdir ORIGINAL` لازم: من غيره باكتات الرد من الـcontainer (ليها نفس الـoriginal tuple، والـsource بتاعها
  مش `BENCH_IP`) بتتعمل DROP، والـbench نفسه ما يقدرش يكلّم الـAPI.
- `--ctorigdstport` هو الـport على الـhost قبل الـDNAT، يعني `RAG_API_PORT`، مش port الـcontainer.
- `--ctstate NEW` لازم: الردود على اتصالات الـhost نفسه للـcontainers (الـcurl من السيرفر في §2.7، والـdocker-proxy
  للـport المنشور) بتدخل `INPUT` من نفس الـsubnet، ومن غيره كانت هتتعمل DROP.
- `INPUT -s <subnet> ... -j DROP` بيقفل **كل** اتصال جديد من الـcontainers بتوعنا للـhost نفسه (MariaDB الجامعة وأي
  خدمة تانية). الـcontainers مش محتاجة الـhost في أي حاجة: الـDNS بتاع Docker جوه الـcontainer، والخروج للنت
  (Modal، والـbench، وLangSmith) بيعدّي على `FORWARD` مش `INPUT`. الـbackend `internal` بس الـhost ليه IP على
  الـbridge بتاعه، فبيتقفل هو كمان. **لو T0.7 قال إن الـbench على نفس السيرفر:** وقّف هنا؛ الـcallback ساعتها
  بيعدّي على `INPUT`، ومحتاج استثناء لـport الـbench بس، يتكتب ويتراجع الأول.

### 3.1 قبل أي تعديل: snapshot + timer رجوع

الـtimer يوقف **مشروعنا `rag-assistant` فقط** أولًا، ويتأكد أن كل containers التابعة له متوقفة، ثم يحذف
قواعدنا الثلاث بنصها (`iptables -D`). إذا stop أو التحقق فشل، **تبقى القواعد** ويُسجل failure؛ لا نخفي الفشل.
لا نسترجع snapshot كاملًا: Docker وcontainers العملاء قد يغيّروا قواعدهم خلال 300 ثانية؛ الـsnapshot مرجع فقط.
الـscript التالي root-owned داخل baseline، ويستخدم مسارات Compose صريحة لا functions من جلسة تفاعلية:

```bash
ts=$(date +%Y%m%d-%H%M%S); d="$BASELINE/fw-$ts"
sudo install -d -m 0700 "$d"
sudo cp -a /etc/ufw "$d/ufw"
sudo sh -c "iptables-save > $d/iptables.rules; ip6tables-save > $d/ip6tables.rules"   # مرجع فقط
sudo tee "$d/rollback.sh" >/dev/null <<EOF
#!/bin/sh
set -eu
fail() { printf '%s\n' "\$1" >&2; logger -t rag-fw-rollback "\$1"; exit 1; }
if ! docker compose --project-name rag-assistant \
  --project-directory /opt/rag-assistant/current/infrastructure/production \
  --env-file /opt/rag-assistant/config/.env.production \
  --env-file /opt/rag-assistant/current/infrastructure/production/release.env \
  -f /opt/rag-assistant/current/infrastructure/production/compose.yml stop; then
  fail 'RAG rollback: stop failed; firewall rules retained'
fi
if ! running=\$(docker ps --filter label=com.docker.compose.project=rag-assistant --format '{{.ID}}'); then
  fail 'RAG rollback: verification failed; firewall rules retained'
fi
[ -z "\$running" ] || fail 'RAG rollback: containers still running; firewall rules retained'
iptables -D DOCKER-USER $API_MATCH || fail 'RAG rollback: API rule removal failed'
iptables -D INPUT $EGRESS_MATCH || fail 'RAG rollback: egress rule removal failed'
iptables -D INPUT $BACKEND_MATCH || fail 'RAG rollback: backend rule removal failed'
EOF
sudo chown root:root "$d/rollback.sh"
sudo chmod 0700 "$d/rollback.sh"
sudo systemd-run --on-active=300 --unit=rag-fw-rollback "$d/rollback.sh"
```

الـrollback لا يستخدم `down` ولا يحذف containers أو volumes، ولا يوقف MariaDB الجامعة أو مشروعًا آخر.
لو `systemd-run` غير متاح، توقف وعدّل G2 قبل أي rule. تحقق من timer ومن root ownership قبل §3.2.

### 3.2 القواعد

```bash
sudo iptables -I DOCKER-USER $API_MATCH   # الـAPI: الـbench بس
sudo iptables -I INPUT 1 $EGRESS_MATCH    # أول INPUT: قبل أي allow لـ3306 أو غيره (ufw بياخد أول تطابق)
sudo iptables -I INPUT 1 $BACKEND_MATCH
sudo iptables -S DOCKER-USER | head -3; sudo iptables -S INPUT | head -3     # قواعدنا في الأول
```

(`-I INPUT 1` عن قصد بدل `ufw deny`: `ufw deny` بيتضاف في آخر قواعد ufw، فأي `allow 3306` موجود قبله بيكسب.)

### 3.3 التأكيد، وبعدين إلغاء الرجوع

- **من سيرفر الـbench** (قبل إلغاء الـtimer، إجباري): `curl -sk -o /dev/null -w '%{http_code}' https://<RAG_API_AUTHORITY>/v1/health/live`
  = 200. (`RAG_API_AUTHORITY` فيه الـport بتاع `RAG_API_PORT`.)
- من أي جهاز تاني: `curl -sk -m 5 "https://${RAG_API_BIND_IP}:${RAG_API_PORT}/v1/health/live"` لازم يفشل.
- تحقق من تطابق قواعد INPUT للشبكتين وDOCKER-USER مع §3.0 باستخدام `iptables -C` و`iptables -S`؛
  **لا تعمل nc/mysql/mariadb-admin أو أي probe لمنفذ قاعدة الجامعة**. هذا فحص سياسة الشبكة، وليس اختبار اتصال DB.
- من container `api` اختبر HTTPS للـbench فقط: `dc exec api python -c 'import os,urllib.request; print(urllib.request.urlopen(os.environ["RAVEN_BRIDGE_CALLBACK_URL"].split("/api/", 1)[0] + "/login", timeout=10).status)'`.
- SSH لسه شغّال، و§1.1 زي الـbaseline.
- بعدها بس: `sudo systemctl stop rag-fw-rollback.timer`.

### 3.4 تثبيت القاعدة بعد الـreboot

**لا تعدّل ملفات ufw ولا تعمل ufw reload.** القواعد يعيدها systemd oneshot بعد Docker، قبل فتح API.
بعد نجاح §3.3، اكتب السكربت كأدمن؛ المتغيرات هي القيم المعتمدة في §3.0 (ليست أسرارًا)، والـsnapshot مرجع فقط:

```bash
sudo install -d -m 0750 /opt/rag-assistant/ops
sudo tee /opt/rag-assistant/ops/firewall-apply.sh >/dev/null <<EOF
#!/bin/sh
set -eu
iptables -C DOCKER-USER $API_MATCH 2>/dev/null || iptables -I DOCKER-USER $API_MATCH
iptables -C INPUT $EGRESS_MATCH 2>/dev/null || iptables -I INPUT 1 $EGRESS_MATCH
iptables -C INPUT $BACKEND_MATCH 2>/dev/null || iptables -I INPUT 1 $BACKEND_MATCH
EOF
sudo chmod 0700 /opt/rag-assistant/ops/firewall-apply.sh
sudo chown root:root /opt/rag-assistant/ops/firewall-apply.sh
sudo tee /etc/systemd/system/rag-firewall.service >/dev/null <<'EOF'
[Unit]
Description=Reapply the approved RAG firewall rules only
After=docker.service tailscaled.service
Requires=docker.service
Wants=tailscaled.service
PartOf=docker.service
[Service]
Type=oneshot
ExecStart=/opt/rag-assistant/ops/firewall-apply.sh
RemainAfterExit=yes
[Install]
WantedBy=docker.service
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now rag-firewall.service
sudo systemctl is-active rag-firewall.service
```

`-C || -I` يمنع ازدواج قواعدنا. لا reboot للاختبار: تحقق من unit dependencies ومن القواعد وH.
لـrestart Docker مخطط: أوقف API أولًا، أعد تطبيق القواعد وتحقق منها قبل إتاحته. Docker قد يعيد containers تلقائيًا
قبل اكتمال oneshot. **مانع قبل G2:** يجب اعتماد ضمان ترتيب استعادة firewall قبل نشر API بعد بدء Docker؛
التوثيق الحالي لا يدّعي أنه أغلق هذه النافذة. لا تعالجها بتعديل معماري من غير قرار المالك والمنسق.
الرجوع: disable/stop لـ`rag-firewall.service` ثم `iptables -D` للقواعد الثلاث **بنصها المعتمد فقط**،
وإزالة unit/script الخاصين بنا بعد حفظهما؛ لا تغيير لباقي قواعد النظام. أي تعديل لاحق للقواعد يعيد §3.1–§3.3.

---

## 4. ترقية لـrelease جديد

1. ابنِ bundle جديدًا من commit على جهاز البناء، وانقله، و`install_release.sh` **من غير** `--activate` (§2.2).
   `current` لا يتغير. `R=/opt/rag-assistant/releases/<new-commit>`؛ افحص H.
2. `dc stop api dispatcher library-worker` لإغلاق نافذة الكتابة قبل backup وحتى انتهاء migration والتفعيل.
3. `/opt/rag-assistant/current/tools/production/backup.sh --stop-writers --label pre-upgrade`؛ انسخ backup إلى التخزين
   المعتمد قبل المتابعة. السكربت يعيد فقط الخدمات التي أوقفها هو؛ تأكد أن writers الثلاثة ما زالوا متوقفين.
4. قارن head الجديد بالقديم في **قاعدتنا فقط**؛ لو اختلف: `dcr "$R" --profile migrate run --rm migrate`.
   لا تكرر backup §2.6 ولا تشغل writers بين backup وmigration. قارن head الناتج مع manifest الجديد.
5. `bash "$R/tools/production/install_release.sh" "$R" --activate`؛ ثم `unset -f dc; source ~/.bashrc`.
6. `library_gate_ready && dc up -d` (§2.7)، و`dc ps`، وH؛ firewall المعتمد يظل موجودًا.
7. اترك images/releases القديمة ونقطة pre-upgrade للرجوع. لا prune ولا حذف backup المحفوظ.

---

## 5. الـbackup والـrestore

كل الـbackups في `/opt/rag-assistant/backups/<ts>/`، ومعاها `SHA256SUMS`. انسخها برّه السيرفر بعد كل مرة.

**الطريق الأساسي هو السكربتين** `tools/production/backup.sh` و`tools/production/restore.sh` (§5.0). الأوامر اليدوية
في §5.1 لـ§5.3 بقت احتياطي، لو السكربت مش متاح. الاختبار اللي بيثبّتهم: `test/tools/production/test_backup_restore.py`
(من غير Docker دايمًا، والـround trip الحقيقي على stack تجريبي لما `RAG_BACKUP_LIVE_E2E=1`).

### 5.0 السكربتين (`backup.sh` و`restore.sh`)

**الـbackup** (بيشتغل كـ`ragsvc`، من غير `sudo`):

```bash
/opt/rag-assistant/current/tools/production/backup.sh --keep 14
# قبل migration أو ترقية (§2.6، §4): نسخة متّسقة بين MariaDB وQdrant والملفات.
# بيوقّف api وdispatcher وlibrary-worker لحد ما يخلص، وبيرجّع يشغّلهم (فيه downtime قصير).
# --label بيكتب ملف KEEP جوه الـbackup، فالـretention عمره ما بيمسحه (بيتمسح بالإيد بس، بعد ما يتنسخ برّه).
/opt/rag-assistant/current/tools/production/backup.sh --keep 14 --stop-writers --label pre-upgrade
```

**الاتساق بين المخازن.** `library-worker` هو الوحيد اللي بيكتب في Qdrant (فهرسة، إعادة فهرسة، سحب نسخة). عشان كده
السكربت **دايمًا** بيوقّفه حوالين الـdump والـQdrant snapshots، حتى من غير `--stop-writers`، وبيرجّع يشغّله قبل نسخ
الـvolumes. ده مش بيعمل downtime للطالب (الشات والبحث شغّالين)؛ الفهرسة ومزامنة الـLMS بس بتستنى دقايق (job شغّال
بيتقطع وبيتكمّل بعدين). فـMariaDB وQdrant بيوصفوا نفس اللحظة: مفيش version نشط في القاعدة ونقطه مش موجودة. اللي
مش متّسق في الـbackup اليومي هو الـvolumes بس (الـapi ممكن يكتب ملف خاص جديد بعد الـdump)، وده سبب `--stop-writers`
قبل الترقية. الـmanifest بيسجّل ده في `consistency` (`index-writer-paused` أو `all-writers-stopped`).

بيكتب `/opt/rag-assistant/backups/<YYYYmmddTHHMMSSZ>/` (`0700`)، وفيه:

| الملف | المحتوى |
|---|---|
| `mariadb.sql.gz` | `mariadb-dump --single-transaction` لقاعدتنا بس (`$MARIADB_DATABASE`)، صف في كل `INSERT` |
| `qdrant/<collection>.snapshot` | snapshot لكل collection، بالـAPI الداخلي من جوه container الـ`qdrant` |
| `volumes/library-originals.tar.gz` و`volumes/lms-sync-reports.tar.gz` | الملفات الأصلية وتقارير المزامنة |
| `volumes/<name>.sha256` | SHA-256 لكل ملف جوه الأرشيف (متحسوب من الأرشيف نفسه) |
| `manifest.json` | الـAlembic head، وعدد الصفوف في كل جدول (متعدود من الـdump نفسه، فبيوصف نفس اللحظة)، وعدد النقط في كل collection، وعدد الملفات في كل volume |
| `SHA256SUMS` | لكل الملفات اللي فوق، وبيشتغل مع `sha256sum -c` |

- **مفيش كلمة سر ولا مفتاح في أي command line.** MariaDB بتاخد كلمة السر من option file `0600` بيتكتب جوه الـcontainer
  من الـCompose secret وبيتمسح بعدها. ومفتاح Qdrant هو متغيّر container الـ`qdrant` نفسه، ومش بيوصل للـhost.
- **بيشتغل في `<ts>.partial`**، وبيغيّر الاسم لما كل حاجة تتكتب وتتراجع. يعني أي مجلد من غير `.partial` كامل. ولو فشل،
  بيمسح الـ`.partial` بتاعه هو بس.
- **الـretention (`--keep N`):** بيسيب آخر N backup كامل، وبيمسح الأقدم منهم بس: مجلدات اسمها `<timestamp>` بالظبط، وجواها
  `SHA256SUMS` و`manifest.json`، **ومن غير ملف `KEEP`** (الـbackups اللي اتعملت بـ`--label`). أي حاجة تانية في `backups/`،
  أو برّه المجلد، ما بيلمسهاش. `--prune-only` بيعمل الـretention بس.
- **تشغيلة واحدة في المرة:** بـ`flock` على `backups/.backup.lock`، والـkernel بيفكّه لوحده لو العملية ماتت (SIGKILL، انقطاع
  كهربا، reboot)، فمفيش lock قديم بيوقف الـtimer. وأي `<timestamp>.partial` فضل من تشغيلة اتقطعت بيتمسح في أول التشغيلة
  الجاية (وهي ماسكة الـlock). ولو السكربت وقع بعد ما عمل snapshot جوه Qdrant، بيمسحه من volume الـsnapshots قبل ما يخرج.
- لو المساحة الفاضية أقل من `--min-free-mb` (افتراضي 5120)، بيوقف قبل ما يكتب أي حاجة.
- **الـimages بتاعة الـrelease:** السكربتين بيقروا `release.env` اللي جنب الـcompose (`RAG_RELEASE_ENV`، افتراضيًا جنب
  `RAG_COMPOSE_FILE`) بعد `.env.production`، زي `dcr` (§2.1)، والـhelper container (`tar` للـvolumes) بيستخدم
  `RAG_ALPINE_IMAGE` اللي فيه (الـalias المحلي اللي اتعمله load في §2.2)، فمفيش أي pull من registry.
- **انسخ المجلد برّه السيرفر** بعد كل مرة (مثلًا `rsync` لجهاز الإدارة)، وهو لسه `0700`.

**التحقق من backup من غير ما تلمس أي stack** (مش محتاج Docker):

```bash
/opt/rag-assistant/current/tools/production/restore.sh --verify-only /opt/rag-assistant/backups/<ts>
```

بيتأكد إن كل ملف مطابق لـ`SHA256SUMS` ومفيش ملف زيادة، وإن الـdump كامل، وإن أعداد الصفوف والـAlembic head اللي
بيطلعوا من الـdump، وقوايم الملفات اللي بتطلع من الأرشيفات، مطابقين للـmanifest.

**التحقق الدوري على سيرفر الجامعة = `restore.sh --verify-only` فقط.** لا مشروع Compose ثانٍ هناك:
أسماء volumes/networks في production compose ثابتة؛ تغيير `-p` لا يعزلها. بروفة restore على الجهاز المحلي فقط،
بـoverride وأسماء containers/volumes/networks مختلفة فعلًا: `rag-rehearsal-restore-*`، لا أي اسم يبدأ
`rag-assistant-*` ولا اسم تستخدمه `rag-rehearsal`. مثال الـfixture المنفصل: `test/tools/production/backup-test.compose.yml`.
قبل أول `up` افحص effective compose بعد تطبيق override: استخرج **حقول name وcontainer_name وأسماء volumes/networks فقط**
من `docker compose config --format json` داخل pipe إلى parser؛ ممنوع طباعة config أو environment الكامل أو حفظهما في log.
إن بقي اسم production أو اسم stack الأصل توقف. cleanup يكون بالاسم المحدد للـcontainers والـvolumes التي أنشأتها البروفة
بعد مطابقتها بالقائمة المسجلة؛ لا cleanup عام ولا `down -v` على production compose.
restore فعلي/كارثة أو rollback يحتاج اعتماد G2 صريحًا مستقلًا.

**فرع السيرفر الجديد (خطة DR بعد الموافقة، لا ينفّذ كفحص):** قبل §2.3 استرجع أرشيف الأسرار والإعدادات المشفّر
في §5.4 إلى نفس المسارات والملكية، دون طباعة أو توليد مفاتيح بديلة. ثبّت bundle المطابق للـbackup من غير activate؛
`R=/opt/rag-assistant/releases/<backup-commit>`. لا `current` حتى تنجح الاستعادة:

```bash
dc() { dcr "$R" "$@"; }
dc --profile init run --rm keys-init && dc --profile init run --rm originals-init
dc up -d mariadb-rag qdrant
dc up --no-start --no-deps library-worker
RAG_COMPOSE_FILE="$R/infrastructure/production/compose.yml" "$R/tools/production/restore.sh" /opt/rag-assistant/backups/<ts>
bash "$R/tools/production/install_release.sh" "$R" --activate
unset -f dc; source ~/.bashrc
```

تطابق counts وhead شرط قبل التفعيل. بعده خطوات «بعد الـrestore» أدناه، وgateway ثم firewall قبل إتاحة API.

**فرع stack فاضي موجود بالفعل** (محلي، أو DR مُعتمد): القاعدة بلا جداول والـcollections غائبة/فارغة والـvolumes فارغة:

```bash
dc up -d mariadb-rag qdrant                         # الـdata stores بس، من غير api/dispatcher/library-worker
dc --profile init run --rm keys-init && dc --profile init run --rm originals-init  # exit codes فعلية
dc up --no-start --no-deps library-worker                 # بيعمل volume تقارير المزامنة من غير ما يشغّل حاجة
/opt/rag-assistant/current/tools/production/restore.sh /opt/rag-assistant/backups/<ts>
```

بعد الـrestore، **وقبل ما الـapi يتفتح للطلاب**:

1. **الـAlembic head.** الـreadiness بيقبل الـhead بتاع الـrelease الحالي بس. قارن اللي في الـbackup باللي في الكود:

   ```bash
   python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["mariadb"]["alembic_heads"])' /opt/rag-assistant/backups/<ts>/manifest.json
   dc --profile migrate run --rm --no-deps migrate alembic heads
   ```

   لو مختلفين (الـbackup أقدم من الـrelease): §2.6 خطوة 2 (`dc --profile migrate run --rm migrate`) دلوقتي، قبل `up -d`.
   ولو الـbackup **أحدث** من الـrelease: ارجع للـrelease بتاعه (§6) بدل الـmigration.
2. **المزامنة مع الـLMS (إلزامي).** القاعدة رجعت لحالة الـbackup: أي مورد الـLMS شاله أو عمله unpublish بعد الـbackup
   رجع ظاهر للطلاب، لحد ما المزامنة الجاية تشتغل. فشغّل الـworker لوحده (من غير api ولا dispatcher)، واعمل مزامنة كاملة
   واستنى لحد ما تخلص:

   ```bash
   library_gate_ready && dc up -d library-worker      # بيشغّل اللي محتاجه (gateway، qdrant-init، ...) من غير api/dispatcher
   dc exec library-worker python -m tools.lms_sync run --yes
   dc exec library-worker python -m tools.lms_sync status     # كرّر لحد ما current_jobs تبقى فاضية وآخر job خلص
   ```

   ده بيصرف GPU على Modal للموارد اللي اتغيّرت بس (§11.3). لو المزامنة مقفولة (`RAG_LMS_SYNC_ENABLED=false`)، الخطوة
   دي مش ممكنة: اعرف إن المحتوى هو محتوى لحظة الـbackup، وبلّغ صاحب المشروع قبل ما تفتح.
3. **اللي ما بيرجعش لوحده:** أي ملف خاص الطالب **مسحه** بعد الـbackup رجع موجود، ومفيش مصدر تاني يقول إنه اتمسح. وقت
   الـbackup مكتوب في `manifest.json` (`created_at`)؛ بلّغ صاحب المشروع، والطلاب يمسحوه تاني.
4. `library_gate_ready && dc up -d` (§2.7؛ `qdrant-init` بيلاقي كل حاجة موجودة، ومش بيضيف غير الناقص)، و`dc ps`، و§1.1.

الترتيب: (1) نفس فحص `--verify-only`، (2) فحص الـstack الهدف: `mariadb-rag` و`qdrant` شغّالين، و**`api`/`dispatcher`/`library-worker`
واقفين**، ومفيش data موجودة (أي حاجة غلط = بيوقف قبل ما يكتب أي حاجة)، (3) الـrestore، (4) **التحقق بالـcontent
markers، مش بالحجم:** عدد الصفوف في كل جدول، والـAlembic head، والجداول نفسها بالظبط، والعدد الدقيق لنقط كل collection،
والـSHA-256 لكل ملف اترجع. كلهم لازم يساووا الـmanifest، وإلا بيخرج بـ1.

**لو الـrestore وقع في النص** (مثلًا Qdrant recover فشل بعد ما MariaDB اترجعت): الـstack نص مترجع، والتشغيلة العادية
هترفض لأن القاعدة بقى فيها جداول. السكربت بيطبع في آخر الخطأ الأجزاء اللي اترجعت واتحققت، و**الأمر بالظبط** اللي
بيكمّل الباقي، مثلًا:

```bash
/opt/rag-assistant/current/tools/production/restore.sh --only qdrant,volumes --replace-collections /opt/rag-assistant/backups/<ts>
```

خلّي الـwriters واقفين وشغّله زي ما هو. الـvolume اللي فيه بالظبط ملفات الـbackup (بالـSHA-256) بيتخطّى، فالاستكمال آمن.
الـvolume اللي فيه **جزء** من الملفات بس (الـtar اتقطع) بيترفض: فضّيه بالإيد الأول (بعد ما تتأكد إنه الـvolume الصح)،
وبعدين نفس الأمر.

**الرجوع في نفس الـstack** (§6، مثلًا لـbackup قبل migration): `--only` بيحدد الأجزاء، و`--replace-database` بيعمل
`DROP DATABASE`/`CREATE DATABASE` لقاعدتنا بس (صلاحيات `rag_app` بتفضل)، و`--replace-collections` بيسمح يكتب فوق
collections فيها نقط. الملفات عمرها ما بتترجع فوق ملفات موجودة.

```bash
dc stop api dispatcher library-worker
/opt/rag-assistant/current/tools/production/restore.sh --only mariadb --replace-database /opt/rag-assistant/backups/<ts>
```

**backup يومي (مقترح، مش متفعّل لوحده).** اختار الساعة بعيد عن ساعة الـbackup بتاع العملاء التانيين (من الـcron في
الفحص القرائي T0.7)، عشان ما يبقاش فيه ضغط I/O على السيرفر في نفس الوقت. **الساعة هي الحماية الوحيدة هنا:**
`Nice=` و`IOSchedulingClass=idle` بيأثروا على عملية `backup.sh` على الـhost بس (الـgzip والـSHA-256)، أما الشغل التقيل
(`mariadb-dump`، والـQdrant snapshot، والـ`tar` بتاع الـvolumes) فبيشتغل جوه containers تحت `dockerd`، ومش بيتحدّ بيهم.

```bash
sudo tee /etc/systemd/system/rag-backup.service >/dev/null <<'EOF'
[Unit]
Description=rag-assistant daily backup (tools/production/backup.sh)
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
User=ragsvc
Group=ragsvc
WorkingDirectory=/opt/rag-assistant
ExecStart=/opt/rag-assistant/current/tools/production/backup.sh --keep 14
# Host-side only (gzip, SHA-256); the dump, snapshots and tar run in containers.
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=3h
EOF
sudo tee /etc/systemd/system/rag-backup.timer >/dev/null <<'EOF'
[Unit]
Description=rag-assistant daily backup

[Timer]
OnCalendar=*-*-* 03:30:00
RandomizedDelaySec=15min
Persistent=true

[Install]
WantedBy=timers.target
EOF
sudo systemctl daemon-reload
sudo systemctl start rag-backup.service      # تجربة يدوية أولًا، وبعدين: journalctl -u rag-backup.service
# التفعيل خطوة منفصلة، بموافقة صاحب المشروع:
#   sudo systemctl enable --now rag-backup.timer && systemctl list-timers rag-backup.timer
```

الإيقاف: `sudo systemctl disable --now rag-backup.timer`. الـtimer مش بيمسح غير الـbackups القديمة بتاعتنا (`--keep`)،
ومش بيلمس اللي فيها `KEEP`. والنسخ برّه السيرفر لسه خطوة يدوية.

**المتابعة (مفيش تنبيه أوتوماتيك).** الـbackup اللي بيفشل في صمت أخطر من مفيش backup. بص مرة في اليوم (أو في الفحص
الدوري §1.1):

```bash
systemctl --failed --no-legend | grep rag-backup || echo "rag-backup: no failed run"
journalctl -u rag-backup.service --since "-2 days" --no-pager | tail -n 20
ls -1d /opt/rag-assistant/backups/2*Z | tail -n 1      # آخر backup كامل: لازم يكون من النهارده أو امبارح
```

لو فيه أداة تنبيه على السيرفر، اربطها بـ`OnFailure=` في الـunit؛ مفيش واحدة متفق عليها دلوقتي. الـlock مش بيقعد بعد
عملية ماتت، والـ`.partial` القديم بيتمسح في أول تشغيلة بعدها، فمفيش تنضيف يدوي غير لو `ls` بيقول إن آخر backup قديم:
ساعتها اقرا الـjournal.

### 5.1 MariaDB بتاعتنا (يدوي، احتياطي)

`mariadb-rag.sql.gz` هنا **ليس بصيغة restore.sh**: الاسم مختلف و`--databases` يكتب CREATE DATABASE/USE.
يستعاد بالأمر اليدوي المقابل فقط، على قاعدتنا وبالموافقة المذكورة في §5.0؛ لا يُمرر للسكربت.

```bash
ts=$(date +%Y%m%d-%H%M%S); b=/opt/rag-assistant/backups/$ts; mkdir -p -m 0700 "$b"
dc exec -T mariadb-rag sh -c 'set -eu
umask 077
d=$(mktemp -d)
trap "rm -rf \"$d\"" EXIT
trap "exit 130" HUP INT TERM
pw=$(cat /run/secrets/mariadb_root_password)
case "$pw" in
  ""|*[!A-Za-z0-9_.~+/=-]*) echo "invalid password file" >&2; exit 3 ;;
esac
printf "[client]\nuser=root\npassword=\"%s\"\n" "$pw" > "$d/client.cnf"
pw=
mariadb-dump --defaults-extra-file="$d/client.cnf" \
  --single-transaction --routines --triggers --events --databases "$MARIADB_DATABASE"' | gzip > "$b/mariadb-rag.sql.gz"
gzip -t "$b/mariadb-rag.sql.gz" && (cd "$b" && sha256sum * > SHA256SUMS)
```

**Restore** (بعد إيقاف اللي بيكتب: `dc stop api dispatcher library-worker`):

```bash
gunzip -c "$b/mariadb-rag.sql.gz" | dc exec -T mariadb-rag sh -c \
  'set -eu
umask 077
d=$(mktemp -d)
trap "rm -rf \"$d\"" EXIT
trap "exit 130" HUP INT TERM
pw=$(cat /run/secrets/mariadb_root_password)
case "$pw" in
  ""|*[!A-Za-z0-9_.~+/=-]*) echo "invalid password file" >&2; exit 3 ;;
esac
printf "[client]\nuser=root\npassword=\"%s\"\n" "$pw" > "$d/client.cnf"
pw=
mariadb --defaults-extra-file="$d/client.cnf"'
dc start api dispatcher library-worker
```

### 5.2 Qdrant (snapshots، يدوي، احتياطي)

الـsnapshot بيتعمل بالـAPI بتاع Qdrant من جوه الـapi container (هو اللي عنده المفتاح، ومن غير ما يتطبع):

```bash
dc exec -T api python - <<'EOF'
import json, os, urllib.request
key = os.environ["RAVEN_LIBRARY_QDRANT_API_KEY"]
req = urllib.request.Request("http://qdrant:6333/snapshots", method="POST", headers={"api-key": key})
print(json.load(urllib.request.urlopen(req, timeout=600))["result"]["name"])
EOF
```

ده بيعمل full snapshot في volume `rag-assistant-qdrant-snapshots`. انسخه للـbackup:

```bash
docker run --rm --pull never -v rag-assistant-qdrant-snapshots:/s:ro -v "$b":/out \
  "$(release_value RAG_ALPINE_IMAGE)" \
  sh -c 'cp /s/*.snapshot /out/'
```

**Restore:** وقّف `qdrant` والخدمات اللي بتقرا منه، وارجع بالـsnapshot بـ`--snapshot` عند تشغيل Qdrant أو بالـAPI
(`PUT /collections/<name>/snapshots/recover`)، حسب توثيق Qdrant للإصدار `v1.13.6`. البديل الأبسط: الـcollections
ممكن تتبني تاني من الملفات الأصلية بإعادة الفهرسة (تكلفة embedding على Modal).

### 5.3 الملفات الأصلية (يدوي، احتياطي)

```bash
docker run --rm --pull never -v rag-assistant-library-originals:/o:ro -v "$b":/out \
  "$(release_value RAG_ALPINE_IMAGE)" \
  tar -C /o -czf /out/library-originals.tar.gz .
```

Restore: نفس الأمر بالعكس (`tar -xzf`) في volume فاضي، وبعدين `dc --profile init run --rm originals-init` عشان الملكية.

### 5.4 الأسرار والإعدادات

`tar` لـ`/opt/rag-assistant/secrets` و`config` بيتشفّر (مثلًا `age` أو `gpg`) قبل ما يطلع من السيرفر. **ما يتنسخش
مفتوح.**

### 5.5 إعادة بناء Qdrant (`qdrant_rebuild.sh`، release 2026-11-08)

مرة واحدة، قبل إعادة الفهرسة الكاملة (B8). بتمسح الـcollections الأربعة (الـhybrid الاتنين، والـdense-v1
الاتنين `university_materials`/`student_materials` اللي اتشالوا من الكود في D1) وبترجّع الـhybrid فاضيين بـ`qdrant-init`.
الأداة بترفض لو الـbackup مش سليم، أو ناقص collection، أو عدد النقط فيه مختلف عن الحالي، أو فيه writer شغّال.

```bash
dc stop api dispatcher raven-inbox library-worker
B=$(tools/production/backup.sh --label pre-qdrant-rebuild | tail -n1)
tools/production/qdrant_rebuild.sh --backup "$B"          # بيتحقق ويطبع الخطة بس
tools/production/qdrant_rebuild.sh --backup "$B" --yes    # التنفيذ + التحقق (hybrid = 0 نقطة، dense مش موجودة)
library_gate_ready && dc up -d api dispatcher raven-inbox library-worker
```

الرجوع: `tools/production/restore.sh --only qdrant --replace-collections "$B"` (والـwriters واقفين).

---

## 6. الرجوع لنسخة سابقة

الـrelease القديم لسه متثبّت في `releases/<old-commit>` ومعاه `release.env` بتاعه (tags الـimages القديمة)، والـimages
لسه موجودة (IDs في `ops/image-ids.txt`، وآخر تفعيل في `ops/activations.log`). فمفيش حاجة تتعدّل في `.env.production`.

🔴 **تحذير:** الرجوع الفعلي يستبدل حالة **قاعدتنا وQdrant معًا** بنقطة pre-upgrade، ولا يمس قاعدة الجامعة.
على السيرفر لا ينفّذ إلا كخطة rollback معتمدة ضمن G2؛ بروفة هذا السيناريو كاملة محليًا في Phase B.

1. `dc stop api dispatcher library-worker`؛ لا writers أثناء الاستعادة/التفعيل.
2. `/opt/rag-assistant/current/tools/production/restore.sh --only mariadb,qdrant --replace-database --replace-collections <pre-upgrade>`.
   يلزم المخزنان معًا حتى إن لم تتغير schema: قد يكون release الجديد حذف نقاط نسخ قديمة من Qdrant.
3. `O=/opt/rag-assistant/releases/<old-commit>`، ثم `bash "$O/tools/production/install_release.sh" "$O" --activate`.
   تحقق counts/head يسبق التفعيل، والـinstaller يفحص head القديم. لو رفض لا تتجاوز الفحص.
4. `unset -f dc; source ~/.bashrc`؛ **لا migrate أثناء الرجوع** ولا تشغيل خطوة §5.0 «بعد الـrestore» رقم 1.
5. نفّذ §5.0 «بعد الـrestore» الخطوتين 2 و3 فقط: **المزامنة مع الـLMS** قبل الطلاب، ومعالجة الملفات الخاصة
   التي حُذفت بعد backup (قد عادت). إن لزم GPU تأكد من موافقته وحدوده أولًا؛ لا تفتح قبل قرار المالك عند تعذر المزامنة.
6. `library_gate_ready && dc up -d` (§2.7)، و`dc ps`، وH.

**إيقاف كامل بأمان (من غير مسح أي data):** `dc down` (من غير `-v`؛ الـvolumes بتفضل). **ممنوع `dc down -v`.**

---

## 7. تثبيت الـbridge على سيرفر الـbench

الـbridge app مستقل (`raven_chat_bridge`، تحت `infrastructure/frappe_raven_chat_bridge/`)، والجامعة موافقة عليه.
**مفيش patches على Raven في الـMVP.**

**بوابة H1 قبل إتاحة المساعد:** أكد من واجهة Website Settings المرئية للمشغّل المعتمد أن التسجيل العام مقفول،
أو سجّل تأكيدًا صريحًا مؤرخًا من مشغّل الجامعة. لا SQL ولا قراءة site config ولا `bench show-config` لهذا الفحص.
إن كانت الحالة مجهولة أو التسجيل مفتوحًا، توقف للتقييم الصريح؛ لا تغيّر إعداد signup. لا تجمع بيانات الطلاب.
`prepare_secrets.py` يولّد `RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=true` في `app.env` و
`raven_chat_bridge_require_student_record=true` في bundle؛ الدليل الموقّع `has_student_record` لازم للطالب حتى لو لديه
LMS Enrollment فقط، دون اشتراط Program Enrollment. غياب الدليل لا يمنح الوصول؛ moderator لا يحتاج Student record.
`false` الصريح اختيار توافق محلي للـruntime فقط؛ مولّد الإنتاج يرفضه ويرفض القيم المشوهة أو duplicate قبل أي كتابة.

**بوابة Press قبل أي أمر أدناه:** الـbench الجامعي داخل Docker وقد يديره Frappe Press. قبل G2 نتحقق قراءة فقط
من service/user الخاص بالـagent وlabels محددة للـcontainer ومالك النشر، من دون environment dump أو ملفات site config.
المالك يحدد مشغّل Press. إن كان Press يديره، هذه الأوامر اليدوية **مقفولة**: app والـwheel والـworker وإعدادات TLS
تدخل في bench group/image والتخزين الدائم عبر مسار Press الذي يعتمده المشغّل؛ `get-app` داخل container قد يضيع عند rebuild.
لا نستنتج طريقة Press ولا ننفّذها الآن. الأوامر التالية للـstand-in المحلي، أو bench تأكد أنه غير مُدار مع موافقة G2
ونافذة الجامعة. تشمل البوابة §2.4 و§11.1 وأي `set-config` أو restart.


1. **backup للـsite قبل أي حاجة:**
   `bench --site <site> backup --with-files`، واتأكد إن الملفات اتعملت في `sites/<site>/private/backups/`.
2. الـdependency بتاعة التوقيع: `bench pip install <raven_service_auth wheel>` (من `tools/dev/build_raven_offline_wheels.sh`).
3. `bench get-app <repo-url-or-path-of-the-bridge-app>` (أو `pip install -e apps/raven_chat_bridge` + سطر في `sites/apps.txt` زي `bootstrap.sh`).
4. طبّق merge §2.4 المعتمد دون عرض القيم: كل tokens والـauthorities والـkeyrings اتضبطت هناك.
   **لا تمرر tokens بـ`set-config`** حتى لا تظهر في `ps` أو history. هنا فقط:
   `bench --site <site> set-config --parse raven_chat_bridge_enabled true`، وإعداد
   `raven_service_auth_replay_redis_url` غير السري (Redis مخصص للـreplay، لا cache)، والـprincipal في §11.1.
   **ممنوع** `raven_service_auth_allow_insecure_same_host_http`. لا تقرأ إعدادات الجامعة للتحقق؛ استخدم فحص round-trip المعتمد.

5. `bench --site <site> install-app raven_chat_bridge`.
6. worker للـqueue `ai_chat`: `infrastructure/frappe_raven_chat_bridge/deploy/ai_chat_worker.conf` في supervisor،
   شغّل `supervisorctl reread` للمراجعة فقط؛ إن ظهر أي تغيير خارج برنامجنا **توقف** ولا تطبّق تحديثًا.
   بعدها `supervisorctl update frappe-raven-ai-chat-worker` فقط (الاسم من `[program:frappe-raven-ai-chat-worker]`
   في ملف الـworker). لا `supervisorctl update` بلا اسم لأنه قد يعيد تشغيل خدمات جامعة أخرى.
7. بعد كل إعدادات `set-config` والـmerge: `bench restart` في النافذة المعتمدة فقط، ثم round-trip موقع وH على السيرفرين.

**أثره على الـbench (عشان يبقى معروف ومكتوب):**
- custom fields على DocTypes بتاعة Raven (`after_install`/`after_migrate` في `provisioning.py`)، يعني جداول الـsite
  بتاع الجامعة بتتغيّر بإضافة أعمدة.
- `doc_events` على `Raven Message` و`Raven Channel` و`User` (`after_delete`، وده مقفول إلا لو اتفعّل صراحة).
- `scheduler_events` كل 5 دقايق (`reconcile_pending_handoffs`)، وبيبص على رسايل البوت بس.
- زرار المساعد في صفحات الـLMS (`after_request`).
- worker جديد على الـqueue `ai_chat`.

**L2:** سحب الأدوار عند uninstall أصبح opt-in مستقلًا: `raven_chat_bridge_revoke_student_access_on_uninstall`
بـJSON `true` صريح؛ افتراضيًا off، وغيابه يترك Has Role كما هو. كل cleanup يتطلب سياق
`uninstall-app` المؤكد و`dry_run is False`؛ dry-run أو غياب السياق لا يكتب شيئًا. هذا لا يمنح إذن uninstall الجامعة.

**الرجوع:** `uninstall-app` في Frappe 16 **لا يزيل** Custom Fields أو الأعمدة الثمانية أو البوت.
الرجوع الكامل يحتاج backup الخطوة 1 وطريقة restore يعتمدها مشغّل الجامعة/Press؛ لا SQL مباشر منا.
إزالة worker أو uninstall/restart ليست قراءة: لا تنفّذ خارج G2 والنافذة المعتمدة.

---

## 8. تدوير المفاتيح

القاعدة: **المفتاح الجديد يتضاف الأول، وبعدين الاستخدام يتحوّل، وبعدين القديم يتشال.** التدوير بنفس أداة §2.3
بنفس `ARGS` + `--rotate <مجموعة>` (ممكن كذا مجموعة بفاصلة)، والأداة بتغيّر المجموعة دي بس وبتسيب الباقي `kept`.
وبعد كل تغيير في `files/`: `dc --profile init run --rm keys-init`، وبعدين restart للخدمة اللي بتستخدمه.
التدويرات اللي بتغيّر حاجة على الـbench (`service-auth`، و`chat-service-token`، و`callback-token`، و`internal-ca`،
و`api-tls`) بترفض مع `--no-bench`: شغّلها من غيره، وانقل `bench/` تاني (§2.4).

```bash
python3 "$P" "${ARGS_NB[@]}" --rotate gateway-api-key                 # مش بيغيّر حاجة على الـbench: ARGS_NB (§2.4)
python3 "$P" "${ARGS[@]}" --rotate service-auth --retire-after-hours 24  # بيغيّر الـbench: ARGS، وانقل bench/ تاني
```

القاعدة: التدويرات اللي في الجملة اللي فوق (اللي بتغيّر الـbench) بـ`ARGS`، وأي تدوير تاني (`gateway-api-key`،
`cursor-secret`، `qdrant-api-key`، `gateway-tls`، `modal`) بـ`ARGS_NB`، عشان الأداة ما ترجعش تكتب `bench/` على السيرفر.

| المفتاح | الطريقة |
|---|---|
| keyrings الـservice auth | `--rotate service-auth`: لكل purpose مفتاح جديد `prod-<purpose>-v<n+1>` `active`، والقديم بيبقى `retiring` لمدة `--retire-after-hours` (افتراضي 24): بيتقبل في التحقق بس ومش بيوقّع. `RAG_GATEWAY_KEY_ID` بيتحدّث لوحده. بعدها: `keys-init` و`dc up -d gateway api dispatcher library-worker`، وانقل `bench/bridge-*.json` للـbench في نفس الوقت (الطرفين بيقبلوا القديم لحد ما يتشال، بس الطرف اللي اتحدّث بيوقّع بالجديد، فالطلبات للطرف التاني بتترفض لحد ما يتحدّث؛ الـbridge بيعيد المحاولة كل 5 دقايق). تدوير بعد انتهاء المدة بيشيل القديم. الملفات بتتقري تاني لما الـmtime يتغيّر (كل 30 ث تقريبًا) |
| `GATEWAY_API_KEYS` / `MODEL_GATEWAY_API_KEY` | `--rotate gateway-api-key`: `GATEWAY_API_KEYS` = الجديد + اللي قبله، و`MODEL_GATEWAY_API_KEY` = الجديد. `keys-init` مش لازم؛ `dc up -d gateway` الأول، وبعدين `dc up -d api dispatcher library-worker`. التدوير الجاي بيشيل الأقدم |
| `RAVEN_CHAT_SERVICE_TOKEN` / `RAVEN_BRIDGE_CALLBACK_TOKEN` | `--rotate chat-service-token,callback-token`: `app.env` و`bench/site-config.json` مع بعض، و`dc up -d api dispatcher library-worker` ودمج `site-config.json` على الـbench (§2.4) في نفس الوقت (فيه ثواني ممكن طلبات تترفض؛ الـbridge بيعيد المحاولة كل 5 دقايق) |
| `RAVEN_CHAT_CURSOR_SECRET` | `--rotate cursor-secret`، و`dc up -d api`؛ الـcursors القديمة بس اللي بتبطل |
| Qdrant API key | `--rotate qdrant-api-key` (`qdrant.env` و`app.env` بنفس القيمة)، و`dc up -d qdrant api dispatcher library-worker` |
| اسم `RAG_DB_USER`/`RAG_DB_NAME` | الأداة بترفض تغييرهم بعد ما `DATABASE_URL` يتبني (MariaDB بيعمل اليوزر والقاعدة في أول تشغيل بس). التغيير يدوي: `CREATE USER`/`CREATE DATABASE` و`GRANT` جوه `mariadb-rag`، وبعدين `DATABASE_URL` في `app.env` والقيمتين في `.env.production` بنفس الأسماء |
| كلمة سر `<RAG_DB_USER>` في MariaDB | **مش بالأداة** (لازم `ALTER USER` جوه القاعدة الشغّالة الأول): `ALTER USER '<RAG_DB_USER>'@'%' IDENTIFIED BY ...` من جوه `mariadb-rag` (من الملف، من غير عرض)، وبعدين `DATABASE_URL` في `app.env` و`files/mariadb-app-password` (الملف ده ملك UID 999 من §2.3، فتعديله بـ`sudo`، ومن غير ما القيمة تظهر)، وrestart للتطبيق |
| `MODAL_PROXY_TOKEN` والـURLs | من Modal / `prepare2` على جهاز الإدارة (§9)، و`python3 "$P" "${ARGS_NB[@]}" --import-env <الملفين> --rotate modal`، و`dc up -d gateway` |
| شهادات TLS | الـgateway: `--rotate gateway-tls` قبل انتهاء الـ397 يوم. الـAPI الداخلية: `--rotate api-tls` (ولو `--api-host` اتغيّر لازم). الاتنين محتاجين `ca/ca.key` يرجع من الـoffline الأول. الـCA نفسه: `--rotate internal-ca` (بيطلّع شهادتين جديدتين و`bench/ca.crt` جديد للـbench). شهادة عامة جديدة: `--api-cert ... --api-key ... --rotate api-tls`. بعدها `keys-init` و`dc restart gateway api dispatcher library-worker`؛ محتوى volume يتغير دون تغيير compose hash، فلا يكفي `up -d` لإعادة تحميل TLS |
| `LANGSMITH_API_KEY` | من LangSmith، و`langsmith.env`، و`dc up -d api dispatcher library-worker` |

## 9. إيقاف Modal في الطوارئ (الفلوس)

Modal بيحاسب بالثانية. الحماية الوحيدة للفلوس هي **الـbudget في Modal dashboard** (Billing → Budgets)، ولازم
يكون متحط قبل أول تشغيل.

1. **أسرع حاجة على سيرفرنا:** `dc stop gateway` (مفيش أي نداء يطلع لـModal؛ الطلاب بياخدوا رسالة فشل).
2. **إيقاف الـapp نفسه** (من جهاز الإدارة اللي عليه Modal CLI والـcredentials، مش من سيرفر الجامعة):
   `modal app stop rag-query-path-inference`
3. **الفحص:** `.venv/bin/python tools/check_modal_runtime_cost.py`
   - `0` = مفيش حاجة شغّالة. `1` = تحذير، اقرأه.
   - **`2` معناها "ما قدرش يبص"، مش "تمام".** ممكن يكون فيه container بيحاسب دلوقتي. صلّح السبب (credentials،
     الشبكة، الـCLI) وأعد الفحص لحد ما يطلع `0`.
4. الرجوع: `prepare2` بس (`python -m scr.gpu_modal.prepare2 run --yes`)، عشان الـscale-to-zero يفضل متضبط.
   **ممنوع** `modal deploy` يدوي.

---

## 10. اللي الـcompose ده بيعمله (ملخّص للمراجعة)

- **الـservices:** `api` (`RAG_RUN_MODE=api`، TLS على 8443 جوه الـcontainer، والوحيد اللي ليه port: `RAG_API_PORT` على `RAG_API_BIND_IP`)، و`dispatcher` (`job-dispatcher`)،
  و`library-worker` (`library-worker`)، و`gateway` (`GATEWAY_ENVIRONMENT=production`، TLS داخلي)، و`mariadb-rag`،
  و`redis` (locks وstreams)، و`auth-replay` (Redis بـAOF و`noeviction`)، و`qdrant` (بـAPI key). والـone-shots:
  `keys-init` و`originals-init` (profile `init`)، و`migrate` (profile `migrate`)، و`qdrant-init` من غير profile:
  بيشتغل مع كل `dc up -d` (create-if-absent، من غير delete)، والـ`api` والـ`dispatcher` والـ`library-worker`
  مش بيقوموا غير لما يخلص بنجاح، لأن `verify_ready` بيرفض لحد ما كل الـpayload indexes تبقى موجودة
  (`lesson_ref` و`component` من `20261017`). الـ`migrate` عمره ما بيبقى dependency (لازم backup قبله، §2.6).
- **سياسة البحث:** نفس قيم `library.hybrid.policy.activate.compose.yml` حرفيًا: hybrid، والـrerank على أحسن 20،
  و5 بيوصلوا للموديل، وكل واحد منهم معاه الـchunk اللي قبله واللي بعده (`RERANK_CANDIDATES=20`؛
  `RAVEN_LIBRARY_RERANK_KEEP` افتراضيه 5 في الكود و`NEIGHBOR_SEEDS` بيتبعه، ومش متحطين في الـcompose). `RAVEN_LIBRARY_NEIGHBORS_ENABLED` اتلغى ومش متضبط (لو `true` الـprocess بيرفض يقوم).
- **مصدر المكتبة:** المزامنة من الـLMS شغالة افتراضيًا (`RAG_LMS_SYNC_ENABLED` لو مش متحط = `true`، ولازم
  `RAVEN_LMS_SYNC_PRINCIPAL` في `app.env`)، والرفع اليدوي مقفول افتراضيًا (`RAG_LIBRARY_MANUAL_UPLOAD_ENABLED` = `false`، §11.6).
- **الشبكات:** `backend` (`internal: true`، كل الـdata stores هنا بس)، و`egress` (الـgateway لـModal، والـapi
  والـdispatcher والـworker للـbench وLangSmith).
- **الحماية:** `no-new-privileges`، و`cap_drop: ALL` في كل container (MariaDB والـone-shots بياخدوا الـcaps
  اللي الـentrypoint محتاجها بس)، و`read_only` + `tmpfs` للـapi والـdispatcher والـgateway، والـimages الخارجية
  بالـdigest.
- **الـhealthchecks:** الـapi والـgateway بـHTTPS على loopback، وMariaDB بـ`healthcheck.sh`، وRedis بـ`PING`،
  وQdrant بـ`/healthz`. الـdispatcher والـworker مالهمش HTTP، فالـhealthcheck بيثبت إن الـprocess عايش بس.

---

## 11. تشغيل مزامنة الـLMS

**المصدر الأساسي للمكتبة هو المزامنة من الـLMS، والرفع اليدوي مسار احتياطي مقفول افتراضيًا** (قرار صاحب
المشروع 2026-10-13: «خلي الأساسي هو المزامنة من الـLMS مش إن حد يرفع»). يعني في الإنتاج: المزامنة شغالة لوحدها
من غير ما حد يعمل حاجة، ورفع الملفات بالإيد (رفع المشرف، ورابط الويب، والـreindex اليدوي، ورفع الطالب لملفاته
الخاصة) بيرجع `503 manual_upload_disabled` لحد ما تفتحه مؤقتًا (§11.6).

المزامنة بتقرا الكورسات والدروس والملفات من الـLMS (عن طريق الـbridge، بطلبات موقّعة بس) وبتحطها في المكتبة.
بتشتغل جوه `library-worker` نفسه (`python -m scr.integrations.lms_sync_app` = الـworker العادي + المزامنة)، ومفيش
service جديدة. مفتاح واحد بيشغّلها أو بيوقفها في الـAPI والـworker مع بعض: `RAVEN_LMS_SYNC_ENABLED`
(في `x-app-environment`، من `RAG_LMS_SYNC_ENABLED` في `.env.production`؛ **لو مش متحط = `true`**). وهي شغالة
لازم `RAVEN_LMS_SYNC_PRINCIPAL` في `app.env` يبقى متظبط صح: من غيره (أو لو شكله غلط) الـ`library-worker` بيرفض يقوم وبيقول اسم
المتغير في الـlog من غير القيمة (fail-closed، مش مزامنة ساكتة مبتعملش حاجة). لو لسه الـbench مش جاهز (§11.1)،
اقفلها صراحةً بـ`RAG_LMS_SYNC_ENABLED=false` لحد ما يجهز.

### 11.1 على الـbench (`site_config.json`)

بعد بوابة Press/G2 في §7 وبنفس backup، أداة `prepare_secrets.py` تكتب
`raven_chat_bridge_lms_sync_principal` في bundle من **نفس** `RAVEN_LMS_SYNC_PRINCIPAL` في `app.env`؛
طبّق bundle بالطريقة المعتمدة في §2.4 دون عرض القيمة أو استبدالها باسم ثابت.
تكتب كذلك `raven_chat_bridge_require_student_record=true`. عنوان `raven_chat_service_url` مكتوب في bundle بالفعل.

```bash
bench --site <site> set-config --parse raven_chat_bridge_enabled true
```

- principal الجديد `rag-lms-sync-<random>@service.invalid`، حيث random من 16 bytes؛ يتولد عند الغياب أو placeholder
  فارغ واحد غير exported ثم يبقى ثابتًا. الفراغ في مثال `app.env` مدعوم؛ الفراغ في سياسة H1 يُرفض.
  label custom صحيح موجود في `app.env` يُحفظ كاختيار operator، ولا يعني هذا أننا أثبتنا عشوائيته.
- القيمة القديمة الثابتة أو malformed أو duplicate تُرفض قبل إنشاء مجلدات أو توليد مفاتيح. وجود
  `RAG_LMS_SYNC_PRINCIPAL` في `.env.production` يُرفض أيضًا حتى لو قيمته فارغة؛ لا مصادر مزدوجة ولا migration صامتة.
- **migration صريح لاحق:** بعد موافقة المنسق للبروفة (وG2 للجامعة)، أوقف writers المعتمدين، واحفظ snapshot خاصًا
  دون عرض القيم؛ أزل legacy key من `.env.production`. إن كانت قيمة `app.env` legacy/غير صالحة، أزلها بالقرار نفسه.
  أعد المولد ثم طبّق bundle المعتمد على الطرف الآخر وأعد تشغيل خدماتنا/bench في النافذة المقررة، وتحقق signed round-trip.
  لا تنفّذ هذا migration ضمن Phase A أو لتجاوز رفض المولد خلسة؛ لا تُقرأ إعدادات الجامعة لهذه العملية دون إذن مستقل.
- `raven_chat_bridge_enabled` لازم يبقى JSON `true` (بـ`--parse`). إشعارات الـLMS (`lms_sync_notify`) بتشترط
  `is True` بالظبط، فـ`1` أو `"1"` بيشغّل الشات بس ويقفل الإشعارات من غير أي رسالة.
- `raven_chat_service_url`: عنوان الـAPI زي §7 (الإشعار بيروح على `<url>/v1/admin/lms-sync/notify`).
- `raven_service_auth_stream_keyring_file` لازم يبقى متضبط (مسار `bridge-stream.json`) **حتى والـstreaming مقفول**:
  الـbridge بيقرا كل مسارات الـkeyrings مع بعض قبل أي طلب موقّع، ومن غيره كل قراءة LMS بترجع 403 من غير سبب
  ظاهر (اتلقى في T17).
- **بعد أي `set-config` لازم restart لعمليات الـbench** (`bench restart`، أو `supervisorctl restart` للـweb والـworkers):
  الـweb process اللي شغّال بيفضل على الإعدادات القديمة (اتلقى في T17: القراءة فضلت 403 لحد الـrestart). الـrestart
  ده انقطاع ثواني على الـbench، فبيتعمل في نفس ميعاد تثبيت الـbridge (§7).

### 11.2 على سيرفرنا (`.env.production`)

تحقق من أسماء إعدادات interval/enabled في `.env.production` دون طباعة أي ملف أسرار:

```bash
grep -c '^RAG_LMS_SYNC_ENABLED=' /opt/rag-assistant/config/.env.production
grep -c '^RAG_LMS_SYNC_INTERVAL_SECONDS=' /opt/rag-assistant/config/.env.production
```

- `RAVEN_LMS_SYNC_PRINCIPAL` و`RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD` مصدرهما `secrets/app.env` فقط؛
  Compose لا يضع override عليهما. الـAPI والـworker يستخدمان principal نفسه، وغيابه يرفض المزامنة.
- `RAG_LMS_SYNC_INTERVAL_SECONDS` (افتراضي `86400` = فحص واحد يوميًا، قرار المالك 2026-11-04، من 300 لـ604800؛ والـpoller كل 60 ثانية مقفول، `RAG_LMS_CHANGE_POLL_ENABLED=false`): كل قد إيه مزامنة كاملة، عشان التغييرات اللي
  ما بتطلعش إشعار (ترتيب الدروس، مسح chapter).
  المزامنة الكاملة اللي ما لقتش تغيير **ما بتعملش ولا نداء GPU** (اتقاس في بروفة P5: `paid_call` = 0)، فالـinterval ده مش بيصحّي Modal لوحده؛ الـGPU بيتصرف بس على الموارد اللي اتغيرت.
- `RAG_LMS_SYNC_ENABLED=true` (ده الافتراضي لو السطر مش موجود)، وبعدين:

```bash
dc config --quiet && library_gate_ready && dc up -d api library-worker
dc ps api library-worker            # healthy
dc logs --since 5m library-worker   # لو الـprincipal غلط أو ناقص الـworker بيرفض يقوم وبيقول اسم المتغير (من غير القيمة)
```

الـworker بيقرا نفس `RAVEN_BRIDGE_CALLBACK_URL` والـkeyring (`native-read`) و`RAVEN_BRIDGE_CALLBACK_TOKEN` (`app.env`)
اللي باقي نداءات الـbridge بتستخدمها؛ مفيش سر جديد.

### 11.3 التحميل الأول

أول ما الـworker يقوم والمفتاح `true`، بيحط مزامنة كاملة في الطابور لوحده (مفيش مزامنة قبل كده)، وبعدين كل
`RAG_LMS_SYNC_INTERVAL_SECONDS`. عشان تشغّل التحميل الأول بإيدك وتتابعه، استخدم `tools/lms_sync` (جوه الـimage
من M13)، من جوه الـcontainer عشان تاخد نفس الإعدادات. وده نفسه «المزامنة الفورية» لما الـLMS يتغير ومش عايز تستنى
المزامنة اليومية. الأداة بتقرا الـLMS بحساب الخدمة عن طريق REST بس، وبترفض أي وضع غير `RAVEN_INTEGRATION_MODE=rest`.
مفيش أي bridge، وده قرار المالك في 2026-11-04.

```bash
dc exec library-worker python -m tools.lms_sync plan          # قراءة بس من الـLMS: أعداد وتقدير (من غير DB ولا GPU)
dc exec library-worker python -m tools.lms_sync run --yes     # بيحط job مزامنة كاملة دلوقتي (بيصرف GPU عن طريق الـworker)
dc exec library-worker python -m tools.lms_sync status        # الـjob الحالي وآخر job خلص، والموارد حسب الحالة
dc exec library-worker python -m tools.lms_sync report        # الصفحات المقبولة والمتسابة لكل مورد + ملف عينات 0600
# بعد تصحيح سبب رفض الاستخراج ومراجعة التقرير وموافقة GPU:
dc exec library-worker python -m tools.lms_sync run --retry-needs-review --yes
```

- التقارير بتتكتب في `RAVEN_LMS_SYNC_REPORT_DIR` = `/var/lib/raven-lms-sync` (volume `rag-assistant-lms-sync-reports`،
  0700 ملك appuser، ملفات 0600)، مش جوه `/app` (ملك root في الـimage). ملف `report-*-chunk-samples.json` فيه نص من
  الـLMS للمراجعة البشرية بس: ما تطبعهوش في log ولا تنقله برّه السيرفر.
- `run` من غير `--yes` بيرفض (exit 2). بعد ما الـjob يتحط، الـid بتاعه بيتطبع الأول؛ لو الإيصال ما اتكتبش بيرجع
  exit 4، ومعناه إن الـjob **اتحط فعلًا** والـworker هيشغّله، فتابعه بـ`status` وما تعيدش `run`.
- مورد `needs_review` (استخراج اترفض) بيظهر في `report` بـ`"manifest": "not_recorded"`: صفحات المحاولة المرفوضة
  مش متسجلة في الـDB، فشوفها في trace الـ`library_ingestion_job` في LangSmith (§11.4). لو المورد ليه نسخة أقدم شغالة، صفحاتها
  تحت `serving_version`.

الكورسات الكبيرة بتاخد وقت (كل ملف بيتعمله index بـembedding على Modal، وده بيحاسب بالثانية، §9). اعمل التحميل
الأول في وقت هادي، وبص على الـbudget في Modal قبله.

### 11.4 المتابعة في LangSmith

لو `langsmith.env` موجود (M8.1)، كل مزامنة بتطلع trace واحد في الـproject بتاع `LANGSMITH_PROJECT`، الـroot span
اسمه **`library_lms_sync_job`**، وفيه أعداد بس (من غير نص من الـLMS): `lms_catalogue_courses`/`_chapters`/`_lessons`،
و`lms_lessons_read`، و`lms_staged` (اتضاف أو اتغيّر)، و`lms_unchanged`، و`lms_reindexed`، و`lms_withdrawn`،
و`lms_failed`، و`lms_failure_<code>` لكل سبب فشل. الملفات اللي اتضافت بيبان لها `library_ingestion_job` trace عادي.
فلتر على اسم الـrun `library_lms_sync_job`. لو `lms_failure_lms_reader_unavailable` بيتكرر: الـbench مش واصل (الشبكة،
الفايروول §3، أو `raven_chat_bridge_enabled`). لو `lms_reader_rejected`: الـprincipal أو الـkeyring مش متطابقين في الطرفين.

### 11.5 الإيقاف

```bash
grep -q '^RAG_LMS_SYNC_ENABLED=' /opt/rag-assistant/config/.env.production \
  || echo 'RAG_LMS_SYNC_ENABLED=false' >> /opt/rag-assistant/config/.env.production
sed -i 's/^RAG_LMS_SYNC_ENABLED=.*/RAG_LMS_SYNC_ENABLED=false/' /opt/rag-assistant/config/.env.production
grep -q '^RAG_LMS_SYNC_ENABLED=false$' /opt/rag-assistant/config/.env.production
dc config --quiet && library_gate_ready && dc up -d api library-worker
```

بعدها الـworker بيبطّل ياخد مزامنات وما بيحطش مزامنات دورية، والـAPI بيرفض الإشعارات صراحةً (مش بيقبل شغل
محدش هيعمله). الـchat والمكتبة بيكمّلوا عادي، واللي اتعمله index قبل كده بيفضل موجود (الإيقاف مش بيمسح حاجة).
تغيير الـbench لإيقاف الإشعارات يحتاج §7/G2 ثم `bench restart`؛ إيقاف API/worker أعلاه لا يغير الجامعة.
الرجوع: نفس 11.2 بـ`true`.

### 11.6 الرفع اليدوي (احتياطي، مقفول افتراضيًا)

`RAG_LIBRARY_MANUAL_UPLOAD_ENABLED` (بيوصل للـAPI بس كـ`RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED`؛ لو مش متحط = `false`).
وهو مقفول، الـendpoints دي بترجع `503` بـ`detail` ثابت `manual_upload_disabled`، بعد التحقق من التوقيع وقبل
قراءة الـbody أو أي طلب هوية:

- `POST /v1/admin/academic-resources` (رفع ملف من المشرف)
- `POST /v1/admin/academic-resources/web` (رابط ويب)
- `POST /v1/admin/academic-resources/{resource_id}/reindex` (reindex يدوي)
- `POST /v1/data/documents` (رفع الطالب لملف خاص)

القراءة والإدارة (الشجرة، القوايم، الـversions، الـpreview، النشر، المسح، الـchapters) شغالة عادي. المزامنة نفسها
مش بتعدّي على الـendpoints دي (بتعمل stage جوه الـworker)، فقفل الرفع اليدوي ما بيأثرش عليها.

عشان تفتحه مؤقتًا (مثلًا ملف مش موجود على الـLMS ولازم يتضاف دلوقتي):

```bash
sed -i 's/^RAG_LIBRARY_MANUAL_UPLOAD_ENABLED=.*/RAG_LIBRARY_MANUAL_UPLOAD_ENABLED=true/' /opt/rag-assistant/config/.env.production
grep -q '^RAG_LIBRARY_MANUAL_UPLOAD_ENABLED=' /opt/rag-assistant/config/.env.production \
  || echo 'RAG_LIBRARY_MANUAL_UPLOAD_ENABLED=true' >> /opt/rag-assistant/config/.env.production
dc config --quiet && library_gate_ready && dc up -d api
```

وبعد ما ترفع اللي محتاجه، **اقفله تاني**:

```bash
sed -i 's/^RAG_LIBRARY_MANUAL_UPLOAD_ENABLED=.*/RAG_LIBRARY_MANUAL_UPLOAD_ENABLED=false/' /opt/rag-assistant/config/.env.production
dc config --quiet && library_gate_ready && dc up -d api
```

أي قيمة غير `true`/`false`
بتخلّي الـAPI يرفض يقوم (مش بيفتح ولا بيقفل في السكوت). الأحسن دايمًا إن الملف يتضاف على الـLMS نفسه والمزامنة
تجيبه.

### 11.7 إعداد LangSmith (قبل تشغيل التتبع)

التتبع الكامل approved؛ القيم يدخلها صاحب المفتاح مباشرة على السيرفر دون عرض في chat/log/history.
`prepare_secrets.py` لا ينشئ الملف أو pseudonym key. من جلسة `ragsvc`:

```bash
cd /opt/rag-assistant/secrets
if [ ! -e langsmith.env ]; then install -m 0600 /dev/null langsmith.env; fi
if [ ! -e optional/trace-pseudonym.key ]; then
  (umask 077; openssl rand -hex 32 > optional/trace-pseudonym.key)
fi
chmod 0600 langsmith.env optional/trace-pseudonym.key
```

املأ أسماء `secrets.example/langsmith.env.example` (من release) بقيمها دون نسخها لأي مكان آخر؛
`RAG_TRACE_PSEUDONYM_KEY_FILE=/run/rag-secrets/trace-pseudonym.key`، والمفتاح 32 bytes على الأقل.
لا تعيّن `LANGSMITH_TRACING*` أو `LANGCHAIN_TRACING*` في env أو الجلسة: الخدمات ترفضهما. تحقّق من **الأسماء فقط**:

```bash
if grep -Eq '^(LANGSMITH_TRACING|LANGCHAIN_TRACING)[A-Z0-9_]*=' langsmith.env app.env; then
  echo 'tracing auto-instrumentation variable present: stop' >&2
  exit 1
fi
dc --profile init run --rm keys-init
library_gate_ready && dc up -d api dispatcher library-worker
```

التأكد في LangSmith من أسماء runs وحالاتها فقط: `library_lms_sync_job`, `library_ingestion_job`, `rag_answer_job`.
لا تنقل نصوص الطلاب أو المفاتيح إلى السجل التشغيلي. تدوير pseudonym key يغيّر ربط الهوية بين traces ويحتاج قرارًا مستقلًا.

## 12. سؤال واقف (`uncertain`): `tools/chat_jobs`

لو نداء الموديل لإجابة خلص بشكل مش مفهوم (timeout بعد الإرسال، أو worker وقع وهو بيولّد)، الـjob بيتحط
`uncertain` وما بيتعادش توليده أبدًا (عشان ما يتدفعش مرتين)، وكل سؤال بعده في نفس الـthread بيفضل مستني وراه.
الأداة `tools/chat_jobs` (جوه الـimage من M13، جنب `tools/lms_sync`) بتطلّعهم وبتفكّهم، من جوه الـdispatcher عشان
تاخد نفس إعدادات قاعدة البيانات:

```bash
dc exec dispatcher python -m tools.chat_jobs list-uncertain              # قراءة بس: ids وpseudonym للـthread وأعمار، من غير أي نص للطالب
dc exec dispatcher python -m tools.chat_jobs list-uncertain --limit 500  # الافتراضي 100؛ لو فيه أكتر بيقول إن القايمة متقصوصة
dc exec dispatcher python -m tools.chat_jobs resolve-uncertain <job_id> --yes
```

- `resolve-uncertain` بيرفض (exit 2، من غير ما يكتب) من غير `--yes`، أو لو الـjob مش `uncertain`، أو بقاله أقل من
  10 دقايق (`--min-age-minutes` يزوّد الحد بس).
- عادةً بيقفل الـjob كـ`failed` بنفس الـ`failure_kind`، والـdispatcher بيبعت رسالة الفشل العربية في الساعة الجاية،
  والسؤال اللي بعده بيتشغّل على طول. **الترتيب مش مضمون**: رسالة الفشل ممكن توصل بعد رد السؤال اللي بعده.
- لو الـjob ليه إجابة متسجلة سليمة (الـdigest مطابق)، الإجابة نفسها بتتسلّم (`answered`) بدل الفشل، من غير توليد.
- exit 3: قاعدة البيانات فشلت قبل الـcommit، فما اتغيرش حاجة. exit 4: الـcommit نفسه فشل، فالنتيجة مش معروفة:
  ما تعيدش الأمر على طول، وشغّل `list-uncertain` تشوف الـjob لسه موجود ولا لأ.


## 13. تتبّع أي طلب وتحليل السجلات (خطة 2026-11-10، المرحلة 1)
- **كل خطوة بتكتب سطر JSON آمن،** فيه `request_id` و`job_id` و`run_id` و`trace_id`:
  - القبول وانتقالات الـjob (`job_transition`)؛
  - رفض الموبايل (`mobile_refusal`) ورسايل Raven (`raven_inbox_message`)؛
  - نداءات Frappe (`frappe_call`)؛
  - خطوات البحث (`retrieval_counts`)؛
  - الـgateway، وسيرفر الـGPU (`gpu_request`)؛
  - ملخص SQL لكل job (`job_sql_summary`).
- **السطر عمره ما فيه نص الطالب، ولا token، ولا سر.**
- **مسار طلب واحد** (أي id يكفي، والأداة بتتبعه للـjob والـrun والـtrace):
  ```bash
  source /opt/rag-assistant/ops/dc.sh
  dc logs --no-color --since 6h | dc exec -T api python -m tools.ops.request_timeline --id <request_id|job_id>
  ```
  ولإضافة سطور الـGPU: `modal app logs rag-query-path-inference > gpu.log`، وبعدين `--extra gpu.log`.
- **تقرير فترة** (الأخطاء حسب الخطوة والكود، وp50 وp95 لكل خطوة، وأبطأ الطلبات):
  ```bash
  dc logs --no-color --since 24h | dc exec -T api python -m tools.ops.log_report
  ```
- **الأرشيف كل ساعة (2026-11-10):** سجل الـcontainer بيتمسح مع أي recreate (رفع، أو `scale`، أو قفل نافذة التست)، ودفعة 2026-11-10 خسرت سجلات الـdispatcher كده. `tools/production/archive_logs.sh` بيكتب `dc logs` لآخر 70 دقيقة في `/opt/rag-assistant/logs/<UTC>.log.gz` (0600)، ومابيكتبش لو المساحة الفاضية أقل من 50 GiB (الـdisk مشترك مع قاعدة الجامعة)، وبيمسح أرشيفاته بس بعد 30 يوم.
  - **التثبيت مرة واحدة** (root، من الـrelease الشغال):
    ```bash
    install -d -o ragsvc -g ragsvc -m 700 /opt/rag-assistant/logs
    install -m 644 /opt/rag-assistant/current/infrastructure/production/systemd/rag-log-archive.{service,timer} /etc/systemd/system/
    systemctl daemon-reload && systemctl enable --now rag-log-archive.timer
    ```
  - **قبل أي recreate** (رفع، أو `--force-recreate`، أو تغيير `RAG_DISPATCHER_REPLICAS`):
    ```bash
    sudo -u ragsvc /opt/rag-assistant/current/tools/production/archive_logs.sh --since 24h
    ```
  - **القراية من الأرشيف:** `zcat /opt/rag-assistant/logs/*.log.gz | dc exec -T api python -m tools.ops.log_report` (والأرشيفات بتتداخل، فممكن سطر يتكرر).
- **تشخيص عميق مؤقت:** `RAG_LOG_DETAIL=full` في `.env.production`، وبعدين restart. ده بيكتب كل سطر SQL. **وبعد التشخيص على طول ترجّعه `standard`** (35% CPU).

## 14. دفعة الـ3500 والتوسع حسب الطابور (خطة 2026-11-10، المرحلة 3.2)
- **التوسع:**
  - الـdispatcher بيحسب عدد الـcontainers اللي محتاجهم من الطابور (`RAVEN_GPU_SCALE_*`)؛
  - وبيطلبهم مرة واحدة من `POST /v1/gpu/scale` في الـgateway، اللي بيوصّلها لـfunction `gpu_scale` على Modal (`update_autoscaler`)؛
  - **وكل طلب ليه صلاحية.** حارس (`gpu_scale_guard`) بيبدأ مع أول طلب توسّع، وبيرجّع العدد لصفر لما الصلاحية تخلص، وبيقفل مع انتهاء الطلب. مفيش أي function شغالة على Modal وقت مافيش ضغط (2026-11-11، كان قبلها cron كل دقيقة).
  - `GPU_SCALE_URL` بييجي من prepare2 بـ`prepare_secrets --import-env … --rotate modal`، ومن غيره التوسع مقفول.
- **عدد عمليات الـdispatcher (2026-11-10):** عملية Python واحدة بتشتغل على حوالي core واحد (الـGIL)، والدفعة الباردة الأولى على السيرفر شغّلت 18 بس من الـ96 مكان. علشان كده:
  - `RAG_DISPATCHER_REPLICAS` في `.env.production` (الافتراضي 1) بيحدد عدد العمليات؛
  - و`RAG_JOB_DISPATCH_CONCURRENCY` و`RAG_CHAT_MAX_INFLIGHT` **لكل عملية**، فاقسم سعة الـGPU المقاسة (96) على عدد العمليات (مثلًا 4 × 24)؛
  - و`RAG_DISPATCHER_DB_POOL_SIZE`/`_MAX_OVERFLOW` لكل عملية كمان (مثلًا 10/10)، علشان المجموع يفضل تحت `max-connections` بتاع MariaDB (200).
  - التطبيق: `dc up -d --no-deps dispatcher` (الـ`scale` بييجي من الإعداد).
- **الأداة `tools/load/burst.py` (طلاب `@load-test.invalid`):**
  1. **فتح النافذة:** `RAG_LOAD_TEST_ACTORS_ENABLED=true` و`RAG_LOAD_TEST_COURSES=<c1,c2>` في `.env.production`، وبعدين restart للـdispatcher **لوحده**.
  2. **الإرسال:** من container مؤقت من صورة الإصدار (الـapi، لأن الأداة بتبني الـapp بإعداداته). الملفات في `/opt/rag-assistant/load` (0700، `ragsvc`):
     ```bash
     dc run --rm --no-deps -T -v /opt/rag-assistant/load:/load api python -m tools.load.burst send --count 3500 --questions /load/q.json --courses c1,c2 --out /load/sent.jsonl
     ```
  3. **المتابعة والتقرير:**
     ```bash
     dc run --rm --no-deps -T -v /opt/rag-assistant/load:/load api python -m tools.load.burst watch --sent /load/sent.jsonl --out /load/jobs.jsonl
     dc run --rm --no-deps -T -v /opt/rag-assistant/load:/load api python -m tools.load.burst report --jobs /load/jobs.jsonl --sent 3500
     ```
  4. **قفل النافذة:** شيل السطرين من `.env.production`، وrestart للـdispatcher **لوحده**، واتأكد إن `RAVEN_LOAD_TEST_ACTORS_ENABLED=false` جوه الـcontainer.
- **إيقاف طارئ:** قفّل النافذة (الخطوة 4). أي job وهمي هيفشل في التحقق من الهوية على طول، والطابور هيفضى. **إصدار قبل `SIGTERM` (قبل 2026-11-11)** بيتجاهل الإيقاف لحد الـ660 ثانية، فاستعمل `docker kill` للـdispatcher وبعدين `dc up -d --no-deps dispatcher`.
- **`--label <run>`** في `send`: كل دفعة ليها طلابها (`<run>-s00001@load-test.invalid`)، علشان `watch` مايخلطش دفعتين.
- **أثناء الدفعة راقب:**
  - أسئلة الطلاب الحقيقيين (`log_report`، وصفوف `rag_chat_jobs` اللي owner بتاعها مش `@load-test.invalid`)؛
  - CPU وIO سيرفر قاعدة الجامعة (`top` و`iostat`، قراية بس).

## native feedback — هوية مخصصة وcutover منسق

candidate feedback يولد `bridge-native-feedback.json` و`api-native-feedback.json` حصريين لـpurpose `native-feedback`،ويضم verifier aggregate نسخة API. لا يضاف purpose إلى bridge-outbound أوdev-console. `compose.env:RAG_NATIVE_FEEDBACK_KEY_ID` مشتق من active dedicated key نفسه الذي يصدره bench/site-config تحت `raven_chat_bridge_native_feedback_key_id`،مع `raven_service_auth_native_feedback_keyring_file`. Compose يمرره صراحةً باسم `RAVEN_NATIVE_FEEDBACK_KEY_ID` في app environment؛لا يوضع public key ID في secret app.env.

تدوير service-auth يحفظ old retiring key للتحقق cryptographically حتى expiry،لكن endpoint revision يتطلب exact configured key ID واحداً. لذلك لا يعني crypto overlap أن old producer يبقى مخولاً بعد cutover. يلزم Root إيقاف producer/drain،وتحميل keyring وkey ID المطابق على الطرفين،ثم التحقق وإعادة التشغيل المراجعة. لا allow-any أوfallback إلى chat-metadata،ولا reset للـcursor أوpending intent. هذه متطلبات source packaging فقط؛لا إذن University DDL أوimage/runtime activation.

## متطلبات نشر التقسيم الدلالي — تحضير مصدر فقط

يجب أن تستعمل النسخ الجديدة semantic/max256/min64 advisory/buffer1/percentile95 صراحةً.
لا تتغير defaults العامة legacy أو manifests المحفوظة، ولا يعيد هذا الإعداد فهرسة النسخ القديمة.
قبل بدء library-worker، وفّر tokenizer العام BAAI/bge-m3 عند revision
`5617a9f61b028005a4858fdac845db406aefb181`، بحجم 17098108 بايت وبصمة SHA256
`21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08`.

اضبط `RAG_BGE_TOKENIZER_FILE` في `.env.production` على مسار مطلق لملف عادي محفوظ
بنسخة مستقلة، وقابل للقراءة بواسطة UID10001. لا تنزيل عند startup، ولا أوزان نماذج أو
mount لمجلد cache عام. يركب worker هذا الملف وحده RO مع create_host_path=false.
تحفظ prepare_secrets هذا الإعداد غير السري؛ لا تولد tokenizer ولا تنزله.

التفعيل يتطلب المسار نفسه الذي يركبه Compose:

```sh
install_release.sh <release> --activate --semantic-tokenizer <same-configured-path>
```

يربط installer أولاً مسار CLI بالـmount الفعلي RO للـlibrary-worker من effective Compose
باستعمال config/release env files. ثم يتحقق من SHA/size ويبني graph المقصود offline قبل
التفعيل، دون DB/GPU أو credentials. يعيد wrapper الجديد فحص actual environment قبل
الدخول إلى worker المعتاد؛ غياب artifact أو اختلاف pins أو policy يوقف startup قبل claims.
نجاح check-only ليس قبول job أو index.

تستعمل releases القديمة installer الخاص بها للرجوع. استعادة config/image لا تستعيد البيانات
المفهرسة أو Originals الأكاديمية التي حذفت بعد التحقق. احفظ artifact والمؤشرات القديمة،
ولا تستبدلها أو تحذفها ضمن هذه الخطوة.

هذه candidate مصدرية غير مروجة وغير مفعلة، وحظر الصور باقٍ. يراجع Root أدلة native
indexing والمصدر والاختبارات وpackaging والأثر التشغيلي قبل promotion. لا يمنح هذا القسم
إذن تشغيل أو كتابة في الجامعة.


### Embedded bridge release parity (source-only release gate)

`infrastructure/frappe_raven_chat_bridge/SOURCE_PARITY.json` pins the complete external bridge source at `c21c10cc068f20045a89b3d062f694b4b4997525`. This directory is an exact release mirror, not a supported older implementation. Root package links, nested package, public JS/CSS, source tests and SDK 0.1.2 must pass parity/packaging tests before source upload. The generic app version `0.1.0` alone is insufficient to identify these bytes. Runtime source overlays may contain fewer distribution files and do not replace this release gate.

A refresh changes source only. It does not authorize Press installation, migration, configuration, image build or activation. Existing University apps/permissions remain outside this source change. The staged WSGI guard exclusion in isolated bootstrap is preserved deliberately; parity does not enable a new ingress path.


### إصدار `mvp-0.0.1-rc2` وبناء محدود الموارد

مصدر backend هو Git commit المراجع من branch `mvp-0.0.1` (الأساس
`8f782f5` مع إصلاحات الإصدار). مصدر Press app هو المستودع الشخصي
`Ali-Abdelhamid-Ali/raven_chat_bridge`، branch `mvp-0.0.1`، مع pin إلى
commit bridge الجديد المراجع (الأساس الحالي `ebf7743`). يجب أن يجلب Press
هذا المستودع؛ النسخة المضمّنة في monorepo مرآة وليست مصدر نشر Press.

ينفّذ root فقط بناء AMD64 على `72.60.94.29`. يُنشئ root builder مستقلًا
من نوع `docker-container` مع حد أولي 2 CPU و4 GiB؛ لا يغيّر default builder.
يُمرّر اسمه صراحةً:

```bash
tools/production/build_release.sh "$MVP_SHA" --platform linux/amd64 \
  --release-version mvp-0.0.1-rc2 --builder rc2-bounded
```

البناء متسلسل app ثم gateway باستخدام `buildx build --load`، دون
attestations ودون push إلى registry. أسماء الصور immutable هي
`rag-assistant-app:mvp-0.0.1-rc2-<sha12>-amd64` وgateway بالمثل؛ يرفض
builder إعادة استخدام tag موجود. تُسجّل manifest النسخة المنطقية وcommit
الكامل وplatform وdigests؛ يظل installer متوافقًا مع manifest القديمة
دون `release_version`. لا يُستبدل tag موجود بمحتوى مختلف عند التثبيت.

يلزم `source-staging/<MVP-sha>/` منفصل يحوي Git bundle وobjects اللازمة
لـ`git archive`؛ archive يأخذ المصدر الملتزم فقط. تبقى الإصدارات الفيزيائية
في `releases/<fullsha>` مع `current`، وتبقى config وsecrets وbackups وops
خارجها. لا تدخل secrets في bundle. عند الرجوع إلى إصدار c5 القديم تُستخدم
أدوات ذلك الإصدار القديمة؛ G2 المثبّت على c5/6e8 لا يثبت صلاحية bridge الجديد.

قبل migration إلى feedback head 21، خذ backup متسقًا من قاعدة بياناتنا
وQdrant واختبر restore في العزل؛ لا automatic downgrade. اختبارات LMS
المتغيرة تحتاج clone كاملًا من University داخل Press site معزول للمرشح،
دون تعديل تطبيقات University الموجودة ودون تثبيت Insights. يُحظر أي SQL
على University حتى SELECT أو ping، وأي قراءة لـsite_config أو
common_site_config أو show-config. لا image prune؛ احتفظ بالإصدار العامل
وإصدار rollback واحد على الأقل.

## Observability

LANE DECISION: الإنتاج Compose على db-server؛ لا k3s ولا تعديل firewall — قرار المالك.
LANE DECISION: الـoverlay آخر ملف، والافتراضي في compose.yml يظل metrics=false وOTel=off — التفعيل اختيار صريح.
LANE DECISION: LMS sync داخل library-worker؛ لا نضيف خدمة lms-sync ثانية — هذا هو تركيب الإنتاج الحالي.
LANE DECISION: نحتفظ بقواعد SLO وgateway من Kubernetes، ونستبعد RagJobsStuck وRagBackupJobStale
وRagCertificateExpiry — لا kube-state-metrics ولا مصدر شهادة فعّال في Compose؛ لا ندّعي مراقبة هذه الثلاثة.
LANE DECISION: الأخطاء والبطيء (≥10s) محفوظة بقرار tail sampling، والباقي، بما فيه load-test، 10% —
الكود الحالي لا يضيف load.synthetic للـspans؛ أخذ العينة العامة يضمن تغطية حمل الاختبار دون الاعتماد على attribute غائب.

المصادر: `observability/versions.lock.md` للصور المثبتة وروابط الإصدارات، و`observability/storage.json`
لسقوف التخزين. أُعيد استخدام expr من `infrastructure/k8s/components/observability-stack/rules.yaml`
وكل JSON في dashboards.yaml، واللوحات الأربع من infrastructure/monitoring مع توحيد datasource UID.
ملفا CLAUDE.md وdesign/review/observability/README.ar.md غير موجودين في worktree التنفيذ؛ لم يتم التحقق منهما.

### التشغيل

المنسّق ينفّذ بعد موافقة النشر المعتادة. لا شيء في هذه الإضافة اتصل بالإنتاج.
قبل النقل: تحقّق من manifests/RepoDigests وفحص الصور المذكورة في versions.lock.md على جهاز البناء،
وشغّل validators الأصلية (promtool check config/rules، Loki verify-config، otelcol-contrib validate،
Alloy validate). كلها حاليًا TO-VERIFY تشغيليًا. انقل الصور الثماني بـdocker save/load؛ السيرفر لا يسحب صورًا.
يجب أن تحتوي صور التطبيق والـgateway شغل OBS (scr/telemetry وscr/operational_metrics واعتماديات OTel).

الـrelease installer الحالي لا يضمن شحن مجلد observability والأدوات الجديدة: أدرج مجلد
`infrastructure/production/observability/` والملفات الثلاثة `tools/production/observability_*`
في حزمة release المراجعة، مع الحفاظ على هذا الترتيب النسبي؛ ثم ثبّتها مع release.env لنفس صور التطبيق.
لا تنقل أي مجلد runtime أو أسرار. افتح نافذة صيانة قصيرة: up يعيد إنشاء خدمات التطبيق لتفعيل التصدير.
تبقى سعة الإنتاج `RAG_API_WORKERS=4` و`RAG_GATEWAY_WORKERS=3` كما هي؛ الـoverlay يفعّل
`RAG_METRICS_MULTIPROC_DIR=/run/rag-metrics` و`PROMETHEUS_MULTIPROC_DIR=/run/rag-metrics`
قبل تشغيل Python لكلا الخدمتين. يرفض السكربت تعدد العمال إن غاب الإعدادان المتطابقان عن الخدمة الفعلية.
المسار tmpfs مستقل لكل حاوية، بحجم 32 MiB وملكية 10001:10001 ووضع 0700؛ يبدأ فارغًا عند بدء الحاوية.
لا تحذف ملفات المقاييس عند خروج عامل: العدادات والـhistograms تشمل أعمال العمال المنتهين حتى إعادة بدء الحاوية.
كل عامل يكتب في الملفات، وscrape ينشئ CollectorRegistry جديدًا مع MultiProcessCollector.
يحتفظ كل endpoint بعائلات registry الأصلي: rag_* في المنفذ الخاص، ومقاييس gateway الأصلية
في /metrics؛ كلاهما مجمّع عبر العمال بلا تكرار المقاييس بينهما. لا ProcessCollector في التجميع
ولا exemplars وفق [توثيق prometheus-client](https://prometheus.github.io/client_python/multiprocess/)
للإصدار المثبت 0.26.0. مقاييس process_* ليست متاحة لـapi/gateway في هذا الوضع.
عامل واحد يحمل منفذ 9108، والبقية تعيد محاولة bind كل `RAG_METRICS_BIND_RETRY_SECONDS=2`
ثانية (مدى 0.01–300) وتتسلمه عند موته؛ فقط EADDRINUSE قابل لإعادة المحاولة. أخطاء bind الأخرى ظاهرة.
الإعداد typed ويُقرأ مرة؛ المسار يجب أن يكون مطلقًا وموجودًا. التعارض أو استيراد المكتبة قبل ضبط الوضع يرفض البدء؛
لا تضبط المتغيرات داخل Python. المسار الفارغ مع غياب المتغير القياسي يبقي الوضع السابق حرفيًا.
توسيع dispatcher بثلاث حاويات مدعوم باكتشاف DNS لكل replica ولا يحتاج ملفات مشتركة بينها.
مراقبة LMS تكون باسم library-worker. الـk8s يبقى بعامل واحد افتراضيًا.

على Linux نحتاج أدوات موجودة سلفًا: python3 وDocker Compose وfallocate وmkfs.ext4 وmount وfindmnt
وlosetup وmountpoint وsha256sum (من غير أداة ACL: Alloy بيقرا الـlogs كـUID 0 وكل الـcapabilities مقفولة)؛ لا تثبيت حزم ولا إعادة تشغيل خدمات الجامعة.
يحتاج التخزين 21.25 GiB مخصّصة فعليًا، وفوقها احتياطي 5 GiB على قرص المضيف.
`prepare` يحتاج root لتركيب ext4 وتحديد ملكية UID 10001 ومنح ACL قراءة للسجلات؛ الحاويات كلها non-root.
الأسرار تتولّد محليًا خارج checkout تحت `/opt/rag-assistant/observability/secrets`، ملفات 0600 مملوكة 10001
داخل مجلد root 0700؛ لا تُعرض ولا تُنسخ للدردشة. Grafana admin يقرأ كلمة المرور من ملف secret فقط.
ننسخ API key الحالي لـQdrant وCA فقط داخل أسرار المراقبة، ولا ندوّرهما. mysqld exporter يتصل حصريًا
بـmariadb-rag:3306 ويضيف rag_observer محدودًا بثلاث اتصالات وامتيازات قراءة ومراقبة، ولا يلمس MariaDB الجامعة.

الترتيب على السيرفر (استبدل مسار الـbackup بالمسار الفعلي الناتج؛ لا تُطبع محتوياته):

```bash
# بعد تحميل الصور وتثبيت الحزمة المراجعة؛ backup.sh يرجع الخدمات بعد النسخ.
/opt/rag-assistant/current/tools/production/backup.sh --stop-writers --label pre-observability
sudo env RAG_OBSERVABILITY_BACKUP="${OBS_BACKUP:?set the completed backup directory}" \
  /opt/rag-assistant/current/tools/production/observability_up.sh prepare
sudo env RAG_OBSERVABILITY_BACKUP="${OBS_BACKUP:?set the completed backup directory}" \
  /opt/rag-assistant/current/tools/production/observability_up.sh up
sudo /opt/rag-assistant/current/tools/production/observability_up.sh check
```

up يرفض backup.partial أو عمر manifest أكبر من 24 ساعة أو checksum فاشل قبل تعديل user قاعدة البيانات
أو إعادة إنشاء التطبيق. يعيد استخدام الأسرار والـvolumes ولا يعيد تهيئة قرص موجود. فشل تهيئة قرص جديد
يوقف التشغيل؛ لا يحاول format مرة ثانية تلقائيًا. فشل الصحة يخرج nonzero ويترك الحالة للتشخيص/rollback.
نتائج الصحة أسماء ثابتة وPASS/FAIL فقط؛ لا يطبع Docker config ولا env ولا أخطاء SQL التي قد تحمل سرًا.
فحص mysqld/redis يطلب mysql_up=1/redis_up=1، ويفحص scrapes لكل replicas والقواعد وQdrant وreadiness لكل مكوّن.

أي أمر إدارة لاحق يجب أن يدمج compose.observability.yml آخرًا مع نفس env files وrelease.env كما يفعل السكربت؛
استخدام dc القديم لـup يعطّل env المراقبة على الخدمة التي يعيد إنشاءها. لا تستخدم --remove-orphans أو down -v.
عند تغيير RAG_OBSERVABILITY_DIR حافظ على القيمة نفسها في كل تشغيل؛ أسرار الإنتاج الرئيسية من RAG_ENV_FILE
(افتراضي /opt/rag-assistant/config/.env.production)، وبعدها RAG_RELEASE_ENV بجوار compose.yml.
السيرفر يستخدم RAG_COMPOSE_FILE عند الحاجة؛ السكربت لا يعمل source لأي env file.

### الوصول عبر Tailscale

المنافذ الجديدة الوحيدة: Grafana `127.0.0.1:${RAG_GRAFANA_PORT:-13000}` وPrometheus
`127.0.0.1:${RAG_PROMETHEUS_PORT:-19090}`. لا منفذ جديد على eth0 أو 0.0.0.0؛ منفذ API الحالي لا يتغير.
كل OTLP وLoki وTempo والـexporters داخل الشبكات الخاصة فقط. Grafana بلا anonymous أو sign-up.
up يطبع الأمر التالي كخطوة بشرية فقط ولا ينفّذه؛ HTTP هنا loopback، وTailscale يقدّم HTTPS داخل الـtailnet:

```bash
tailscale serve --bg --https=3000 http://127.0.0.1:13000
tailscale serve status
# اختياري لو احتجت UI Prometheus داخل الـtailnet أيضًا:
tailscale serve --bg --https=9090 http://127.0.0.1:19090
```

استخدم عنوان HTTPS الذي يعرضه tailscale serve status، على المنفذ 3000، بحساب admin وكلمة المرور التي
يدخلها المسؤول محليًا من secret عبر طريقته الآمنة. قيّد tailnet ACL بمن يحتاج الوصول؛ لا tailscale funnel.
لو غيّرت المنافذ RAG_* خذ أمر Grafana الذي يطبعه up بدل القيم الافتراضية أعلاه.
الـdatasources موصّلة Prometheus→exemplar→Tempo وTempo→logs وLoki→trace؛ trace_id يبقى داخل السطر ولا يصبح label.

LANE DECISION: نحافظ على UIDs وتخطيط اللوحات، ونكيّف panels التي تعتمد على metrics غائبة —
مصدر التكييف موثّق في observability/dashboard-adaptations.json؛ الموارد من process metrics،
وتغيب process_* عن api/gateway مع multiprocess (لا نستبدلها بقياس عامل واحد مضلل)،
والـqueue تعرض transitions وزمن job_generation بدل ادعاء قياس عمق/عمر queue غير مُصدَّر.
لوحات GPU/host memory/VUs توضّح حدود التغطية. لوحة resources القديمة تستخدم أسماء jobs الحالية.

### الموارد والاحتفاظ

| الخدمة | CPU | RAM MiB | PID |
|---|---:|---:|---:|
| Prometheus | 0.40 | 768 | 128 |
| Grafana | 0.25 | 384 | 128 |
| Loki | 0.30 | 640 | 128 |
| Tempo | 0.25 | 640 | 128 |
| OTel Collector contrib | 0.30 | 640 | 128 |
| Alloy | 0.15 | 256 | 128 |
| mysqld exporter | 0.05 | 64 | 128 |
| redis exporter | 0.05 | 64 | 128 |
| auth-replay exporter | 0.05 | 64 | 128 |
| **المجموع الإضافي** | **1.80** | **3520** | **1152** |

هذه حدود الحاويات الإضافية؛ تشمل ذاكرة tmpfs داخل cgroup، ولا تشمل كلفة التصدير الإضافية داخل التطبيق
أو cache النواة على المضيف. قِس الاستهلاك تحت الحمل قبل زيادة head sampling أو buffers.
Prometheus 15d أو 7GB TSDB أيهما يصل أولًا داخل قرص 8 GiB (WAL ضمن القرص أيضًا)، Loki 7d داخل 8 GiB،
Tempo 72h داخل 4 GiB مع block/trace/ingest limits، Grafana 1 GiB وAlloy positions 256 MiB.
سقف القرص ext4 فعلي؛ إذا امتلأ قبل انتهاء المدة يفشل الإدخال وتظهر الصحة/التنبيهات؛ لا تعني المدة ضمان حفظ
كل البيانات عند ضغط يفوق السعة. راقب الحجم محليًا بـdf على data/*؛ Prometheus يقيّم التنبيهات ويعرضها
داخل UI، ولا يوجد توجيه إشعارات خارجي/Alertmanager ضمن هذا النطاق.

Alloy يقرأ /var/lib/docker/containers/*/*-json.log عبر bind read-only بلا docker.sock؛
prepare/up يضبطان ACL قراءة UID 10001 على شجرة سجلات Docker، مع default ACL للدوران.
Default ACL يورّث قراءة الملفات الجديدة في هذه الشجرة؛ mount الحاوية read-only يمنع الكتابة.
Docker قد يضيّق ACL mask عند إعادة إنشاء container: أعد prepare بعد إعادة الإنشاء/ترقية Docker ثم check،
وتحقّق من وصول سطر rag_metric حديث في Grafana Explore/Loki. check يثبت readiness والـscrapes؛
لا يثبت وحده وصول log أو trace حقيقي. Alloy يبدأ من نهاية ملف جديد ويحدّ التدفق بـ500 سطر/ثانية؛
راجع dropped/failed log counters عند الحمل. يستخدم trace sampling buffer محدود 5000 trace وdecision_wait=30s؛
الضغط أو spans المتأخرة بعد قرار العينة قد يترك trace جزئيًا؛ سياسة 100% للأخطاء/البطيء ليست ضمانًا ضد فقد النقل/OOM.

بعد reboot: أوقف حاويات المراقبة، ثم أعد prepare لتركيب الأقراص قبل up؛ لا توجد هنا تعديلات fstab أو systemd.
المجلد تحت كل mountpoint صلاحياته 000 في غياب القرص ليمنع الكتابة عليه بالخطأ. restart تلقائي قد يفشل
حتى تركيب الأقراص؛ لا تحذف volumes أو ملفات ext4 لمعالجة ذلك.

### الإيقاف والرجوع

خُذ backup حديثًا إن تجاوز السابق 24 ساعة، ثم:

```bash
sudo env RAG_OBSERVABILITY_BACKUP="${OBS_BACKUP:?set the completed backup directory}" \
  /opt/rag-assistant/current/tools/production/observability_up.sh rollback
# خطوات بشرية لإزالة endpoints المراقبة التي أضفتها فقط:
tailscale serve --https=3000 off
# نفّذ السطر التالي فقط لو أضفت منفذ Prometheus الاختياري:
tailscale serve --https=9090 off
```

rollback يعيد إنشاء خدمات التطبيق من base Compose مع false/off، ثم stop/rm لحاويات المراقبة المحددة فقط؛
يترك named volumes وملفات الأقراص والأسرار وrag_observer وACL كما هي ليسهل الرجوع. لا down ولا -v ولا حذف بيانات.
للعودة شغّل up بنفس المسارات بعد التحقق من freshness الـbackup. إزالة user/ACL والأقراص نهائيًا تغيير مستقل
يحتاج مراجعة ونسخة احتياطية؛ لا يُجرى تلقائيًا ضمن rollback.
