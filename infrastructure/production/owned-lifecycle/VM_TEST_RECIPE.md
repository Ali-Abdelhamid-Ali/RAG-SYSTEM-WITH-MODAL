# اختبار P4 المحلي — root ينفذه لاحقًا فقط

الكاتب لم ينشئ VM أو Docker runtime. OrbStack machine تشارك kernel المضيف؛ machine جديدة مع nested Docker تعطي دليل network/userspace جزئيًا فقط، ولا تثبت host boot أو kernel isolation. `ubuntu-dev` القائم لا يُمس. مساحة الجهاز الحالية6.5 GiB غير كافية لافتراض full VM؛ لا download أوإنشاء آلي. root يقرر المساحة والصورة والموارد.

Full VM مطلوبة: Linux منفصل kernel/systemd، Docker بنفس build/backend وlive-restore=true، nft/iptables versions موثقة، قرص كافٍ ومنافذ لا تصل إلى LAN الجامعة، snapshot قابل للرجوع. ثلاث namespaces أوclients تمثل bench المصدر المأذون والمصدر المرفوض وhost-local؛ interfacetailscale0 تجريبي والعناوين الموثقة نفسها **داخل VM معزولة فقط**، دون ربط Tailscale حقيقي.

1. capture baseline tables وbindings وخدمة TCP unrelated ومواقع synthetic؛ لا أسرار حقيقية.
2. render/install الأدوات والجداول والوحدتين؛ nft --check ثم apply/check. قارن tables غير الخاصة بنا، واختبر unrelated traffic كما كان.
3. ضع listeners وحاويات synthetic على8443 و16379؛ اختبر bench/tailscale0 مسموح، نفسsource علىinterface آخر مرفوض، source آخر مرفوض. host-local مسموح عمدًا. لا IPv6/wildcard/extra bindings.
4. بدّل كل invariant منفردًا: priority/hook/destination/port/source/interface/verdict/extra rule/restart policy/binding/direct-route. check أوpreflight يفشل ولا ينفذ up. config stdout لا يحتوي Env/URL حتى عندfailure.
5. اختبر nft transaction غير صالح: dump/hash جدولنا قبل وبعد يبقى نفسه، والمنافذ المرفوضة لا تصبح متاحة. تحقق typed JSON الحقيقي من nft؛ لا تخفف verifier لتمرير الاختبار دون مراجعة semantics.
6. ابدأ daemon معlive-restore، اقتل daemon فقط **داخلVM**؛ الحاويات الحية تستمر والحارس يمنعsource المرفوض باستمرار. أعد daemon وتأكد no extra bindings ولا policy drift. لا restart Docker الجامعة.
7. host boot كامل: services restart:no؛ ownunit وحدها تبدأ بعدguard. امنع تحميلguard عمدًا، واثبت عدم تشغيل خدماتنا رغمDockerup. أصلح guard وأعد ownunit. يسجل systemd graph ومراقب packet مستمر ووقت listeners؛ لا ادعاءproof من ترتيب unit فقط.
8. أوقف guardunit؛ table يبقى والحماية قائمة. أوقف ownstack؛ جدولguard/AOF/volume تبقى. فشل stop لا يزيل قواعد.
9. TLS باستخدامCA تجريبية مستقلة: verify IP صحيح، wrongCA/wrongIP/plaintext/wrongpassword كلها مرفوضة؛ACLيرفضGET/DEL/EVAL/CONFIGSET وprefixآخر. INFO/CONFIGGET يثبت durability؛nonce NX+TTL وreplay refusal؛restart replay يحفظ AOF. لا workloadطلاب/GPU.
10. preserve traceoverride: أدخل override يحمل marker غير سري، ثمrestart-noآخره؛resolvedconfig يحتفظ بالـmarker وreceiptيحفظ المسارات والبصمات بنفسالترتيب. كلخدماتناrestart:no فعليًا.

Pass يعني matrix receipts صفرتعرض unauthorized وصفرmutationللجداول/الخدماتunrelated، معجردruntimeوالبصمات. فشلأيحالةيوقفproductionreadiness، ولايتحولإلىSKIPصامت. شهادةVMلا تعوضfresh inventory/mوافقاتG2علىالجامعة.


النسخة الحاليةpreprovisioned-only: تُنشأcontainersوالvolumesوالone-shotsفيتحضيرVMالصريحمنrootقبلwrapper؛startupلايعيدmigration. اختبر imageID drift وmissingHealth وstopغيرمكتمل وsubprocessTimeout؛ المتوقعrefusalبلاrawEnv/RedisURL. Artifactops منفصلمنcommitR وبصمات،unitspointversioneddirectory؛rootapprovalreceiptحقيقيلاfixtureفيproduction.
