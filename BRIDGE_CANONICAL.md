# Canonical bridge source and release packaging

`bridge/` is the canonical Frappe app source in this development monorepo.
Press must consume the generated standalone app repository. The tag workflow
builds and installs its wheel on Python 3.12 and 3.14 before releasing images. The monorepo root
is a `rag-system-dev` tooling project with no runtime packages or dependencies.

Export offline using Python 3.12 or newer:

```sh
python tools/release/export_app_repo.py --ref HEAD --out /tmp/raven-app
python tools/release/export_app_repo.py --verify --out /tmp/raven-app
```

Outputs are physical files: app package (hooks/modules/patches/public/DocTypes),
`deploy/`, bridge tests and their fixtures, `contracts/`, project metadata and
only the reviewed `raven_service_auth-0.2.1` wheel. `contracts/assistant_v2/`
from WP1 is included when present at that revision. No backend, infrastructure,
`.env*`, links or recognized credentials are accepted. The scanner checks
private keys, common provider tokens and literal credential assignments; it is
an additional gate, not a claim to recognize every possible secret.

`SOURCE-REVISION.json` binds the monorepo commit, Git bridge tree, file modes,
sizes, SHA-256 digests and export tree hash. The hash covers canonical JSON of
all file entries except that self-referential source record. Files and dirs use
normalized permissions and the commit timestamp. Two exports of the same
revision have identical bytes, modes, timestamps and hashes. `--worktree` is
available for review of uncommitted app changes, marks that provenance and is
refused by the release manifest builder. Outputs never overwrite existing trees.

`SBOM.cdx.json` is an offline CycloneDX 1.5 inventory of direct app requirements,
including the SDK version/hash. Unresolved dependency ranges are explicitly
identified; this is not a transitive lockfile. The local wheel URL deliberately
uses Press's installation path `/home/frappe/frappe-bench/apps/raven_chat_bridge/vendor/`
with a SHA-256 fragment. An installation elsewhere needs the same app path or a
reviewed dependency-location adaptation. No backend dependencies enter Bench.

The `v*` workflow builds the API (`infrastructure/images/api.Dockerfile`), WP5
gateway (`scr/gpu_modal/gateway/Dockerfile`) and retrieval
(`infrastructure/retrieval/Dockerfile`). All use one frozen Git snapshot. OCI
archives include BuildKit SBOM attestations; the manifest verifies their blobs
and source labels and binds their distribution digests, app tree and the API
image's single Alembic head. `app-repo.tar` preserves modes across artifact
upload/download and is verified byte-for-byte against the app tree; use that
archive as the Press repository input. All three image definitions are required before any build; missing retrieval refuses a release.
Set repository variable `RELEASE_PYTHON_BASE` to a reviewed
`python:3.12-slim@sha256:<digest>` and `RELEASE_SBOM_GENERATOR` to a reviewed
`docker/buildkit-syft-scanner@sha256:<digest>` before building. WP5/WP6 own the base/model
pins and runtime content of their Dockerfiles.

Registry publishing is disabled by default. Explicit repository variable
`RELEASE_PUSH_IMAGES=true` enables only the private-registry copy after verified
artifacts are uploaded. Set `RELEASE_REGISTRY=hostname/namespace` and secrets
`RELEASE_REGISTRY_USER` / `RELEASE_REGISTRY_PASSWORD`. Skopeo uses a temporary
private authfile and preserves the bound OCI digests; a registry receipt records
pushed references. No workflow deploys or contacts Press/Modal. The callback-era `tools/production/{build,install}_release.sh` entrypoints are retired. Use `tools/release` and the reviewed Press rollout plan.

During transition ONLY, root Bench discovery can be explicitly enabled:

```sh
RAVEN_BRIDGE_LEGACY_BENCH=1 make legacy-bench-enable PY=python
# Perform the legacy discovery/rehearsal, then restore the tooling metadata:
make legacy-bench-disable PY=python
```

The flag rewrites root packaging metadata; do not commit the temporary change.
Normal builds, CI and exports never enable it. `bridge/pyproject.toml` continues
to describe the actual app. The root `raven_chat_bridge/*` compatibility links
and `infrastructure/frappe_raven_chat_bridge` remain for existing installations;
export does not follow them. After WP8 moves Press App Source to a reviewed,
physical exported repo and proves build/install/migrate/rebuild discovery,
remove those links in a separate change and retire the opt-in command. The old
`BRIDGE_SOURCE_PROVENANCE.json` records the initial import only; current release
parity is proved against canonical source and the generated provenance.

## C2A Full auth — مصدر غير مفعّل

Full auth native نصف مستقل بعقد assistant-v2.1/full-r1، مع master/auth gates مغلقة وC3 native coverage hold. لا تمثل bootstrap/renew/logout تنفيذ consumers أو قبول capabilities كاملة. ملكية C3 دائمة؛ session rows وgrants/revokes منفصلة. المرايا v21 مستقلة runtime، وتصدّر pure contracts/assistant_v21 للاختبارات فقط دون backend أوconfig أوlinks. لا dependency أوSDK جديدة، ولا بناء أوتثبيت أوتشغيل في هذه الدفعة.

## C4a: ملاحظات مصدر داخلية فقط

تقرأ وحدتا `full_sources` و `full_academic` graph عامة محدودة، مع رفض EC-DEMO و aliases وسجل Source خاص. تنتجان أنواع C1 الخاصة بـ academic catalog و tombstone و file parts داخليًا فقط، مع `content_grant=False`. لا تضيف هذه الدفعة RPC أو outbox أو StagePermit أو GPU أو backend consumer.

`StudentScopeSnapshot` ملاحظة وليست certificate أو grant. يجب حسم primary/range/phantom semantics وتفعيل body ports في C4b قبل إصدار صلاحيات العمل. أصل PDF يبقى Native File؛ أما public lesson text فتستخدم codepoint offsets بلا PDF أو صفحات مصطنعة. سجلات index CAS لا تثبت Qdrant ولا atomic transaction بين DB و Qdrant. إيصال cleanup الداخلي port مستقبلي موثوق، وليس native ACK أو دليل حذف vectors.

تظل master/source switches مغلقة افتراضيًا. الحدود الحالية PDF بحجم 25 MiB و 200 صفحة و parts بحجم 512 KiB؛ والنص العام 512 KiB. لا تشمل الدفعة DOCX أو PPTX أو video أو OCR أو instructor content. الاختبارات المحمولة تستخدم named doubles ولا تثبت native permissions أو parser image الفعلي. لم يشغّل المؤلف المصدر أو الاختبارات؛ قبول native مرحلة مستقلة.

## C4b-1: نقل أكاديمي غير مفعّل

تضيف full_file_transport و full_academic_outbox خدمة metadata/parts منفصلة عن C2 AuthEvent. تتطلب preview/confirm/status طلب native POST حقيقية و CSRF و Origin و User/SID و System Manager حديثة؛ لا تمنح selectors أو Admin role صلاحية الطالب. preview تستعمل قراءتي C4a فقط وتسمح alias-ledger writes، بلا publish/withdraw قبل mass forecast وموافقة confirm المطابقة. الحدود: 8 مصادر و 50 MiB و 30 ثانية تحضير؛ كل مصدر يحرر معاملته قبل التالي. apply metadata نهائية ≤ ثانية مع rollback كامل عند تغير/تجاوز.

الأجزاء 512 KiB تحت SDK HTTP cap الحالي 1 MiB. Part receipts تستخدم library purpose الفعلية، و control response تبقى result-write. outbox/transfer metadata فقط؛ claim/fence/slot commit قبل CPU/HTTP، و Source→Event→Transfer lock order. حتى 3 consumed attempt slots لكل event/part و original deadline ثابتة 300 ثانية؛ ليس هذا عداد HTTP فعليًا. verified part ACK لا تثبت assembly أو native ACK أو حذف vectors أو readiness؛ لا تستدعى cleanup/index-ready من النقل. تغير المصدر يلغي النقل ويحتاج preview/confirm جديدة، دون mass withdraw تلقائي.

جميع gates مغلقة افتراضيًا، ولا worker تصدر Student أو service GPU permit. C1/A0/C2/C3/C4a cores بلا تعديل. لا native business-app writes أو paid calls. الاختبارات المصدرية والـ SDK synthetic crypto ليست native acceptance. C4b-2 و UI و consumers و result writer ليست جزء هذه الدفعة.


### تصحيح مراجعة C4b-1: النقل وfreshness وترتيب الأقفال

الـhelper الجديدة تعتمد صراحة على `httpx==0.28.1` وتستعمل AsyncHTTPX مع deadline تعاونية واحدة 12 ثانية تشمل انتظار headers وقراءة body. لا redirects أو proxy environment أو retries، وTLS وhostname verification يبقيان إلزاميين. تظل DNS executor shutdown وtransport cleanup حدّين معروفين قد يتجاوزان deadline؛ لا ادعاء hard wallclock 12 ثانية. يُرفض استدعاء sync wrapper من event loop قائمة قبل إنشاء coroutine أو HTTP. تكرار أسماء response headers دون اعتبار حالة الأحرف يرفض قبل دمجها أو التحقق من التوقيع؛ لا تعديل SDK.

تُعاد قراءة native graph وpublic body أو File لنفس catalog snapshot بعد HTTP وقبل تسوية ACK. تغير المصدر يلغي event القديمة ولا يقدّم transfer cursor. Tombstone لا تعيد قراءة أصل مسحوب أو تحييه. سبق وصول metadata إلى peer لا يمكن محوه بإلغاء ledger محلية؛ ACK هنا ما يزال إيصال نقل فقط.

تأخذ preparation native Course وgraph قبل Source. تأخذ confirm جميع Course anchors الموجودة بترتيب ثابت قبل فحص native النهائي وSource CAS وEvent وTransfer. تكرار native checks داخل C4a يحدث تحت anchors المحجوزة نفسها؛ لا انتظار Course جديدة بعد Source. غياب Course ملاحظة محدودة، لا range lock أو phantom-proof grant. هذه orchestration لا تغيّر native writers أوعزل الجامعة، ولا تدّعي linearizability. تُحرر المعاملة قبل كل HTTP.

اختبارات هذه الدلتا تستخدم actual SDK0.2.1 بمفاتيح synthetic وHTTP fake فقط، وتثبت الوصول إلى HTTP وpeer verify وresponse signing والرفض المحدد لكل mutation. slow headers وdrip body وTLS handshake وsocket cleanup تُختبر عبر TLS loopback صناعية داخل Compose المعزولة، لا ضد الجامعة. fixtures تستعمل site متسقة دون تعديل goldens أو تخفيف binding. المصدر غير مفعّل، ولم ينفذ المؤلف هذه الاختبارات أو قبولًا native.

## C4b2: Native adapters لـ Full، مصدر غير مفعّل

هذه الإضافة تربط C2 و C3 و C4a بنقل Full، ولا تمثل تفعيل backend أو GPU أو قبولًا على الجامعة. مفاتيح `assistant_full_native_adapters_enabled` و `assistant_full_academic_sync_enabled` افتراضيًا OFF. لا تكفي flag لتخطي C5: طلب ingest مدفوع يعيد قرار `profile-disabled`، و `PrivateReady` الموقعة وحدها لا تغيّر حالة المصدر إلى Ready. لا تحول transport ACK إلى job admission أو cleanup أو index readiness. مسار result writer وواجهة Full وقراءة نص الإجابات خارج هذه الدفعة.

الـ RPC الجديدة سبع فقط، POST أصلي مع Origin و CSRF و User/Sessions حالية و C3 ownership/conversation فعلية:

| RPC | inputs | output |
|---|---|---|
| `full_turns.library_tree` | `conversation_id, course_alias=None, cursor=None` | aliases و taxonomy محدودة، `content_grant=False` |
| `full_turns.prepare` | `conversation_id, native_message_id, academic_ids, private_ids, image_file_ids, request_id` | IDs-only `BrowserJobSubmit`، حالة handoff، `api_admission=False` |
| `full_turns.poll` | `conversation_id, job_id` | حالة موقعة إن وجدت و typed checkpoint processing، بلا answer plaintext |
| `full_files.private_intent` | `conversation_id, expected_sha256, expected_bytes, request_id` | intent ثابتة بعد ACK تسجيلها فقط؛ الأصل المشفر عند ownRAG |
| `full_files.private_reuse` | `resource_id, version` | `{state, authority:null}` أثناء الانتظار؛ `PrivateReuseAuthority` بعد Ready موثوقة فقط |
| `full_files.private_read` | `resource_id, version` | `FileReadAuthority` حديثة للأصل بعد storage و ownership ACK، مستقلة عن نجاح الفهرسة |
| `full_files.private_forget` | `resource_id, version, request_id` | tombstone ثابتة و cleanup pending، مع fencing محلي فوري |

`prepare` تعيد قراءة Raven Message داخل ordinary thread الخاصة بـ C3؛ browser لا يرسل question أو Owner أو native grant. دفتر Turn يحتفظ بـ question SHA/bytes/revision و immutable binding فقط، ويعاد بناء `NativeJobEnvelope` من السؤال الأصلي عند النقل. لا نسخة plaintext في outbox. المكتبة الخاصة دائمة لنفس Owner بعد login جديد؛ logout يمنع pending starts ولا يحذف الأصل. foreground polling لا يجدد deadline ولا remints grant ولا يعيد embedding لمورد Ready. لا توجد هوية SID محفوظة تُستعمل كصلاحية.

فترة native observation تبدأ قبل أول query و lock wait، وتُراجع عند الإصدار وقبل النقل وبعده، بحد إصدار ≤ 1s. هذه ليست hard HTTP deadline أو linearizability تجاه native writers. صلاحية `NativeTurnAuthority` مستقلة ≤ 30s؛ deadline الأصلية للـ job خمس دقائق، و HTTP لها deadline تعاونية 12s مع connect sub-budget 3s، دون retries داخل HTTP. توجد residual DNS/cleanup races معلنة. لا HTTP أثناء احتفاظ Bridge بأقفال native؛ لا تغييرات isolation أو native writers.

### بروتوكول Full native و nonces

SDK الموردة `0.2.1` لا تتغير. المسار POST `/v2/bridge/control`، و native image PUT `/v2/bridge/files/full-r1/images/{transfer_id}/parts/{part_index}`. الجديد `full_native_control` فقط يراجع **same-purpose** response عبر SDK الفعلية، مع profile/contract-set negotiation صريحة؛ jobs/library/library-admin/chat-metadata حسب الطلب، ولا fallback إلى result-write أو إسقاط purpose في principal. A0 و C2 و control القديمة تبقى كما هي.

التزام producer: signature nonce للطلب تساوي `FullControl.poll_nonce`. تُوقَّع الاستجابة بـ signature nonce **جديدة مستقلة**، بينما `FullResponse.poll_nonce` تعيد correlation nonce الطلب. وبالمثل `NativeImagePartReceipt.request_nonce` تعيد nonce الطلب، ولا تكون nonce توقيع الاستجابة. request self-verification تستهلك nonce الطلب؛ إعادة استخدامها لتوقيع الرد تفشل replay. كل محاولة جديدة توقع envelope/nonce جديدة، لكن ControlEvent payload و idempotency و deadline تبقى ثابتة.

بعد crypto verification ناجحة تُحفظ response nonce بـ commit و close **قبل** typed JSON validation أو fresh native checks أو Source CAS. هذه transaction تخص replay فقط: لا ACK أو permit أو ready فيها. لذلك signed malformed body أو stale local fence لا تحرر nonce لإعادة الاستعمال. Unknown/duplicate JSON و case-duplicate headers و wrong scope و replay تبقى fail-closed. الاختبارات الجديدة تنفذ SDK sign/verify الحقيقية عبر HTTP port synthetic، ولا تمثل اتصالًا بالخدمة المنشورة.

### private ingest correlation

`ingest_id = storage.reference_id('full-private-ingest', site, upload_id, resource_id, resource_version)`.
الصيغة الدقيقة: `tuple_sha = SHA256(UTF8(JSON(parts, ensure_ascii=False, separators=(',', ':'))))`، ثم `UUIDv5(NAMESPACE_URL, 'assistant-v2:' + tuple_sha)`، دون normalization أو joining مبهم. vector synthetic ثابتة:

- parts: `["full-private-ingest","synthetic.invalid","10000000-0000-4000-8000-000000000001","20000000-0000-4000-8000-000000000002",1]`
- tuple SHA: `8dbbab2c5719e8c07e0b4d764e673cdf69ba9750a55722faefa5e532b50890dc`
- ingest UUID: `b5550b92-743e-5b48-8bd9-b8cd4291d3e7`

original deadline = `intent.issued_at_ms + 300000`، لا يغيرها poll أو login أو محاولة HTTP. upload authority لا تتجاوز هذه المدة أو session expiry. `PrivateFilePart` تبقى بين browser و ownRAG حسب C1، ولا تمر عبر academic put_part أو NativeImagePart. request الخاصة بالـ ingest لا تحتوي Job/Binding/question، وتطلب embedding فقط؛ C5 تحتاج actual trusted storage/deployment/readiness facts قبل أي allow.

### LMS automatic dirty ledger

Full sync ON تكتب native hooks سجلات IDs-only في `Assistant Full Academic Dirty` داخل transaction الأصلية، ثم enqueue بعد commit؛ OFF تحفظ A0 notice كما كانت. لا parsing أو bytes أو HTTP داخل hook. targeted/discovery/reconcile حصص مستقلة محدودة؛ صفحة 20+sentinel، دفعة ≤ 8 موارد و 50MiB و CPU preparation 30s. Discovery ليست إذن سحب: destructive auto-forecast لدرس واحد فقط، مرتبط بـ native notice موثوقة وكل known sources؛ broad/missing/ambiguous/cross-course/overflow ينتقل إلى needs-confirmation دون partial withdrawal. `Source → Event → Transfer → Dirty` تأتي بعد sorted native Course/graph checks، ولا أقفال عبر HTTP.

تغير source ينسحب قبل restage. بقاء Source withdrawn/pending حتى C5 أمر مقصود؛ transport ACK لا يستدعي `acknowledge_withdrawal` أو `record_index_ready`. يلزم receipt مع actual trusted producer facts و Source/event/version/generation/operation CAS قبل تفعيل ذلك لاحقًا. لا ادعاء atomic DB+Qdrant أو عدم إعادة embedding أثناء انتقال المحتوى. لا توسعة DOCX/video/OCR أو semester مصطنعة أو instructor fields.
