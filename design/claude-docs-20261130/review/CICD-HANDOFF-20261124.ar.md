# تشغيل الـCI/CD لأول مرة: خطوات المالك (2026-11-24)

> **ليه الخطوات دي عليك إنت:** فيها token تسجيل من GitHub، وأنا ماينفعش أدخّل tokens ولا أتحكم في المتصفح.
> باقي الحاجات جاهزة: الـworkflows، وسكربتات السيرفر، والحارس، والاختبارات.

## 1. على GitHub (مرة واحدة)
1. افتح `https://github.com/bdcbiz/RAG-SYSTEM-MVP-UNI/settings/actions`:
   - **Actions permissions:** خلّيها «Allow all actions» (أو «Allow bdcbiz, and select non-bdcbiz» ومعاها `actions/checkout`).
   - **Fork pull request workflows:** فعّل «Require approval for all outside collaborators».
2. افتح `Settings → Actions → Runners → New self-hosted runner`، واختار **Linux** و**x64**. من الصفحة دي هتحتاج 3 حاجات:
   - **رابط الملف:** الرابط اللي في سطر `curl -o actions-runner-linux-x64-<version>.tar.gz -L <URL>`.
   - **الـSHA-256 بتاعه:** من سطر `echo "<SHA>  actions-runner-...tar.gz" | shasum -a 256 -c`.
   - **الـtoken:** من سطر `./config.sh --url ... --token <TOKEN>`. **صالح ساعة واحدة بس.**

## 2. على السيرفر (كـroot)
> **ملفات الإعداد:** اتنسخت لـ`/root/rag-ci-setup/` (نسخة من `infrastructure/ci/` في الـcommit).

```bash
ssh root@72.60.94.29
```

```bash
read -rs TOKEN && echo "$TOKEN" | bash /root/rag-ci-setup/install_runner.sh '<URL>' '<SHA256>'; unset TOKEN
```

(بعد ما تشغّل الأمر، الصق الـtoken واضغط Enter. مش هيظهر على الشاشة، ومش هيتحفظ.)

**السكربت بيعمل:**
- المستخدم `ghrunner`؛
- `/opt/rag-assistant/ci/`: نسخ root من `deploy.sh` و`rollback.sh` و`e2e.sh` و`runner_guard.sh`؛
- قاعدة sudoers للتلات سكربتات دول بس؛
- الـrunner كـservice، بـlabel ‏`rag-prod`، والحارس قبل كل job.

## 3. القوايم على السيرفر
- **مين مسموح له يشغّل** (اسم GitHub في كل سطر). الافتراضي `Ali-Abdelhamid-Ali` بس:

```bash
nano /opt/rag-assistant/ci/allowed-actors
```

- **حساب Modal اللي النشر بيتعمل عليه:** لحد 1/12 هو `ali-abdelhamid-ali`، وبعدها حساب الشركة:

```bash
echo ali-abdelhamid-ali > /opt/rag-assistant/ci/modal-profile
```

- **دخول Modal للمستخدم `ghrunner`:** محتاجه بس لو كود الـGPU اتغيّر. اعمله بعد أول تشغيل للـchecks، لأنه هو اللي بيبني image الاختبار:

```bash
IMG=$(docker image ls --format '{{.Repository}}:{{.Tag}}' rag-assistant-ci-test | head -1); sudo -u ghrunner docker run --rm -it --user "$(id -u ghrunner)" -v /home/ghrunner:/home/ghrunner -e HOME=/home/ghrunner "$IMG" modal token new --profile ali-abdelhamid-ali
```

## 4. أول تشغيل
- **أي push على فرع غير main:** بيشغّل `ci` (الاختبارات بس).
- **push على `main`:** بيشغّل `deploy`، يعني الاختبارات، ثم الـGPU (لو اتغيّر)، ثم الـrelease، ثم الـe2e، ولو فيه فشل مش متوقع بيرجّع الـrelease اللي قبلها.
- **تنبيه عن `main`:** `main` النهارده عند `ff26e6a`. وأول push من `mvp-0.0.2` هينشر `40e4d37` ومعاه الـCI. **مستني أمرك قبل الـpush.**

## 5. لو حصلت مشكلة
- **الـjob اترفض:** «runner_guard: refused: …». السبب مكتوب، والحل غالبًا إنك تضيف الاسم لـ`allowed-actors`.
- **الرجوع يدوي:**

```bash
sudo /opt/rag-assistant/ci/rollback.sh
```

- **وقف الـrunner:**

```bash
cd /home/ghrunner/actions-runner && sudo ./svc.sh stop
```
