# Phase-2 revision: assistant-v2-phase2-v1

WP2-CONTRACT implements FINAL-ARCHITECTURE-v2 §6, on top of the frozen A₀ and
general/status contracts. This is a specification/reference validator only.
No runtime route, upload, history, memory, image generation or UI is enabled.
Use in deployment requires accepted Phase1 and the consumer-specific
predecessors/approvals in FINAL-ARCHITECTURE-v2 §6; neither is claimed here.

## Compatibility and negotiation

`phase2.py` and the ten `schemas/phase2_*.schema.json` roots are additive. The
existing `SCHEMA_MODELS`, schemas, valid/negative/HMAC vectors, manifest bytes,
idempotency keys, result ciphertext and AES-GCM AAD are unchanged. The reserved
legacy `profile="extended"` label now also refuses deferred inputs: it is not
permission to bypass A₀. The replacement refusal tests cover history, summary,
image and private resource dependencies under that label.

`Phase2Inputs` requires the exact new revision, a native `Binding`, thread ID
and single course binding, even when the picker is absent. `profile="extended"`
defaults only the label. Every capability is a
strict boolean defaulting to **false**, collections default to empty, and
history/selection default to absent. Supplying a feature's content without its
individual capability is refused. Images additionally require private resource
infrastructure. Facade, streaming, shared cache, tools and tracing are absent;
unknown fields/flags/versions refuse. General remains the question-only A₀
revision; this revision only defines grounded prompt inputs.

Capabilities inside a document are requested capabilities, never grants. Before
acceptance, every consumer must negotiate this exact revision and intersect
each capability with current operator policy. `validate_phase2_live` illustrates
the latter check, expected binding/thread, selection revision CAS and expiry.
These documents are **not currently control events**: do not attach them as
unknown fields to A₀ requests. Old parsers must refuse them. Downstream owners
must implement a coordinated versioned transport/permit/result/Vault adapter,
with generated schema snapshots and refusal tests, before using the revision.
There is no second callback protocol or browser-to-RAG transport.

## Schema deltas and consumers

| New root(s) | Fields/rules | Phase-2 consumers |
|---|---|---|
| `phase2_private_resource` | PrivateTuple(site/owner/resource/version), owner-only visibility, original digest, PDF bytes/pages, generation, creation/expiry | PRIVATE; DELETE; SOURCES, UX and DIAG via fresh resource gates |
| `phase2_image` | exact native File ID/revision, PrivateTuple, original and sanitized digests/bytes/dimensions, reencoded=true, EXIF stripped, no animation/URL | IMAGE (K5); PRIVATE/DELETE storage and lifecycle |
| `phase2_history_window` | native site/owner/channel/thread, 1–8 ordered user/assistant/summary entries, digest/source revision, measured tokens/UTF-8 bytes, TTL, complete derived_from | MEMORY; UX; STREAM for actual input dependencies |
| `phase2_memory_fact`, `phase2_memory_revocation` | owner/thread, approved fact ID/version/digest/ancestors, revocation revision/time, bounded TTL; separate monotonic forget/dependency/thread/expiry tombstone without TTL | MEMORY; DELETE; UX; STREAM |
| `phase2_client_submission`, `phase2_selection_revision` | untrusted course/chapter/lesson/private IDs + expected revision; native scoped immutable revision and resolved owner/version tuples | UX; PRIVATE; SOURCES; FEEDBACK binds the resulting answer/source revision |
| `phase2_inputs`, `phase2_prompt_manifest` | explicit feature flags, complete ordered graph including question/chunks/neighbors/history/summary/image/memory, native binding, selection, model/policy/deployment pins and prompt digest | all consumers; backend assembler; gateway; native delivery/view; STREAM |
| `phase2_refusal` | feature + closed reason enum + opaque request ID + retryable; no free text | all consumers; DIAG uses metadata only |

SQL/Alembic remain owned by WP3. Phase-2 consumers must request their ledgers,
version/generation fences and native DocTypes from the appropriate runtime
owner; this contract does not assign overlapping filesystem ownership.

## Limits

| Input | Hard ceiling |
|---|---|
| Private PDFs | 25 MiB; 200 pages; 20 descriptors/job; owner-only; derivative expiry ≤30 days from original creation |
| Images | 4/job; original **and** sanitized bytes each ≤5 MiB; original decoded **and** sanitized dimensions each ≤12,000,000 pixels; sanitize/re-encode + EXIF removal mandatory |
| History including summaries | 8 entries, 2,048 tokens **total**, 32,768 UTF-8 bytes **total**; TTL ≤30 days; entries must be bound to the same native thread |
| Facts | 20/job; 1–100 ancestors/fact; explicit approval; TTL ≤30 days; no silent cross-thread reuse |
| Selection | one course; optional chapter then lesson; up to20 unique private IDs; immutable native revision ≥1; expected revision required from client |
| Manifest | 1–100 unique topologically ordered dependencies; exactly one current question; no missing/cyclic/untracked inputs |

The history ceilings are conservative new contract limits, not measured model
capacity. Original A₀ transport/gateway caps still apply: control ≤1 MiB/25
events, PDF parts ≤1 MiB, transfer≤2 MiB/s, inference serialized request≤256 KiB,
**entire** model input context≤4k tokens and output≤512. Metadata token/pixel/byte
claims must be recomputed by trusted processing; never trust a client claim or
use a history allowance as extra model context. Extraction stays on Host3;
native file work stays on `assistant_files`, control on `ai_chat`.

Image metadata does not assert that MedMo supports vision or authorize a new
model/deployment. IMAGE must prove model input support, exact bytes binding,
image cloud classification and approved pins before any vision path opens.
Unapproved image classes fail closed; no URL fetch or silent provider fallback.

## Dependency, revoke and retention semantics

`phase2_dependency_hash` is SHA256 of the existing canonical JSON encoding of
the **whole normalized Phase2PromptManifest**, including revision, flags, native
binding/thread, selection revision/choices, all resource versions/generations,
image source/sanitized digests, history/summary/fact ancestors and retention/
revocation state, pins and assembled prompt digest. The frozen golden hash is
in `vectors/phase2.json`. Never hash citations or a client-selected subset.

Every history/summary/image/fact descriptor must have exactly one matching
dependency node with the same digest/version and ancestors. An assistant
history entry or summary requires complete ancestors; summaries consume the
same history byte/token/message budget. A private chunk/neighbor requires its
exact owner/version descriptor; private selections require resolved tuples.
Facts and summaries cannot extend known derivative ancestors' expiration.

Native authorization must re-resolve current course/chapter/lesson placement,
private ownership/version/generation, exact File binding and source revision,
history owner/thread/source revisions, fact approval/revocation and **all**
ancestors at scope, text/rerank, generation, delivery and every view. Chapter
membership is native data, not an independent vector filter. Empty/unknown
native state is denial, never general-mode fallback. Private resource ownership
is reusable across chats only after a fresh native check; memory/history are
thread scoped. A selector ID, existing vector or successful prior upload is
never a grant. The same unauthorized refusal covers missing/foreign IDs so
cross-owner existence is not disclosed.

`validate_phase2_dependencies` demonstrates complete ancestor inclusion against
a fresh native-authorized dependency set and requires an exact current fact
revocation revision (missing state refuses). It does not acquire native locks
or substitute for resolving the grant's source metadata. One-second single-use
permits must bind the new hash and native job revision; downstream adapters must
authenticate it in result AAD, delivery receipts and Vault storage/read gates.

Forget/revoke first fences visibility and all dependent answers/facts/summaries,
then tombstone→drain old writers→purge→verify. Increment revocation revision and
generation; keep tombstones beyond every restorable backup/job. Rebuild only
from currently authorized surviving dependencies; never silently reset TTL by
copying, re-approving, sanitizing or retrying. Apply the independent tombstone
journal before readers/writers after restore. Remain deleting until proven
purged. PRIVATE cannot launch before DELETE's restore/late-writer acceptance.
Raven original message retention is unchanged; derivative/Vault expiry is ≤30
days and exclusive at the end timestamp. A previously released byte is not
recoverable by revoke.

## Closed refusals

The common reasons for **each** feature are `invalid_contract`,
`client_owner_forbidden`, `profile_disabled`, `not_authorized`,
`dependency_mismatch`. Additional reasons are:

| Feature | Additional allowed codes |
|---|---|
| private_resources | size_limit, tombstoned, deadline_exceeded |
| images | size_limit, image_not_sanitized, tombstoned, deadline_exceeded |
| history | history_window_limit, deadline_exceeded |
| memory | memory_revoked, deadline_exceeded, tombstoned |
| selection | stale_revision, tombstoned |

Structural schema/type/extra-field/bound violations map to `invalid_contract`;
trusted preflight/sanitizer size or sanitization failures use the corresponding
feature-specific reason. Typed cross-field checks implement the other stable
reasons. Client-supplied owner keys at any nesting level always map to
`client_owner_forbidden`, even if equal to the current native owner. Do not
log Pydantic exception/input objects; emit only closed codes and opaque IDs.
Schema validation alone is insufficient: use relational and fresh state checks.

## Reproduce

```sh
python -m contracts.assistant_v2.generate_schemas
python -m contracts.assistant_v2.vectors.build_phase2_vectors
python -m pytest test/contracts/assistant_v2 test/scr/shared/test_service_auth.py -q
python -m ruff check contracts/assistant_v2 test/contracts/assistant_v2
make lint-ratchet
git diff --check
```

Negative vectors use an immutable named golden base plus explicit set/delete
mutations to keep review manageable. Each records whether refusal is structural
or relational and the expected stable code. Tests materialize and validate both
layers, test default-off behavior, old parser refusal, legacy bytes/hashes, all
new hash inputs, exclusive TTLs, stale selection, missing fact revocation state
and withdrawal of every dependency. No deployment or live acceptance is claimed.
