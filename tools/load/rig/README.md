# Rig محلي

LANE DECISION: override يمسح env_file للـgateway ويقصر شبكة GPU على internal — منع وراثة عناوين Modal المدفوعة.
لم يُشغّل هذا الـrig تلقائيًا؛ يلزم Docker وصورة التطبيق الحالي وقاعدة محلية مهيأة ومهاجرة.

1. جهز صورة التطبيق الحالي باسم `LOAD_APP_IMAGE` (افتراضي rag-assistant-app:latest)، ومتغيرات قاعدة local_backend المحلية وفق إجراءات المشروع.
2. صدّر `LOAD_REPO_ROOT` لمسار worktree المطلق و`LOAD_TLS_DIR` لمجلد جديد خاص خارج git، ثم `bash tools/load/rig/prepare_tls.sh`.
3. صدّر `LOAD_PROXY_TOKEN` لقيمة مؤقتة معزولة، و`LOAD_GATEWAY_KEYRING` لمسار inbound keyring خاص بالمعمل (صيغة service_auth الأصلية، مفتاح gateway، site=load.invalid). الـgateway يعمل signed مع replay Redis مستقل AOF/noeviction وauthority=127.0.0.1:28000 (يمكن ضبط LOAD_GATEWAY_AUTHORITY). ثم شغّل:
   `docker compose -f infrastructure/local_backend/compose.yml -f tools/load/rig/compose.override.yml up -d`
   Compose ≥2.24.4 مطلوب لـ`!reset`. لا تستخدم env الإنتاج. الخدمة gateway الحالية وصورتها تبقيان حقيقيتين، وكل upstream يذهب إلى fake-modal عبر TLS محلي.
4. اضبط عمليات API/dispatcher/inbox/worker المحلية لتستخدم `FRAPPE_REST_BASE_URL=http://127.0.0.1:18081` وهوية البوت `assistant@load-test.invalid` وFrappe REST integration وRaven inbox كما يعرّف المشروع. الـfake يقبل مفاتيح اختبار مؤقتة فقط ويعيد lt-N من introspection.
5. `RAVEN_LOAD_TEST_ACTORS_ENABLED=true`, `RAVEN_LOAD_TEST_COURSES=anatomy`, `RAVEN_LOAD_TEST_MODERATORS=moderator@load-test.invalid`؛ استورد catalog الوهمي وجهز فهرسًا حقيقيًا للمقرر لاختبار البحث.
6. `python tools/load/rig/make_tokens.py --count 20000 --output tools/load/rig/students.tokens`؛ كل iteration تستعمل طالبًا جديدًا. لا تستعمل dev_static المحدود بـ500.
7. جهز SERVICE_KEYS_FILE خاصًا (0600)، مصفوفة مفاتيح المعمل `{key_id,purpose,site,secret_b64,status:"active"}`، بالأغراض chat-metadata/library/library-admin/gateway، واربط counterparts في خدمات المعمل وفق service_auth. لا تطبع الملف ولا تضفه إلى git.
8. شغّل sampler ثم smoke/contract-all قبل السعة. chats يحتاج CHAT_ID/CHAT_OWNER/CHAT_CHANNEL/CHAT_MESSAGE_ID/CHAT_SOURCE_MESSAGE_ID من محادثة اختبار مهيأة. التوقيع والـclaim يطابقان service_auth الحقيقي.

chaos ينفذه الأوركستراتور البشري في المعمل فقط (dispatcher stop/start، Redis/MariaDB restart، ثم تبديل الصورة). سجّل الوقت والمرحلة؛ شغّل recovery بعد إيقاف وصول أسئلة جديدة وراقب queue=0/uncertain=0. k6 لا يتحكم في Docker/Kubernetes. FAKE_COLD_SECONDS يحتاج إعادة تشغيل fake-modal قبل cold-start.
