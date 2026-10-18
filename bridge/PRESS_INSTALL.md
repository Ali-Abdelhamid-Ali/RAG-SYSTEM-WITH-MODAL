# تثبيت raven_chat_bridge عبر Press — A₀

المسار التشغيلي الملزم هو [RUNBOOK](../infrastructure/production/RUNBOOK.md)، §§1–7:
export WP7 → App Source → App Release full pin → group الجامعة وحدها → candidate/build-only
بعد disk gate → rehearsal → backup-site → deploy → install-app → migrate داخل agent → postflight.
نجاح build لا يعني site-installed. التطبيق فقط يدخل bench؛ backend وretrieval على host3،
والتوليد على Modal الجامعة. لا backend في Press ولا source overlay في الحاوية الحية.

WP7 تسلّم مستودع تطبيق ماديًا مُصدّرًا، root pyproject وraven_chat_bridge/ وDocTypes/assets/
patches وSDK wheel مثبتة بالبصمة وlicense/provenance/SBOM. تستخدم Press **artifact WP7** بعد
مراجعة اسم المستودع ومسار manifest الناتجين؛ لا تستخدم رابط monorepo أو commit الإصدار القديم.
مرجع app name في project/tool.bench/hooks هو raven_chat_bridge. جميع الملفات مادية، بلا
symlinks إلى monorepo أو `scr/` أو weights. Python>=3.12، واختبار صورة الجامعة Python3.14.8
مع Frappe16.34.0/Raven3.0.0/LMS2.63.0؛ اختبار --no-deps أو wheel وحده ليس بروفة Press.

تحقق من wheel/sdist ومطابقة hashes مع export manifest قبل إنشاء App Source. الـvendored SDK
تأتي pin من WP7؛ لا تنسخ بصمة قديمة من هذه الوثيقة ولا fallback إلى PyPI. root links لا تزال
حتى يغير المشغّل App Source إلى export ويتحقق من rebuild، ثم يزيلها WP7.

الإعدادات تبدأ AI-off؛ لا browser-auth أو callbacks أو native-reader inbound أو stream/cache/
LangSmith. Answer Vault مشفرة وRaven بطاقة ID/status فقط؛ فحص الإذن الحي لا يستبدل بعضوية DM.
مفاتيح purpose منفصلة في RO mounts دائمة عبر Press؛ لا token في set-config أو image أو logs.
ربط bot/DM وعزل motc_web_chat من WP9، ودليل محرك الجامعة الفعلي من WP10 قبل pilot.

`deploy/ai_chat_worker.conf` و`deploy/assistant_files_worker.conf` نماذج rehearsal فقط، لا تنسخ
إلى live supervisor: Press تولد العاملين وإعداداتهما من group/agent. راجع RUNBOOK §3: قالب
agent الحالي يقرأ typo `no_of_wokers`؛ لا تصلح JSON وحدها. يلزم قارئ `no_of_workers` مصحح
ومختبر أولًا ثم ai_chat×1/timeout45 وassistant_files×1/timeout120، وتحقق بعد rebuild ثانية.
ارفع gunicorn إلى2 وحدد3vCPU/6GiB من group bench_config عبر workflow Press الإداري، لا default
agent أو Bench.background_workers. caps على الورق أو Agent Job Success لا تثبت enforcement.

راجع [أدوات rollout](../tools/press_rollout/README.md) للـdry-run وplan digest وread-before-write
وjournal؛ لا تتضمن fixture أدلة حيّة أو IDs جاهزة للتشغيل. بوابة البناء used≤75% وfree≥100GiB
وأيضًا≥2×build peak+20GiB، وتشمل ERP/registry وbuilder. الوضع84% بعد التحصين ما زال مرفوضًا.

rollback تعيد candidate السابقة مع AI-off وschema متوافقة وVault/tombstones محفوظة؛ إذا تعذر
التوافق أبقِ AI-off وأصلح للأمام. لا uninstall ولا drop ولا استرجاع DB قديمة فوق بيانات الجامعة.
