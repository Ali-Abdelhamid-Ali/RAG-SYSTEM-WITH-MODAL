# CLAUDE.md

A RAG study assistant for the college's medical students. It is embedded in the
university's Frappe site (LMS + Raven). This file holds the current decisions and
rules only. Rewritten 2026-10-29; the previous 2,248-line version (history up to M13)
is archived at
`.cache/deleted-archive-20261005/claude-cleanup-20261029/pre-change/repo/CLAUDE.md`.
Read it only when you need a historical detail, and never treat it as a current rule.

**When a decision changes, update this file in the same session** (the owner's rule).
It is the single source of truth. If anything else — memory, an old doc, a plan under
`docs/` or `.cache/` — disagrees with it, this file wins. Say so to the owner.

---

## 1. Language

Every reply, question, report and summary to the owner is in **Arabic only**.
Technical terms stay in English as-is: code, identifiers, paths, commands, product and
library names, and terms like API, commit, PR, embedding and Docker. Agents and
subagents write their reports in Arabic too.

## 2. The project and its scope

- **Idea.** Each student has a private assistant inside Raven. The student picks a
  course or a file and asks by text or image. Answers come from the college's library,
  and the sources shown are the ones the answer actually cited.
- **Monorepo.** It has three parts:
  - backend: `scr/` (FastAPI, dispatcher, retrieval, Alembic);
  - Frappe bridge app: none at the moment (the old one was deleted on
    2026-10-29; a new one will be designed);
  - GPU code: `scr/gpu_modal/`, deployed separately on Modal.
- **Scope is the college only.** That means the university site
  `motc.albasarcamp.org` (`/lms`, `/raven`) and our own RAG
  services. Nothing else.
- **Open question (2026-10-29).** The owner is deciding between two options:
  - keep the assistant inside Raven and simplify the bridge;
  - replace it with a standalone site. The earlier experiment folder
    `../RAG-SYSTEM-LOCAL-STANDALONE` no longer exists on disk (found gone on
    2026-10-29). Its branch `codex/local-standalone` remains, at `9120b96` with no
    commits of its own.

  Do not start either option until the owner decides.
- **Decision (2026-10-29): the existing bridge is dropped. A new bridge will be
  built** that is organised and simple, with the assistant living inside Raven.
  - The old `bridge/` code (mvp-0.0.2) and Ibrahim's `a0` are not used and not
    extended.
  - Deleted on 2026-10-29 (see §4).
- **Decision (2026-11-03, owner): forget the bridge entirely.** Nothing built on a
  bridge is worked on any more: no new bridge, no `legacy_bridge` mode, no
  `/v1/raven/jobs*`, `/v1/raven/stream`, lms-sync notify, the old S2S signature or
  `RAVEN_BRIDGE_*` settings. Production config is written for `rest` only. The
  legacy code stays switched off and untouched until the owner asks to delete it;
  never extend or fix it. This replaces the "a new bridge will be built" line above.
- **Decision (2026-10-29): no change to the university's Raven at all.** There is
  no approval to modify it.
  - We use only what Raven and Frappe already offer. Inbound is **polling** with
    the assistant account: Frappe permissions limit it to the assistant's own DMs.
    Webhooks were rejected because they cannot filter DMs and would receive every
    site message. Outbound is the standard REST API, as the assistant account. There is no Raven patch,
    no injected UI and no custom app inside the bench.
  - We build only features that the university's Raven can display. Anything it
    cannot show (token streaming, side panels, the LMS button) is not built until
    a channel needs it. Show "⏳ preparing" first, then one final answer.
  - Security sits at our gateway: a private network path, API-key accounts (the
    assistant, plus a read-only service user), and the mobile Frappe Bearer
    checked with `get_logged_user`. There is no bespoke
    signing layer across a bridge.
- **Decision (2026-11-03): Raven is read through Raven's member API.** Raven scopes
  `get_list` of `Raven Message`/`Raven Channel Member` to the caller's own rows, so the
  inbox lists the bot's DMs (`get_all_channels`), reads new messages with
  `get_messages`/`get_older_messages` (`update_last_visit=false`), proves the DM from
  `dm_user_1/2`, and replies to a refused message with a fixed notice. An edited
  question in a quiet channel waits for the channel's next message (later).
- **Decision (2026-11-03): one client API.** `/v1/assistant/*` serves the mobile app and
  any future web client (another OAuth client id in `ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS`);
  Raven is a channel over the same use cases, not a client. `citations[]` carry the
  answer's `{{n}}` (`number`) and `page`.
- **Decision (2026-11-03): no staging at all.** Integration tests (mobile and
  Raven) run on production `motc.albasarcamp.org` with a test student in one
  published course (the university's director said the college has no ready
  staging). The staging site and its database stay off-limits to us; every
  production write still needs the owner's approval and a backup first (§5).
- **Decision (2026-11-03): the mobile app's full feature set** is 7 endpoints (9 since 2026-11-04: `courses`, `courses/{course}/lessons`), all on the
  student's bearer: `status`, `ask` (JSON, or multipart with up to 4 images), `turns/{request_id}`,
  `turns?course=`, and `POST/GET/DELETE /v1/assistant/files` (a student's own course files:
  1..5 per upload, 50 MiB each, PDF/DOCX/PPTX/TXT, through `library_api.StudentFiles`, the
  same private-file path `/v1/data/*` uses; a foreign file is 404). The reply to the mobile
  developer waits until files and images work on web and mobile
  (`design/review/MOBILE-DEVELOPER-REPLY.ar.md`). `{{n}}` stays as is in mobile text.
- **Decision (2026-11-04, owner): the mobile chat's selection** (`d7612af`). The app's tab
  sends it with every question (stateless, no new endpoint): `material`
  `course` (default) | `selection` (exactly the named LMS `lessons` and the student's own
  `files` ids; nothing else of the course; already embedded, never re-embedded) | `none`
  (the model alone: no search, no citations, no images). Additive optional fields; the
  turn digest binds them; a foreign file id is 417. History stays one per course.
- **Release 2026-11-08 (owner approved the plan `design/review/PLAN-RELEASE-20261108.ar.md`
  and its defaults for D1–D10; executed without check-ins, final report at the end).**
  - **Hybrid only:** dense-v1 code and its collections are removed. Every version is
    `hybrid-v1`. The library refuses to start unless `RAVEN_LIBRARY_HYBRID_ENABLED=true`.
    `RAVEN_LIBRARY_INGEST_INDEX_PROFILE` is gone.
  - **Generation:**
    - `RAVEN_CHAT_ANSWER_MIN_TOKENS=48` applies to study answers only. MedMO emits
      `<|im_end|>` right before a list (measured; `matched_stop=151645`).
    - An incomplete answer (`RAVEN_ANSWER_MIN_COMPLETE_TOKENS=20`) is regenerated and
      kept out of history.
    - Social replies see no history, clarify replies see the last student message.
    - The language and English-terms rule closes the user turn on every route
      (prompt versions `library-answer-v11`, `answer-v3`, `social-v2`, `clarify-v2`).
    - Turn analysis is v3/v4 with schema `raven_turn_analysis_v2`, which needs Modal
      first. Its new fields: `search_query_en`, `question_scope`, `sub_questions`.
    - Off until measured: `RAVEN_LIBRARY_DECOMPOSITION_ENABLED=false`,
      `RAVEN_ANSWER_PIVOT_LANGUAGE=off` (the pivot was measured and failed: MedMO's Arabic
      translation corrupts a correct English draft), `RAVEN_CITATION_SUPPORT_ENABLED=false`.
    - **Measured and on (2026-11-08, D1):** production sets
      `RAG_LIBRARY_SEARCH_QUERY_SOURCE=both` (code default `question`). Sudan eval: Recall@5
      went from 0.791 to 0.884, 12 won / 4 lost.
  - **Library:**
    - No 100-resource cap: `RAVEN_LIBRARY_SEARCH_MAX_RESOURCES=1000`, with batched
      leases and Qdrant batches.
    - Same-file dedupe by content key, plus a race-safe first upload.
    - An answer waits for a file sent in the same Raven batch (`file_staging`).
    - `identity_epoch` stops a recreated account inheriting files.
    - Explicit file replacement.
    - «؟»/«؛» end sentences.
    - Embedded text carries a course/chapter/lesson/book header
      (`RAVEN_LIBRARY_EMBED_CONTEXT_HEADER=on`).
    - LMS PDFs are `document`.
    - Structural `page_kind`, with cover/title/copyright/toc/index excluded from search.
    - Error codes.
    - Resumable indexing.
    - Revisions `notes-index-v3`/`attachments-index-v1`.
    - Not built: summaries, OCR for LMS and page-kind LLM (off).
  - **Operations:**
    - The worker claims GPU work only on a fresh verified `ready`
      (`RAVEN_LIBRARY_MODEL_READY_TTL_SECONDS=120`).
    - `tools.lms_sync run --restage-all|--confirm-mass-withdrawal --yes`.
    - `tools/library_restage_private.py`.
    - `tools/production/qdrant_rebuild.sh` (RUNBOOK §5.5).
    - Alembic head `20261109_owner_epoch`.
  - **Our content upload:** `tools/lms_content` with `--target library-local`, run in the
    api container as system actor `content-import`. No Frappe Moderator account is
    used. StatPearls/CEHJ/OpenStax are excluded (D7 default). It covers 416 files, 89
    courses and ~296 lessons.
- **Decision (2026-11-08, owner, with the university's consent): we may upload
  temporary teaching content into the LMS** until the university uploads its own.
  - Only content changes: files attached inside existing lessons. No new or
    renamed course, chapter or lesson, and no changed course code. A file keeps
    its downloaded name.
  - Only openly licensed material that allows redistribution, in PDF, PPTX,
    DOCX or TXT. Each file's source, licence and LMS `File` name go in a
    manifest so ours can be removed when the university's content arrives.
  - The plan is `design/review/lms-content/PLAN-LMS-CONTENT-20261108.ar.md`.
    Research and preparation stay local. Uploading needs an LMS account with
    write rights, a backup and the owner naming the stage.
  - This narrows "we only read the LMS" below, for this content only.
  - **No embedding now (owner, 2026-11-08):** prepare the content only. Embedding
    runs after the latest release is deployed, with any changes decided then.
    Files placed in the LMS before that would be embedded by the daily sync
    (`RAG_LMS_SYNC_ENABLED=true`), so the upload waits for that deploy or the
    sync is paused first.
- **Decision (2026-11-04, owner): the LMS is checked once a day.** We only read the LMS and
  never change it. `RAG_LMS_SYNC_INTERVAL_SECONDS=86400` (code default too); the 60 s
  `modified` poller is off (`RAVEN_LMS_CHANGE_POLL_ENABLED=false`, default false). The full
  sync re-embeds only a file whose listing changed (name, size, modified); the rest stays.
  The stored extracted text (`rag_library_versions.extracted_text`) stays for now (owner chose
  "daily check only").
- **Decision (2026-11-04, owner): the library worker waits for a cold GPU.** An embedding call
  that meets a cold/unreachable model (`BGEProviderUnavailable`/`HybridEmbeddingUnavailable`,
  gateway backpressure) requeues the job with its attempt given back (`fail_job(refund_attempt=)`)
  and the worker claims nothing until the gateway readiness probe reports a verified `ready`
  (`scr/stores/library/model_wait.py`, `RAVEN_LIBRARY_MODEL_WAIT_ENABLED|MAX_SECONDS=900|POLL_SECONDS=10`).
  A wait that runs out stops the refunds until the model is seen ready, so a broken GPU still
  spends the normal 3 attempts.
- **Found 2026-11-04: Ibrahim (keys `i.abosham@…`) changed production from `erp` over Tailscale
  SSH** (13:09–13:50 UTC): the Bench proxy `/assistant-api/v1/assistant/` (exactly our letter),
  the real Frappe keys, `RAG_LMS_SYNC_ENABLED=true` (interval still 3600 there), a full LMS sync
  (1188 published resources), and a mobile canary test (`student-a@test.albasarcamp.org`,
  course `assistant-canary`). Server release is still `f0bac73`.
- **Decision (2026-11-05, owner): no hard-coded logic at all.** No word list, no
  regex on the student's words, no reply keyed on specific words. A decision
  that depends on what the student meant is made by the model as a structured
  output; the code routes on enum values. Structural facts (an image attached,
  the material chosen, no excerpt passed the floor) come from data. Every
  number is a typed setting with a measured source.
  `test/boundaries/test_no_phrase_detectors.py` keeps the removed detectors
  out.
- **Decision (2026-11-05): turn analysis before retrieval** (both channels).
  - One short `json_schema` call (`scr/shared/prompts/turn.py`,
    `raven_turn_analysis_v1`, needs the Modal allowlist) reads the message,
    the last 2 turns and the facts.
  - It returns `turn_type` (study_question | follow_up | social | unclear),
    `refers_to_attachment` and `refers_to_selected_material`.
  - The one routing table is `_turn_route` in `raven_job_service.py`:
    - social → `social.SOCIAL`; unclear → `social.CLARIFY` (no search, no
      footer);
    - an attachment named with no image → the fixed `IMAGE_NOT_ATTACHED`;
    - a question about the chosen material that no excerpt answers → the
      fixed `MATERIAL_NOT_FOUND` (never invented);
    - follow_up → the search names the previous student message.
  - Any failure is a study question. Settings: `RAVEN_TURN_ANALYSIS_ENABLED`
    (true), `_MAX_TOKENS=64`, `_TIMEOUT_SECONDS=20`, `_RECENT_TURNS=2`.
- **Decision (2026-11-05): decoding and memory.**
  - `RAVEN_CHAT_ANSWER_REPETITION_PENALTY=1.1`, measured 10/10 with no loop
    and no early stop. `presence_penalty` is never used (it cut lists short).
  - `truncate_loop` cuts a loop that remains (`RAVEN_ANSWER_LOOP_*`).
  - Earlier answers enter history condensed
    (`RAVEN_HISTORY_ASSISTANT_MAX_WORDS=80`); the student's questions stay
    whole.
  - **(2026-11-08)** An earlier answer that is degenerate never re-enters a
    prompt or summary, judged as generated (before the loop cut):
    - empty;
    - repetitive: seq-rep-4 above `RAVEN_HISTORY_MAX_REPETITION_RATE=0.11`
      (`_NGRAM_WORDS=4`). This was measured on 96 production answers plus
      sound parallel lists: degenerate >= 0.122, sound <= 0.098; n=3 flagged
      a sound muscle list;
    - an echo that adds fewer than `RAVEN_HISTORY_ECHO_MIN_NEW_WORDS=1` new
      words to its question.

    The cause was production job `2304dd01`: one loop sat twice in history and
    greedy decoding copied it. SGLang v0.5.19's `repetition_penalty` counts
    output tokens only, and once per token, so it cannot stop copying from
    the context. Each drop logs `history_answer_dropped_<reason>`. Arabic
    diacritics no longer split a word (`answer_quality._WORD`).
  - Summary v2 records only what the student said; a summary under
    `RAVEN_CHAT_SUMMARY_MIN_WORDS=3` is refused.
  - Plain chat prompt `raven-native-answer-v2`.
- **Decision (2026-11-05, owner): the footer of an answer with no source** says
  it comes from the model's own knowledge (`GENERAL_KNOWLEDGE_FOOTERS`:
  `general` with no material, `no_match` when the material has no match),
  never that something is wrong.
- **Decision (2026-11-10, owner): who may change the material.**
  - **Students** delete only their own private files, never a public one.
    `_require_resource_writer` checks ownership (owner, course, `identity_epoch`) first; a public file
    needs the moderator role.
  - **The course material** changes from the LMS. A changed LMS file gets a new version beside the
    old one. The old version answers until the new one is fully embedded and its index is verified
    against its text (`mark_index_verified`). Only then is the old one superseded and cleaned up, and a
    failed index keeps the old one.
  - **Kept as they are, by the owner's choice:** the admin write routes (`/v1/admin/*`, moderator, for
    emergencies) and our temporary `content-import` content (11-08). The rule covers day-to-day changes.
- **Decision (2026-11-10, owner): every quality or feature change ships on Raven and mobile
  together.** The one exception is the chat commands: on mobile they stay refused, because the app
  selects material through its own screens and the request fields ("خلينا زي ما احنا"). A mobile change
  is a contract change, and the mobile developer is told before relying on it.
  - Examples from 2026-11-10: an image with no text (Raven B1; mobile in the job-done branch), and a
    repeated file delete (mobile 202; Raven `/امسح` now succeeds too).
- **Decision (2026-11-05): every feature on both channels, each in its own way.**
  - Raven threads (each thread has its own memory and material).
  - Student files from Raven.
  - Commands `/دروس`, `/درس`, `/ملفاتي`, `/ملف`, `/امسح`, answered before
    memory and the model.
  - One rate limit across both channels (`RAVEN_STUDENT_RATE_LIMIT_*`, 10
    per 5 min).
  - A cold-start notice.
  - Mobile `conversation_id` and `GET /v1/assistant/conversations` (10
    endpoints; migration `20261024_mobile_conversations`).
  - LangSmith `thread_id` is set on every run; tests never send traces.
- **Decision (2026-11-09, owner): a thread per question in Raven.** Built locally and
  off by default (`RAVEN_INBOX_REPLY_IN_NEW_THREAD=false`). It is not deployed.
  - **What it does.** A new question in the bot's DM is answered in a thread the bot
    opens on it, using Raven's own `raven.api.threads.create_thread`. There is no Raven
    change.
  - **What it touches.** `frappe_rest/reply_threads.py` is new. The client gains
    `create_thread`. The inbox's `_question` decides the question's channel.
  - **Where each kind of message is answered.**
    - Commands stay in the DM.
    - A question inside a thread is answered there.
    - A question already answered in the DM stays there (`NativeAnsweredQuestions`,
      by the deterministic job id).
    - A thread the student opened leaves its root in the DM.
    - If Frappe is down, the question is retried with the cursor held.
    - Any other refusal answers in the DM and logs `raven_inbox_thread_open_failed`.
  - **A thread's root is its first message.** It lives in the DM, and it is the only
    message from outside the thread that `raven_source` accepts. This holds for its
    history, its images and `message_channel_id`. As a result, a student-opened thread
    now also shows its root in its history.
  - **The reply to the root goes in the thread unlinked.** Raven refuses a link across
    channels.
  - **Proven on the local `fac2b92` bench, then rolled back.** It was run in-process,
    not over REST. A bot with only `Raven User` opened the thread. The thread's owner
    is the bot, and its members are exactly the bot and the student. A linked reply
    across channels was refused. A second create was a `DuplicateEntryError`.
  - **Metric:** `inbox_threads_opened`.
- **Decision (2026-11-05): BGE-M3 weighted hybrid fusion.** Dense and sparse are
  combined by the paper's weighted sum (`RAVEN_LIBRARY_HYBRID_FUSION=weighted`,
  `_DENSE_WEIGHT=1.0`, `_SPARSE_WEIGHT=0.3`; M3-Embedding Sec. 4.1), not an
  equal-vote RRF: lexical matching is weak across languages (MKQA sparse 45.3 vs
  dense 75.1). Hits record `score_basis=weighted-v1`.
- **Found (2026-11-05): MedMO-8B ignores long system prompts** (trained without
  one). A filled-in layout in the user turn works better; any change of format
  can break it (empty answers). Every answer prompt is measured on production
  before adoption; none is adopted yet. Turn analysis v2 was measured and
  adopted. Structured calls decode at `answer_temperature`.
- **Decision (2026-11-08, owner): work stays local until the owner names the
  stage.** No server deploy, no Modal deploy and no paid model call until then.
  The plan is the top section of `/Users/bdc/.claude/plans/iridescent-jumping-gem.md`.
- **Built locally (2026-11-08), not deployed:**
  - **The new answer is checked, and regenerated once if degenerate.**
    - The check uses the history measures: empty, repetitive above
      `RAVEN_ANSWER_MAX_REPETITION_RATE=0.11`, or an echo.
    - The regeneration uses `RAVEN_ANSWER_RETRY_*`. Its defaults are the model
      card's sampling with `repetition_penalty` 1.1, pending the replay
      measurement.
    - It never streams, and runs only if both calls fit within one model
      call's time (`RAVEN_ANSWER_REGENERATION_TIMEOUT_SECONDS=120`), so no
      lease changes.
    - The better of the two answers is kept, and a failed second call keeps
      the first.
    - It applies to text answers on the normal route: no image, structured,
      social/clarify or v10 answers.
    - `answer_decision.regeneration_reason` records it. The trace records
      the first run with the new `reject` event (`rejected_answer_ids`), and
      both LangSmith verifiers accept a rejected earlier run.
  - **The GPU server and the gateway refuse a client
    `custom_logit_processor`/`custom_params`.** SGLang executes such a
    string with dill, so this is a security fix and is needed even with the
    guard off.
  - **The decoding guard** (off by default):
    - The client names `decoding_guard: raven_no_repeat_ngram_v1`
      (`RAVEN_CHAT_ANSWER_DECODING_GUARD`).
    - The GPU server injects SGLang's built-in
      `DeepseekOCRNoRepeatNGramLogitProcessor` with its own limits
      (`RAG_QUERY_DECODING_GUARD_NGRAM_SIZE`/`_WINDOW_SIZE`). These cover
      the last window tokens of the prompt plus the answer, so a copy from
      the history is blocked too.
    - It needs `RAG_QUERY_SGLANG_ENABLE_CUSTOM_LOGIT_PROCESSOR=true`; the
      image build checks that the processor exists.
  - **Tracked deploy profile:** `scr/gpu_modal/query_path_inference/profiles.py`
    (`production`: L40S). `prepare2 --profile production` is the default,
    and a conflicting `RAG_QUERY_*` value is refused. A measured change
    (`sglang_kv_cache_dtype` fp8, `sglang_mem_fraction_static`, the guard)
    goes into this profile.
  - **`tools/dev/answer_replay.py`:** replays the production prompts on the
    production model by profile and seed, and scores them with
    `answer_quality`. Paid; it waits for the owner.
- **Decision (2026-11-08, owner): the GPU part stays as it is.** After the
  step-by-step design review (app clients → model gateway → Modal
  `http_server` → SGLang), the owner judged its design, organisation and
  security very good. There is no refactor: no OpenAI-compatible Bearer URL,
  no renaming of `MedMoHttpChatClient`/`medmo_url`, and the service signature
  stays. The review moves on to the next part of the system, one step at a
  time.
- **Found (2026-11-08):** `sglang_mem_fraction_static=0.75` dates from
  2026-10-11 as a conservative start on L4 and was never measured. The
  readiness measurements (`gpu_free_bytes_after_load`, `kv_pool_tokens`) are
  recorded at every start but unread. FP8 KV and a higher fraction wait for
  them.
- **Decision (2026-11-09, owner): capacity for 300 questions in the same second
  on one container.** All are accepted and answered with zero errors; the last
  ones wait in an orderly queue (about 1–3 minutes), within the 8-minute
  deadline.
  - The plan is the top section of `/Users/bdc/.claude/plans/iridescent-jumping-gem.md`.
  - The owner allowed GPU code changes for this goal, measured before adoption.
    This narrows the 11-08 "GPU part stays as it is" decision for this only.
  - Measured from the 11-08 Modal logs: KV pool 165,882 bf16 tokens, and a full
    question needs 3–5k tokens. So about 40 answers decode at once on an
    L40S, and SGLang queues the rest.
  - **Built locally (GPU, not deployed):**
    - Each local model (BGE-M3, the reranker) runs on its own model lane:
      one thread with a coalescing queue (`ModelLane` in
      `scr/gpu_modal/query_path_inference/providers.py`). This replaces 200
      threads sharing one tokenizer, and the token counts that ran on the
      event loop beside them. That is the likely cause of the hidden
      `RuntimeError` above 24 users.
    - New settings: `RAG_QUERY_MODEL_LANE_WINDOW_MS` (0),
      `_EMBEDDING_LANE_MAX_TEXTS` (256) and `_RERANK_LANE_MAX_PAIRS` (256).
      `microbatch_enabled`/`_window_ms` and `_EmbeddingMicroBatcher` are gone.
    - A provider failure now logs a fixed reason
      (`already_borrowed|cuda_oom|cuda_error|other`), never its message.
    - Deploy profiles `capacity-300` and `capacity-300-fp8kv` set
      `max_inputs` 320, `target_inputs` 300, SGLang running requests and CUDA
      graph batch 128, `lpm`, and `max_queue_depth` 400; the second adds
      `fp8_e5m2` KV.
    - `production` stays unchanged until the 300 test passes. FP8 also needs
      an `answer_replay` with no worse answers.
  - **Built locally (2026-11-09, phases 2 and 3; not deployed, not committed):**
    - Gateway: new `GATEWAY_UPSTREAM_MAX_CONNECTIONS` (unset keeps httpx's 100);
      `GATEWAY_POOL_QUEUE_WAIT_SECONDS` may reach 120 (was 5). Compose: one pool of
      400 (reserve 100), chat/embedding/rerank 320 each, 400 waiters for 60 s,
      3000 req/min (reserve 750), 400 upstream connections, 2 CPU / 1g.
    - Dispatcher (`scr/integrations/raven_job_capacity.py`):
      `RAVEN_JOB_DISPATCH_CONCURRENCY` 1..512 (was "≤ 2"); one claim loop per kind
      keeps up to N answers and `RAVEN_JOB_DELIVERY_CONCURRENCY` (8) deliveries
      running; separate thread limiters `RAVEN_JOB_RETRIEVAL_THREADS` (320) and
      `RAVEN_JOB_RAVEN_THREADS` (10), database threads = the pool
      (`RAVEN_JOB_DB_THREADS=0`; dispatcher pool default now 20+20);
      `RAVEN_JOB_GPU_GATE_CACHE_SECONDS` (5) / `_RETRY_SECONDS` (2);
      `RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS` (30) makes acceptance wait in MariaDB
      `GET_LOCK` (measured locally: 300 at once, 292 refused with 0 wait, 0 with
      the wait); `RAVEN_JOB_GLOBAL_QUEUE_LIMIT` 600 and `RAVEN_CHAT_MAX_INFLIGHT`
      300 in compose; `RAVEN_LIBRARY_GATEWAY_MAX_CONNECTIONS` (320) for the
      search-embedding and rerank clients (httpx's 100 + 5 s pool wait would
      fail the 101st); `RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS` is
      `${RAG_…:-20}` for measurement.
    - Inbox: `RAVEN_INBOX_CONCURRENCY` (8) students and channel reads at once;
      one student's messages stay in order.
    - Mobile: enrolment "yes" cached for `FRAPPE_REST_IDENTITY_CACHE_SECONDS`
      (positive only); `ASSISTANT_MOBILE_CLIENT_IP_TRUSTED_HOPS` (1) for a chain
      of proxies appending to `X-Forwarded-For` (the production value and
      header are the owner's to confirm with Ibrahim); `RAG_API_THREADS`
      (40 = the API pool 10+30).
    - Compose: MariaDB `--max-connections` 200 (pools sum 111), Redis
      `maxmemory` 512mb / 640m, api 3g/1024 pids, dispatcher 2 CPU/2g/1024 pids.
      All as `${RAG_…:-default}`; phase 4 measures them.
- **Decision (2026-11-09, owner): the next capacity target is 3500 questions sent in the
  same second** (scenario S4), each answered within the 8-minute deadline with zero errors.
  - It is a queue drain: ≥ 7.3 questions/s from the first second.
  - That needs several **warm** L40S containers at the burst. Measured μ≈4/s means 3; an
    expected μ≈8 after the lanes means 2.
  - A cold GPU cannot meet it, because a cold start takes 3–5 min. So the burst must be
    scheduled (exam or lecture) with a warm schedule.
  - Gaps found in the code review (`design/review/load/CAPACITY-3500-REVIEW-20261109.ar.md`
    §3, §8):
    - B1: acceptance is serialized behind one global MariaDB advisory lock with a COUNT
      inside;
    - `RAVEN_JOB_GLOBAL_QUEUE_LIMIT` is 600;
    - B9: mobile images wait in a 512mb noeviction Redis;
    - a burst of cold mobile tokens is up to 3 Frappe calls each;
    - B3: in-process auth, identity and failed-auth caches;
    - B2: mobile turn polling has no server hint;
    - the gateway limit of 3000/min sits at the edge.
  - The university Frappe side (auth, Raven) can only be modelled, not load-tested.
  - The plan is that report's §6: free local per-layer bursts, then one container, then 3
    containers, then a night end-to-end with synthetic owners.
  - **Phase 1 measured (local, report §9):**
    - **B1 is not a bottleneck.** 3500 acceptances took 10 s (350/s, ~2.9 ms per lock).
      Only the limit was wrong: `RAVEN_JOB_GLOBAL_QUEUE_LIMIT` is now 4000 in compose
      (600 refused 2900).
    - **CPU:** our code spends 76 ms per question.
    - **L1:** 35% of that CPU is the per-SQL stage logs. They are unconditional, two JSON
      lines per query/checkout/transaction, about 370 lines per question.
    - **D1:** 55% is MariaDB round trips. Each question makes 90 queries and 40 checkouts,
      each checkout with a pre-ping and a reset rollback, about 170 round trips.
    - **Fix order:** L1, D1, B9, then the Frappe bulkhead and B3, then B2.
  - **Fixed locally (2026-11-09, report §10–§11; committed `f534298` on `mvp-0.0.2` together with the
    300-capacity phases 1–3 and the Raven thread feature; pushed to `dev`, not deployed):**
    - **L1:** `RAG_SQL_STAGE_LOG=slow`, the default in code and compose. An SQL stage is
      logged only when it fails or takes ≥ `RAG_SQL_STAGE_LOG_SLOW_MS` (100). Metrics and
      trace timings still see every record. Log lines fell 91%, CPU per question 76 → 64 ms.
    - **D1 (part):**
      - the library catalogue schema check runs once per process (it was 3
        `information_schema` reads per question);
      - the three history-exclusion lookups share one session
        (`history_excluded_reply_message_ids`);
      - a fixed pool (40+0) was measured, made no difference and was not adopted.
    - **B9:** mobile images were in the chat Redis that holds every question's leases.
      - They now wait in `FileMobileImageStore`, on volume `rag-mobile-images` (api,
        dispatcher, inbox), with `ASSISTANT_MOBILE_IMAGE_STORE=file` in compose.
      - A 50 GiB free-space floor protects the disk shared with the university MariaDB.
      - Run `originals-init` before deploy: it owns the new volume.
    - **B10:** a held `ask` re-read its job every 0.5 s, about 7000 reads/s for a
      3500 burst. The gap now grows: `ASSISTANT_SYNC_POLL_BACKOFF=2`,
      `ASSISTANT_SYNC_POLL_MAX_SECONDS=2`, about 12 reads in 20 s instead of 40.
    - **Retry-After:**
      - It was a fixed 1 s (503) or 60 s (429) and dropped the service's own delay.
      - It is now the delay plus 0..`ASSISTANT_MOBILE_RETRY_JITTER_SECONDS` (5).
      - A `request_in_progress` answer carries `Retry-After` =
        `ASSISTANT_MOBILE_POLL_AFTER_SECONDS` (3) plus jitter (B2). The mobile developer
        must honour it.
    - **B3:** `ASSISTANT_MOBILE_AUTH_STATE=redis` (compose) puts the bearer verdict
      caches and the failed-check budget in the chat Redis
      (`assistant_mobile/shared_auth_state.py`). A Redis error is a miss, never a denial.
    - **Not added:** a separate Frappe bulkhead. `FRAPPE_REST_POOL_SIZE` already bounds
      the calls; measure its wait in phase 4.
    - **Suite:** 9032 passed, only the 8 known failures.
    - **Next, each by approval:**
      - job-done notification (Redis pub/sub) instead of polling;
      - a dispatcher unit of work (D1);
      - the API worker count by measurement;
      - phases 2–4.
    - Bench tools are opt-in (`RAG_CAPACITY_BENCH=1`):
      `test/scr/DB/crud/test_jobs_acceptance_capacity_3500.py` and
      `test/api_flow/test_90_capacity_bench.py`.
- **Decision (2026-11-09, owner), not yet built:**
  - **No material chosen (text or image, Raven or mobile):** the model answers from its own
    knowledge only, with **no footer or note at all** (no "general knowledge", no "not
    found", no "choose a material"). Any topic, not only the eye.
    - **Mobile default (owner, 2026-11-09):** an ask without `material` becomes `none`
      (today `course`, `contract.py` `effective_material`). This is a contract change; the
      mobile developer must be told before it ships.
  - **A material chosen:** the search is exactly that material (course, lessons or files)
    and the answer comes from its excerpts with their references.
    - **No matching excerpt in the chosen material (owner, 2026-11-09):** one short line
      first saying the chosen material does not answer it, then the model's own answer.
      The line goes before the answer, not as a footer.
    - **A course choice keeps the student's own private files of that course (owner,
      2026-11-09):** the 2026-11-01 rule stands; they are part of "that material".
  - **No "not in the material" refusal from code:** `MATERIAL_NOT_FOUND` goes. This replaces
    the C1 rule.
  - **The literal-grounding guard** no longer replaces a whole answer with
    `CITED_LITERAL_REFUSALS`.
  - **Prompts** stop telling the model to "say so".
  - **Images go straight to MedMO as its model card shows:** images then text, no
    system prompt, no course gate (`IMAGE_NEEDS_COURSE`), no retrieval, the processor's
    preprocessing only.
  - **The query rewrite (`search_query_en`, same GPU and model) is improved**, not
    rebuilt.
  - **Evidence** (production, read-only): since the 11-08 release, 6 of 12 text questions
    on a chosen material were answered from excerpts; 2 had excerpts but the literal
    guard replaced the answer; 4 got the fixed `MATERIAL_NOT_FOUND`.
  - **Any language or dialect is understood:** research-backed query rewriting in the same
    turn-analysis call (`search_query_en` exists).
  - **Several questions in one message:** each gets its own search and rerank (the turn
    analysis already returns `sub_questions`; `RAVEN_LIBRARY_DECOMPOSITION_ENABLED` is off),
    and every part is answered with its reference.
  - **Harness²** (Google Cloud AI Research, arXiv:2610.14224, `google-research/harness2`):
    use its Propose–Probe–Compose method to tune our harness (prompts, turn analysis,
    retrieval settings, guards) around the frozen MedMO. Adapt the method, not its
    agent-only code. **The editor is Claude in a separate Claude Code session (owner,
    2026-11-09), not the API.**
    - It may ask the production model as many questions as it needs, compare the answers
      and propose harness edits.
    - It may upload the content it asks about into our library, with a backup first.
    - Code changes still go through the plan here.
  - Diagnosis and steps: `design/review/RAG-GROUNDING-DIAGNOSIS-20261109.ar.md`.
  - Full requirement list and research: `design/review/REQUIREMENTS-RAG-NEXT-20261109.ar.md`.
  - The plan is written after the owner's decisions in that file's section ج.
- **Built (2026-11-09, student-modes plan, commit `bf37dd4`; owner authorized deploy tonight; top of the plan file):**
  - **Principle (owner): no hard-coded student replies in answer situations.**
    - The code passes structural facts to the model, which writes the reply.
    - Only menus/lists and operational notices with no model call stay fixed.
  - **Answers are never thrown away.**
    - The literal guard strips only the `[S#]` of a claim whose values its excerpt lacks
      (`strip_unsupported_citation_groups`), never `CITED_LITERAL_REFUSALS`.
    - `MATERIAL_NOT_FOUND`, the `attachment_missing` route and every
      `GENERAL_KNOWLEDGE_FOOTERS` line are gone from the answer path.
    - A no-match answer is the model's own: the outside prompt asks it to open with one
      short sentence that the chosen material does not cover the question, then answer
      fully.
  - **Prompts:**
    - `raven-native-library-answer-v12`: no "abstain", no "if unsure say so", no
      "briefly"; uncovered parts are answered from the model's knowledge; every
      question in the message is answered.
    - Plain chat `raven-native-answer-v4`: any topic, no "choose a course", no footer.
    - From v12, `outside_sources` text needs no fixed declaration
      (`outside_sources_declaration_required`).
  - **Images (`raven-native-image-v6`):**
    - The images, then the student's text, in one user message. No system, no search,
      no material, no memory, and no `IMAGE_EDUCATIONAL_DECLARATIONS`.
    - Greedy decoding with a 48-token floor, no text penalties and no decoding guard
      (`RAVEN_IMAGE_TEMPERATURE|TOP_P|TOP_K|MIN_TOKENS`). Harness² L8 measured the card's
      0.7 / 0.8 / 20: it gave one-word or garbled answers.
    - An image question needs no course and ignores any chosen material:
      `NativeLibrarySelection.for_images` (`native-image-question-v1`), on Raven and
      mobile. `IMAGE_NEEDS_COURSE` is no longer reached.
  - **Selection:**
    - `/درس` and `/ملف` replace each other instead of merging.
    - A thread inherits the DM's whole choice.
    - The LMS course button clears lessons, files and books.
    - A question sent with files is answered from exactly those files
      (`widen_selection_with_files` now narrows).
    - Mobile: an ask without `material` is `none` (the model alone).
  - **Harness² round 1 lessons applied** (`design/review/harness/LESSONS.ar.md`, 201 labelled cases):
    - **L2:** the language rule is a labelled line before the question
      (`LANGUAGE_RULE_HEADER`); echo fell from 3/200 to 0.
    - **L3:** turn analysis `v5` (clean t2c) asks for complete English queries; Recall rose
      from 89.9% to 95.3%.
    - **L4:** `RAG_LIBRARY_DECOMPOSITION_ENABLED` now defaults to true in compose; both
      parts were found in 7/8 cases instead of 3/8.
    - **L6:** Arabic inside quotes is not a verbatim quote.
    - **Open for the owner:**
      - **L7:** whole-document questions answered from the model invent content.
      - **L9:** near-duplicate excerpts.
      - **L10:** foreign-script words.
  - **Not yet built** (plan phases 5–8 and remaining items):
    - an image-only Raven message with no text (B1);
    - HEIC;
    - post-hoc citation attribution;
    - turn analysis v5 and multi-question decomposition;
    - memory of the last full answer;
    - the job-done notification;
    - a dispatcher unit of work;
    - the mobile `course` becoming optional.
  - **Follow-up fixes (2026-11-09, local commits):**
    - `1526a46`: when turn analysis says the message refers to an attachment and none
      arrived, the model gets `MISSING_ATTACHMENT_FACT` right before the question
      (`_with_fact_before_question`), never a fixed reply.
    - `843f604`: turn analysis `v6` restates the attachment rule after the t2c block
      (v5 returned `refers_to_attachment=false`, so an unsent X-ray got an invented
      diagnosis). Probed on the production model: all 4 unsent-image phrasings flagged,
      the 5 ordinary questions unchanged.
  - **Deployed (2026-11-09):** `bf37dd4` at 20:20 Cairo (e2e 39/39), `1526a46` at 21:22
    (e2e 38/39: one mobile image ask got 503, likely the per-owner open-job limit with
    `Retry-After`), then `843f604` at ~22:12 (services healthy; its e2e was 23/38 because
    Modal had no L40S to schedule from 21:41 Cairo, `waiting to be scheduled on a
    GPU_L40S worker`; every model check got `provider_unavailable`, every non-model check
    passed; rerun the e2e and read the unsent-image answer once Modal schedules). Backups
    `backups/20261109T180927Z`, `20261109T191757Z`, `20261109T200645Z`; no migration. `.env.production`
    gained `RAG_JOB_DISPATCH_CONCURRENCY=24` and `RAG_CHAT_MAX_INFLIGHT=24` (the measured
    GPU capacity; ModelLane is not on Modal). Modal was not redeployed. Night report:
    `design/review/STUDENT-MODES-DEPLOY-20261109.ar.md`.
  - **Found (2026-11-10, after the switch to `ali-abdelhamid-ali`):** e2e 37/39. The two failures
    left no job (refused before acceptance, likely the per-owner open-job limit). But the unsent-image
    question still got an invented diagnosis ("Stroke"), because turn analysis v6 returned
    `refers_to_attachment=false`.
    - Measured on the production model with new phrasings, run concurrently: the flag inside the
      six-field JSON caught 29/72 (40%). It flips between runs with identical input, because greedy
      decoding is not batch-invariant. The 4/4 probe before the deploy used the prompt's own examples.
    - The answer model given `MISSING_ATTACHMENT_FACT` invented nothing in 8/8 cases, but echoed the
      question after its reply (`min_tokens 48` forces it past one sentence). A fact on every question
      worked in 5/8, and with no fact 1/8.
    - A separate yes/no question scored by `logprobs` (the gateway already passes them; no Modal
      change) reached AUC 0.997 on the 59 labelled cases and 0.921 on 32 new ones. At P(yes) ≥ 0.75
      it caught 14/14 in each set, with 4 false positives in each (imaging asked about as a topic,
      file questions).
    - Files: `design/review/eval/*-20261110.*`.
    - **Built locally (2026-11-10, owner: "ابنيه محليًا"); local commit `c549492` on `mvp-0.0.2`,
      not pushed or deployed:**
      - **Prompt.** `scr/shared/prompts/attachment.py` (`raven-native-attachment-reference-v1`) is
        one user turn, with the message as JSON data. `yes_probability` sums each answer's
        spellings.
      - **Client.** `MedMoHttpChatClient.complete_attachment_reference` asks for 1 token with
        `logprobs`/`top_logprobs`, and `ModelAnswer.first_token_top_logprobs` carries them back
        (bounded).
      - **Runner.** `scr/integrations/raven_attachment_reference.py` never fails the turn (no score
        means it is not used).
      - **Dispatcher.** `_attachment_referenced` runs the question after the turn analysis, so one
        question never holds two model slots. It runs only on an `answer` route of a study question
        or follow-up with no image, and only when the analysis flag is false. The fact is given when
        the flag or P(yes) ≥ threshold. That reply gets no `min_tokens`.
      - **Settings** (in `TurnAnalysisSettings`): `RAVEN_ATTACHMENT_REFERENCE_ENABLED` (true),
        `_THRESHOLD` (0.75), `_TIMEOUT_SECONDS` (10), `_TOP_LOGPROBS` (10).
      - **Metric.** `attachment_reference` logs its status and `attachment_probability_permille`.
      - **No Modal change.** The GPU server already accepts the payload; a test pins that.
      - **Cold-GPU wait.** A text turn that will call the model before retrieval (the analysis or
        the question) waits in the queue while the model is cold (`_turn_calls_need_ready_model`).
        The first full run caught the question reaching a sleeping GPU (`api_flow` 83).
      - **`api_flow`** turns the question off (`RAVEN_ATTACHMENT_REFERENCE_ENABLED=false`), as it
        does the analysis, because its journeys count one model call per answer.
      - **Tests.** `test/scr/integrations/test_raven_attachment_reference.py` and
        `test/scr/shared/prompts/test_attachment.py`.
  - **Found and fixed (2026-11-10, owner "الاتنين"):** `uncertain` jobs held queue slots forever.
    - **Cause:** `_assert_acceptance_capacity` (`scr/DB/crud/jobs.py`) counted every job not
      `delivered`/`failed`. An `uncertain` job is never claimed again, and an `uncertain` summary
      has no way out (the operator tool, `tools.chat_jobs`, resolves answers only).
    - **Effect:** 7 `uncertain` summaries of the test student (11-05..11-09) left 1 of its 8 slots,
      so the e2e's parallel asks were refused with 503 (11-09 and 11-10).
    - **Code fix (local, not deployed):** the count excludes `QUEUE_CAPACITY_FREE_STATES`
      (`delivered`, `failed`, `uncertain`). Test:
      `test/scr/DB/crud/test_jobs_queue_capacity.py`.
    - **Production data (owner approved):** the 7 rows were failed in one guarded transaction,
      with the operator tool's fields: `failed`, fence+1, no lease, `completed_at`/`available_at`
      now. Summaries get no failure notice.
      - Row backup: `/opt/rag-assistant/backups/rows-uncertain-summaries-20261110T120633Z.json`,
        with a copy in `.cache/prod-backups/` (sha256 `f5f98aee…`).
      - No real student had such jobs.
    - **e2e after the cleanup: 38/39.** The one failure is the shared limit of 10 questions per
      5 min: two back-to-back e2e runs sent 10 mobile questions, so the Raven question got the
      fixed notice. The e2e should pace itself.
    - The unsent-image question was answered without an invented diagnosis this time, with the
      old code, by the flag's chance. The reply still echoed the question (`min_tokens`); `c549492`
      fixes both.
  - **Open (found on production):** synthetic e2e images (meaningless colour fields) get
    invented descriptions under `min_tokens 48`; image reading still needs labelled
    X-rays (D10). The mobile developer must get the contract changes (`material`
    default `none`, images without material, `Retry-After`) before they rely on them.
- **Decision (2026-11-10 night, owner): the full plan** (top section of
  `/Users/bdc/.claude/plans/iridescent-jumping-gem.md`). It replaces
  `design/review/harness/ROUND2-AGREEMENT-20261110.ar.md`.
  - **The order:**
    1. per-step logging and tracing first;
    2. the question corpus and Harness² by its rules;
    3. the code;
    4. full local tests and a local 3500 burst;
    5. GPU tests before release, then report 1;
    6. restore the per-student limit, then release;
    7. a server burst and the full question tests, then report 2;
    8. push `dev` and `main` (allowed after server verification);
    9. a final audit of every layer and the logs.
  - **A cold 3500 burst must finish within the 8 minutes, including GPU wake-up.**
    There is no warm schedule and no always-on container. Hence:
    - more than one container (the code lock `deployment.py:92-103` /
      `prepare2.py` goes);
    - backlog-driven scale-out (`Server.update_autoscaler(min_containers=N)`
      from a Modal CPU function, with expiry);
    - a GPU memory snapshot, measured before adoption.
  - **L14:** when the chosen material has no matching excerpt, the model gets
    that fact on its own line before the question and writes the reply itself.
    There is no fixed text.
  - **Measurement images:**
    - public datasets (fundus and chest), licensed CC BY / CC0 / public domain,
      with an expert diagnosis per image and a trusted source; downloaded with
      the owner's approval;
    - the owner's own chest X-ray (`image.png`, pneumonia + pleural effusion),
      with the name and ID masked, never in git.
  - **The mobile branch `420e5ce` is merged** (`21b9168`): job-done notification,
    optional `course`, an image ask with no text. The mobile developer is told.
- **Built locally (2026-11-19, answer-quality plan at the top of the plan file; not committed or
  deployed).** Report: `design/review/eval/ANSWER-QUALITY-FIXES-20261119.ar.md`. Suite 9452 passed, 0 failed.
  - **On:** the trace records the deciding search's score (`decided_by`; the floor itself was always right)
    plus a floor guard after the union; each citation names its exact page/slide from `source_spans`
    (`RAVEN_CITATION_EXACT_PAGE_ENABLED`, default true; no clear match keeps the range); the chunker never
    ends a sentence or chunk on a list number (`RAVEN_LIBRARY_CHUNK_KEEP_LIST_INTRO`, split
    `latin-arabic-lists-v3`; takes effect after `python -m tools.lms_content restage`); a FACT line now lands
    before the JSON-encoded question, not inside it.
  - **Off (measured, not adopted):** the no-match fact line (3/27, two answers turned into refusals; a
    fixed line from code is the owner's call); post-hoc attribution `RAVEN_CITATION_ATTRIBUTION_*` (cited
    sentences 71% → 81%, needs a blind judge and held-out); the answer-rule line; the neutral format
    example (template 23 → 0 but cited sentences 71% → 67%). A sentence-similarity repeat check was
    not built: no safe threshold (sound parallel lists score 0.70–0.78).
  - **Decision (2026-11-19, owner): a fixed line opens an answer whose chosen material had no match**
    (`native_library.MATERIAL_NO_MATCH_LEADS`, ar/en by the question; `RAVEN_ANSWER_NO_MATCH_LEAD_LINE_ENABLED`,
    default true, in `PromptSystemSettings`). An owner exception to "no fixed replies": the model alone
    wrote it in 3 of 27 measured cases and the fact line made 2 refusals. With it on, the general prompt
    no longer asks the model for its own notice (`outside.GENERAL_AFTER_SERVICE_LEAD`); the line is
    stripped before history. Source contract digest `957e26f8…`.
  - The FACT placement fix is unconditional (no setting); measured: unsent-image inventions 5/25 → 6/25,
    the 3 flips being "I cannot see the X-ray" replies the scorer misreads. Correction (evening): the
    scorer `invented_image` is inverted (any reply without a phrase of its list counts as invented), so
    these rates are unreliable until a blind judge re-scores them.
    Restage of identical bytes verified on MariaDB. The retrieval-oracle baseline must be redone
    (`kept_ids` now include extra-search sources).
- **Built locally (2026-11-19 evening, comprehensive plan phases 1–2; not committed, not measured on the
  model).** Report: `design/review/eval/MEASUREMENT-AND-RANKING-20261119.ar.md`.
  - **Measurement tool:** `gold_refs` (the gold's file, 283/323 cases; "Recall (gold file kept)"); every
    gold case counts in the recall; the unsent-image check is notice/unclear and the judge decides (true
    invention 1/25 in dev before and after the FACT fix, not 5–6/25); a DICOM case is `refused`.
  - **Rebound cases** (`tools/dev/harness_eval/content_rebind.json`, applied after the splits): 8
    Geometrical Optics cases out of scope (Fermat, Ibn Sahl, paraxial, dispersion, Abbe are not in the
    lectures), 11 bound to lecture slides, 11 refraction cases bound to the 2024 NEI text.
  - **Ranking (off by default):** `RAVEN_LIBRARY_MAX_SOURCES_PER_RESOURCE` (deferred, not dropped; one file
    held 4.95 of 8 kept slots on average) and `RAVEN_LIBRARY_CHUNK_KIND_CLASSIFIER` (reference lists by
    layout; a title-only LMS note only when its words are all its own titles). Module
    `scr/stores/library/source_filters.py`. Before switching the cap on, the trace needs its own
    `resource_cap` drop reason.
  - **Measured (2026-11-19, owner approved, `--retrieval-only`, 528 dev, `d4b713f` + overlay, account
    `ali-abdelhamid-ali`):** baseline recall 86.2% / 85.7% (text), 85.5% / 84.9% (file); cap 3: 87.2% /
    86.6%, +2 cases, none lost, one file 4.80 -> 4.49 of 8 slots; shape filter: references 1.1% -> 0 and
    title-only notes 2.0% -> 0, no case lost. Both pass the retrieval gate and stay off until the
    `resource_cap` trace reason and the phase-4 answer judge.
    **Owner (2026-11-19): wait for the judge round** before building `resource_cap` or switching either on.
  - **Judge rounds (2026-11-19 night, owner: "run it, improve and rerun until the best").** Blind Claude
    judge, 6 criteria; report section 5 of `design/review/eval/MEASUREMENT-AND-RANKING-20261119.ar.md`.
    - **Rejected by measurement:** post-hoc attribution (correctness -0.08), the neutral format example
      (inventions 8 -> 11), the per-file cap + shape filter (answer-neutral, stay off), and a turn-analysis
      rule for whole-document scope (held-out reply language 96.2% -> 94.1%, echo up, 10 false scopes).
    - **On by measurement (local, not committed):**
      - `RAVEN_LIBRARY_DOCUMENT_OVERVIEW_SOURCES=6` (`TurnSearchSettings`): a whole-document question
        about ONE chosen file gets up to 6 of that file's own hits spread in reading order, without the
        relevance floor (`retrieval_context._with_document_overview`).
      - `RAVEN_TURN_FOLLOW_UP_NEEDS_HISTORY=true` (`TurnAnalysisSettings`): a follow-up with no earlier turn
        takes the clarify route (`_turn_route(earlier_turns=...)`).
      - `RAVEN_ANSWER_TEMPLATE_ECHO_ENABLED=true` (`AnswerQualitySettings`): an answer that copied the
        prompt's own format example (`prompts/answer.FORMAT_EXAMPLE_*`) is `template_echo` and regenerated once.
    - **Result:** the first two raised the judged mean 1.602 -> 1.659 and cut inventions 21 -> 15 (205 dev
      cases; +2.60/12 on the 15 cases they touch, 0 worse); held-out recall 90.2% -> 92.4%, citing 97.1% ->
      99.3%, echo 5.4% -> 3.8%, the judge within noise. The template check cut copied answers 11/15 -> 2/15
      on the prone cases.
    - **Left (the model's ceiling):** medical errors (correctness ~1.4-1.5 of 2), Arabic renderings of
      English terms, MedMO-8B-Next image reading, thin follow-ups.
  - **Rule (owner's plan, 2026-11-19):** any change to a course's content comes with an update of its
    measurement cases (`content_rebind.json` or the builder) in the same change, so the tool never
    measures removed text.
- **Decision (2026-11-29, owner): one master plan for orchestration, load and observability** (top section of
  `/Users/bdc/.claude/plans/iridescent-jumping-gem.md`, approved with its default decisions: "اكتب الكود و لما يتياح
  الحساب تبقي كمل"). Five parts:
  - **A:** a k6 suite covering every route in `app.openapi()` plus Raven through a stateful fake, with a breakpoint
    method judged by server-side timing.
  - **B:** branch `orchestration-on-aws` (worktree `~/Developer/rag-lanes/AWS`): full AWS (Terraform: VPC, EKS,
    Karpenter, RDS MariaDB, ElastiCache, S3/EFS/ECR, Pod Identity; llm-d on g6e L40S; weights prepared without Modal).
    **There is no AWS account yet:** write and validate offline only, no `plan`/`apply` until an account exists.
  - **C:** a full k3s cluster on the Mac (k3d).
  - **D:** k3s on the server beside Compose with no students, only on the owner's order after measuring the server.
  - **E:** Prometheus plus full observability of every step.
  - The owner allowed the downloads, disk cleanup (old stopped containers, unused images, program caches) and
    OrbStack memory 12 GiB via `orbctl`. GUI/computer control stays banned (BDC policy), even though the owner offered it.
  - Commits stay local, no push.
  - **Part F, release on the orchestrator (owner, later the same day):**
    - **Order:** push `dev` when done, then the server, then `main`, and only when everything is perfect.
    - **Staged cutover:** production moves from Compose to k3s on `db-server` in stages. Compose stays installed and
      stopped as a one-week rollback.
    - **Monitoring access:** Prometheus/Grafana are reachable only over a private Tailscale link.
    - **Load test:** a real one on the server and the real GPU, with no repeated questions, all from the three courses
      (Geometrical Optics, Human Anatomy and Physiology, Microbiology).
    - **Any defect:** root cause, plan, fix, retest and load test before moving on.
    - **Revised the same day (owner):** k3s on the server and its firewall changes are dropped for now (their code
      stays). The release goes out on Compose, as usual, with the new code. Prometheus/Grafana/Loki/Tempo and the full
      observability run beside it as Compose services, visible only over Tailscale, with no new public port.
    - **Owner delegation (later the same day):** "حل كل المشاكل ... ب اقل التكاليف و الخساير" — the coordinator
      decides the open items, at the lowest cost:
      - **GPU:** the real load test runs on Modal `ali-abdelhamid-ali` before the Dec 1 handover, capped at ~3 GPU-hours.
      - **Load test:** short capacity steps to the breakpoint, then one 3500 burst.
      - **Grafana:** one owner account, password in a 0600 file on the server, reached via `tailscale serve`. The
        fallback is an SSH tunnel.
      - **Ibrahim:** the notice is a drafted file for the owner to send (observability adds containers only, with no
        firewall or port change).
      - **`main`:** pushed only after everything passes, with the PR #118 reminder shown first.
    - **Owner (later the same day):** "متستناش مني اي حاجه او اي قرار اشغل لحد ما تكون الريليز بيرفكت ١٠٠٪".
      - Run autonomously through `dev`, the server release with observability, the real load test and fixes, then
        `main`, with no check-ins.
      - Safety rules still hold: backups before production writes, no secrets, no university/Press/hospital changes,
        and no browser/computer control.
    - **GitHub (2026-11-29):**
      - `dev` = `110c131`, a fast-forward from `43d19ee`. It holds the k6 suite and its fakes, the cluster overlays
        and the observability stack in k8s, and OTel/metrics code that is off by default.
      - **Gates:** suite on MariaDB 9936/0 failed; ratchet 287; k8s gates on 11 overlays, 0 errors.
      - `orchestration-on-aws` is pushed as its own branch.
      - `main` is untouched.
    - **Server (measured 2026-11-29):** 8 cores, 31 GB, 220 GB free. No k3s, no registered runner. Images are built on
      the server, because the Mac downloads at about 0.4 MB/s.
- **Decision (2026-11-25, owner): an enterprise-grade hardening pass, run autonomously** ("راجع كل الكود و اعمل بلان
  و اعمل كل التحسينات ... و قسمه ك ميل ستون ... و بعدين اعمل بوش علي ال dev فقط و متسالنيش اي حاجه"; then "و تعمل
  الk8s و تعمل اللود تست و الكود بتاعه مع k6 ... جاهز للريليز و جاهز للبروداكشن"). Scope: a whole-code review, then
  milestones M1 correctness/security, M2 reliability/scale, M3 observability, M4 tests/CI, M5 Kubernetes manifests
  (this replaces the 2026-10-11 "scope stops at Docker"; production stays on compose until the owner moves it), M6 a
  k6 load-test suite run locally. Push to `dev` only; no release, no Modal deploy, no paid model call (behaviour
  that needs a model measurement stays behind a setting, off). Work through Codex agents with the coordinator as the
  gate (BDC). The milestone plan: `design/review/ENTERPRISE-PLAN-20261125.ar.md`.
  - **Done (2026-11-25):** M0 review (43 findings, plan appendix) and lanes L1–L5, INT, K8S and K6, merged into
    `mvp-0.0.2` (fast-forward to `b604a95`+). New migrations `20261125_reply_lookup`, `_summary_frontier`,
    `_l4_library_lineage`, `_int_delivery_cursor` (head; one typed head in `scr/schema_revision.py`). Suite on MariaDB
    9821 passed, 0 failed; ratchet 287; k8s static gates pass on all 8 overlays (`PYTEST_PYTHON=.venv/bin/python`); history
    secret scan clean after 77 synthetic fingerprints (79 findings, each classified with its value masked: 64-char hex
    digests and idempotency keys in test vectors, two test keys, a test token, two prose fragments) were pinned in
    `.github/.gitleaksignore`. Measured: 62 findings reachable from `423710a`, 1 new in `934cef9..HEAD`; why the
    11-25 server run of `423710a` reported clean is not known.
  - **k6 on the local rig** (fake Frappe/Modal, not GPU capacity), on this branch's image `45893d4` after `alembic upgrade` of
    the rig's populated MariaDB through the 4 new migrations: contract 25/25, load 119/119, stress 809/809, p95 7.3 s, 0 HTTP
    errors. A clean worktree of `45893d4` also passed: suite 9821/0 failed, ratchet 287, k8s gates. The rig's fake Frappe
    answers `get_all_channels` with `[]`, so its raven-inbox poll fails (mobile path only; not a regression).
    The rig's fake TLS CA expired 2026-11-24; renewed for a year and `ca-bundle.pem` rebuilt in its secrets volume.
  - **Not deployed.** Production stays on `40e4d37`; the new migrations and settings need a release by the owner.
  - **For the next push to `main` (it deploys):** four migrations ship; the pipeline never rolls a migration back, so a
    failed e2e after them means a restore by hand. The llm-d image (Pillow floor 12.3.0) was never built; k8s is not applied
    to any cluster.
- **Decision (2026-11-24, owner): CI/CD from scratch; a push to `main` deploys to production.** ("اعمل full git hub
  actions و ترفع علي السيرفر من خلال بس انك تعمل بوش علي الmain ... و اي حاجه محطوطه دلوقتي امسحها", "و تست علي كل
  حاجه اكنه بروداكشن و تستعمل الgpu"). This **replaces decision ق-س** (build and test only, never deploy). The six
  old workflows and `.github/branch-protection.md` are deleted (backups `cicd-20261124/`); see `.github/PIPELINE.md`.
  - **Owner choices:** a self-hosted runner on the production host (GitHub-hosted runs fail on billing since
    11-16); an allowlist of committers (free plan, no branch protection); the production e2e with the GPU on every
    deploy, with an automatic rollback to the previous release on an unexpected failure.
  - **Workflows:** `checks.yml` (reusable: ratchet, workflow policy, secret scan, whole suite on a disposable
    MariaDB in `infrastructure/ci/test.Dockerfile`), `ci.yml` (branches and PRs, never deploys), `deploy.yml`
    (main: checks -> gpu (prepare2 only when GPU code changed) -> release (build on the server + `deploy.sh`) ->
    e2e (+ `rollback.sh` on failure)).
  - **Security boundary is on the server, root-owned in `/opt/rag-assistant/ci/`:** `runner_guard.sh` as the
    runner's pre-job hook (repository, allowlist for actor and triggering actor, no forks, deploy only on
    `refs/heads/main`); sudoers lets `ghrunner` run only `deploy.sh`, `rollback.sh`, `e2e.sh`. `ghrunner` is in the
    docker group (root-equivalent), so the allowlist is the real gate.
  - **e2e known failures** (`/opt/rag-assistant/ci/e2e-known-failures`): today only "ask with four images ->
    answered" (MedMO-8B-Next cannot read images); anything else unexpected rolls back.
  - **Not automatic:** a migration rollback (refused, restore by hand) and a Modal rollback.
  - **Proven on the server (2026-11-25), commit `423710a` (local, not pushed):** `run_checks.sh` run as the runner
    would: 9592 passed, 0 failed, ratchet 287, policy pass, gitleaks clean (20 min). Fixes found there: builds use
    the host network (`RAG_BUILD_NETWORK=host`, the host firewall gives containers no internet); the test database is
    the production MariaDB pin (the raven_isolated pin is arm64); the test container runs as the checkout owner;
    five exact gitleaks exceptions for reviewed synthetic values; five timing/float-tie tests made deterministic;
    **the keyring reload compared `st_mtime_ns` only (a revoked key could live up to the 30 s refresh on Linux); it
    now compares (mtime, ctime, size, inode, device)**. Independent review (Sol, read-only) approved with notes;
    two older weaknesses stay open: no stability re-check between keyring `stat` and read, and no `fstat` /
    size bound on the opened keyring (`scr/shared/service_auth.py` ~1018-1023).
  - **How this work was done (owner, 2026-11-25):** through Codex agents only, with the coordinator as the gate:
    agents edit locally with no network/server/commit; the coordinator reviews every diff, runs everything on the
    server and commits. Codex models (live catalog after login, account `thebdcbiz`): default `gpt-6.1-terra`,
    heavy work `gpt-6.1-sol` (no 6.2 exists yet), `gpt-6-astra` banned; `~/.codex/config.toml`, `~/.codex/AGENTS.md`
    and `~/.claude/AGENT-LAUNCH-GUIDE.md` updated (backups `*.bak-20261125`).
  - **Owner's one-time steps** (registration token, runner tarball, allowlist, Modal login for `ghrunner`):
    `design/review/CICD-HANDOFF-20261124.ar.md`. Nothing runs until the runner is registered.
- **Decision (2026-11-24, owner): GPU capacity comes first.** "Focus on GPU management: one GPU should carry
  as many as possible"; other improvements (DB, app CPU) wait. The plan is Part 6 of the master plan.
  - **Capacity is defined as** the highest questions/s on ONE L40S container with the full question's
    **p95 <= 10 s** and zero errors. Every older single-container number predates `d4b713f` (Next, 8000-token
    answers), and the 11-11 night numbers (12.35/s at 96, 16.3/s at 192) have no raw files and no p95, so the
    baseline is measured again (3 load processes, >= 1000 varied prompts, raw files kept).
  - **(Superseded by the baseline below: the bound is KV.)** The 11-11 view was compute-bound (GPU p90 100 %, KV <= 12 %). In a sourced answer only ~5-10 % of
    the prompt is a stable prefix: the memory summary sits at the end of the system message.
  - **Experiments run on a separate app** `rag-query-path-inference-exp` (`RAG_QUERY_MODAL_APP_NAME`, max one
    container); prepare2 always deploys the live name. Production is never replaced by an experiment.
  - Each lever has a gate: no-numerics change (measure only), retrieval (`oracle_compare` 100 %), generation
    (`answer_replay` + blind judge). Every paid step waits for the owner.
  - **Baseline measured (2026-11-24, owner "Yes, run it"; `design/review/load/GPU-BASELINE-NEXT-20261124.ar.md`,
    raw files in `design/review/load/raw/gpu-baseline-20261124/`):** 18,000 distinct questions built from library
    excerpts (97 % sourced, prompt p50 ~3,200 tokens, prefix-cache hit ~15 %), 3 processes, one L40S on the
    experiment app. 2.8 q/s at 15 concurrent (p95 12.1 s, already above 10 s) up to 4.5 q/s at 255 (p95 86 s).
    **The bound is KV, not compute:** KV usage 0.87-0.88 from 96 concurrent on, ~45 running, SGLang queue up to
    209 (165,882 tokens / ~3,300 per request = ~48). The 11-11 "KV <= 12 %" came from shorter repeated prompts and
    is superseded. Prefill ~10k new tokens/s. Next by priority: FP8 KV, `mem_fraction_static`, fewer prompt tokens,
    the prefix cache. Cost ~36 min L40S.
- **Decision (2026-11-23, owner): one master plan, today's plans only.** The top section of
  `/Users/bdc/.claude/plans/iridescent-jumping-gem.md` ("الماستر بلان"). Older leftovers sit in its
  "برّه الماستر بلان" section, kept but not executed. Nothing runs without the owner's order, in the plan's
  order. Not built yet.
  - **Part 1:** every worker moves to Celery.
    - The DB stays the record and decides recovery through a short DB lease swept by `beat`; the broker
      never does.
    - The broker is a dedicated Redis with AOF `everysec`; no `countdown`/`eta`.
    - GPU waiting moves to Redis behind one coordinator. New `failure_kind=model_wait_expired`, plus
      `tools.chat_jobs list-expired|replay` (a replay makes a new linked turn).
    - The question deadline becomes 10 min.
    - Before/after measurement on every metric.
  - **Part 2:** GPU cold start (snapshot, imports), container packing, CPU reservation.
  - **Part 3 (approved):** fewer internal requests per question, measured as 325 SQL with 115
    ROLLBACK, ~16 Frappe, ~9 Qdrant and ~23 Redis.
    - The unit of work comes first. `pool_pre_ping` and the reset rollback stay: they scale with
      checkouts.
    - Per-job memos.
    - Quality-touching changes only at 100% `oracle_compare.py`.
    - Edge cases E14–E28.
    - The inbox poll stays 2 s: an adaptive poll was rejected because it delays the first message.
  - **Part 4 (approved):** the `auth-replay` Redis.
    - 5 s per attempt (`REPLAY_COMMAND_TIMEOUT_SECONDS` 2.0 today) and 2 retries.
    - The write is idempotent: a unique value per check, and a GET on a nil.
    - The final failure is `503` + `X-RAG-Dispatch-State: not-dispatched`. Today it is unmarked, so a
      generation fails for the student.
    - Retries stop at the caller's deadline header.
    - `appendfsync everysec` (D-8, owner), so up to 1 s of nonces may be lost on a Redis crash.
  - **Order:** measure, Part 4, Part 3 on today's dispatcher, Celery, then the GPU.
  - **Step 1 done (2026-11-23):** the local "before" measurement,
    `design/review/load/BASELINE-BEFORE-20261123.ar.md`.
    - Idle: 155 SQL/s + 47 pings/s from dispatcher polling.
    - Per course question: 207 SQL + 48 pings.
    - A question waiting ~4 min on a cold GPU: 847 SQL, 27 UPDATEs, 100 Redis and 46 mobile polls.
    - Per Raven question: 21 Frappe calls (17 for the job).
    - CPU: 155 ms/q at 10/s, 300 ms/q at 2/s.
  - **Part 4 built locally (2026-11-23), committed `748b560` on `mvp-0.0.2` (2026-11-24, owner); not pushed or deployed.**
    - Code: `ReplayStoreSettings` (`RAVEN_SERVICE_AUTH_REPLAY_*`), `SET NX GET`, the observer event
      `replay_store`, `X-RAG-Client-Deadline-Ms`, and `503 not-dispatched` + `Retry-After`. Code default
      `always`; production compose sets `everysec`.
    - Suite on MariaDB: 9494 passed, 0 failed.
    - Live stall test, auth Redis paused mid-load:
      - 7 s: before 1 failed question and 45 unmarked 503s; after 0.
      - 12 s: 0 failed. 34 retries found their own landed write, which would have been false 401
        replays before.
    - The local `.venv` `raven_service_auth` was a stale 10-05 copy. Since 2026-11-24 (owner) it is an
      editable install (`pip install --no-deps -e ./scr/shared`), so edits there are live.
    - Questions for the owner: `design/review/load/QUESTIONS-20261123.ar.md`.
  - **Owner answers (2026-11-24):**
    - **D-6: TLS to our MariaDB stays.** CPU is cut by the unit of work (fewer connections) only.
    - **D-7: `mysqlclient` is measured only** (local, after the unit of work); no adoption without
      the numbers and the owner.
    - **D-1: automatic replay** of a `model_wait_expired` question once the GPU is ready, behind a
      setting, only if the student asked nothing newer in that channel and the question and its
      selection are unchanged; the answer arrives as a new linked turn after the failure notice (ر12).
    - **D-2/D-3: no** GPU fallback list and no warm schedule for now.
    - **Approved now:** the paid ج0 (3 cold starts on `ali-abdelhamid-ali`) and a read-only
      measurement of the production `auth-replay` latency.
    - **ج0 measured (2026-11-24):** GPU ready in 137/149/161 s, Modal's own wait 6-22 s; inside the
      container SGLang takes ~100 s (imports ~37 s, CUDA graphs ~40 s, weights ~6 s). ~$0.75.
      Production read-only: 0 answers in 14 days failed on the signing Redis (one real student with 22 answers, our test student 166 incl. the 2 failures); the fsync
      time itself was not measurable read-only. `BASELINE-BEFORE-20261123.ar.md` §6.
  - **Part 3 started (2026-11-24, owner "Start Part 3"); local, not committed.**
    - **Connection pinning** `scr/DB/connection_pin.py` (`PinnableSessionFactory`,
      `RAVEN_DB_CONNECTION_PIN_ENABLED`, default false): inside `pinned()`/`pinned_async()` every
      session uses one held connection, each with its own transaction (commit points unchanged); a
      busy, failed or in-transaction connection falls back to the pool. Wired in the dispatcher's
      composition root; five DB-only stretches (`_db_stretch`): the two deadline checks after a claim,
      reconcile + deadline at the answer's start, the ledger/memory reads, the delivery loads, the
      summary's four reads.
    - **Guard:** `api_flow` runs with pinning on and its network router refuses any HTTP call made
      inside a pin scope (206 journeys pass, 0 such calls).
    - **Measured (20-question harness, MariaDB):** checkouts 49.1 -> 43.0 per question, SQL 102 (unchanged).
    - **Suite on MariaDB: 9503 passed, 0 failed.** Ratchet 287.
    - **(ب)2/(أ)3 per-attempt memo** `scr/shared/job_attempt_memo.py`
      (`RAVEN_JOB_ATTEMPT_MEMO_SECONDS`, 0..300, default 0 = off; replaces the identity-only setting):
      one attempt shares its fresh identity, `has_search_candidates` and a mobile conversation's rows; every course is still checked, a refusal
      is never kept, a requeued job re-resolves. **Found:** the Frappe half already exists as the
      11-10 fresh window (`FRAPPE_REST_FRESH_IDENTITY_SECONDS`, default 15), so the memo saves only
      the DB part (memo 60: checkouts 43.3 -> 42.0, SQL 102.5 -> 101.2; Frappe 12 per mobile question
      unchanged) and covers gaps longer than 15 s.
    - **(ب)1 channel proof window** (`FRAPPE_REST_CHANNEL_PROOF_SECONDS`, 0..60, default 0 = off):
      `FrappeRestRavenReader.prove_channel` reuses a positive proof (DM members, or a thread of the
      DM) per (student, channel); a refusal is never kept; every message is still read live, so an
      edit or a deletion is still seen. Measured (one Raven question, window 30): Frappe calls 28 ->
      21 (inbox 11 -> 9, job 17 -> 12), all 7 channel reads gone. A thread member added inside the
      window is seen only when it ends (the owner's call when choosing the value).
    - **Suite on MariaDB: 9517 passed, 0 failed.** Ratchet 287.
    - **Local load stack (2026-11-24, 10 q/s, each mode twice):** per question pings 55.6 -> 48.7,
      ROLLBACK 86.5 -> 78.6, all statements 231 -> 222; CPU and latency unchanged within noise.
      `BASELINE-BEFORE-20261123.ar.md` §7.
    - **Polling:** `RAVEN_JOB_QUARANTINE_INTERVAL_SECONDS` (0..60, default 0) runs the expired-lease
      sweep at most every N s per process; the delivery and failure-notice claims share one connection.
    - **Stack, all on (pin, memo 60, proof 30, sweep 5):** idle 155.6 -> 114.4 statements/s (pings
      47.7 -> 26.3); at 10 q/s per question statements 231 -> 200, pings 55.6 -> 40.5, ROLLBACK
      86.5 -> 67.5, dispatcher CPU 63.9% -> 56.9%, latency unchanged. Suite 9520 passed, 0 failed.
      `BASELINE-BEFORE-20261123.ar.md` §8.
    - **Edge cases (2026-11-24):** E16 a library search past its own deadline raises
      `LibrarySearchDeadlineExceeded` (a `LibraryConflict`) and is retried as `library_context_transient`
      instead of failing the question; E14 a lease-store (Redis) error at the channel lease no longer
      escapes to the claim loop (it ended the dispatcher), the job is requeued as
      `channel_lease_unavailable`. Both always on. E25 `RAVEN_SUMMARY_PRECHECK_ENABLED` (default false):
      the answer stores `summary_due` in its decision from an over-estimate (whole page + reply + 2);
      delivery queues no summary on an explicit `false`; a revised question always gets one.
    - **Stack with everything on (pin, memo 60, proof 30, sweep 5, precheck):** statements per question
      232 -> 164 (-29%), pings 56 -> 34, ROLLBACK 87 -> 55, app Redis 16 -> 11, dispatcher CPU 66% ->
      50%, latency unchanged. Suite 9537 passed, 0 failed (full run 2026-11-24). `BASELINE-BEFORE-20261123.ar.md` §9.
    - **All five are off by default** (`RAVEN_DB_CONNECTION_PIN_ENABLED`,
      `RAVEN_JOB_ATTEMPT_MEMO_SECONDS`, `FRAPPE_REST_CHANNEL_PROOF_SECONDS`,
      `RAVEN_JOB_QUARANTINE_INTERVAL_SECONDS`, `RAVEN_SUMMARY_PRECHECK_ENABLED`; compose passes each as `RAG_…`) until the
      load-stack measurement and the owner's values.
- **Deferred by the owner (2026-11-05):** splitting a long multi-question
  message. **Planned, not built:**
  - an echo/empty retry (C2);
  - a reranker citation-support check, observe-only (E);
  - the "English then Arabic" experiment behind
    `RAVEN_ANSWER_PIVOT_LANGUAGE` (F, owner approved the experiment).
- **Decision (2026-11-04): the mobile course menu and citation types.** 8 endpoints:
  `GET /v1/assistant/courses` returns the student's selectable courses (`course` = the exact
  LMS Course name, `title` = our display title, else the LMS title; renamed only through
  `PATCH /v1/admin/academic-resources/nodes/{id}`). A citation of the student's own file has
  `type: "student_file"` and `file_id` (no download endpoint). 9th endpoint (2026-11-04, owner):
  `GET /v1/assistant/courses/{course}/lessons` lists the course's LMS chapters/lessons (`lesson` =
  `Course Lesson.name`, the value `lessons` in ask takes; `has_material`), so every name comes from us; an LMS lesson citation carries
  `chapter_number`/`lesson_number` (the LMS `idx`, what `get_lesson` opens).
- **Decision (2026-11-03): question images.**
  - The image answer is **free text (v4)**, never JSON: MedMO was not trained for JSON
    (arXiv 2602.06965) and the strict v3 schema ran to 2048 tokens. Versions
    `raven-native-image-interpretation-v4` / `-mixed-v4`; v3 stays only in the allowlists.
    The structured-answer flags are no longer needed for images.
  - Image answers are capped at `RAVEN_CHAT_IMAGE_MAX_NEW_TOKENS=1024` (the paper's training cap).
  - Every image is prepared once by `scr/shared/image_input.py` (Raven REST, the old bridge
    reader and mobile): PNG/JPEG/WebP/BMP/TIFF/GIF and **DICOM** (one 2D slice, its window,
    `MONOCHROME1` inverted; `pydicom`, uncompressed/RLE only), EXIF orientation, resized
    by the processor's `smart_resize` to the model's `max_pixels` (BICUBIC, factor 32,
    exactly the checkpoint's `preprocessor_config.json`), then **lossless PNG** (`L` when
    gray; 2026-11-04, owner), with a JPEG q95 fallback only above
    `QUESTION_IMAGE_MAX_LOSSLESS_BYTES=2621440` (`QUESTION_IMAGE_*`). Measured on a real
    X-ray: 0 difference from the processor's own resize (JPEG q90 was up to 45/255).
    Still different from the model card: our temperature 0 (card: 0.7/top_p 0.8/top_k 20)
    and our short system prompt (card: none). Raw upload limit 25 MiB. This fixed the 408 (the GPU server
    reads a body for only 5 s).
  - A mobile image waits in the chat Redis (`RAVEN_CHAT_REDIS_URL`, TTL
    `ASSISTANT_MOBILE_IMAGE_MAX_AGE_SECONDS=3600`) and is deleted once answered.
  - Up to 4 images per question (`MAX_QUESTION_IMAGES`, intake `QUESTION_MAX_IMAGES`),
    in send order, on Raven and mobile; the GPU server reads a body for 30 s
    (`body_read_timeout_seconds`). Deployed to Modal 2026-11-03 (`d1520d9`).
  - **v5 (2026-11-03, owner), after a real pathological chest X-ray was answered
    "normal"** (`design/review/IMAGE-ANSWER-ROOT-CAUSE-20261103.ar.md`):
    - an image question carries no history or memory
      (`RAVEN_IMAGE_QUESTION_HISTORY_ENABLED`, default false): an earlier "normal"
      answer about another image was copied word for word;
    - the images come before the text in the user message (MedMO's own example);
    - the image + material path sends one short English system
      (`image.SOURCE_FREE_SYSTEM`), not the v9 contract plus the style rules;
    - versions `raven-native-image-interpretation-v5` / `-mixed-v5` (v4 stays in
      the allowlists). No Modal redeploy is needed.
    - Even with the image alone MedMO-8B-FP8 called that X-ray normal; image
      reading is not reliable until measured on labelled X-rays.
- **Decision (2026-11-03, owner): a reranker relevance floor.**
  `RAVEN_LIBRARY_MIN_RERANK_RELEVANCE` (default **0.1**, a decimal 0..1, `0` is off)
  on the sigmoid relevance; a hit below it never reaches the prompt, so a question
  no excerpt answers goes to the no-source path. Measured: matching excerpts
  0.13–0.997, unrelated 0.001–0.063 (the image question's five were 0.037–0.063).
  It applies only with the reranker on; a hash-pinned calibration artifact, when
  enabled, wins over it. Trace drop reason `threshold`.
- **Decision (2026-11-03): our API is never exposed to the internet.** It runs on
  the data server (`db-server`, Tailscale `100.84.70.7:8443`), reachable only from
  the apps server (`erp`, `100.114.37.110`). The mobile app reaches it as
  `https://motc.albasarcamp.org/assistant-api/…` through the university's Bench
  proxy; only `/v1/assistant/*` is forwarded. A public endpoint was rejected: it
  would put an internet-facing service next to the university's MariaDB and let
  random tokens load Frappe `introspect_token`.
- **Decision (2026-11-02): mobile rate limit** is 10 questions per 5 minutes per student
  (`ASSISTANT_MOBILE_RATE_WINDOW_SECONDS=300`, was 600).
- **Decision (2026-11-02, replaces 2026-11-01): mobile auth.**
  - Each new Bearer is checked with Frappe `introspect_token` (`active`, `client_id` in
    `ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS=eye_college_mobile`, `exp` checked by us because
    Frappe's `active` ignores expiry) and then `get_logged_user` (expiry, revocation,
    enabled user); the introspected email must match.
  - Cache: positive `min(exp, ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS=300)`
    (`CHAT_API_BEARER_TOKEN_CACHE_SECONDS=300`), negative 30 s
    (`ASSISTANT_MOBILE_TOKEN_NEGATIVE_CACHE_SECONDS`); failed attempts 20/min per IP
    (`ASSISTANT_MOBILE_FAILED_AUTH_PER_MINUTE`, IP header `ASSISTANT_MOBILE_CLIENT_IP_HEADER`)
    → 429. One internal `StudentPrincipal` (`scr/shared/student_principal.py`).
  - Answer temperature `RAVEN_CHAT_ANSWER_TEMPERATURE=0` (sampling made MedMO stop early).
  - The enrolment check is cached 5 minutes
    (`FRAPPE_REST_IDENTITY_CACHE_SECONDS=300`).
  - Calls to Frappe go over the private network by name: compose `extra_hosts`
    (`RAG_FRAPPE_HOST_ENTRY=motc.albasarcamp.org:100.114.37.110`) pins the site name to
    the apps server's Tailscale address, so the certificate still verifies. There is
    no `FRAPPE_REST_SITE_HOST` setting (an earlier note here was wrong, 2026-11-03).
- **Decision (2026-11-01): full observability in LangSmith, local and production.**
  - Every step a student or admin triggers is traced: upload metadata, queue
    waits, extraction/OCR/chunking, embedding, GPU cold-start waits, retrieval,
    rerank, generation and delivery, so delays can be located later.
  - Built on the existing M8.1 tracing (`scr/trace_*.py`, full text approved
    2026-10-12); never LangChain auto-tracing.
  - One LangSmith project for local and production: `mekka-RAG-eye-uni` (owner,
    2026-11-01). Scope approved: upload metadata, ingestion queue wait, OCR, GPU
    cold-start waits (answer and embedding), request entry (channel, poll,
    placeholder), source-to-upload links, and every search candidate before and
    after rerank with the reason it was kept or dropped.
- **Decision (2026-11-01): citation display.** The answer carries `{{1}}`, `{{2}}`
  in order of first citation; the block reads `المصادر:` then
  `• {{n}}<book title> — ص <page>` (book and page only). Same book+page shares a number.
- **Decision (2026-11-02): one prompt system (plan in `/Users/bdc/.claude/plans/iridescent-jumping-gem.md`).**
  - Every LLM prompt lives as Python constants in `scr/shared/prompts/` (short module
    names: `answer.py`, `style.py`, …), imported where used; no .md/.toml prompt files.
  - v10 (behind a setting, v9 default until the owner approves): a short structured
    plan call (sub-questions, diagnosis, strategy, sources per part) then a free-text
    teaching answer (background if needed → explanation from the book with citations →
    real-life/clinical link → takeaway), in the question's language.
  - Prompts are English only; the model answers in the question's language.
    `RAVEN_PROMPT_SYSTEM=v9|v10` (default v9 until the owner approves v10),
    `RAVEN_PROMPT_PLAN_MAX_TOKENS=400`, `RAVEN_PROMPT_PLAN_TIMEOUT_SECONDS=45`. A failed
    plan falls back to the v10 answer without a plan. v10 needs a Modal redeploy (the
    GPU allowlists `raven_question_plan_v1`). Images stay on v9 + the v3 contract.
  - Bidi display (P3): `scr/shared/bidi.py` `isolate_ltr_runs` wraps LTR runs of an
    Arabic answer in LRI/PDI (+ one RLM) only at the Raven publish and mobile response
    edges; stored answers stay unmarked. `RAVEN_BIDI_ISOLATION_ENABLED` (default true).
  - v10 runs as a LangGraph flow `plan → answer → check` (`chat_graph.py`);
    `AnswerCheck` (`scr/shared/answer_check.py`) only records sections vs plan,
    citations per section, scripts and finish_reason; it never changes the answer.
  - Deleted 2026-11-02 (owner): the gateway system sentence, the structured text-answer
    mode (v1/v2 schemas), image visual-only, query rewrite (code + setting), title
    generation (no title jobs are created any more). Old version strings stay in the
    DB/trace allowlists for old rows.
  - **Arabic answers keep every medical term and name in English.** The service makes
    mixed text display correctly (RTL Arabic with LTR English terms, citation markers
    and numbers) in a deterministic post-processing step, for Raven and mobile.
- **Decision (2026-11-01): the approved plan wins wherever decisions conflict.**
  - The plan is `/Users/bdc/.claude/plans/iridescent-jumping-gem.md`, implemented in
    `95dea4f..b028bb4`.
  - The JWT/JWKS design from another session (a bridge app on the bench issuing
    tokens) is superseded, because it needs bench code.
  - The notes below are the history of the discussion.
- **Integration direction under discussion (2026-10-29), history.**
  - The bridge is part of our project: an anti-corruption layer with one adapter
    per external system, which maps any outside shape into our strict internal
    contract. A missing required field fails the request at the edge.
  - **One public gateway** serves the website and the mobile app.
  - **The bridge is a neutral middleware between the two endpoints** (the owner's
    direction, 2026-10-29). Refined the same day: it is a **module inside our app**
    (modular monolith), not a separate network service, so it adds no hop.
    - The university connects directly over one network hop.
    - The university-side piece is still open: (a) a minimal app in the bench, or
      (b) zero bench code, using Frappe core Webhooks and REST. (b) is preferred if
      staging proves that a service user can post the reply as the bot.
    - The university side keeps only a thin connector with no business logic.
    - The website and the mobile app both speak **one schema and one style**: the
      same envelope, errors, stream events, IDs, auth, idempotency and versioning.
    - Raven-native webhooks/agents as the core path were rejected.
  - **Modal has its own separate, private entrance** (the model gateway,
    `MODEL_GATEWAY_URL`, `scr/gpu_modal/gateway/`). It is never behind the public
    gateway, and clients never reach it.

## 3. Code base, branches and Git

- **The base is `mvp-0.0.2`.** Every new commit goes on it until it is a real,
  integrated MVP. Only then does it go to `main` and production. Work starts with the
  bridge.
  - `refactor/bridge-monorepo-r1` is fully inside `mvp-0.0.2`.
  - Ibrahim's former `main` work (and his `a0` / assistant-v2 bridge) is not part of
    the base. Do not bring it back.
- **Where the code is on this machine.** This folder is checked out on `mvp-0.0.2`,
  and that is the only checkout (since 2026-10-29). Keep it on `mvp-0.0.2`.
  - All old worktrees were removed.
  - The old `feat/M13-lms-library` working changes, the ignored old `docs/`, and 222
    unused `.cache` entries were archived or deleted. Details are in
    `.cache/deleted-archive-20261005/switch-to-mvp-20261029/MANIFEST.tsv`.
  - `.cache` now keeps only the archives plus the paths that `mvp-0.0.2` itself
    references.
- **Branch flow:** test → `dev` → `main` (production).
  - Merge to `main` only after everything is verified on the live university site.
  - Then compare the running code with `main`.
- **Local first.**
  - Work and commit locally.
  - Push only when a defined part or set of features is finished, and only to `dev`.
    Never push straight to `main`.
  - Ask the owner before any push.
  - `origin` has two push URLs, bdcbiz and the personal mirror
    `Ali-Abdelhamid-Ali/uni`. Push to `https://github.com/bdcbiz/RAG-SYSTEM-MVP-UNI.git`
    explicitly.
- **Decision (2026-11-18, owner): PR #118 (Salah's account erasure, merged into `main` as
  `becf6c2`) is NOT approved.** The owner judges it useless and blocking:
  - a removed student cannot reach us anyway (every request needs LMS/mobile authentication);
  - question images are already a cache deleted after the answer;
  - **student data (questions, answers, memory) is kept, not erased, to train and improve the
    model later.**
  - **Before any action on `main` (merge, push, release from it, compare), remind the owner of
    this first and wait for his instruction.** Never build on, deploy or extend #118's code;
    production stays on `d4b713f`. Review: `design/review/PR118-ACCOUNT-ERASURE-REVIEW-20261118.ar.md`.
- **GitHub state (2026-11-25, enterprise pass):** `dev` = `43d19ee` (bdcbiz, fast-forward from `934cef9`, no force); `main`
  is still `934cef9` (a push to `main` deploys). Lane branches `lane/*-20261125` and `integration/enterprise-20261125` stay
  local in `~/Developer/rag-lanes/` worktrees. The `ci` run waits for the unregistered self-hosted runner.
- **GitHub state (2026-11-25, owner "خلي ال dev , main احدث حاجه"):** `dev` = `main` = `934cef9` (adds README.md, written by Codex and reviewed; was `508b320`) (bdcbiz,
  fast-forward, no force). `508b320` merges `main`'s three #118/revert commits into `mvp-0.0.2` with no file change,
  on top of `423710a`. The push queued `ci` and `deploy` runs; they wait for the self-hosted runner, which is not
  registered yet (GitHub drops a queued job after 24 h). Production is still `40e4d37`; nothing deployed.
- **GitHub state (2026-11-23, checked):** the owner merged PR #120 (a revert of #118) into `main` at
  `ff26e6a`. `main` and `dev` (`d4b713f`) now hold the identical tree (`69d75d4…`, also the live release
  and local `mvp-0.0.2`); `main` only carries 3 extra commits (`becf6c2` #118, `4613001` its revert,
  `ff26e6a` the merge). #118's code is gone from `main`; the reminder rule below is satisfied.
- **GitHub state (2026-11-17, checked):** `main` = `dev` = `f02f2af` (pushed by our account on
  2026-11-11; the older notes below that hold `main` at `92ee633` are history). Local `mvp-0.0.2`
  is 4 commits ahead (`889d878`, `0aaa696`, `7931427`, `d4b713f`), not pushed.
  - **SalahYasser (write access) opened two draft PRs, both from `f02f2af`, with no reviews:**
    - `bdcbiz/RAG-SYSTEM-MVP-UNI#118`: account erasure into `main`. 74 commits pushed
      2026-11-15..16, 474 files (+23.8k), 13 new Alembic migrations, changes to
      `infrastructure/production/compose.yml` and the RUNBOOK, and 20 files shared with our
      local commits.
    - `bdcbiz/RAG-SYSTEM-MVP-UNI#119`: mobile image retries, into #118's branch.
  - **GitHub Actions does not run:** the account's payments failed or its spending limit is
    reached. Every run since 2026-11-16 failed before starting, including the scheduled secret
    scan on `main`. A red check there says nothing about the code.
  - Read-only copies were fetched as `refs/review/*`; no local branch changed.
- **GitHub state (2026-11-09, later, owner asked):** `dev` = `f534298` (bdcbiz), a fast-forward from
  `fc271d2` with no force: the capacity-300 phases, the 3500-burst fixes and the Raven thread feature
  (off). `main` is still `92ee633`; the personal mirror `uni` was not pushed.
- **GitHub state (2026-11-09, owner asked):** `dev` = `fc271d2` (bdcbiz), a fast-forward
  with no force. It is the local `mvp-0.0.2` (up to `42a9bfd`, release `987be01`) plus
  one merge of `92ee633` that changes no file. `main` is still `92ee633`, and remote
  `mvp-0.0.2` is still `5220d43`. The personal mirror `uni` was not pushed.
- **GitHub state (2026-10-29).**
  - `main` = `dev` = `test` = `92ee633`. That is one revert merge whose tree is exactly
    `mvp-0.0.2` (`9120b96`).
  - Ibrahim's 31 branches were deleted.
  - A bundle of every ref from before that change is in
    `.cache/deleted-archive-20261005/github-cleanup-20261029/`.
  - There is no branch protection (private repo on the free plan).
- **Never run** `git clean`, `git checkout --`, `git restore` or `git stash`. Large
  parts of the tree are untracked and would be lost.
- **No commit, push or `git add`** unless the owner asks.

## 4. The bridge: deleted on 2026-10-29, a new one is being designed

These were removed at the owner's request; backups and a manifest are in
`.cache/deleted-archive-20261005/bridge-removal-20261029/`.

- **Bridge code:**
  - `bridge/` (124 files);
  - the `infrastructure/frappe_raven_chat_bridge` symlink;
  - the repo-root `raven_chat_bridge/` symlinks;
  - `BRIDGE_*.md/json` and `MANIFEST.in`;
  - the bridge distribution sections of `pyproject.toml`, which is now tool
    configuration only. Nothing installs the repo root as a package.
- **Raven source patches** (`infrastructure/raven_frontend/`, 8 patches) and the
  bench signing overlay `infrastructure/raven_isolated/auth.bench.activate.compose.yml`.
- **Tests that only checked the old bridge:**
  - `test/infrastructure/frappe_raven_chat_bridge/`;
  - the bridge parity, pin and pre-parser tests under `test/tools/production/`;
  - `test_raven_citation_wire_contract.py` and `test_patch_refresh.py`;
  - the bridge cases in `test_bootstrap.py`, `test_auth_activate_compose.py`,
    `test_admin_keyring_provisioning.py`, `test_bench_probe.py`,
    `test_validation.py`, `test_runbook_safety.py` and
    `test_dependency_security_floors.py`.
- **`docs/` and `vendor/`** (deleted by the owner). The two files the code reads
  moved:
  - the required-checks list: `.github/branch-protection.md`;
  - the acceptance manifest: `tools/run_rag_acceptance.manifest.json`.

  `docs/` is now ignored as a whole, and `test_tracked_inputs.py` was removed.

What still works:
- **The local Raven stack** (`infrastructure/raven_isolated/bootstrap.sh`) now
  brings up plain, **unpatched** Frappe + Raven with no bridge, no bench service
  auth and no `ai_chat` worker.
- **The backend now integrates with Raven directly by REST** (2026-10-29; WS1
  `95dea4f`, WS2 `0d47f8f`, WS4/WS5 `ea9d495`).
  - `RAVEN_INTEGRATION_MODE=rest` is the default. It uses
    `scr/integrations/frappe_rest/` and the `raven-inbox` poller
    (`python -m scr.raven_inbox`).
  - The legacy bridge routes (`/v1/raven/jobs*`, lms-sync notify, identity
    retirements) and the `/v1/raven/stream` WebSocket are kept but switched off
    by `LEGACY_BRIDGE_ROUTES_ENABLED=false` and `RAVEN_STREAM_ENABLED=false`.
  - Production compose is rest-only since 2026-11-03 (`91e3a0a`); k8s is untouched.
    A deploy without `FRAPPE_REST_*` refuses to start (fail-closed).
  - The mobile assistant API (`/v1/assistant/*`, eye_college contract) is in
    `3f8a9af`, and stays off until `ASSISTANT_MOBILE_API_ENABLED=true`.
  - The 47 MariaDB `api_flow`/`end_to_end` failures inherited from base
    `9120b96` were fixed in `b028bb4` (a stale bridge fake and old answer-format
    assertions).
    - Status on 2026-10-29: `api_flow`+`end_to_end` on MariaDB, 192 passed and
      0 failed.
    - Full suite: 8 known environment failures.
- **Review fix A (2026-11-01, not committed):**
  - LMS sync in `rest` mode reads through `FrappeRestLmsReader`
    (`scr/integrations/frappe_rest/lms_reader.py`, service account). The old
    `FrappeLmsReader` stays for `legacy_bridge`; the composition root picks one.
    `RAVEN_LMS_SYNC_PRINCIPAL` is required only in `legacy_bridge`.
  - The sync trigger in `rest` mode: the worker's periodic full sync, plus a
    `modified` change poller (`frappe_rest/lms_changes.py`, `RAVEN_LMS_CHANGE_POLL_*`)
    running as a thread of `python -m scr.integrations.lms_sync_app`. Its cursors
    reuse `rag_raven_inbox_cursors` (no migration). Deletes and reorders wait for
    the full sync.
  - Named ports: `StudentIdentityPort` (`library_access.py`), `DeliveryPort`
    (`raven_job_contract.py`), and `RavenNativeSourceResolver` (= `MessageSourcePort`).
  - `assistant_mobile/` is split: logic in `answering`, `auth.py` in `raven`, and
    wiring in `composition.py`/`channel.py`/`citations.py` (composition root).
  - `/v1/chats*` gets `CHAT_API_AUTH_MODE=frappe_bearer` (default
    `service_signature`, unchanged). Bearer mode needs `rest`. The old S2S signature
    only has a signer in `legacy_bridge`.
- **Local backend without Raven or Frappe (2026-11-01, `8841080`).**
  - `python tools/dev/local_backend.py init|up|migrate|seed|api|dispatcher|worker|token|down`.
    Infrastructure in Docker (`infrastructure/local_backend/compose.yml`, ports on
    127.0.0.1); the three processes on the host from `.venv`. Scalar:
    `http://127.0.0.1:18080/scalar`.
  - Auth: `RAVEN_SERVICE_AUTH_MODE=development` (bearer from `token` plus
    `X-Chat-Owner`). Identity: `LIBRARY_IDENTITY_SOURCE=dev_static` from
    `.cache/local-backend/dev-identities.json`; refused outside development.
  - Local-only limits fit the owner's test book (600 MB, 1500 pages, 4M chars,
    32 MiB manifest). Server defaults are unchanged (50 MiB, 500, 2M, 4 MiB).
  - OCR on the host needs `brew install poppler tesseract tesseract-lang`
    (installed 2026-11-01); run the worker with `/opt/homebrew/bin` on `PATH`.
  - Ask from Scalar (`16d52c1`): `POST /v1/assistant/ask` with
    `Bearer <token --user <email>>` (`DevStaticTokenIdentity`), then
    `GET /v1/assistant/turns/{request_id}`. Uploaded academic files stay `draft`
    until `PATCH .../publication`.
  - **Decision (2026-11-01, `8d1b701`):** an admin upload into an LMS course
    must name its lesson (`lesson_ref`, 400 without it, 409 for a lesson outside
    its chapter/course). Admin uploads keep `lms_source_key` NULL; the LMS sync
    never touches them. `bind-lesson` stays for files indexed before this.
  - Open: library errors all map to `library_conflict` (the admin cannot see
    why); a deleted LMS lesson hides its admin files (fail-closed) without
    withdrawing them.
- **The student simulation harness** (`tools/student_simulation`) targets the old
  bridge's flow. It will not run end to end until the new bridge exists.

## 5. Servers (SSH allowed, inside the college's scope only)

| server | role |
|---|---|
| `72.60.95.72` | apps + Press. Frappe benches in Docker. Production site `motc.albasarcamp.org` on `bench-0004-000059-erp`; staging on `bench-staging-000003-erp` |
| `72.60.94.29` | data server. Host MariaDB 10.11 with the site databases |

- **Change nothing that is not ours.** The same servers run other production
  projects, including the **hospital project**. One mistake can take them down.
- Not ours, never touch:
  - `motc_portal` and `eye_college` (the LMS↔mobile bridge);
  - `motc_web_chat`;
  - albasar, maidan, kano and `ec*`;
  - Press and its registry;
  - `/backup` and `/srv/backups/erp-registry`.
- **Host MariaDB: never touch it.** Site map (by `db_name`):

  | database | site |
  |---|---|
  | `_c75747c0f23728b4` | motc (production) |
  | `_aeed91e3a10b2be4` | motc-staging |
  | `_2cb9b64b9c9330fb` | cloud |
  | `_c2061a522a9e51ff` | camps |
  | `_1dc4ee18c00acaf1` | erptest |
  | `_4ee907d8f8c427ae` | 2 GB, LMS + Healthcare tables, no current site, owner unknown |

- **State (2026-11-30, latest).** Release `27d9a1c` is live on the server and on Modal (`prepare2 --profile burst-3500`
  from a clean worktree). A backup came before each deploy, no migration ran, observability is PASS, and the e2e is in the
  report. `dev` = `27d9a1c`; `main` NOT pushed: the cold 3500 target is unmet. Remind the owner of PR #118 before any
  `main` action. Report: `design/review/load/SERVER-LOAD-REPORT-20261129.ar.md`.
  - **Real load test** (3 courses, every question distinct across all runs, synthetic students, window closed after,
    auto-stop guard at host load 14 or any real student):
    - 100, 300, 800 and a final cold 1000 on `27d9a1c`: 100% within 8 min, 0 uncertain.
    - 3500 warm: 75%.
    - 3500 cold with 6 dispatchers: 39% (cold start 292 s, host load 23.7). Reverted to `RAG_DISPATCHER_REPLICAS=3`.
  - **Bottleneck:** each dispatcher process sits at 1.0 core (GIL), ~0.5-0.6 core-s per answer, ~5.5 answers/s for 3.
    The GPU, gateway and MariaDB had headroom. An A/B shows the OTel export (`RAG_OTEL_SAMPLE_RATIO=1.0`) costs ~15%
    (0.578 -> 0.493 core-s). Next: sampling, Part 3 switches, D1, GPU snapshot, or a separate CPU host (owner's cost call).
  - **Fixed tonight (each root-caused from Loki/Modal logs):**
    - Three keep-alive races, client windows now below the servers':
      - `RAVEN_CHAT_KEEPALIVE_EXPIRY_SECONDS=2`;
      - `RAVEN_LIBRARY_QDRANT_KEEPALIVE_EXPIRY_SECONDS=2`;
      - gateway `--timeout-keep-alive ${RAG_GATEWAY_KEEP_ALIVE_SECONDS:-20}`;
      - `RAG_QUERY_SGLANG_CLIENT_KEEPALIVE_SECONDS=2`.
    - The transient rule follows `ResponseHandlingException.source`.
    - `RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS=30`: no generation starts inside 30 s of the 600 s deadline.
    - Retrieval failures past the deadline are labelled `native_library_e2e_deadline_exceeded`.
    - A GPU `admission_full` or `sglang_not_reached` 503 is relayed as `not-dispatched` (requeued).
    - The load tools: the hashed course refs map back, and burst request ids derive from the run label.
  - **Synthetic rows deleted after backups:** `backups/rows-loadtest-20261129T212408Z`, `T222603Z` and `T235844Z`
    (`.jsonl.gz`). Modal ~2-2.5 GPU-hours (estimate).
- **State (2026-11-29, earlier).** Release `e2c27d9` is live.
  - **Build:** built on the server from a git bundle with `RAG_BUILD_NETWORK=host`, because the Mac uploads at about 25 KB/s.
  - **Deploy:** activated 17:37 UTC.
    - **Backup:** `backups/20261129T173150Z`.
    - **Migrations:** 4 ran, `20261109_owner_epoch` → `20261125_int_delivery_cursor`.
    - **Start order:** dispatcher last and alone.
    - **Health:** all services healthy; live/ready 200.
  - **Contents:** the 11-25 hardening, observability code (off by default), the k6 suite, and the multiprocess metrics.
  - The release bundle now ships `infrastructure/production/observability` and `tools/production/observability_*`.
  - Server deploy script: `/opt/rag-assistant/incoming/deploy-e2c27d9.sh` (log beside it).
  - **e2e:** 39/39 on `e2c27d9`.
  - **Release `3af24b8` (18:00 UTC):** the same images plus the observability files in the bundle. `build_release.sh` now
    refuses to run unless it is the commit's own copy.
  - **Observability on (18:18 UTC):**
    - The 15-component check PASS.
    - Grafana is tailnet-only at https://db-server.taile7a930.ts.net:3000 (`tailscale serve`, off with
      `tailscale serve --https=3000 off`).
    - The admin password lives only in `/opt/rag-assistant/observability/secrets/grafana.password` (0600).
    - Three bugs found on the server were fixed on `dev` (`4916ff0`): the internal CA path, Alloy reading logs as UID 0
      with every capability dropped (no ACL tool), and Tempo data at `/var/tempo`.
    - The fixed tools run from `/opt/rag-assistant/incoming/obs-tools`, an exact `git archive` of `4916ff0`, until the
      next release ships them.
- **State (2026-11-24).** Release `40e4d37` is live (owner: "خلص و جهز كل حاجه و ارفع الريليز"): Part 4
  (auth-replay 5 s x 3 tries, `everysec`), Part 3 (all five switches off), the 11-19 answer-quality changes and the
  Part 6 measurement hooks. Backup `backups/20261124T184033Z`; no migration (head `20261109_owner_epoch`);
  `auth-replay` recreated with `appendfsync everysec`; dispatcher started alone. No Modal redeploy (the GPU code
  change is telemetry only). Suite 9561 passed, 0 failed. `dev` = `40e4d37` (pushed, fast-forward); `main` not
  touched. **e2e 38/39:** the four-image ask ran to the 8000-token ceiling (`finish_reason=length`,
  `ModelOutputIncompleteError` -> `provider_invalid`), the known MedMO-8B-Next image limitation (11-16), not this
  release. The 11-19 chunker change needs `python -m tools.lms_content restage` (GPU) to take effect.
  - **Scheduled (owner, 2026-11-24):** a one-time task `handover-20261201` (Dec 1, 09:00 Cairo) moves Modal to a
    company account and walks the owner through signing out of his personal accounts, each step confirmed.
- **State (2026-11-17, latest).** Release `d4b713f` is live (nx-d, PNG/JPEG-only question images,
  8000-token answers, `.ppt` and slide OCR); backup `backups/20261117T131524Z`; no migration (head
  `20261109_owner_epoch`). Modal `burst-3500` redeployed from `d4b713f` (same app and URLs). e2e 39/39
  (the DICOM check now expects 417). `dev` = `main` = `d4b713f` (main fast-forwarded by the owner's
  instruction, 2026-11-17); the running release equals `main`. Activation needs
  `--semantic-tokenizer /opt/rag-assistant/public/bge-m3-tokenizer-5617a9f6.json`.
  - **The owner's 3 courses are in our library** (`content-import`, manifest
    `.cache/lms-content-20261116/UPLOAD-MANIFEST-3-COURSES.result.json`): Geometrical Optics 9,
    Human Anatomy and Physiology 11, Microbiology 14, plus 1 canary; all active, index verified,
    Qdrant points match. The 12 Wikipedia articles of Geometrical Optics were removed (0 points left).
    LMS lesson notes stay (the daily sync owns them).
  - **Validated on production** (`design/review/lms-content/THREE-COURSES-VALIDATION-20261117.ar.md`):
    15 course-scoped questions, the gold excerpt reached the model in 14; all 49 kept excerpts came
    from the chosen course only. The course code (e.g. OPTO1101) is not an LMS field; it lives only in
    the «Course Overview» lesson text, so it is searchable but not course metadata.
- **State (2026-11-11, evening, latest).** Release `f02f2af` is live (backups `20261111T161707Z`,
  `20261111T171252Z`, `20261111T173620Z`); Modal `burst-3500` redeployed from it. Plan: top section
  "خطة الكفاءة الكاملة" of the plan file. Every new behaviour is a setting; what is on is measured:
  - **On (measured):** direct one-pass reranker and models loaded in RAM beside SGLang (profile);
    11 CUDA graphs; `target_inputs` 86 (0.9 x knee); `RAG_GPU_SCALE_QUESTIONS_PER_CONTAINER_PER_SECOND`
    10; one-read neighbours; cold-start claim pause 30 s; ready cache 5 s; shared replay Redis; scale
    leader lease 30 s; trace export no-retry/4 at once; `RAG_CPU_SHARES=512`;
    `RAG_MARIADB_MAX_CONNECTIONS=300` (the pools' worst case was 196 of 200).
  - **Measured on one L40S:** 12.35 questions/s at 96 at once (was 7.5; 6.8/10.3/11.8 at 24/48/72),
    rerank lane 34-60% busy (was 75-81%), KV <= 12%, no SGLang queue; in-container start ~98 s (was
    ~170 s), models ready 1.3 s after SGLang (was 25 s). The single test client was itself capped at
    ~7.5/s (GIL): measure with three processes (`dc exec --index N`).
  - **Fixed:** lease acquisition no longer range-deletes expired leases unless one exists (InnoDB
    deadlocks failed 1-1.4% of retrievals at 24-80 users on one course); an image sent with no text no
    longer carries "(No image was sent ...)".
  - **Off by measurement:** batched embedding/Qdrant/grouped rerank (99.7% identical but fp16 noise
    changed 1 top-3 of ~330; natural noise 0) -- owner's call; image language line (language 0 -> 32/76
    but diagnosis terms 17 -> 1/76 and loops); echo trim / citation-run merge (no effect on 201 answers).
  - **Not built, with evidence:** summary deferral (4 of 3511 summaries reached the model in cold run 3,
    all after the drain); parallel attachment question (two model slots per question).
  - **Deferred:** D1 unit of work, Qdrant experiments, `mysqlclient`, prompt-wording items of wave 4.
  - e2e 39/39 on `8f52e63` (one rerun after a 4-minute 503 of the university site, 16:27-16:31 UTC).
  - **Open:** three load processes reached 16.3 questions/s at 192 at once on ONE container (Modal did
    not add a second though target 86 / max 4 / scaleup 1 s are live; L40S scheduling waits were seen
    the same evening) -- re-measure the 1B packing gate; container CPU p99 2.95 cores with GPU p90
    100% -- an explicit CPU reservation is the next measured step; Modal took 14 min to grant an L40S
    at 18:00 UTC (questions in that window fail at 8 min; a GPU fallback list is the owner's cost call).
    Report: `design/review/load/EFFICIENCY-REPORT-20261111.ar.md`.
- **State (2026-11-11, ~01:00 Cairo, latest).** Release `9511831` is live (backup `20261110T222350Z`):
  the log fix (`log_metric` no longer sweeps every logger cache per line) plus `RAG_API_WORKERS=4`
  (`RAG_API_DB_POOL_SIZE=5`/`_MAX_OVERFLOW=10`, `RAG_API_CPUS=3`) and `RAG_GATEWAY_WORKERS=3` in
  `.env.production`; e2e 39/39. Cold run 3: acceptance 88 s, drain ~10 answers/s, but the GPU cold
  start took ~5.5 min (Modal), so 1893/3500 within 480 s of acceptance; from the tap the last answer
  came at ~664 s (run 2 ~740 s). Host load 22 on 8 cores during acceptance. Remaining gap (report 2):
  cut the cold start (GPU memory snapshot), raise the drain (D1 round trips: ~75 rollbacks + 44 pings
  per question), one cold-start wait for the claim loop instead of per-job requeues, and a separate
  CPU app host (owner's cost decision). Rows of run 3 deleted after backup
  `rows-loadtest-20261110T225706Z.jsonl.gz`. `dev` = `e1753e3`; `main` still held.
- **State (2026-11-10 night).** Release `1b7d505` is live (activated 21:32 UTC; backups
  `backups/20261110T202428Z` before `378a193`, `20261110T213128Z` before `1b7d505`; no migration).
  Report: `design/review/load/SERVER-LOAD-REPORT-20261110.ar.md`.
  - **e2e 39/39** on both releases. **The per-student limit is back** (the `1000` line removed):
    measured on production, 10 accepted, the 11th 429, another student at the same moment 200.
  - **`.env.production` now:** `RAG_DISPATCHER_REPLICAS=3`, `RAG_JOB_DISPATCH_CONCURRENCY=32` and
    `RAG_CHAT_MAX_INFLIGHT=32` (per process), `RAG_DISPATCHER_DB_POOL_SIZE=10`/`_MAX_OVERFLOW=10`,
    `RAG_DISPATCHER_CPUS=1.5`. The load-test window lines are removed (all 3 processes report `false`).
  - **Cold 3500 bursts on production:** run 1 (`378a193`, one dispatcher) 1544/3500 within 480 s;
    run 2 (`1b7d505`, 3 dispatchers) 3492 answered, **3187 (91%) within 480 s of acceptance**, p95 521 s.
    Backlog scale-out worked end to end (floor 3, back to 0 by itself). **Target not met yet.**
  - **Measured limits:** every Python process runs at about one core (GIL): API acceptance ~13/s
    (3500 in ~270 s), 3 dispatchers ~9.2 answers/s, the gateway at 80-100% of a core, host load 11 on
    8 cores at the peak (the university MariaDB shares the host). **Next:** CPU per question
    (profile), uvicorn workers for the API and the gateway (measured with a multi-process sender),
    then cold run 3; a separate CPU app host is the owner's cost decision if the shared host is short.
  - **Fixed tonight:** the answer's first deadline checkpoint outside its `try` crashed the dispatcher;
    acceptance takes only the student's lock (global limit unlocked) and retries InnoDB deadlocks
    (`scr/DB/transient_errors.py`); dispatcher replicas (`scale`); SIGTERM stops the dispatcher (restart
    3 s, was 11 min); `tools/ops`/`tools/load` ship in the image; hourly log archive
    (`rag-log-archive.timer`, installed from `/opt/rag-assistant/ops/log-archive/` until a release
    carries `archive_logs.sh`; then point the unit at `current/`).
  - **Synthetic rows** (30,690 in 4 tables) deleted after a row backup
    `backups/rows-loadtest-20261110T220445Z.jsonl.gz` (sha256 `0b67f1b9…`).
  - **GitHub:** `dev` = `54782cd` (fast-forward from `f534298`). `main` is held at `92ee633` until the
    3500 target is met (owner: push main "when everything is fine").
- **State (2026-11-10, later, latest).** Release `cdbecf5` is live.
  - **Deploy:** activated ~15:00 UTC. Backup `backups/20261110T145343Z`. No migration, no Modal change.
  - **Contents:**
    - `7c2923f`, wave 3 batch 1: L9 near-duplicate excerpts, L10 third-script regeneration, the
      last answer kept to 300 words, the `/مساعدة · /help` index, and a repeated `/امسح` that
      succeeds.
    - `cdbecf5`, the fix for an image-only Raven question.
  - **The B1 bug, found by the job-done session's api_flow run:** on `c78b641` an image with no
    text failed its answer job ("invalid native answer job"), which can stop the answer worker. Its
    delivery receipt also queued a summary that refuses "". No such job reached production (0 rows),
    and the owner chose to wait for the fixed release rather than switch the flag off.
  - **e2e:** 38/39. The one failure is the same canary code copied inexactly (model quality,
    wave 5). The unsent-image question is answered "the image did not arrive", with no diagnosis.
  - **Harness `n0` on `cdbecf5`, 201 cases** (`design/review/harness/runs/n0-cdbecf5.jsonl`):
    - Recall 94.0%, against 92.6% (n0) and 92.5% (on `1526a46`). The gain is from L9: MSA 92.9 → 95.2,
      Sudanese 90.9 → 92.7.
    - Unchanged: fixed "not found" 0%, sourced answers 100% cite.
    - p50 latency 3.3 s, against 2.8 s.
    - The Harness runner calls the model directly, not through the dispatcher's regeneration, so it
      does not measure L10 (foreign script 1.5%) or the answer regeneration.
  - **Not merged:** the job-done branch `refs/heads/claude/elastic-roentgen-770505` (`420e5ce`)
    holds the job-done notification, mobile `course` optional and the mobile image ask with no text.
    These are contract changes, and the branch waits for the owner.
- **State (2026-11-10).** Release `c78b641` is live, wave 1 of the plan's top section.
  - **Deploy:** activated ~13:35 UTC. Backup `backups/20261110T132626Z`. No migration, no Modal change.
    Modal account `bdccoworking`.
  - **Contents:**
    - `c549492`: the yes/no attachment question by logprobs.
    - `61237af`: `uncertain` jobs hold no queue slot.
    - `3eaee36`: `/عام`, the real file count, and the limit settings in compose.
    - `68845f2`: B1, an image sent with no text is a question.
    - `06ea888`: safe repeated DELETE, all-or-nothing upload, a clear `request_id` reuse message.
    - `c78b641`: the e2e pacer.
  - **The per-student limit is lifted for testing (owner, 2026-11-10).** `.env.production` has
    `RAG_STUDENT_RATE_LIMIT_PER_WINDOW=1000` (backup `.env.production.bak-20261110-pre-limit-1000`).
    Remove that line to restore 10 per student per 5 min (wave 6 of the plan). Real students have no
    limit until then.
  - **e2e:** 38/39.
    - The unsent-image question was answered "the image did not arrive", with no diagnosis and no echo.
    - Attachment scores: references 0.867/0.932, ordinary questions 0.245–0.406.
    - The one failure: the Raven canary answer copied the code inexactly ("Assistant Canary ed49…"
      for `ASSISTANT-CANARY-ed49…`), so the literal guard removed its citation. That is model quality
      (exact copying), not a defect; it belongs to wave 5.
  - **B1 live** needs the owner to send an image with no text in the bot's DM (no tool uploads a
    Raven image, and there is no browser control).
  - **Not pushed:** `dev` is still `f534298`.

- **State (2026-11-08).** Release `987be01` is live (activated ~19:00 UTC; backup
  `backups/20261108T185710Z`, copy in `.cache/prod-backups/`; head `20261109_owner_epoch`).
  - Qdrant was wiped and rebuilt (`qdrant_rebuild.sh`):
    - `university_materials_hybrid_v1` 26,617 points;
    - `student_materials_hybrid_v1` 444 points;
    - both exactly equal the active chunks;
    - the dense collections are gone.
  - Our content is in the library as `content-import`:
    - 406/416 files published plus the canary;
    - the manifest with results is `.cache/lms-content-20261108/UPLOAD-MANIFEST-20261108.result.json`;
    - 10 files were refused (an OCR-empty page, or `semantic unit budget exceeded`).
  - **`RAG_LIBRARY_SEARCH_QUERY_SOURCE=both` is on (D1).** Measured on the Sudan eval: gold in the
    kept 5 went from 0.791 to 0.884 (n=86).
  - Results:
    - e2e 39/39;
    - Sudan eval of 150 questions: Recall@5 0.80, citations 99%;
    - load test: one L40S container handles **24 concurrent questions at 5 q/s, p95 8 s**. Beyond
      that the BGE embedding/reranker 503s with a hidden `RuntimeError` (suspected tokenizer
      "Already borrowed").
  - **Found:** production answers only 2 questions at once (`RAVEN_JOB_DISPATCH_CONCURRENCY=2`,
    `RAVEN_CHAT_MAX_INFLIGHT=2`). The gateway allows 8 in flight (6 chat) and 120 req/min. The
    recommendation (16/16, gateway 32/16, 600/min) waits for the owner.
  - Report: `design/review/RELEASE-FINAL-REPORT-20261108.ar.md`. Not pushed. Local commits:
    - `a34decc`
    - `235332e`
    - `598d849`
    - `987be01`
    - `42a9bfd`, which ships `qdrant_rebuild.sh` and the content/re-stage tools in the image.
  - **Operations lesson:** never `dc up` several services at once with the dispatcher. Compose
    waits for its 660 s grace, and the api stays down (9 min on 2026-11-08). Recreate the
    dispatcher alone.
  - `check_modal_runtime_cost.py` needs `MODAL_PROFILE=bdcenter-ai`.
- **State (2026-11-05).** Release `45c297b` is live (activated 18:04 UTC; backups
  `backups/20261105T164716Z` before `e065f14`, `20261105T175228Z` before `45c297b`; migration
  `20261024_mobile_conversations` applied). Modal redeployed the same day (allows
  `raven_turn_analysis_v1`). `tools/dev/assistant_e2e.py --images --raven`: **39/39** on production
  (mobile + images + Raven + threads + the new commands + the turn-analysis routes). Local commits
  `b24d376`, `e065f14`, `45c297b` on `mvp-0.0.2`, not pushed. Measurements and the prompt loop:
  `design/review/PROMPT-AND-EMBEDDING-LOOP-20261105.ar.md`. Open: the notes re-chunk needs a full LMS
  sync (GPU); the answer prompt loop is unfinished (no answer prompt adopted); Arabic-only queries on
  English notes still fall under the rerank floor.
- **State (2026-11-04, earlier).** Release `1cb0262` is live (activated 21:06 UTC; backups
  `backups/20261104T191800Z`, `20261104T205454Z`). The university delivered the real keys, the
  proxy (`/assistant-api/v1/assistant/` on the bench nginx), the bot `assistant-bot@motc.albasarcamp.org`
  (Raven User only; `RAG_FRAPPE_ASSISTANT_USER`), the test student `student-a@test.albasarcamp.org`
  in `assistant-canary` (password in `secrets/files/test-student.credentials`, never printed), and
  the first LMS sync (1188 published resources). `.env`: `RAG_LMS_SYNC_ENABLED=true`, interval
  86400, `RAG_LMS_CHANGE_POLL_ENABLED=false`. **A changed Frappe key reaches the services only after
  `dc --profile init run --rm keys-init` and a restart.** Full check: `tools/dev/assistant_e2e.py`
  (32/32 on production, mobile + images + Raven); results in
  `design/review/PRODUCTION-TEST-RESULTS-20261104.ar.md`. Not yet pushed to GitHub.
- **Earlier state (2026-11-03).** Our rest-only stack runs on the data server (`db-server`)
  in Docker, project `rag-assistant`, user `ragsvc`, `/opt/rag-assistant` (release,
  `current`, `config/.env.production`, `secrets/`), our own `mariadb-rag` container
  (never the host MariaDB). API on `100.84.70.7:8443` (TLS, internal CA), reachable
  only from the apps server (`DOCKER-USER` rule, persisted by `rag-firewall.service`;
  our containers may open HTTPS to `100.114.37.110:443` only, rule
  `rag-frappe-rest-20261103`). Helpers: `source /opt/rag-assistant/ops/dc.sh; dc ps`.
  Waiting on the university: the bot's and the service user's API keys
  (`secrets/files/frappe-*.key` are placeholders, so Raven, enrolment checks and the
  LMS sync do not work yet; `RAG_LMS_SYNC_ENABLED=false` until then), the site time
  zone (`Africa/Khartoum` assumed), the bot's user email (placeholder
  `rag-assistant@motc.albasarcamp.org`) and the `/assistant-api/` proxy. Nothing of
  ours runs on the apps server. A production backup from before the 2026-10-28
  uninstall is pinned at `/root/motc-before-bridge-uninstall-20261028/` there.
- **Before any production write:** ask the owner and take a backup first.
- **Press APIs:**
  - Never call `press.api.site.update_config`. It replaces the whole config.
  - To change one key, use `Site.update_config` through
    `press.api.client.run_doc_method`, which merges.

## 6. Modal, GPU and cost

- **Account (2026-11-19, owner): `ali-abdelhamid-ali`** ("حول حساب مودال لحساب ali-abdelhamid-ali", with
  the same settings as `bdccoworking`). This replaces the 2026-11-10 choice below.
  - `prepare2 run --yes --profile burst-3500` from a clean worktree of `d4b713f` (the production release, the
    same profile as `bdccoworking`); it quantized `MedMO-8B-Next-FP8` on that account (the old
    `MedMO-8B-FP8` folder from 10-11 is still on its volume, unused). App `rag-query-path-inference`,
    `min_containers=0`.
  - Server: secrets backup `/opt/rag-assistant/secrets-backup-20261119T151924Z`; `prepare_secrets.py
    --import-env … --rotate modal` (run from a `ragsvc`-readable copy with the same folder layout:
    from stdin it fails on `parents[2]`) rotated exactly `MODAL_PROXY_TOKEN`, the four server URLs and
    `GPU_SCALE_URL`; inputs shredded; `dc up -d --no-deps --force-recreate gateway`.
  - `bdccoworking` still has its app deployed at 0 containers; its only secret (`university-genera…`,
    last used 10-21) is not used by the app and was not copied.
  - `check_modal_runtime_cost.py` needs `MODAL_PROFILE=ali-abdelhamid-ali`.
- **Account (2026-11-10, owner, replaced 2026-11-19): `bdccoworking`** (Starter plan; work on it, not on
  `ali-abdelhamid-ali`).
  - **Deploy:** `MODAL_PROFILE=bdccoworking python -m scr.gpu_modal.prepare2 run --yes
    --profile production`, from tree `c549492` (no GPU change since `843f604`).
    - App `ap-LlOyDCYaTELwIIgynuZt08`, `min_containers=0`, deployed in 414 s.
    - prepare2 filled the `rag-models` volume and checked `medmo-model` (it was there since
      2026-10-21).
  - **Server:** the URLs and proxy token were imported by
    `prepare_secrets.py --import-env … --rotate modal`; only those 5 keys changed (backup
    `/opt/rag-assistant/secrets-backup-20261110T115650Z`). Then
    `dc up -d --no-deps --force-recreate gateway`; the first cold start reached a verified
    `ready` in 175 s.
  - **The same day, earlier:** `bdcenter-ai` ran out of money, and production ran on
    `ali-abdelhamid-ali` for about an hour (app `ap-JFUsp518pkp91tsxWg80dT`, backup
    `secrets-backup-20261110T104444Z`).
    - Both old apps are still deployed at 0 containers.
    - `bdcenter-ai` and `ali-abdelhamid-ali` are not used.
  - **Logins:** the local login is `modal token new --profile bdccoworking`, which is now the
    active profile. `check_modal_runtime_cost.py` needs `MODAL_PROFILE=bdccoworking`.
  - **Running prepare_secrets:** the release folder is root-only, so the tool runs as `ragsvc`
    from stdin (`cat … | sudo -u ragsvc python3 - …`).
- **Decision (2026-11-16, owner): the model is MedMO-8B-Next, quantized by us.**
  - `scr/gpu_modal/query_path_inference/medmo_model.json` is the single source: serving
    folder `MedMO-8B-Next-FP8`, base `MBZUAI/MedMO-8B-Next@44f78725…`, source `requantize`
    (the same text-only FP8_DYNAMIC recipe; vision and `lm_head` stay BF16). prepare2 reads
    it, so `prepare2 run` on any account downloads the base and quantizes it on one L40S
    (`QUANTIZE_GPU`) with no manual step. The BF16 base is downloaded to the quantizer's
    scratch disk only, never kept on a Volume.
  - **The old model is gone (owner, 2026-11-16):** the mirror path, `--medmo-source`,
    `medmo_content_manifest.json` and the `verify_medmo_content` setting were removed
    from the code, and `MedMO-8B-FP8` plus the BF16 base were deleted from the
    `medmo-model` Volume. The Volumes now hold only `MedMO-8B-Next-FP8`, `source/bge-m3`
    (hybrid embedding) and `source/bge-reranker-v2-m3`. There is no rollback folder.
  - The server refuses to start unless `<folder>.prepare2.json` names the contracted model
    (`medmo_model.prepared_model_problem`).
  - Deployed on `bdccoworking` (profile `burst-3500`, local tree on `f02f2af`, not
    committed). One weight file of 10.6 GB. One test question answered correctly
    (cold start 321 s, answer 1.1 s); the container was stopped right after.
  - Next is live for students but **not yet measured** (Harness², images, `answer_replay`).
  - **Decision (2026-11-17, owner): text answers use the measured Harness² `nx-d`, not the
    model card's sampling.** This replaces the text half of the 11-16 decision below; images
    keep the card's sampling. Local and not committed.
    - **Text answers:** greedy (`RAVEN_CHAT_ANSWER_TEMPERATURE=0`), repetition penalty 1.1,
      the 48-token study floor, and the retry's penalty 1.1 (`ANSWER_SAMPLING_DEFAULTS`,
      `ANSWER_MIN_TOKENS_DEFAULT`, `RETRY_SAMPLING_DEFAULTS`; compose passes the same values).
      On Next the card's 0.7/0.8/20 cited a source in 89.4% of sourced answers (99% greedy),
      echoed 5.9% and regenerated 16%.
    - **`RAVEN_ATTACHMENT_REFERENCE_THRESHOLD=0.5`** (was 0.75, calibrated on MedMO-8B; Next's
      P(yes) is lower). Invented images: 28% → 16% dev, 40% → 20% held-out.
    - **A firmer `LANGUAGE_RULE`:** "Reply only in {language}, whatever the topic, even when
      the message is off-topic, unclear or a greeting…". The right language rose from 94.7% to
      about 97% on 528 dev cases. The prompt versions are unchanged; the source contract digest
      changed (`3be1a61d…`).
    - **Rerank keep stays 8**, which has been the code default since 11-10 (Harness² k8). The
      report's "8 instead of 5" round measured nothing new; its gain was noise.
    - **Blind Claude judge, 200 cases:** `nx-d` 1.641 vs Next with the production settings
      1.631; 56 better, 56 worse, 88 tie; answers with an invented fact 13 vs 17. Medical
      correctness stays about 1.4/2: the ceiling is the model.
    - Report: `design/review/eval/HARNESS-NEXT-OPTIMIZATION-20261116.ar.md`.
  - **Decision (2026-11-16, owner): everything runs exactly as the model itself
    recommends: text and image, generation and preprocessing.** (Text sampling replaced on
    2026-11-17 by `nx-d`, above.) Local and not committed;
    it ships with the next release, and the GPU part needs a Modal deploy.
    - **Sampling for every answer, text or image:** the checkpoint's `generation_config.json`:
      temperature 0.7, top_p 0.8 and top_k 20.
      - **Nothing extra:** no repetition penalty, no decoding guard and no `min_tokens`
        floor. Compose now passes `RAVEN_CHAT_ANSWER_REPETITION_PENALTY` and
        `RAVEN_ANSWER_RETRY_REPETITION_PENALTY` empty and `RAVEN_CHAT_ANSWER_MIN_TOKENS=0`.
      - **Code:** `MODEL_SAMPLING_DEFAULTS` in `raven_chat_service.py`.
      - **Replaces:** greedy decoding, the 1.1 penalty and the 48-token floors, all of which
        were measured on the old MedMO-8B.
      - **Release check:** a `RAG_CHAT_ANSWER_*` line in `.env.production` would still
        override these defaults. Check before the release (names only).
    - **Stays deterministic:** the internal classifier calls (turn analysis, the question
      plan, and the yes/no attachment question by logprobs) use
      `RAVEN_CHAT_STRUCTURED_TEMPERATURE=0`. They are routing decisions, and the 0.75
      threshold was calibrated on greedy logprobs.
    - **The answer ceiling is 8000 tokens** for text and image. It is set in four places:
      - `MEDMO_DEFAULT_MAX_NEW_TOKENS`;
      - the GPU `max_new_tokens` (Modal deploy);
      - compose `RAVEN_CHAT_MAX_NEW_TOKENS`;
      - the image ceiling, which now equals the text one.
      - A prompt must now fit in 32768 − 8000 tokens.
    - **Images:**
      - **Formats:** PNG and JPEG only (`QUESTION_IMAGE_SOURCE_FORMATS`, default
        `png,jpeg`), the formats MedMO was trained and shown on. WebP, BMP, TIFF, GIF and
        DICOM are refused on both channels with a PNG-or-JPEG notice. Their decoders stay
        behind the setting.
      - **Always lossless:** `QUESTION_IMAGE_MAX_LOSSLESS_BYTES` defaults to 10 MiB, so no
        image is re-encoded to JPEG.
      - **Envelope:** the chat image envelope is 32 MiB (was 14) in three places: the app
        signer, the gateway and the GPU server.
    - **Verified locally** against the official processor (transformers 4.57.1, the
      checkpoint's files, our serving overlay), on 12 images:
      - the same image grid and token count every time;
      - pixel values within at most 2/255 (rounding: PIL vs torchvision bicubic);
      - the chat template renders our message exactly like the card's.
    - **Found:** the published `tokenizer_config.json` swaps `min_pixels`/`max_pixels`. With
      the files as published, transformers 4.57.1 shrinks every image to 32×32 (one token).
      `vision_contract.prepare_vision_overlay` fixes this for serving.
    - **A Raven image in a refused format is refused by name** (2026-11-16):
      `RavenNativeImageUnsupported` becomes 422 `native_image_unsupported`, and the student
      gets the `image_unreadable` PNG-or-JPEG notice. It used to be a silent 404.
    - **Local check (2026-11-16):**
      - the whole suite on MariaDB: **9439 passed, 0 failed**;
      - the 34 lecture files re-extracted identically to the verified output;
      - `test_model_native_image_path.py` sends four worst-case lossless images through the
        client, the gateway and the GPU route.
    - **Review:** `design/review/MEDMO-NEXT-IMAGE-REVIEW-20261116.ar.md`.
  - **Found (2026-11-16): the published MedMO-8B-Next cannot read images.**
    - **At the correct resolution,** BF16 with the card's own code returns empty, "assistant"
      or invented "Options:" answers. This held in every prompt format MedMO was trained on
      and at every size from 48 to 1728 image tokens.
    - **It only writes fluent text when the swapped `tokenizer_config` shrinks the image to one
      token.** That text is a guess: the diagnosis changes run to run.
    - **Control:** the same code and the owner's X-ray work with Qwen3-VL-8B-Instruct and the
      old MedMO-8B. So the fault is Next's published weights, not our quantization, SGLang or
      preprocessing.
    - **Decision (owner, 2026-11-16): images stay as they are for now (on Next) and are
      revisited later.** The candidates are Qwen3-VL-8B or MedMO-8B for images only.
    - **Evidence:** review §7–§11.
- **The "8 known failures" are gone (2026-11-16, owner).**
  - **Deleted:** seven tests of bridge-only tooling, backed up under
    `.cache/deleted-archive-20261005/bridge-tests-20261116/`:
    - the delivery callback in `fastapi_modal_validation` (4);
    - `press_rc2`, which released `raven_chat_bridge` (2);
    - the bench service-auth offline wheel (1).
  - **Fixed:** the semantic preflight test now skips without the pinned tokenizer, like its
    neighbours.
  - **The bar is 0 failed.**
- **Scale to zero all day.** A question waits in the queue during a cold start
  (~5 min). There are no service windows and no warm floor.
- **GPU sizing:**
  - development: **L40S** with `max_containers=1` (changed 2026-11-01 by the owner,
    when Modal ran out of L4 capacity and every question failed). The code
    default is still L4, so deploy with
    `RAG_QUERY_MODAL_GPU=L40S MODAL_PROFILE=bdcenter-ai python -m scr.gpu_modal.prepare2 run --yes`;
  - production: L40S with no fixed cap.
  - One container serves MedMo, BGE-M3 and the reranker together.
  - `rerank_max_length=8192` (owner, 2026-11-01; was 1024: a long chunk made the
    reranker refuse the whole call with 400). Embedding max length is 8192;
    `embedding_batch_size=32` (owner, 2026-11-01; was 8); `rerank_batch_size=32`
    (was 16). Batch sizes are ceilings within one request; requests from different
    students are not batched together (`microbatch_enabled=false`).
  - `gpu_semaphore=200`, `thread_pool_size=200` (owner, 2026-11-01, against the
    stated OOM risk: the embedding/rerank calls share the GPU with SGLang). The
    container still accepts at most `max_inputs=48` concurrent requests.
- **Rule (2026-11-01): a student's own private files are searched in a
  whole-course question** (mobile and Raven), and a course with only the
  student's own ready private file is selectable for that student only. Another
  user never sees it (selection, search, citations, traces). A PDF page that is
  only a full-page colour fill (any colour operator, no text/image/form) counts
  as decorative and no longer rejects the file.
- **Deferred by the owner (2026-11-01): retrieval quality.** Found in
  `design/review/SYSTEM-REVIEW-20261101.ar.md`, to do later, not now:
  - Arabic questions on English books: translate the query before search/rerank;
  - ~~a minimum reranker relevance~~ done 2026-11-03 (see the floor decision in §2);
  - clean the index of copyright/TOC/index/references pages and repeated
    publisher boilerplate; tag review (MCQ) pages;
  - the model sometimes omits [S1]: try the structured answer mode.
  - deferred again 2026-11-02 after the WHO test
    (`design/review/RETRIEVAL-TEST-20261102.ar.md`): split multi-part questions
    (one search+rerank per part, a setting that can be switched off); the
    reranker ranks the cover/title pages first when the question names the book;
    the model answers only the first part of a multi-part question even when the
    other parts' sources are in the prompt.
- **Decision (2026-11-01): the answer queue.** A question never fails because the
  GPU is asleep or busy: it waits in the dispatcher's durable queue (the job
  table, not HTTP connections) up to **8 minutes from acceptance**, then fails
  with the normal student message. The 300 s means only the container's idle
  scale-down (`scaledown_window`), never a retry budget.
  - Built 2026-11-01 (uncommitted at first): `scr/integrations/answer_queue_wait.py`;
    `RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS=480` (0..480), poll 5 s, max delay 30 s;
    waits on readiness `starting`, retrieval 502/503/504 (`model_cold_start`),
    429 not-dispatched (`model_capacity`), and a provably not-dispatched
    generation refusal. An undispatched-unknown generation failure is never
    retried. `failure_kind` for these two kinds survives a claim.
  - Gateway `GATEWAY_COLD_START_RETRY_BUDGET_SECONDS=20`, max attempts 8 (were
    300/24); set explicitly in both compose files. k8s still says 300 (untouched).
- **Decision (2026-11-02): no prompt budget.** The model window is 32768
  (`MEDMO_CONTEXT_LENGTH` / `sglang_context_length`, deployed on L40S) and the answer
  ceiling is 2048 (`MEDMO_DEFAULT_MAX_NEW_TOKENS`, one setting). Sources and history
  are never trimmed by tokens; history is bounded by message count (20). The only
  check left rejects a prompt that does not fit, and only with the exact MedMo
  tokenizer (the byte counter just logs). A model 4xx ends the job with
  `provider_request_rejected`, no retry. Sourced-answer prompt is v9 (answer every
  part in full detail); the no-source prompt stays brief.
  - Rerank keep is 5 (`RAVEN_LIBRARY_RERANK_KEEP`, code default only, not pinned in
    any compose file); `RAVEN_LIBRARY_NEIGHBOR_SEEDS` defaults to the resolved keep.
  - Measured 2026-11-02 (WHO file): no truncation (all `finish_reason=stop`, ≤422 of
    2048 tokens); MedMo 8B still answers multi-part questions briefly, and title/TOC
    pages take rerank slots. Question splitting is on hold until the owner decides.
- **Deploy only through** `python -m scr.gpu_modal.prepare2 run --yes`. A bare
  `modal deploy` of the code defaults deploys a warm L4 (`min_containers=1`).
- **Cost.**
  - No budget cap and no cost ledger anywhere.
  - The cost ledger (`scr/model_cost_ledger.py`, `paid_call_guard`,
    `evaluation_budget`, prepare2 cost bounds) was deleted on 2026-11-01
    (uncommitted at first; backups in `cost-removal-20261101/`). Never add cost caps
    back. The load-test USD cap was removed too (`0d66380`).
  - Modal bills seconds. Run `tools/check_modal_runtime_cost.py` after any Modal work.
    Exit code 2 means "could not check", not "all clear".
- **Make a paid model call only when the owner asks for it.**

## 7. Security

- Never read or print a secret: `.env*`, `*.runtime.env`, `site_config.json` values,
  `infrastructure/raven_isolated/.service-auth/*`, `.modal-*.runtime.env`.
- No SQL writes on any university database.
- Our schema is a separate database with zero foreign keys into the ERP `tab*`
  tables. Identity is resolved through our API (`scr/integrations/`).

## 8. Agents and tools (BDC policy, `~/.claude/AGENT-LAUNCH-GUIDE.md`)

- Default is one agent; at most 4–5 at once. Terra is the default model, Sol only
  for complex work. Never use `gpt-6-astra`.
- **No browser or computer control** by agents or by the coordinator, even if the
  owner asks. Write a handoff file with steps for the owner instead.

## 9. Backups before deleting or editing

- Copy the file to
  `.cache/deleted-archive-20261005/<pass>-<date>/pre-change/<original path>`.
- Add a row to that pass's `MANIFEST.tsv` (kind, tracked, path, note).
- Append its hash to `.cache/deleted-archive-20261005/SHA256SUMS` and verify the new
  lines with `shasum -c`.
- The scratchpad is not durable; use it for throwaway output only.
- Verify a restore by content, not by size.

## 10. Architecture rules that the checks enforce (on `mvp-0.0.2`)

- **Modular monolith** with six business slices: `library`, `retrieval`,
  `conversation`, `answering`, `analytics` and `raven`.
  - Siblings do not import each other.
  - `platform` is shared and imports nothing.
  - The composition root (`scr/main.py` and the entry points) sees everything.
  - Slice cycles are 0.
- **`make lint-ratchet`** is the gate: a boundary-violation count may never rise
  (enforced per rule and module pair). Regenerate the baseline only after a reviewed
  change.
- **The application image is CPU-only.**
  - It may not import torch, vllm, sentence_transformers, modal and similar
    (`test/boundaries/test_no_ml_runtime_in_application.py`).
  - Models are reached only through `MODEL_GATEWAY_URL`.
- **Tests: the bar is 0 failed.**
  - MariaDB is the real target; SQLite hides foreign-key, trigger and length defects.
  - To run the MariaDB set, use `python tools/dev/provision_non_rag_mariadb.py up`
    and `eval "$(python tools/dev/provision_non_rag_mariadb.py env)"`, plus
    `NON_RAG_MARIADB_CONFIRM=synthetic-only`.
  - Assert route presence against `app.openapi()`, never a shallow `app.routes`
    walk (FastAPI defers `include_router`).
  - Never add a global autouse ledger fixture to `test/conftest.py`.

## 11. How every change is written (the owner's standing rule, 2026-10-29)

Apply these to every new or edited piece of code, not only to big features. When
existing code you touch breaks one of them, improve it within the scope of the
change and say what you improved.

1. **Modular monolith.** Each feature lives in its own module inside its slice
   (§10).
   - A module exposes a small public API (its package root or an explicit
     `__all__`), and everything else stays private.
   - A slice never reaches into another slice's internals; it goes through the
     other slice's public API or a port.
2. **Interfaces before implementations.** Any external dependency goes behind a
   `Protocol` (or an abstract base) that the consumer owns, with the concrete
   adapter wired only in the composition root (`scr/main.py` and the entry points).
   - External dependencies include model providers, embedding, rerank, vector
     store, storage, LMS/Raven, tracing and queues.
3. **Swappable providers.** Changing a provider (for example one model or embedding
   vendor for another) must mean adding one adapter and changing configuration.
   - It never means editing callers.
   - No provider name, URL or model id is hard-coded in business code.
4. **Settings, not literals.** Any value that may change, or that appears in more
   than one place, is a named setting and never a literal scattered through the
   code.
   - Examples: limits, timeouts, top-k, token budgets, model ids, URLs, feature
     flags and thresholds.
   - Each module owns one typed settings schema (pydantic or a frozen dataclass)
     with a default, validation (range or allowed values) and one env variable
     name.
   - Settings are read once at the edge and passed in, never read with
     `os.environ` deep inside logic.
   - Shared vocabularies are declared once (`Literal`/`Enum`) and imported, never
     retyped.
5. **Schemas at every boundary.** Every HTTP body, queue message, stored JSON and
   cross-slice DTO has an explicit schema (pydantic/dataclass) that validates on
   the way in.
6. **Scalable by default.**
   - Keep request paths stateless; state lives in the database, Redis or the
     queue.
   - Make work idempotent and bounded (timeouts, batch sizes, retries as
     settings).
   - Never assume a single process or a single container.
7. **Easy to change later.**
   - One responsibility per module.
   - Small functions with names that say what they do.
   - No copy-pasted logic: extract it once and reuse it.
   - Tests sit next to the behaviour (mirror path under `test/`), so a feature can
     be changed with confidence.
8. **Checks still apply.** `make lint-ratchet` must not rise, slice cycles stay 0,
   and new files are mapped in `test/inventory/non_rag_inventory.py`.

## 12. Commands

```bash
make lint-ratchet   # the gate
make test           # whole suite; MariaDB tests skip without the config
make test-mariadb   # whole suite on the disposable MariaDB
make ci             # lint + check-workflows + test, before asking for review
.venv/bin/python tools/check_modal_runtime_cost.py   # after any Modal work
```
