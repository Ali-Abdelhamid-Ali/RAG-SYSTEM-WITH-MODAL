# Runbook الإنتاج: مساعد Raven على سيرفر الجامعة

الدليل ده لصاحب المشروع ومدير المشروع. بيشرح إزاي نرفع الـstack على سيرفر الجامعة `72.60.94.29`،
وإزاي نرجع لنسخة سابقة، ونعمل backup وrestore، ونوقف Modal في الطوارئ، ونغيّر المفاتيح، ونشغّل مزامنة الـLMS (§11).

- **الملف اللي بيتشغّل:** `infrastructure/production/compose.yml` (compose واحد، project اسمه `rag-assistant`).
- **القيم:** `infrastructure/production/.env.production.example` (عناوين وأسماء بس، **مفيش ولا سر**).
- **أسماء الأسرار:** `infrastructure/production/secrets.example/*.env.example` (أسماء من غير قيم).
- **الاختبار اللي بيثبّت القواعد:** `test/infrastructure/production/test_compose.py`.

> كل أمر هنا بيتنفّذ **بإيد اللي عنده الصلاحية على السيرفر**، خطوة خطوة، ومعاه الفحص اللي بعده.
> لو أي فحص فشل: **وقّف، وارجع للخطوة اللي قبلها** (§6)، وما تكمّلش.

---

## 0. حاجات لازم تتحل قبل أول تشغيل (مفتوحة)

| # | البند | ليه بيوقّف التشغيل | الحل المقترح |
|---|---|---|---|
| O2 | **مولّد الـkeyrings معمول للـisolated بس.** `infrastructure/raven_isolated/prepare_service_auth_keyrings.py` مثبّت فيه `SITE = "raven.localhost"` وkey ids `isolated-*` | الـkeyrings لازم تتربط باسم الـsite الحقيقي (`RAG_FRAPPE_SITE`) | تاسك أداة: نسخة production بنفس الـ`LAYOUT` (نفس الـpurposes والملفات)، والـsite والـkey ids من الإعدادات. والـ`key_id` بتاع الـpurpose `gateway` هو `RAG_GATEWAY_KEY_ID` |
| O3 | **شهادة TLS للـAPI لازم الـbench يثق فيها.** الـbridge بيستخدم `requests` بالـCA الافتراضي | `production` بيرفض HTTP العادي في الاتجاهين (`scr/shared/service_auth.py`)، فالـbench لازم يكلّمنا `https` | **الأفضل:** شهادة عامة (Let's Encrypt بـDNS-01) لاسم زي `rag-api.<domain>`، ومفيش أي تعديل على الـbench. **البديل:** شهادة من الـCA الداخلي + `REQUESTS_CA_BUNDLE` على الـbench (ده تعديل على بيئة الـbench، ومحتاج موافقة) |
| O4 | **عنوان الـbench ووصول ليه** | الـcallback والـidentity بيروحوا لـ`RAG_BENCH_BASE_URL` | من المستخدم (مكتوب في البلان) |
| O5 | **نتيجة الفحص القرائي T0.7** | لازم نعرف: Docker متثبّت؟ إصداره؟ الـports، والفايروول، والـRAM/CPU/الديسك، والشبكات الموجودة | لو Docker **مش** متثبّت: وقّف. تثبيته بيعدّل `iptables` وممكن يتخطّى `ufw`، ومحتاج موافقة منفصلة |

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

---

## 1. قواعد الأمان (شرط صاحب المشروع، ما فيهاش استثناء)

1. **ممنوع لمس MariaDB الجامعة** (على `3306`) **أو قواعد العملاء التانيين.** إحنا عندنا MariaDB خاصة بينا
   (`mariadb-rag`) جوه شبكة `backend` الداخلية، **ومن غير ولا port منشور**. ما فيش أي `DATABASE_URL` بيشاور
   على حاجة غير `mariadb-rag`.
2. **ممنوع:** `reboot`، و`apt upgrade`/`apt dist-upgrade`، وrestart لأي خدمة مش بتاعتنا،
   و`docker system prune` أو `docker volume prune` أو `docker image prune`، و`rm -rf` برّه `/opt/rag-assistant`.
   وأي أمر `docker` بيتكتب بالـproject بتاعنا بس (`dc ...` تحت).
3. **backup قبل كل خطوة** (§5)، ومعاه أمر الرجوع جاهز ومكتوب قبل التنفيذ.
4. **الفايروول برجوع تلقائي:** أي تعديل بيتعمل ومعاه timer بيرجّع الحالة القديمة بعد 5 دقايق، إلا لو
   اتلغى بإيدك بعد ما اتأكدت إن الوصول شغّال (§3).
5. **فحص صحة المواقع بعد كل خطوة** (§1.1). لو أي موقع اتغيّر من 200: ارجع فورًا.
6. **حدود الموارد:** كل container ليه `mem_limit` و`cpus` و`pids_limit`، والـlogs `json-file` بحد 50m × 5.
   المجموع حوالي 13.5 GB RAM من 31 GB.
7. **الأسرار عمرها ما بتتطبع.** ما تعملش `cat` لأي ملف تحت `secrets/`، ولا `docker compose config` على
   الشاشة (بيعرض الـenvironment). اتحقق من وجود مفتاح بالاسم بس: `grep -c '^NAME=' file`.

### 1.1 فحص صحة المواقع (قبل وبعد كل خطوة)

في الفحص القرائي (T0.7) بنكتب لستة المواقع والخدمات الموجودة في `/opt/rag-assistant/ops/sites.txt`
(URL في كل سطر). الفحص:

```bash
while read -r url; do
  printf '%s %s\n' "$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$url")" "$url"
done < /opt/rag-assistant/ops/sites.txt
systemctl is-active mariadb 2>/dev/null || true      # قراءة حالة بس، من غير restart
docker ps --format '{{.Names}} {{.Status}}' | sort    # الـcontainers التانية لازم تفضل زي ما هي
df -h / /var/lib/docker; free -g
```

احفظ ناتج أول مرة في `/opt/rag-assistant/ops/health-baseline.txt`، وقارن بيه بعد كل خطوة.

---

## 2. التثبيت خطوة بخطوة

### 2.1 المستخدم والمجلدات

```bash
sudo useradd --system --create-home --home-dir /opt/rag-assistant --shell /bin/bash ragsvc
sudo usermod -aG docker ragsvc          # ملاحظة: جروب docker = صلاحيات root على الـhost
sudo -u ragsvc install -d -m 0750 /opt/rag-assistant/{releases,config,ops,backups}
sudo -u ragsvc install -d -m 0700 /opt/rag-assistant/secrets/{files,optional}
```

الهيكل:

| المسار | المحتوى |
|---|---|
| `/opt/rag-assistant/releases/<tag>` | نسخة من الكود لكل release (git checkout لـtag، read-only) |
| `/opt/rag-assistant/current` | symlink لآخر release شغّال |
| `/opt/rag-assistant/config/.env.production` | نسخة من `.env.production.example` بالقيم الحقيقية (مفيهاش أسرار) |
| `/opt/rag-assistant/secrets/*.env` | `app.env`، و`gateway.env`، و`qdrant.env`، و`langsmith.env` (اختياري)، كلها `0600` |
| `/opt/rag-assistant/secrets/files/` | ملفات الـCompose secrets (كلمات سر MariaDB، والـkeyrings، والشهادات) |
| `/opt/rag-assistant/secrets/optional/` | `trace-pseudonym.key` لو LangSmith شغّال |
| `/opt/rag-assistant/backups/` | الـbackups (§5) |

اختصار بنستخدمه في كل الأوامر (حطّه في `~ragsvc/.bashrc`):

```bash
dc() { docker compose --project-directory /opt/rag-assistant/current/infrastructure/production \
  --env-file /opt/rag-assistant/config/.env.production \
  -f /opt/rag-assistant/current/infrastructure/production/compose.yml "$@"; }
# قيمة من .env.production (مفيهوش أسرار، فالقراءة دي آمنة)
env_value() { grep -m1 "^$1=" /opt/rag-assistant/config/.env.production | cut -d= -f2-; }
```

### 2.2 الكود

```bash
cd /opt/rag-assistant/releases
git clone --branch <release-tag> --depth 1 <repo-url> <release-tag>
ln -sfn /opt/rag-assistant/releases/<release-tag> /opt/rag-assistant/current
cp /opt/rag-assistant/current/infrastructure/production/.env.production.example /opt/rag-assistant/config/.env.production
```

عدّل القيم في `/opt/rag-assistant/config/.env.production` **دلوقتي** (قبل §2.3، لأن `DATABASE_URL` بيتبني من
`RAG_DB_USER` و`RAG_DB_NAME`): `RAG_APP_IMAGE`/`RAG_GATEWAY_IMAGE` = `rag-assistant-{app,gateway}:<release-tag>`،
و`RAG_API_BIND_IP` (عنوان الـinterface اللي الـbench بيوصله، مش `0.0.0.0`)، و`RAG_API_PORT`، و`RAG_API_AUTHORITY`،
و`RAG_FRAPPE_SITE`، و`RAG_BENCH_BASE_URL`، و`RAG_GATEWAY_KEY_ID`، و`RAG_EGRESS_SUBNET` و`RAG_BACKEND_SUBNET` (الاتنين
ما يتعارضوش مع `docker network ls` و`ip route`، ولا مع بعض).

### 2.3 الأسرار (بتتولّد على السيرفر، ومحدش بيشوفها)

```bash
umask 077; cd /opt/rag-assistant/secrets
gen() { python3 -c 'import secrets; print(secrets.token_urlsafe(48))'; }
gen > files/mariadb-root-password
gen > files/mariadb-app-password
# DATABASE_URL يتكتب من الملف **قبل** الـchown: بعده ragsvc مش هيقدر يقرا الملف.
# token_urlsafe بيطلّع [A-Za-z0-9_-] بس، فمفيش حاجة محتاجة escape في الـURL. ولا قيمة بتظهر على الشاشة.
db_user=$(env_value RAG_DB_USER); db_name=$(env_value RAG_DB_NAME)
: "${db_user:?RAG_DB_USER فاضي في .env.production}" "${db_name:?RAG_DB_NAME فاضي في .env.production}"
printf 'DATABASE_URL=mysql+pymysql://%s:%s@mariadb-rag:3306/%s?charset=utf8mb4\n' \
  "$db_user" "$(cat files/mariadb-app-password)" "$db_name" >> app.env
# الـentrypoint بتاع MariaDB بيقرا الملفين دول بعد ما يبقى المستخدم mysql (UID 999).
# بعد السطر ده أي قراية أو تعديل للملفين محتاج sudo (§8).
sudo chown 999:999 files/mariadb-root-password files/mariadb-app-password
```

بعدين كمّل `app.env`، واكتب `gateway.env` و`qdrant.env`، على نفس أسماء `secrets.example/` بالظبط، والقيم بتتكتب
للملف مباشرة من غير ما تظهر على الشاشة. مثال لسطر:

```bash
printf 'RAVEN_CHAT_SERVICE_TOKEN=%s\n' "$(gen)" >> app.env
```

- `DATABASE_URL` اتكتب فوق (`mysql+pymysql://<RAG_DB_USER>:<نفس files/mariadb-app-password>@mariadb-rag:3306/<RAG_DB_NAME>?charset=utf8mb4`).
- `MODEL_GATEWAY_API_KEY` لازم يساوي واحد من `GATEWAY_API_KEYS`.
- `RAVEN_LIBRARY_QDRANT_API_KEY` لازم يساوي `QDRANT__SERVICE__API_KEY`.
- `MODAL_PROXY_TOKEN` والـURLs الأربعة من ملفات `prepare2` على جهاز الإدارة (§9)، بتتنقل من غير عرض.
- `RAVEN_CHAT_SERVICE_TOKEN` و`RAVEN_BRIDGE_CALLBACK_TOKEN` لازم تتحط بنفس القيمة في `site_config` على الـbench (§7).

التحقق من غير طباعة:

```bash
for n in DATABASE_URL RAVEN_CHAT_SERVICE_TOKEN RAVEN_CHAT_CURSOR_SECRET RAVEN_BRIDGE_CALLBACK_TOKEN \
         MODEL_GATEWAY_API_KEY RAVEN_LIBRARY_QDRANT_API_KEY; do
  printf '%s %s\n' "$(grep -c "^$n=." app.env)" "$n"; done      # لازم كله 1
stat -c '%a %U %n' *.env files/*                                  # 600، ومالكها ragsvc (أو 999 لملفين MariaDB)
```

### 2.4 الـkeyrings والشهادات

- **الـkeyrings:** `files/api-runtime.json` و`files/gateway-inbound.json` (الـaggregate بتاع الـAPI، والـverifier
  بتاع الـgateway)، بنفس تقسيمة الـpurposes في `prepare_service_auth_keyrings.py`. **مستنيين O2.**
  ملفات الـbridge (`bridge-*.json`) بتتنقل للـbench بس، بقناة آمنة، ومش بتفضل على سيرفرنا.
- **CA داخلي + شهادة الـgateway** (الـgateway اسمه `gateway` جوه شبكة `backend`):

```bash
cd /opt/rag-assistant/secrets && umask 077 && mkdir -p ca
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 825 \
  -subj "/CN=rag-assistant internal CA" -keyout ca/ca.key -out files/internal-ca.crt
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=gateway" \
  -keyout files/gateway-tls.key -out ca/gateway.csr
printf 'subjectAltName=DNS:gateway\nextendedKeyUsage=serverAuth\n' > ca/gateway.ext
openssl x509 -req -in ca/gateway.csr -CA files/internal-ca.crt -CAkey ca/ca.key -CAcreateserial \
  -days 397 -extfile ca/gateway.ext -out files/gateway-tls.crt
```

  بعد التوقيع، انقل `ca/ca.key` لمكان offline آمن (مش على السيرفر).
- **شهادة الـAPI:** `files/api-tls.crt` (الـchain كاملة) و`files/api-tls.key`، باسم `RAG_API_AUTHORITY`. **مستنيين O3.**

### 2.5 البناء والتجهيز

```bash
# .env.production اتنسخ واتعدّل في §2.2
dc config --quiet && echo compose-ok          # بيتأكد من القيم من غير ما يطبع حاجة
df -h /var/lib/docker                         # البناء محتاج مساحة؛ لو أقل من 15 GB متاح، وقّف
dc build api gateway
docker image inspect --format '{{.Id}}' "$(grep '^RAG_APP_IMAGE=' /opt/rag-assistant/config/.env.production | cut -d= -f2)" \
  >> /opt/rag-assistant/ops/image-ids.txt     # سجل للرجوع (§6)
dc --profile init up --no-deps keys-init originals-init      # لازم يطبع keys-init-ok ويخرج 0
dc up -d mariadb-rag redis auth-replay qdrant
dc ps                                                        # الأربعة healthy
dc up qdrant-init                                            # collections وpayload indexes، create-if-absent؛ لازم يخرج 0
```

### 2.6 الـmigration (أول مرة وكل release فيه revision جديدة)

1. backup بـ`backup.sh --stop-writers --label pre-upgrade` (§5.0؛ أو يدوي §5.1). الـ`--label` بيخلّي الـretention
   ما يمسحهاش أبدًا، لأنها نقطة الرجوع في §6. (أول مرة القاعدة فاضية، وبرضه بنعمله عشان نثبت إن الأمر شغّال.)
2. `dc --profile migrate run --rm migrate` (= `alembic upgrade head`).
3. الفحص. Alembic عندنا بيكتب في `rag_alembic_version` (`alembic/env.py` `VERSION_TABLE`)، مش `alembic_version`،
   واسم القاعدة بيتقري من `$MARIADB_DATABASE` جوه الـcontainer (= `RAG_DB_NAME`)، مش مكتوب ثابت:

   ```bash
   dc exec -T mariadb-rag sh -c 'MYSQL_PWD="$(cat /run/secrets/mariadb_root_password)" exec mariadb -uroot -N \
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

**preflight البوابة (§0):** `library_gate_ready` بيتأكد إن الكود اللي في `current` فيه بوابة المكتبة اللي
بتقبل `production` (B5). release أقدم منها بيعمل crash-loop للـ`api` والـ`dispatcher`، فـ`dc up -d` مش بيتنفّذ.
ما تشغّلش `dc up -d` لوحده.

```bash
library_gate_ready() {
  local s=/opt/rag-assistant/current/scr/integrations
  # ملف ناقص = مش متأكدين = وقّف (grep على ملف مش موجود كان هيعدّي الفحص)
  test -r "$s/library_access.py" && test -r "$s/raven_job_service.py" ||
    { echo 'بوابة المكتبة: ملفات الكود مش موجودة في current: وقّف' >&2; return 1; }
  grep -q 'def require_library_deployment_environment' "$s/library_access.py" &&
    grep -q 'require_library_deployment_environment()' "$s/raven_job_service.py" ||
    { echo 'الـrelease ده أقدم من بوابة production للمكتبة (RUNBOOK §0): وقّف' >&2; return 1; }
}
library_gate_ready && dc up -d   # الـlong-running + qdrant-init (الـapi والـdispatcher والـworker بيستنّوه يخلص بـ0)؛ باقي الـone-shots في profiles
dc ps                   # كله healthy (الـdispatcher والـworker: liveness للـprocess بس)
curl -sk -o /dev/null -w '%{http_code}\n' "https://${RAG_API_BIND_IP}:${RAG_API_PORT}/v1/health/live"   # من السيرفر
```

وبعد كده §3 (الفايروول)، و§7 (الـbridge)، و§1.1 (فحص المواقع).

---

## 3. الفايروول (برجوع تلقائي)

الـport بتاع الـAPI منشور على `RAG_API_BIND_IP` بس. Docker بينشر الـports قبل `ufw`، فـ`ufw allow/deny`
**مش كفاية** للـport ده؛ القاعدة بتتحط في chain `DOCKER-USER`. وحماية الـhost من الـcontainers بتاعتنا (MariaDB
الجامعة على `3306` وأي خدمة تانية للعملاء) بتتحط في أول `INPUT`، عشان ما يسبقهاش أي `allow` موجود.

### 3.0 المتغيرات

نفس متغيرات §2.7 (`RAG_API_BIND_IP` و`RAG_API_PORT` و`BENCH_IP`). والـsubnets بتتقري من Docker نفسه، يعني الشبكات
اللي اتعملت فعلًا، مش القيمة اللي في الملف:

```bash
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

الـtimer **بيشيل القواعد اللي إحنا ضفناها بس** (`iptables -D`). مفيش `iptables-restore` لـsnapshot كامل: Docker
وcontainers العملاء ممكن يغيّروا قواعدهم في الـ5 دقايق دول (restart لـcontainer مثلًا)، والـrestore الكامل كان
هيمسح ده ويقطع مواقعهم. الـsnapshot للمقارنة بس.

```bash
ts=$(date +%Y%m%d-%H%M%S); d=/root/rag-fw-$ts
sudo mkdir -p "$d" && sudo cp -a /etc/ufw "$d/ufw"
sudo sh -c "iptables-save > $d/iptables.rules; ip6tables-save > $d/ip6tables.rules"   # مرجع، مش للـrestore
sudo systemd-run --on-active=300 --unit=rag-fw-rollback \
  /bin/sh -c "iptables -D DOCKER-USER $API_MATCH; iptables -D INPUT $EGRESS_MATCH; iptables -D INPUT $BACKEND_MATCH; true"
```

(البديل لو `systemd-run` مش متاح: `echo "<نفس الأمر>" | sudo at now + 5 minutes`، والإلغاء بـ`atrm`.)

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
- الـcontainers بتوعنا ما توصلش لـ3306 على الـhost (من الشبكتين):

  ```bash
  for net in rag-assistant-egress rag-assistant-backend; do
    gw=$(docker network inspect "$net" --format '{{(index .IPAM.Config 0).Gateway}}')
    docker run --rm --network "$net" \
      alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc \
      sh -c "nc -z -w 3 $gw 3306 && echo \"$net OPEN\" || echo \"$net blocked\""
  done                                           # لازم الاتنين blocked
  ```
- SSH لسه شغّال، و§1.1 زي الـbaseline.
- بعدها بس: `sudo systemctl stop rag-fw-rollback.timer`.

### 3.4 تثبيت القاعدة بعد الـreboot

القواعد دي بتتمسح مع الـreboot. بنضيفها لملفات ufw (بعد backup للملفين، ومعاه timer رجوع بيرجّع **الملفين دول
بس** و`ufw reload`):
- `/etc/ufw/before.rules`: قبل سطر `COMMIT` في بلوك `*filter`، سطرين
  `-A ufw-before-input -s <RAG_EGRESS_SUBNET> -m conntrack --ctstate NEW -j DROP` ونفسه لـ`<RAG_BACKEND_SUBNET>`
  (`ufw-before-input` بيتقيّم قبل قواعد المستخدم، يعني قبل أي `allow`).
- `/etc/ufw/after.rules`: بلوك `*filter` فيه `:DOCKER-USER - [0:0]` و`-A DOCKER-USER $API_MATCH` (بالقيم مكتوبة) و`COMMIT`.

وبعدين `sudo ufw reload`، وتكرار §3.3. لو ufw مش `active` (من T0.7): الملفات دي مش هتتطبّق، والتثبيت محتاج
طريقة تانية تتقرر ساعتها.

---

## 4. ترقية لـrelease جديد

1. §1.1 + backup كامل بـ`backup.sh --stop-writers --label pre-upgrade` (§5.0). انسخه برّه السيرفر قبل ما تكمّل.
2. checkout للـtag الجديد في `releases/<new-tag>`، وتحديث `RAG_APP_IMAGE`/`RAG_GATEWAY_IMAGE` للـtag الجديد.
3. `ln -sfn` لـ`current`، و`dc build api gateway`، وتسجيل الـimage IDs.
4. لو فيه revision جديدة: §2.6، **قبل** `up -d`. الـreadiness بيقبل revision واحدة بس (الـhead، دلوقتي
   `20261017_library_lms_content`)، فالـ`api` من غير migration بيفضل not-ready. الـ`qdrant-init` بيضيف الـindexes
   الجديدة لوحده مع `up -d`.
5. `library_gate_ready && dc up -d` (§2.7)، و`dc ps`، و§1.1.
6. **الـimages القديمة ما تتمسحش** (ده اللي بيخلّي الرجوع ممكن).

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
- **انسخ المجلد برّه السيرفر** بعد كل مرة (مثلًا `rsync` لجهاز الإدارة)، وهو لسه `0700`.

**التحقق من backup من غير ما تلمس أي stack** (مش محتاج Docker):

```bash
/opt/rag-assistant/current/tools/production/restore.sh --verify-only /opt/rag-assistant/backups/<ts>
```

بيتأكد إن كل ملف مطابق لـ`SHA256SUMS` ومفيش ملف زيادة، وإن الـdump كامل، وإن أعداد الصفوف والـAlembic head اللي
بيطلعوا من الـdump، وقوايم الملفات اللي بتطلع من الأرشيفات، مطابقين للـmanifest.

**الـrestore** في stack فاضي، أو منفصل (سيرفر جديد، أو بعد كارثة). القاعدة من غير جداول، والـcollections مش موجودة أو
فاضية، والـvolumes من غير ملفات:

```bash
dc up -d mariadb-rag qdrant                         # الـdata stores بس، من غير api/dispatcher/library-worker
dc --profile init up --no-deps keys-init originals-init   # الأسرار، وvolume الملفات الأصلية بالملكية الصح (§2.5)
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

```bash
ts=$(date +%Y%m%d-%H%M%S); b=/opt/rag-assistant/backups/$ts; mkdir -p -m 0700 "$b"
dc exec -T mariadb-rag sh -c 'MYSQL_PWD="$(cat /run/secrets/mariadb_root_password)" exec mariadb-dump -uroot \
  --single-transaction --routines --triggers --events --databases "$MARIADB_DATABASE"' | gzip > "$b/mariadb-rag.sql.gz"
gzip -t "$b/mariadb-rag.sql.gz" && (cd "$b" && sha256sum * > SHA256SUMS)
```

**Restore** (بعد إيقاف اللي بيكتب: `dc stop api dispatcher library-worker`):

```bash
gunzip -c "$b/mariadb-rag.sql.gz" | dc exec -T mariadb-rag sh -c \
  'MYSQL_PWD="$(cat /run/secrets/mariadb_root_password)" exec mariadb -uroot'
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
docker run --rm -v rag-assistant-qdrant-snapshots:/s:ro -v "$b":/out \
  alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc \
  sh -c 'cp /s/*.snapshot /out/'
```

**Restore:** وقّف `qdrant` والخدمات اللي بتقرا منه، وارجع بالـsnapshot بـ`--snapshot` عند تشغيل Qdrant أو بالـAPI
(`PUT /collections/<name>/snapshots/recover`)، حسب توثيق Qdrant للإصدار `v1.13.6`. البديل الأبسط: الـcollections
ممكن تتبني تاني من الملفات الأصلية بإعادة الفهرسة (تكلفة embedding على Modal).

### 5.3 الملفات الأصلية (يدوي، احتياطي)

```bash
docker run --rm -v rag-assistant-library-originals:/o:ro -v "$b":/out \
  alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc \
  tar -C /o -czf /out/library-originals.tar.gz .
```

Restore: نفس الأمر بالعكس (`tar -xzf`) في volume فاضي، وبعدين `dc --profile init up originals-init` عشان الملكية.

### 5.4 الأسرار والإعدادات

`tar` لـ`/opt/rag-assistant/secrets` و`config` بيتشفّر (مثلًا `age` أو `gpg`) قبل ما يطلع من السيرفر. **ما يتنسخش
مفتوح.**

---

## 6. الرجوع لنسخة سابقة

1. `ln -sfn /opt/rag-assistant/releases/<old-tag> /opt/rag-assistant/current`.
2. رجّع `RAG_APP_IMAGE`/`RAG_GATEWAY_IMAGE` في `.env.production` للـtag القديم (الـimage لسه موجود، وIDs في `ops/image-ids.txt`).
3. **لو الـrelease الجديد عمل migration:** الكود القديم ممكن ما يقبلش الـschema الجديدة (الـreadiness بيقبل
   revision واحدة بس). ساعتها: `dc stop api dispatcher library-worker`، وrestore لـMariaDB من backup ما قبل
   الـmigration: `restore.sh --only mariadb --replace-database <backup>` (§5.0؛ أو يدوي §5.1). ما تعتمدش على `alembic downgrade` إلا لو الـrevision بتدعمه ومتجرّب.
   بعدها نفس خطوات «بعد الـrestore» في §5.0 (المزامنة مع الـLMS قبل ما الطلاب يدخلوا، والملفات الخاصة اللي اتمسحت بعد الـbackup).
4. `library_gate_ready && dc up -d` (§2.7)، و`dc ps`، و§1.1.

**إيقاف كامل بأمان (من غير مسح أي data):** `dc down` (من غير `-v`؛ الـvolumes بتفضل). **ممنوع `dc down -v`.**

---

## 7. تثبيت الـbridge على سيرفر الـbench

الـbridge app مستقل (`raven_chat_bridge`، تحت `infrastructure/frappe_raven_chat_bridge/`)، والجامعة موافقة عليه.
**مفيش patches على Raven في الـMVP.**

1. **backup للـsite قبل أي حاجة:**
   `bench --site <site> backup --with-files`، واتأكد إن الملفات اتعملت في `sites/<site>/private/backups/`.
2. الـdependency بتاعة التوقيع: `bench pip install <raven_service_auth wheel>` (من `tools/dev/build_raven_offline_wheels.sh`).
3. `bench get-app <repo-url-or-path-of-the-bridge-app>` (أو `pip install -e apps/raven_chat_bridge` + سطر في `sites/apps.txt` زي `bootstrap.sh`).
4. الإعدادات في `site_config.json` (`bench --site <site> set-config ...`، القايمة كاملة في `docs/env-contract.md` §8):
   `raven_chat_bridge_enabled true` (بـ`set-config --parse`، عشان إشعارات الـLMS بتشترط JSON `true`، §11.1)، و`raven_chat_service_url https://<RAG_API_AUTHORITY>`،
   و`raven_chat_service_token` و`raven_chat_callback_token` (نفس قيم `app.env`)، و`raven_service_auth_mode signed`،
   و`raven_service_auth_environment production`، و`raven_service_auth_api_authority <RAG_API_AUTHORITY>`،
   و`raven_service_auth_bridge_authority <host الـbench>`، و`raven_service_auth_replay_redis_url` (Redis **مخصّص**
   على الـbench للـreplay، مش Redis الـcache)، وملفات الـkeyrings `bridge-*.json` (مسارات مطلقة، `0600`، برّه الـsite).
   **ممنوع** `raven_service_auth_allow_insecure_same_host_http`.
5. `bench --site <site> install-app raven_chat_bridge`.
6. worker للـqueue `ai_chat`: `infrastructure/frappe_raven_chat_bridge/deploy/ai_chat_worker.conf` في supervisor،
   و`supervisorctl reread && supervisorctl update` (بيضيف برنامج جديد بس، من غير restart للباقي).

**أثره على الـbench (عشان يبقى معروف ومكتوب):**
- custom fields على DocTypes بتاعة Raven (`after_install`/`after_migrate` في `provisioning.py`)، يعني جداول الـsite
  بتاع الجامعة بتتغيّر بإضافة أعمدة.
- `doc_events` على `Raven Message` و`Raven Channel` و`User` (`after_delete`، وده مقفول إلا لو اتفعّل صراحة).
- `scheduler_events` كل 5 دقايق (`reconcile_pending_handoffs`)، وبيبص على رسايل البوت بس.
- زرار المساعد في صفحات الـLMS (`after_request`).
- worker جديد على الـqueue `ai_chat`.

**الرجوع:** `bench --site <site> uninstall-app raven_chat_bridge` (بيسأل ويعمل backup)، أو restore للـbackup اللي
في الخطوة 1، وشيل برنامج الـsupervisor.

---

## 8. تدوير المفاتيح

القاعدة: **المفتاح الجديد يتضاف الأول، وبعدين الاستخدام يتحوّل، وبعدين القديم يتشال.** وبعد كل تغيير في
`files/`: `dc --profile init up --no-deps keys-init`، وبعدين restart للخدمة اللي بتستخدمه.

| المفتاح | الطريقة |
|---|---|
| `GATEWAY_API_KEYS` / `MODEL_GATEWAY_API_KEY` | ضيف مفتاح جديد لـ`GATEWAY_API_KEYS` (لحد 4)، و`dc up -d gateway`، وغيّر `MODEL_GATEWAY_API_KEY` في `app.env`، و`dc up -d api dispatcher library-worker`، وبعدين شيل القديم من `gateway.env` |
| keyrings الـservice auth | `key_id` جديد لنفس الـpurpose في الطرفين (سيرفرنا والـbench)، والتوقيع يتحوّل، وبعدين القديم يتشال. الملفات بتتقري تاني لما الـmtime يتغيّر (كل 30 ث تقريبًا) |
| `RAVEN_CHAT_SERVICE_TOKEN` / `RAVEN_BRIDGE_CALLBACK_TOKEN` | تتغيّر في الطرفين في نفس الوقت (فيه ثواني ممكن طلبات تترفض؛ الـbridge بيعيد المحاولة كل 5 دقايق) |
| `RAVEN_CHAT_CURSOR_SECRET` | بيتغيّر لوحده؛ الـcursors القديمة بس اللي بتبطل |
| Qdrant API key | `qdrant.env` و`app.env` بنفس القيمة، و`dc up -d qdrant api dispatcher library-worker` |
| كلمة سر `<RAG_DB_USER>` في MariaDB | `ALTER USER '<RAG_DB_USER>'@'%' IDENTIFIED BY ...` من جوه `mariadb-rag` (من الملف، من غير عرض)، وبعدين `DATABASE_URL` في `app.env` و`files/mariadb-app-password` (الملف ده ملك UID 999 من §2.3، فتعديله بـ`sudo`، ومن غير ما القيمة تظهر)، وrestart للتطبيق |
| `MODAL_PROXY_TOKEN` | من Modal / `prepare2` على جهاز الإدارة، و`gateway.env`، و`dc up -d gateway` |
| شهادات TLS | ملفات جديدة في `files/`، و`keys-init`، و`dc up -d api gateway`. الـgateway: قبل انتهاء الـ397 يوم |
| `LANGSMITH_API_KEY` | من LangSmith، و`langsmith.env`، و`dc up -d api dispatcher library-worker` |

---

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
  و3 بس بيوصلوا للموديل، وكل واحد منهم معاه الـchunk اللي قبله واللي بعده (`RERANK_CANDIDATES=20`،
  `RERANK_KEEP=3`، `NEIGHBOR_SEEDS=3`). `RAVEN_LIBRARY_NEIGHBORS_ENABLED` اتلغى ومش متضبط (لو `true` الـprocess بيرفض يقوم).
- **الشبكات:** `backend` (`internal: true`، كل الـdata stores هنا بس)، و`egress` (الـgateway لـModal، والـapi
  والـdispatcher والـworker للـbench وLangSmith).
- **الحماية:** `no-new-privileges`، و`cap_drop: ALL` في كل container (MariaDB والـone-shots بياخدوا الـcaps
  اللي الـentrypoint محتاجها بس)، و`read_only` + `tmpfs` للـapi والـdispatcher والـgateway، والـimages الخارجية
  بالـdigest.
- **الـhealthchecks:** الـapi والـgateway بـHTTPS على loopback، وMariaDB بـ`healthcheck.sh`، وRedis بـ`PING`،
  وQdrant بـ`/healthz`. الـdispatcher والـworker مالهمش HTTP، فالـhealthcheck بيثبت إن الـprocess عايش بس.

---

## 11. تشغيل مزامنة الـLMS

المزامنة بتقرا الكورسات والدروس والملفات من الـLMS (عن طريق الـbridge، بطلبات موقّعة بس) وبتحطها في المكتبة.
بتشتغل جوه `library-worker` نفسه (`python -m scr.integrations.lms_sync_app` = الـworker العادي + المزامنة)، ومفيش
service جديدة. مفتاح واحد بيشغّلها أو بيوقفها في الـAPI والـworker مع بعض: `RAVEN_LMS_SYNC_ENABLED`
(في `x-app-environment`، من `RAG_LMS_SYNC_ENABLED` في `.env.production`؛ لو مش متحط = `false`).

### 11.1 على الـbench (`site_config.json`)

بعد §7، وبنفس الـbackup بتاع §7 خطوة 1:

```bash
bench --site <site> set-config raven_chat_bridge_lms_sync_principal 'rag-lms-sync@service.invalid'
bench --site <site> set-config --parse raven_chat_bridge_enabled true
bench --site <site> set-config raven_chat_service_url 'https://<RAG_API_AUTHORITY>'
```

- `raven_chat_bridge_lms_sync_principal`: **نفس القيمة بالظبط** اللي في `RAG_LMS_SYNC_PRINCIPAL` (الشكل
  `<label>@service.invalid`؛ ده اسم مش سر). الـbridge بيرفض أي طلب قراءة LMS من صاحب تاني، والـAPI بيرفض أي
  إشعار من صاحب تاني.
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

```bash
grep -E '^RAG_LMS_SYNC_(ENABLED|INTERVAL_SECONDS|PRINCIPAL)=' /opt/rag-assistant/config/.env.production
```

- `RAG_LMS_SYNC_PRINCIPAL` = نفس قيمة الـbench (بيوصل للـAPI والـworker كـ`RAVEN_LMS_SYNC_PRINCIPAL`). الـAPI
  بيقارن بيها توقيع كل إشعار (من غيرها: `503 lms_sync_not_configured`)، والـworker بيوقّع بيها كل قراءة.
- `RAG_LMS_SYNC_INTERVAL_SECONDS` (افتراضي `3600`، من 300 لـ604800): كل قد إيه مزامنة كاملة، عشان التغييرات اللي
  ما بتطلعش إشعار (ترتيب الدروس، مسح chapter).
- `RAG_LMS_SYNC_ENABLED=true`، وبعدين:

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
من M13)، من جوه الـcontainer عشان تاخد نفس الإعدادات:

```bash
dc exec library-worker python -m tools.lms_sync plan          # قراءة بس من الـLMS: أعداد وتقدير (من غير DB ولا GPU)
dc exec library-worker python -m tools.lms_sync run --yes     # بيحط job مزامنة كاملة دلوقتي (بيصرف GPU عن طريق الـworker)
dc exec library-worker python -m tools.lms_sync status        # الـjob الحالي وآخر job خلص، والموارد حسب الحالة
dc exec library-worker python -m tools.lms_sync report        # الصفحات المقبولة والمتسابة لكل مورد + ملف عينات 0600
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
sed -i 's/^RAG_LMS_SYNC_ENABLED=.*/RAG_LMS_SYNC_ENABLED=false/' /opt/rag-assistant/config/.env.production
dc config --quiet && library_gate_ready && dc up -d api library-worker
```

بعدها الـworker بيبطّل ياخد مزامنات وما بيحطش مزامنات دورية، والـAPI بيرفض الإشعارات صراحةً (مش بيقبل شغل
محدش هيعمله). الـchat والمكتبة بيكمّلوا عادي، واللي اتعمله index قبل كده بيفضل موجود (الإيقاف مش بيمسح حاجة).
عشان توقف الإشعارات من ناحية الـbench كمان: `bench --site <site> set-config raven_chat_bridge_lms_sync_principal ''`.
الرجوع: نفس 11.2 بـ`true`.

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
