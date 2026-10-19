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
