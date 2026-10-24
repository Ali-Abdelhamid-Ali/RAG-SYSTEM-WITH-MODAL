# متطلبات الربط الأصلي قبل التفعيل

هذه متطلبات تشغيل كشفها اختبار محلي اصطناعي على Frappe/Raven/LMS أصليين. رفع المصدر، وإنشاء release، وبناء صورة، وتفعيل خدمة، وقبول إنتاج الجامعة مراحل منفصلة. لا يثبت نجاح HTTP أو OAuth محليًا نجاح واجهة الطالب أو فهرسة الجامعة أو النشر الإنتاجي. يظل حظر بناء صور جديدة قائمًا إلى قرار المالك، ولا تتطلب هذه الوثيقة قراءة قواعد الجامعة أو ملفات إعداداتها.

## الزمن والهوية والكتالوج

يجب ضبط `raven_chat_bridge_timezone` من قيمة Frappe الفعلية: System Settings ثم helper المنطقة الزمنية الفعالة عند فراغ القيمة. `raven_chat_bridge/lms_read.py::_utc` يرفض timestamps غير المزودة بمنطقة زمنية إن غاب هذا الإعداد؛ لا تستنتج المنطقة من نظام المضيف أو البلد. أعطى اختبار الموقع المحلي `Asia/Kolkata` مع System Settings فارغة؛ هذا دليل محلي فقط، وليس إعداد الجامعة المقترح.

نجاح `native_reader.library_identity` الموقّع، أو إرجاع enrollment صحيح، لا ينشئ course nodes داخل قاعدة التطبيق. `scr/integrations/library_browser.py::BrowserLibraryService._actor` يستخدم resolver بهوية حديثة، و`library_access.py` يمنح فقط canonical course refs ذات nodes مستوردة وصحيحة. في التجربة أعادت الهوية مقررين لـA ومقررًا لـB، ومع ذلك كانت عمليات المكتبة 403 عندما كان عدد canonical imported course nodes صفرًا. لا توسع ACL ولا تنشئ grants اصطناعية لتجاوز ذلك.

قبل قبول browser tree أو attachments أو private upload، استورد كتالوج LMS الفعلي الكامل والمخوّل بالمسار الموجود `scr/stores/library/lms_import.py::import_lms_catalog`، ثم تحقق من nodes والعلاقات والنسخة المستوردة. استيراد metadata لا يساوي فهرسة المستندات؛ أول مزامنة محتوى تتطلب جردًا وحجمًا وتكلفة وموافقة المالك وفق خطة التشغيل. لا تتجاوز queue/worker أو تنشر versions يدويًا في SQL. تبقى course/chapter/lesson IDs ومعرفات الموارد canonical ومربوطة بالمالك وenrollment الحالي.

## النقل والإعدادات

OAuth يستخدم issuer/origin المسجلين حرفيًا وcallback الثابت تحت `/assistant-api/auth/callback`، مع Authorization Code وS256 وstate وCSRF الأصليين. proxy يحفظ prefix وHost وHTTPS، ويمرر فقط cookies المخصصة لمسار auth، ولا يمرر native session cookies إلى API. TLS يتحقق من hostname والسلسلة دون تعطيل verification؛ `SSL_CERT_FILE` للعملاء المعتمدين على process trust يحتفظ بالجذور العامة ويضيف CA المحلية عند الاختبار فقط. لا تعرض secrets أو keyrings أو tokens أو cookie values في السجلات. يحتفظ كل عميل بقيمة site/authority الصحيحة؛ نجاح OAuth وحده لا يثبت بقية روابط القراءة أو callback.

browser bearer ليس مفتاح S2S. استخدم purpose الموافق لكل عملية: native-read للقراءة الأصلية، jobs لحالة job/citations، library لعمليات مكتبة الطالب، result-write لتسليم النتيجة. owner يأتي من OAuth/session الموثقة، لا من body المتصفح. يلزم live owner/channel/thread proof قبل الكشف أو التنفيذ. Redis replay مورد تشغيلي مطلوب؛ لا تمسح nonces لتجاوز الرفض. تبقى key IDs وsite وauthority والـaudience متطابقة دون نشر قيم المفاتيح.

العلم الفعلي لفتح النماذج هو `RAVEN_CHAT_WAKE_ON_OPEN`؛ ضعه false في مرحلة auth-only. العلم القديم `RAVEN_MODEL_WAKE_ON_OPEN_ENABLED` لا يحل محله. `RAVEN_LMS_SYNC_ENABLED` و`RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED` علمان مستقلان؛ لا تفترض تشغيلهما من نجاح browser auth. تفعيل manual upload لاحقًا يتطلب اختبار الهوية والملكية والاستخراج والصفحات وsemantic chunks وworker/index مرة واحدة. أبقِ dispatcher/library workers متوقفين ومصفّين خلال مرحلة auth-only، ولا تدّع أن config applied تعني service ready.

## principal والإشعارات

`raven_chat_bridge_lms_sync_principal` هو service principal من النمط المسموح، وليس User طالبًا. الحارس الأصلي يرفض collision مع User بنفس الاسم، ويتحقق من signed native-read owner-only قبل LMS bytes. يجب أن يطابق API `RAVEN_LMS_SYNC_PRINCIPAL` القيمة الأصلية عند تشغيل sync الفعلي.

لا يوجد علم مستقل مفترض لإطفاء native notices: `lms_sync_notify_enabled` يصبح true عند bridge enabled وprincipal صالح وعنوان API صالح. لذلك نافذة اختبار range المحلية مؤقتة ومستقلة بعد fixture commit: لا LMS/File writes، كل workers/scheduler المقصودين متوقفون، API autosync false وwake false، ثم استعادة principal absent بالبصمة الأصلية وإعادة تحميل web. القراءة تُحدث replay nonce؛ لا تصفها بأنها بلا أي أثر. لا تشغّل إعدادًا مؤقتًا على الجامعة.

## حدود القبول

الدليل المحلي الأصلي أثبت OAuth A/B وتبادل tokens وإبطالها وlogout، ثم بروتوكول الربط بـFastAPI. لا يكفي ذلك لقبول Chrome أو full production. يلزم job حقيقي مع callback واحد وreply/message/version IDs مترابطة، مراجع بشرية بصفحات صحيحة، منع التكرار من إعادة document embedding، ودليل LangSmith الفعلي للسؤال والسياق وprompt وsource chunks والرد الخام والنهائي والتقييم وfeedback الصحيح. يلزم حفظ التطبيقات الإنتاجية الأخرى وبصماتها وخطة rollback منفصلة قبل تفعيل أي نشر. لا تنقل أسماء أو قيم fixture المحلية إلى إعداد الجامعة بالتخمين.

## 2026-10-24 A0 addendum: adoption disarm actor recovery

Press redeploy required: yes. Operator image rebuild: no. The CLI and native
relay contracts stay unchanged; this change is confined to the Frappe app.
This is an offline-tested recovery mechanism, not evidence of live acceptance.

The c39 failure was a valid HMAC disarm sealed as Administrator for the expired
adopter `03e010704a861154f73fc9e959acb0dd`. Transfer ownership still belongs to the
acceptance operator. An administrator role alone does not authorize adoption.

With the approved fresh run commissioned once, stop all external controllers
and keep generation, general answers and library push OFF. As the acceptance
operator, rerun the existing native-host command:

```sh
python -m tools.acceptance_v2.deploy.orphans prepare --config recovery.json --output corrected-disarm.json
python -m tools.acceptance_v2.deploy.orphans list --config recovery.json --output preview.json
```

`prepare` follows the immutable adoption chain to the last expired adopter. If
its latest disarm signer differs from the operator, it appends a correction.
The old native run config may already have been removed. The correction copies
the sealed descriptor, preserves its scope/window/approval, and includes
`previous_record_sha256`, the SHA256 of the previous canonical snapshot. Its
deterministic journal name includes that digest; the original permanent disarm
slot is retained and locked. An identical retry returns the existing correction
without inserting or updating anything. No approval window or baseline resets.
Use fresh output filenames because CLI output creation remains exclusive.

Every record in the correction chain must have a valid HMAC, matching descriptor
and predecessor link. Inventory checks the last record's actor. A corrupt seal
refuses with `disarm_signature_invalid`, including during corrective prepare;
it cannot be repaired by appending over the corrupt evidence. An unapproved
last actor refuses with `disarm_actor_unknown`; an older operator seal cannot
be used as fallback. Existing scope, live-run, File ownership, source/card/Vault
provenance, fresh approval and signed baseline checks remain mandatory.

Alternatively, the owner may explicitly approve the administrator's historical
disarm without a correction. Add `disarm_administrator_approval` to the fresh
native `assistant_acceptance_runs[run_id]` configuration as an object with
`action` and base64 `signature`. The action contains exactly:

| Field | Value |
| --- | --- |
| `run_id` | Fresh, live approved run ID |
| `disarmed_run_id` | Expired previous binding's run ID |
| `site` | Native site |
| `administrator` | The disarm snapshot's pseudonymous `operator` digest |
| `owner_approval_sha256` | The fresh run's approval digest |
| `disarm_record_sha256` | SHA256 of the exact canonical disarm snapshot |

Sign `b'assistant-disarm-actor-v1\0' + cleanup_bytes(action)` with the same owner
Ed25519 key trusted by `assistant_acceptance_adoption_public_key_file`. The
domain separates this authorization from an adoption signature. Canonical bytes
are UTF-8 JSON with sorted keys, no whitespace separators, `ensure_ascii=False`
and `allow_nan=False`. The signature pins the exact actor, seal, site, run and
approval digest; missing or invalid approval fails closed. The live run's fixed
window and immutable baseline are checked before transfer. No plaintext identity,
private key, prompt or document content is added to the journal.

After preview, use the existing owner-signed adopt and normal DELETE/completion/
purge/restore procedure. Both transfer and File ownership checks still require
the acceptance operator. Disarm records grant no DELETE permission by themselves.

Regression coverage includes a scrubbed c39 metadata fixture (site replaced;
no production signatures, keys or content), real delivery/card/Vault fixtures,
admin approval rejection controls, linked corrective append, immutable history,
idempotent retries and refusal to fall back after an invalid latest seal/actor.

## Historical adoption actor recovery (2026-10-24)

C40 reached the operator-corrected c36 disarm but refused its historical
Administrator-sealed adoption. Historical records remain immutable. The native
transfer verifier now checks the adoption HMAC first (`adoption_signature_invalid`
on failure), then accepts the operator or an explicitly owner-approved actor
(`adoption_actor_unknown` otherwise). Roles or the Administrator name alone do
not authorize a transfer. Fresh adoptions are still sealed as the current operator.

For a historical administrator record, the fresh acceptance run configuration
must contain `adoption_administrator_approval = {"action": action, "signature": ...}`.
The action must contain exactly:

- `run_id`: fresh acceptance run ID
- `old_run_id`: original creator run ID from the historical adoption
- `adopted_run_id`: historical adoption's `new_run_id`
- `site`: native site
- `administrator`: historical adoption's sealed operator pseudonym
- `owner_approval_sha256`: fresh run's approval digest
- `adoption_record_sha256`: SHA256 of `cleanup_bytes(historical_snapshot)`

The signature is base64 Ed25519 over `b'assistant-adoption-actor-v1\0' +
cleanup_bytes(action)`, verified with the existing owner public key in
`assistant_acceptance_adoption_public_key_file`. This approval permits inventory
verification only; the separate fresh owner-signed inventory approval remains
mandatory for the actual transfer. Existing expiry, scope, disarm, File ownership,
baseline, original-file and chain-link checks remain enforced.

The C40 fixture preserves observed run IDs, actor pseudonyms and disarm metadata,
with site redacted. The evidence did not export the complete adoption snapshot;
tests use a portable synthetic record and ephemeral seals, never live keys or
signatures. No live recovery or commissioning was performed by this code change.
