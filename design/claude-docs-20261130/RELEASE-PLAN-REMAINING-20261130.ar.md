# الخطة: كل اللي فاضل لحد الريليز على `main` (2026-11-30)

> **الحالة وقت الكتابة:**
> - **الإنتاج:** `27d9a1c`، على السيرفر وعلى Modal (`prepare2 --profile burst-3500`، حساب `ali-abdelhamid-ali`).
> - **`dev`:** نفس الكود، ومعاه commit واحد زيادة. الـcommit ده بيضيف الملف ده، وتقرير الحمل، وسكربتات الاختبار اللي اتشغّلت على السيرفر (`tools/load/server/`).
> - **`main` ماترفعش.** شرط المالك لـ`main`: «كل حاجة مظبوطة 100%». وهدف 3500 سؤال في نفس الثانية والـGPU بارد، كلهم يتجاوبوا في ≤ 8 دقايق، **ماتحققش**.
> - **قبل أي حاجة على `main`:** نفكّر المالك بقرار PR #118 (مش موافَق عليه، واترجع بـ#120)، ونستنى أمره.
>
> **بأمانة:** commit ده فيه كود اتجرّب على الإنتاج، وكمان سكربتات تشغيل مكتوبة للسيرفر ده بالذات (مساراته ومجلداته)، مش أدوات عامة. وكل اللي مش متأكد منه 100% مكتوب صريح تحت.

## 1. اللي اتعمل ومتأكد منه (كله على `dev`)
| commit | التعديل | الدليل |
|---|---|---|
| `63c0904` | أداة تصدير المقاطع بتحوّل اسم المقرر لـ`lms-course/<sha256>` | بنك 30 ألف سؤال مختلف من الـ3 مقررات |
| `ed9d188` | keep-alive العميل أقل من السيرفر: `RAVEN_CHAT_KEEPALIVE_EXPIRY_SECONDS=2`، و`RAVEN_LIBRARY_QDRANT_KEEPALIVE_EXPIRY_SECONDS=2`، والـgateway `--timeout-keep-alive 20`. وقاعدة إعادة البحث بتتبع `.source` | 300 و800 بقوا 100%، والخطأين اختفوا |
| `a6630d1` | `request_id` بتاع دفعة الحمل بيتحسب من الـlabel | التشغيلة التانية ماترفضتش 417 |
| `dcfdf23` | مفيش توليد بيبدأ قبل المهلة بأقل من 30 ث (`RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS`). وفشل المهلة بيتسمّى صح (`native_library_e2e_deadline_exceeded`). و`admission_full` بيتمرّر `not-dispatched` | ماعادش فيه `uncertain` عند المهلة |
| `27d9a1c` | keep-alive بين خادم الـGPU وSGLang = 2 ث، والخطأ في الاتصال بـSGLang بقى `sglang_not_reached` ويتمرّر `not-dispatched` (ومعاه نشر Modal) | 1000 بارد = 1000/1000، وصفر uncertain |

- **الحزمة:** 10019 نجح، و0 فشل. والـratchet 287 (الـbaseline 288).
- **e2e:** 38/39. الفشل الوحيد هو حالة الـ4 صور المعروفة (حد MedMO-8B-Next، مكتوب في `/opt/rag-assistant/ci/e2e-known-failures`).
- **المراقبة:** فحص الـ15 مكوّن PASS. وGrafana على Tailscale بس.
- **التقرير الكامل:** `design/claude-docs-20261130/SERVER-LOAD-REPORT-20261129.ar.md` (نسخة من التقرير المحلي).

## 2. اللي في الـcommit ده ومش متأكد منه 100%
- **سكربتات `tools/load/server/`:** اتشغّلت فعلًا على السيرفر، وهي اللي طلّعت الأرقام. لكن:
  - **ماعليهاش اختبارات وحدة**، وفيها مسارات السيرفر بالاسم (`/opt/rag-assistant/...`، وأسماء مجلدات التشغيلات اللي فاتت في `PREV`).
  - `deploy_release.sh` فيه `OBS_BACKUP=/opt/rag-assistant/backups/20261129T173150Z`، وده لازم يتحدّث في الريليز الجاية.
  - `burst_steps.sh` و`burst_verify.sh` و`ab_otel_export.sh` **بيكتبوا في `.env.production`** (بيفتحوا نافذة الطلاب الوهميين وبيقفلوها). ولازم ماحدش يشغّلهم وقت الطلاب الحقيقيين.
  - **المطلوب قبل `main`:** نحوّلها لأداة واحدة بإعدادات (مش مسارات ثابتة)، ومعاها اختبار `bash -n` وshellcheck في `test/tools/production/`، أو نسيبها مرجع تشغيل ونكتب ده صريح في الـRUNBOOK.
- **أداة `cleanup_synthetic_rows.sh`** بتمسح من 4 جداول. لو ظهر جدول جديد فيه `owner`، الصفوف بتاعته مش هتتمسح. ولذلك `count_synthetic_rows.sh` بيدوّر في كل الأعمدة، ولازم يتشغّل بعد المسح ويطلّع صفر.
- **التعديلات التلاتة الأخيرة (`ed9d188` و`dcfdf23` و`27d9a1c`)** عدّت الحزمة واتقاست على الإنتاج، **بس ماتراجعتش مراجعة مستقلة** (وكيل تاني أو مراجعة بشرية). وده لازم قبل `main`.

## 3. مشكلة الـcontainers اللي فاضلة شغالة على Modal (اتحقق منها 2026-11-30 13:45 UTC)
- **الملاحظة:** فيه 2 containers شغالين في app `rag-query-path-inference` من ساعات (من 00:24 UTC ومن 08:28 UTC).
- **اتأكد بـ`modal container exec`:** **الاتنين CPU، مش GPU.** مفيش `/dev/nvidia*` ولا `nvidia-smi`. يعني **مفيش GPU بيتحاسب عليه**، والتكلفة بتاعة CPU صغيرة.
- **فرضية Prometheus اترفضت:** طلبات `GET /metrics` اللي ظهرت في سجلات الـGPU يوم 11-29 بدأت بعد تشغيل المراقبة، بس الـcontainers فضلت شغالة بعد ما Prometheus اتقفل حوالي 13 ساعة. **Prometheus رجع اشتغل** (ready 200).
- **اللي فاضل:**
  1. نعرف مين الـfunction اللي جوه كل container (`ScaleController`، أو web endpoint الـ`gpu_scale`، أو الـcron `gpu_scale_guard`)، من `modal app logs --show-container-id` على الـid.
  2. نعرف ليه مابتنامش: `scaledown_window`، أو `min_containers`، أو طلب دوري من السيرفر (الـgateway بيبعت تلميح التوسع؟).
  3. **الإصلاح:** `scaledown_window` صغير للـCPU functions، أو `min_containers=0` صريح، في `deployment.py` بإعداد، واختبار.
  4. **التحقق:** بعد ساعة من غير أسئلة، `modal container list` = صفر.
  5. **ومعاه:** مصدر طلبات `/metrics` على الـGPU يوم 11-29 (`172.20.0.1`) لسه مش معروف، ولازم يتعرف.

## 4. الهدف اللي ماتحققش: 3500 في نفس الثانية والـGPU بارد، كلهم في ≤ 8 دقايق
**المقاس:**
| الدفعة | النتيجة |
|---|---|
| 100 / 300 / 800 / 1000 بارد | 100% |
| 3500 دافي | 75% (التفريغ 5.5 إجابة/ث) |
| 3500 بارد بـ6 dispatchers | 39% (الصحيان 292 ث، والـload 23.7 على 8 cores، ورجّعناها 3) |

**عنق الزجاجة:** CPU الـdispatcher (كل process = core واحد بسبب الـGIL، وحوالي 0.5–0.58 core-ثانية لكل إجابة). الـGPU والـgateway وMariaDB عندهم مساحة.

**الحساب:** لو الصحيان 150 ث، محتاجين ≥ 10.6 إجابة/ث. ولو 290 ث، ≥ 18 إجابة/ث. النهارده 5.5.

**الخطوات بالترتيب (الأرخص الأول)، وكل واحدة بقياس قبل وبعد:**
1. **OTel sampling:** `RAG_OTEL_SAMPLE_RATIO` من 1.0 لـ0.1، أو tail sampling (الأخطاء والبطيء 100%). المقاس: الـexport بياخد حوالي 15% من CPU (0.578 ← 0.493). **قرار مراقبة**، والتنفيذ إعداد بس.
2. **تشغيل الـ5 switches بتاعة الجزء 3** (`RAVEN_DB_CONNECTION_PIN_ENABLED`، و`RAVEN_JOB_ATTEMPT_MEMO_SECONDS=60`، و`FRAPPE_REST_CHANNEL_PROOF_SECONDS=30`، و`RAVEN_JOB_QUARANTINE_INTERVAL_SECONDS=5`، و`RAVEN_SUMMARY_PRECHECK_ENABLED`). اتقاسوا محليًا: CPU الـdispatcher −24%. **المطلوب:** قياس 3500 دافي على السيرفر.
3. **D1 (unit of work)** وتقليل CPU لكل إجابة. الهدف ≤ 0.25 core-ثانية. ده كود، ومحتاج profile بـ`py-spy` على الـdispatcher تحت الحمل الأول.
4. **نعيد قياس عدد الـdispatchers** بعد 1–3. 6 dispatchers وصّلوا الـload لـ23.7 قبل التحسين.
5. **GPU memory snapshot** (`enable_memory_snapshot` و`enable_gpu_snapshot`) لتقصير الصحيان من حوالي 290 ث. مدفوع، ومحتاج `answer_replay` بنفس الإجابات و3 إقلاعات من غير أعطال.
6. **سيرفر CPU منفصل للتطبيق.** ده **قرار تكلفة للمالك**، وهو الحل الوحيد اللي بيبعد الخطر عن MariaDB بتاعة الجامعة وقت الدفعات.

**البوابة:** 3500 بارد = 100% جوه 480 ث من القبول، وصفر uncertain، والـload على السيرفر < 14 (الـguard).

## 5. نواقص تانية قبل الريليز
1. **مقاييس CPU للـhost والـcontainers مش موجودة في Prometheus** (مفيش cAdvisor ولا node-exporter في stack الـCompose). نضيفهم للمراقبة بحدود موارد، وعلى Tailscale بس.
2. **الصور (D-5):** حالة الـ4 صور بتفشل لأن MedMO-8B-Next مابيقراش الصور. القرار للمالك: موديل صور منفصل (Qwen3-VL-8B أو MedMO-8B)، ولا يفضل معروف.
3. **تسليم Modal لحساب الشركة:** مهمة مجدولة `handover-20261201` (1 ديسمبر، 09:00 بتوقيت القاهرة). بعدها `prepare_secrets --rotate modal` على السيرفر، وbackup قبله، وe2e.
4. **إشعار إبراهيم** بالمراقبة (containers بس، من غير أي تغيير في الفايرول أو البورتات): الملف جاهز، والمالك هو اللي يبعته.
5. **مطوّر الموبايل:** العقد المتغيّر (`material` الافتراضي `none`، و`course` اختياري، والصور من غير مادة، و`Retry-After`، و`job_done`). يتبلّغ قبل ما يعتمد عليه.
6. **CLAUDE.md** (ملف محلي ومتجاهل في git) بيتحدّث بالحالة دي في نفس الجلسة.
7. **الـself-hosted runner** لسه مش متسجّل، فأي push على `main` مش هيعمل deploy تلقائي. الخطوات في `design/review/CICD-HANDOFF-20261124.ar.md` (محلي).

## 6. خطة التأكيد قبل `main` (كل البنود لازم تعدّي)
1. **محليًا:** الحزمة على MariaDB بـ0 فشل، و`make lint-ratchet` ≤ 287، وبوابات k8s على الـoverlays كلها، و`gitleaks` نضيف.
2. **مراجعة مستقلة** للـ3 commits الأخيرة، ولأي كود من البند 4.
3. **النشر على السيرفر:** backup (`backup.sh`)، وبعدين `start_build.sh`، وبعدين `deploy_release.sh` بـ`C` و`SUMS` (بعد تحديث `OBS_BACKUP`)، والـdispatcher لوحده لو اتعاد إنشاؤه، وبعدين فحص المراقبة.
4. **e2e:** `assistant_e2e.py --images --raven` = 39/39، أو 38/39 بالحالة المعروفة بس.
5. **دفعات الحمل بالليل** (`burst_steps.sh` بـ`STEPS="1000 3500"`، والـguard شغال):
   - 1000 بارد = 100%؛
   - **3500 بارد = 100% جوه 480 ث**، وصفر uncertain؛
   - مفيش طالب حقيقي اتأخر أكتر من 8 دقايق؛
   - النافذة اتقفلت (`printenv RAVEN_LOAD_TEST_ACTORS_ENABLED` = فاضي أو `false`).
6. **التنضيف:** `cleanup_synthetic_rows.sh` بعد backup الصفوف، وبعدين `count_synthetic_rows.sh` = صفر.
7. **Modal:** `check_modal_runtime_cost.py` بـ`MODAL_PROFILE=ali-abdelhamid-ali`، ومفيش GPU شغال، و`modal container list` = صفر بعد الهدوء (البند 3).
8. **تقرير نهائي** بالأرقام قبل وبعد.
9. **تذكير المالك بقرار PR #118**، وبعدين بأمره: push على `main` (fast-forward، من غير force، على `https://github.com/bdcbiz/RAG-SYSTEM-MVP-UNI.git`)، وبعدين مقارنة الكود الشغال بـ`main`.

## 7. الترتيب المقترح
1. البند 3 (الـcontainers الـCPU) والبند 5.1 (cAdvisor/node-exporter): رخاص ومحليين.
2. البند 4.1 و4.2 (إعدادات بس)، وبعدين 3500 دافي وبارد بالليل.
3. البند 4.3 (D1)، وبعدين القياس.
4. لو لسه أقل من 100%: 4.5 (snapshot، مدفوع)، و4.6 (قرار المالك).
5. البند 6 كامل، وبعدين `main`.
