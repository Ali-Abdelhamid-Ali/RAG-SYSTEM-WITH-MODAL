# مصادر fixtures والرخص الأصلية

هذه ملاحظات للمصادر المنقولة داخل اختبارات هذه الحزمة، وليست تعيينًا لترخيص التطبيق كله.

| الملفات | المصدر المثبت | الرخصة المرفقة |
|---|---|---|
| pinned_send_batch.py.fixture وpinned_visibility.py.fixture | The-Commit-Company/raven عندfac2b927982cd2fb84c032715ebd6e4aafc9ea3f | نصGNU AGPL version3 كامل في tests/fixtures/LICENSE.raven.txt |
| pinned_permissions.py.fixture | frappe/frappe عندc1f1e8ec3708750d7254f7f99d869ffb9886f19f | نصMIT كامل في tests/fixtures/LICENSE.frappe.txt، معcopyright2016–2021 Frappe Technologies |

تحمل manifests الخاصة بكل fixture رابطLICENSE مثبتًا وبصمة النص وsource hash وfixture hash. أبقينا نصRavenAGPL كما هو، ولم نستبدله بـMIT. النص الكامل لـFrappeMIT جلبه root من المصدر الرسمي المثبت، وبصمتهSHA256 `bc6001a54ffcc4ab520424d7dbb85b293578efcdcb7d8f8055e00dddf942e5d7`.

كان المصدر المحلي المراجع يحمل تعليقMIT خاطئًا في Raven fixtures وإشارةMIT فيmanifest الخاص بـsend batch. تصحح نسخة publication هذه الملاحظات فقط؛ تسجل PUBLICATION_TRANSFORMS.json بصمات قبل وبعد، ويثبت تطابقAST أن وظائفnative المنقولة لم تتغير. لا يعد هذا تعديلًا للحزمة المجمدة أوruntime البريدج، ولا ينسب الرخصة نفسها لكل المشروع.
