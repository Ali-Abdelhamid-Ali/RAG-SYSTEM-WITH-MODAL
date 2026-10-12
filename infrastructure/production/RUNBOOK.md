# Runbook الإنتاج: مساعد Raven على سيرفر الجامعة

الدليل ده لصاحب المشروع ومدير المشروع. بيشرح إزاي نرفع الـstack على سيرفر الجامعة `72.60.94.29`،
وإزاي نرجع لنسخة سابقة، ونعمل backup وrestore، ونوقف Modal في الطوارئ، ونغيّر المفاتيح.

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
| O1 | **بوابة المكتبة لسه `isolated` بس.** الـAPI والـdispatcher بيرفضوا `RAG_LIBRARY_ENABLED=true` لو `RAVEN_SERVICE_AUTH_ENVIRONMENT` مش `isolated` (`scr/integrations/library_access.py` `initialize_isolated_library_runtime`، و`scr/integrations/raven_job_service.py` `compose_native_library_context`) | الـcompose ده بيحط `production`، فالـAPI مش هيقوم لحد ما الكود يتعدّل | تاسك كود منفصل: البوابة تقبل `production` مع signed auth وTLS. الملف ده **ما غيّرش الكود** |
| O2 | **مولّد الـkeyrings معمول للـisolated بس.** `infrastructure/raven_isolated/prepare_service_auth_keyrings.py` مثبّت فيه `SITE = "raven.localhost"` وkey ids `isolated-*` | الـkeyrings لازم تتربط باسم الـsite الحقيقي (`RAG_FRAPPE_SITE`) | تاسك أداة: نسخة production بنفس الـ`LAYOUT` (نفس الـpurposes والملفات)، والـsite والـkey ids من الإعدادات. والـ`key_id` بتاع الـpurpose `gateway` هو `RAG_GATEWAY_KEY_ID` |
| O3 | **شهادة TLS للـAPI لازم الـbench يثق فيها.** الـbridge بيستخدم `requests` بالـCA الافتراضي | `production` بيرفض HTTP العادي في الاتجاهين (`scr/shared/service_auth.py`)، فالـbench لازم يكلّمنا `https` | **الأفضل:** شهادة عامة (Let's Encrypt بـDNS-01) لاسم زي `rag-api.<domain>`، ومفيش أي تعديل على الـbench. **البديل:** شهادة من الـCA الداخلي + `REQUESTS_CA_BUNDLE` على الـbench (ده تعديل على بيئة الـbench، ومحتاج موافقة) |
| O4 | **عنوان الـbench ووصول ليه** | الـcallback والـidentity بيروحوا لـ`RAG_BENCH_BASE_URL` | من المستخدم (مكتوب في البلان) |
| O5 | **نتيجة الفحص القرائي T0.7** | لازم نعرف: Docker متثبّت؟ إصداره؟ الـports، والفايروول، والـRAM/CPU/الديسك، والشبكات الموجودة | لو Docker **مش** متثبّت: وقّف. تثبيته بيعدّل `iptables` وممكن يتخطّى `ufw`، ومحتاج موافقة منفصلة |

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
```

### 2.2 الكود

```bash
cd /opt/rag-assistant/releases
git clone --branch <release-tag> --depth 1 <repo-url> <release-tag>
ln -sfn /opt/rag-assistant/releases/<release-tag> /opt/rag-assistant/current
```

### 2.3 الأسرار (بتتولّد على السيرفر، ومحدش بيشوفها)

```bash
umask 077; cd /opt/rag-assistant/secrets
gen() { python3 -c 'import secrets; print(secrets.token_urlsafe(48))'; }
gen > files/mariadb-root-password
gen > files/mariadb-app-password
# الـentrypoint بتاع MariaDB بيقرا الملفين دول بعد ما يبقى المستخدم mysql (UID 999)
sudo chown 999:999 files/mariadb-root-password files/mariadb-app-password
```

بعدين اكتب `app.env` و`gateway.env` و`qdrant.env` على نفس أسماء `secrets.example/` بالظبط، والقيم بتتكتب
للملف مباشرة من غير ما تظهر على الشاشة. مثال لسطر:

```bash
printf 'RAVEN_CHAT_SERVICE_TOKEN=%s\n' "$(gen)" >> app.env
```

- `DATABASE_URL` = `mysql+pymysql://rag_app:<نفس files/mariadb-app-password>@mariadb-rag:3306/rag_assistant?charset=utf8mb4`
  (اكتبه بـ`printf` من الملف نفسه، من غير عرض).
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
cp /opt/rag-assistant/current/infrastructure/production/.env.production.example /opt/rag-assistant/config/.env.production
# عدّل القيم: RAG_APP_IMAGE/RAG_GATEWAY_IMAGE = rag-assistant-{app,gateway}:<release-tag>،
# RAG_API_BIND_IP (عنوان الـinterface اللي الـbench بيوصله، مش 0.0.0.0)، RAG_API_AUTHORITY، RAG_FRAPPE_SITE،
# RAG_BENCH_BASE_URL، RAG_GATEWAY_KEY_ID، RAG_EGRESS_SUBNET (ما يتعارضش مع `docker network ls` و`ip route`)
dc config --quiet && echo compose-ok          # بيتأكد من القيم من غير ما يطبع حاجة
df -h /var/lib/docker                         # البناء محتاج مساحة؛ لو أقل من 15 GB متاح، وقّف
dc build api gateway
docker image inspect --format '{{.Id}}' "$(grep '^RAG_APP_IMAGE=' /opt/rag-assistant/config/.env.production | cut -d= -f2)" \
  >> /opt/rag-assistant/ops/image-ids.txt     # سجل للرجوع (§6)
dc --profile init up --no-deps keys-init originals-init      # لازم يطبع keys-init-ok ويخرج 0
dc up -d mariadb-rag redis auth-replay qdrant
dc ps                                                        # الأربعة healthy
dc --profile init up qdrant-init                             # collections وindexes، create-if-absent
```

### 2.6 الـmigration (أول مرة وكل release فيه revision جديدة)

1. backup لـMariaDB بتاعتنا (§5.1). (أول مرة القاعدة فاضية، وبرضه بنعمله عشان نثبت إن الأمر شغّال.)
2. `dc --profile migrate run --rm migrate` (= `alembic upgrade head`).
3. الفحص: `dc exec -T mariadb-rag sh -c 'MYSQL_PWD="$(cat /run/secrets/mariadb_root_password)" mariadb -uroot -N -e "SELECT version_num FROM rag_assistant.alembic_version"'`
   لازم يطلع آخر revision في `alembic/versions/`.
4. الـAPI عمره ما بيعمل DDL وهو بيقوم؛ الـmigration بتتعمل بالأمر ده بس.

### 2.7 التشغيل

```bash
dc up -d          # بيشغّل الـlong-running بس؛ الـone-shots في profiles ومش بيقوموا هنا
dc ps             # كله healthy (الـdispatcher والـworker: liveness للـprocess بس)
curl -sk -o /dev/null -w '%{http_code}\n' "https://${RAG_API_BIND_IP}:8443/v1/health/live"   # من السيرفر
```

وبعد كده §3 (الفايروول)، و§7 (الـbridge)، و§1.1 (فحص المواقع).

---

## 3. الفايروول (برجوع تلقائي)

الـport بتاع الـAPI منشور على `RAG_API_BIND_IP` بس. Docker بينشر الـports قبل `ufw`، فـ`ufw allow/deny`
**مش كفاية** للـport ده؛ القاعدة بتتحط في chain `DOCKER-USER`.

### 3.1 قبل أي تعديل: snapshot + timer رجوع

```bash
ts=$(date +%Y%m%d-%H%M%S); d=/root/rag-fw-$ts
sudo mkdir -p "$d" && sudo cp -a /etc/ufw "$d/ufw"
sudo sh -c "iptables-save > $d/iptables.rules; ip6tables-save > $d/ip6tables.rules"
sudo systemd-run --on-active=300 --unit=rag-fw-rollback \
  /bin/sh -c "cp -a $d/ufw/. /etc/ufw/ && iptables-restore < $d/iptables.rules && ip6tables-restore < $d/ip6tables.rules"
```

(البديل لو `systemd-run` مش متاح: `echo "<نفس الأمر>" | sudo at now + 5 minutes`، والإلغاء بـ`atrm`.)

### 3.2 القواعد

```bash
# الـAPI: الـbench بس (الـport الأصلي قبل الـDNAT)
sudo iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdst "$RAG_API_BIND_IP" --ctorigdstport 8443 \
  ! -s "$BENCH_IP" -j DROP
# الـcontainers بتوعنا ما يوصلوش لـMariaDB الجامعة على الـhost
sudo ufw deny from "$RAG_EGRESS_SUBNET" to any port 3306 proto tcp
```

### 3.3 التأكيد، وبعدين إلغاء الرجوع

- من سيرفر الـbench: `curl -sk -o /dev/null -w '%{http_code}' https://<RAG_API_AUTHORITY>/v1/health/live` = 200.
- من أي جهاز تاني: الاتصال لازم يفشل.
- SSH لسه شغّال، و§1.1 زي الـbaseline.
- بعدها بس: `sudo systemctl stop rag-fw-rollback.timer`.

### 3.4 تثبيت القاعدة بعد الـreboot

قواعد `DOCKER-USER` بتتمسح مع الـreboot. بنضيفها في `/etc/ufw/after.rules` (بعد backup للملف ومعاه timer
الرجوع نفسه في §3.1) كبلوك `*filter` فيه `:DOCKER-USER - [0:0]` ونفس القاعدة، وبعدين `sudo ufw reload`،
وتكرار §3.3.

---

## 4. ترقية لـrelease جديد

1. §1.1 + backup كامل (§5).
2. checkout للـtag الجديد في `releases/<new-tag>`، وتحديث `RAG_APP_IMAGE`/`RAG_GATEWAY_IMAGE` للـtag الجديد.
3. `ln -sfn` لـ`current`، و`dc build api gateway`، وتسجيل الـimage IDs.
4. لو فيه revision جديدة: §2.6.
5. `dc up -d`، و`dc ps`، و§1.1.
6. **الـimages القديمة ما تتمسحش** (ده اللي بيخلّي الرجوع ممكن).

---

## 5. الـbackup والـrestore

كل الـbackups في `/opt/rag-assistant/backups/<ts>/`، ومعاها `SHA256SUMS`. انسخها برّه السيرفر بعد كل مرة.

### 5.1 MariaDB بتاعتنا

```bash
ts=$(date +%Y%m%d-%H%M%S); b=/opt/rag-assistant/backups/$ts; mkdir -p -m 0700 "$b"
dc exec -T mariadb-rag sh -c 'MYSQL_PWD="$(cat /run/secrets/mariadb_root_password)" exec mariadb-dump -uroot \
  --single-transaction --routines --triggers --events --databases rag_assistant' | gzip > "$b/mariadb-rag.sql.gz"
gzip -t "$b/mariadb-rag.sql.gz" && (cd "$b" && sha256sum * > SHA256SUMS)
```

**Restore** (بعد إيقاف اللي بيكتب: `dc stop api dispatcher library-worker`):

```bash
gunzip -c "$b/mariadb-rag.sql.gz" | dc exec -T mariadb-rag sh -c \
  'MYSQL_PWD="$(cat /run/secrets/mariadb_root_password)" exec mariadb -uroot'
dc start api dispatcher library-worker
```

### 5.2 Qdrant (snapshots)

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

### 5.3 الملفات الأصلية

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
   الـmigration (§5.1). ما تعتمدش على `alembic downgrade` إلا لو الـrevision بتدعمه ومتجرّب.
4. `dc up -d`، و`dc ps`، و§1.1.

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
   `raven_chat_bridge_enabled 1`، و`raven_chat_service_url https://<RAG_API_AUTHORITY>`،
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
| كلمة سر `rag_app` في MariaDB | `ALTER USER 'rag_app'@'%' IDENTIFIED BY ...` من جوه `mariadb-rag` (من الملف، من غير عرض)، وبعدين `DATABASE_URL` في `app.env` و`files/mariadb-app-password`، وrestart للتطبيق |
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

- **الـservices:** `api` (`RAG_RUN_MODE=api`، TLS على 8443، الوحيد اللي ليه port)، و`dispatcher` (`job-dispatcher`)،
  و`library-worker` (`library-worker`)، و`gateway` (`GATEWAY_ENVIRONMENT=production`، TLS داخلي)، و`mariadb-rag`،
  و`redis` (locks وstreams)، و`auth-replay` (Redis بـAOF و`noeviction`)، و`qdrant` (بـAPI key). والـone-shots:
  `keys-init` و`originals-init` و`qdrant-init` (profile `init`)، و`migrate` (profile `migrate`).
- **الشبكات:** `backend` (`internal: true`، كل الـdata stores هنا بس)، و`egress` (الـgateway لـModal، والـapi
  والـdispatcher والـworker للـbench وLangSmith).
- **الحماية:** `no-new-privileges`، و`cap_drop: ALL` في كل container (MariaDB والـone-shots بياخدوا الـcaps
  اللي الـentrypoint محتاجها بس)، و`read_only` + `tmpfs` للـapi والـdispatcher والـgateway، والـimages الخارجية
  بالـdigest.
- **الـhealthchecks:** الـapi والـgateway بـHTTPS على loopback، وMariaDB بـ`healthcheck.sh`، وRedis بـ`PING`،
  وQdrant بـ`/healthz`. الـdispatcher والـworker مالهمش HTTP، فالـhealthcheck بيثبت إن الـprocess عايش بس.
