# اختبار backup/restore المحلي عبر Compose

هذا runner اختياري لـroot بعد مراجعة socket grant. لا يغيّر tests runner
الافتراضي. socket يمنح Docker daemon access؛ لا تشغّل معه إلا اختبار
round trip المحدد. يستخدم الاختبار stackين synthetic فقط:
`rag-backup-test` و`rag-backup-test-restore`. يجب التأكد مسبقًا من عدم وجود
مشروع آخر بهذين الاسمين؛ cleanup للاختبار يعمل `down -v` عليهما فقط.

يلزم official Linux Docker CLI image مثبت بـdigest، مع Compose
plugin، وrunner `rag-mvp-validation-tests:20261017-r3` المحلي. لا تستخدم
macOS Docker binary داخل Linux ويجوز لـroot جلب official vendor image المراجعة قبل البناء؛ لا تستخدم
صور الحساب الشخصي ولا تستبدل pin بـtag متحرك.

```bash
export RAG_OPS_REPO_ROOT="$PWD"
# قيمة كاملة راجعها root: docker:<version>-cli@sha256:<64hex>
export DOCKER_CLI_IMAGE='docker:28.5.2-cli@sha256:625d9431a9f54c5a2bc90f24f0e1c3d55b1349fd857dd85035f98c2c9acbdd4d'
docker compose -f infrastructure/mvp_validation/compose.yml \
  -f infrastructure/mvp_validation/compose.ops.yml --profile ops build ops
mkdir -p "$RAG_OPS_REPO_ROOT/.cache/m13/rc2-backup-e2e"
docker compose -f infrastructure/mvp_validation/compose.yml \
  -f infrastructure/mvp_validation/compose.ops.yml --profile ops \
  run --rm --no-deps ops
```

الـcheckout read-only؛ مسار evidence الوحيد writable هو
`.cache/m13/rc2-backup-e2e` في نفس absolute host path، حتى يرى Docker
secrets وbind mounts التجريبية. `pytest` يدير basetemp الخاص به فقط.
`RAG_BACKUP_SECRET_MODE=0644` يخص passwords عشوائية مؤقتة للاختبار، ولا
تُستخدم بيانات أو credentials حقيقية. يتطلب الاختبار images المراجعة في
`backup-test.compose.yml` وhelper image محليًا أو يجلب root official vendor pins المراجعة عند الحاجة.
احتفظ بـ`results.xml` كدليل؛ النتيجة غير المنفّذة ليست نجاحًا.

راجع root pin الرسمي أعلاه لـ`docker:28.5.2-cli` (index متعدد المنصات).
لم يُبنَ ops image ولم يُنفّذ live round trip ضمن التأليف؛ root يراجع
ويشغّل هاتين الخطوتين.
