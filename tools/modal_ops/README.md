# حارس Modal على db-server

يحمي الجولة إذا نام اللابتوب؛ يعمل كوحدة systemd مستقلة على المضيف، خارج حاوية القبول.
يقرأ العلامتين من `/srv/rag/.tools/ac8p12-<run8>`؛ مسار الحاوية هو `/operator`، واسمها `rag-operator-ac8p12-<run8>`.
`health.json` نبض متحكم الخادم وليس نبض اللابتوب؛ استخدم ملف `laptop-heartbeat` المستقل.

قواعد الإيقاف الخمس:
1. الأداة لم تبدأ، والنبض مفقود أو عمره أكبر من 300 ثانية.
2. وجود `harness-finished.json` بعد مهلة سماح 60 ثانية.
3. مضي `tool-timeout + 300` ثانية منذ البدء دون علامة انتهاء؛ الافتراضي 1200 ثانية.
4. بلوغ 120 دقيقة GPU أو الحد التقديري `usd-cap − 2`؛ الافتراضي 27 دولارًا.
5. فشل رصد Modal ثلاث مرات متتالية مع نبض قديم؛ الأخطاء وحدها مع نبض حديث لا توقف.

أثناء تشغيل الأداة لا يلزم النبض لاستمرارها؛ غيابه وحده لا يوقفها. القاعدة الخامسة تتطلب الإشارتين معًا.
التقدير للجولة منذ تثبيت الحارس، وليس فاتورة مساحة العمل: L4 بسعر 1.3986 وL40S بسعر 3.4146 دولار/ساعة،
مع هامش CPU/ذاكرة `4×0.0473 + 32×0.008` لكل ساعة GPU و0.25 دولار ثابتة.
تُحتسب المدة من إدراج المهمة وتشمل عدد GPUs؛ تُستعاد القياسات بعد إعادة تشغيل الحارس.
المثبّت يفحص Python ≥3.12 وModal: أولًا `DEADMAN_PYTHON` ثم `/opt/rag-assistant-acceptance-*/.venv/bin/python3` بالأحدث mtime أولًا، ثم بيئات `/srv/rag` ثم Python النظام.
المسار المثبت لدى المنسق هو `/opt/rag-assistant-acceptance-3c6ccc1/.venv/bin/python3`؛ Python النظام بلا Modal.
يمكن تحديد المفسّر عبر `sudo DEADMAN_PYTHON=/absolute/venv/bin/python3 ... install ...`؛ لا يثبت اعتماديات.
يرفض التثبيت إن لم يتوفر المفسّر؛ توافر Python داخل حاوية المشغل وحده لا يكفي لوحدة المضيف.

النشر من جذر المستودع على Mac؛ ينشئ `install -d -m 755 /srv/rag/tools/modal_ops` المسار غير الموجود:
```sh
ssh -o BatchMode=yes root@72.60.95.72 "ssh -o BatchMode=yes root@100.84.70.7 'install -d -m 755 /srv/rag/tools/modal_ops'"
scp -p -o BatchMode=yes -o ProxyJump=root@72.60.95.72 tools/modal_ops/{deadman_guard.py,install_deadman.sh} root@100.84.70.7:/srv/rag/tools/modal_ops/
```
جهّز `deadman.env` بصلاحية 0600 ويحتوي فقط `MODAL_TOKEN_ID` و`MODAL_TOKEN_SECRET`، دون طباعة القيم.
لا يوجد alias باسم `db-server`؛ الاتصال عبر المضيف الوسيط فقط. استبدل `RUN8` بمعرّف الجولة ذي الثماني خانات الست عشرية.
هذه الأسطر الثلاثة ينفذها المشغل من اللابتوب: تثبيت عند prewarm، نبض كل 30 ثانية، إزالة عند disarm:
```sh
ssh -o BatchMode=yes root@72.60.95.72 "ssh -o BatchMode=yes root@100.84.70.7 '/srv/rag/tools/modal_ops/install_deadman.sh install RUN8 /srv/rag/.tools/ac8p12-RUN8/deadman.env'"
while :; do ssh -o BatchMode=yes root@72.60.95.72 "ssh -o BatchMode=yes root@100.84.70.7 'touch -- /srv/rag/.tools/ac8p12-RUN8/laptop-heartbeat'"; sleep 30; done
ssh -o BatchMode=yes root@72.60.95.72 "ssh -o BatchMode=yes root@100.84.70.7 '/srv/rag/tools/modal_ops/install_deadman.sh uninstall RUN8 /srv/rag/.tools/ac8p12-RUN8/deadman.env'"
```
يطبع المثبّت الأسطر الفعلية أيضًا؛ `commands <run8> [env-file]` يطبعها دون تثبيت.
يبقى على مشغل اللابتوب التثبيت قبل التسخين، وتشغيل حلقة النبض، وإيقاف الحلقة والإزالة عند نزع التسليح.
الإزالة توقف وحدة الحارس وتمحو ملف الاعتماد بـ`shred`؛ لا توقف Modal ولا تغيّر Press أو flags.
الحارس لا يلمس Press/flags؛ إطفاؤها والتحقق منها مسؤولية المشغل عند disarm.
حارس اللابتوب يصبح استشاريًا فقط؛ حارس الخادم هو المسؤول عن الإيقاف المتحقق منه.

عند الإيقاف يأمر جميع التطبيقات المطابقة في المساحة والبيئة المحددتين، ويعيد المحاولة كل 30 ثانية حتى 15 دقيقة.
لا يعد نجاح CLI إثباتًا: يتحقق من `APP_STATE_STOPPED` ومن عدم وجود مهام GPU نشطة عبر إعادة RPCs.
يكتب كل دورة `deadman/deadman-control.json` ذريًا بصلاحية 0600، ثم `deadman-stopped.json`:
`{reason, at_utc, attempts, verified, gpu_minutes, usd_estimate}`؛ attempts عدد أوامر الإيقاف.
الخروج 0 يعني إيقافًا متحققًا، و3 يعني عدم التحقق؛ افحص `verified` قبل نزع التسليح.
الخروج 4 يعني استثناءً غير متوقع؛ يعيد systemd تشغيل الحارس بعد 5 ثوانٍ دون حد لمعدل البدء.
السجلات بيانات تشغيلية فقط، بلا محتوى طلبات أو أسرار. لا توجد GitHub Actions.

CLI: `--run-root --app-name --environment --workspace --env-file --heartbeat-file`
`--heartbeat-max-age --gpu-minutes-cap --usd-cap --tool-timeout --poll --state-dir`.
للفحص المحلي: `python -m ruff check tools/modal_ops test/tools/modal_ops` و`python -m pytest test/tools/modal_ops -q`.
