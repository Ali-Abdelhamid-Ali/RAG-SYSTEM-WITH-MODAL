"""Harness² runner v2: the production answer path over the corpus v2 (plan 2.3, H1/H5/H6).

``run.py`` prepends ``BUNDLE = {...}`` and pipes this file to ``python -`` in the dispatcher
container.  Imported without ``BUNDLE`` (the unit tests) it runs nothing.

H1 -- the production path, not a rebuild of it.  Each case becomes an in-memory synthetic job
handed to ``NativeRavenJobGenerationHandler._generate_answer`` (``scr/integrations/
raven_job_service.py``), composed like ``run_native_dispatcher_from_environment`` composes it:
the same settings objects (``RavenJobRuntimeSettings.from_environment()``), the same library
assembler (``compose_native_library_context``) and the same model client
(``_worker_model_client``).  So the turn analysis, the attachment yes/no question
(``_attachment_referenced``), the routes, ``COURSE_OUTLINE``/``include_page_kinds``, history,
summary, ``files_attached``, retrieval, the answer prompt, ``truncate_loop``, the degenerate
and third-script regeneration and the literal guard all run exactly as deployed.

Only the edges are replaced, all in memory:

* the Raven history: the case's ``history`` + ``question`` as verified sources;
* the job store: nothing is read or written (``_NoDatabase`` refuses any use; every
  transition and the persisted answer are recorded instead);
* the channel lease, the image reader (the case's images, prepared like Raven's reader), the
  staged-file states (``file_map``), the conversation state of the commands (empty);
* the library actor: a read-only evaluation actor granted exactly the case's course; the course
  outline reads the same library tree with every lesson readable;
* the dispatcher's queue: a cold or busy model requeues the case (``requeued``); the runner
  waits for a verified ``ready`` and runs it again, up to ``requeue_retries`` times.

Variants (H1): ``env`` overrides of named settings, checked by ``run.py`` against the names the
code reads, applied before any settings object is built (so each is validated by its own
schema), plus optional ``prompt_overrides`` of string constants in ``scr.shared.prompts.*``
(the Propose step's text edits), checked to exist and be strings.

H5: the run starts only after a verified ``ready``; it aborts and is marked invalid when more
than ``abort_rate`` of the last ``abort_window`` finished cases failed on the provider; a 503 or
any provider failure is ``status: error`` with ``provider_error: true``, never an empty answer;
every row carries ``started_at``, the harness commit and the server release.  H6: ``repeat``.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import dataclasses
import hashlib
import importlib
import inspect
import json
import os
import re
import time
import traceback
from collections import deque
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

#: ``failure_kind`` values that mean the model or its gateway was not available.
PROVIDER_FAILURE_KINDS = frozenset({
    "model_cold_start", "model_capacity", "provider_unavailable", "provider_timeout", "gateway_unavailable",
})
#: Exception class names (the class or any base) that mean the same.
PROVIDER_ERROR_NAMES = ("Unavailable", "AdmissionRejected", "ConnectError", "ReadTimeout", "ConnectTimeout",
                        "RemoteProtocolError", "TimeoutError", "PoolTimeout")
ENV_NAME = re.compile(r"^(RAVEN|RAG|ASSISTANT|MEDMO|GATEWAY|LIBRARY|QUESTION)_[A-Z0-9_]+$")
CURRENT: contextvars.ContextVar[dict | None] = contextvars.ContextVar("harness_case", default=None)
STUB_ANSWER = "Retrieval-only run: no answer was generated for this case."


# --- variants ----------------------------------------------------------------------------------


def apply_env_overrides(env: dict[str, Any], environ=os.environ) -> dict[str, str | None]:
    """Set each ``NAME=value`` (names checked by shape here, by existence in ``run.py``); return the old values."""
    previous: dict[str, str | None] = {}
    for name, value in (env or {}).items():
        if not ENV_NAME.match(name):
            raise ValueError(f"not a settings name: {name}")
        if not isinstance(value, (str, int, float, bool)):
            raise ValueError(f"{name}: a scalar value is required")
        previous[name] = environ.get(name)
        environ[name] = str(value).lower() if isinstance(value, bool) else str(value)
    return previous


def apply_prompt_overrides(overrides: dict[str, str]) -> dict[str, str]:
    """Replace ``scr.shared.prompts.<module>.<CONSTANT>`` strings; return the old texts."""
    previous = {}
    for dotted, text in (overrides or {}).items():
        module_name, _, attribute = dotted.rpartition(".")
        if not module_name.startswith("scr.shared.prompts.") or not attribute.isupper():
            raise ValueError(f"prompt override outside scr.shared.prompts: {dotted}")
        module = importlib.import_module(module_name)
        old = getattr(module, attribute, None)
        if not isinstance(old, str) or not isinstance(text, str):
            raise ValueError(f"{dotted}: both the constant and the override must be strings")
        previous[dotted] = old
        setattr(module, attribute, text)
    return previous


# --- provider failures and the abort rule -----------------------------------------------------


def is_provider_error(error: BaseException | None = None, *, failure_kind: str | None = None,
                      http_status: int | None = None) -> bool:
    if failure_kind in PROVIDER_FAILURE_KINDS:
        return True
    if http_status is not None and (http_status == 429 or http_status >= 500):
        return True
    if error is not None:
        names = [cls.__name__ for cls in type(error).__mro__]
        return any(marker in name for name in names for marker in PROVIDER_ERROR_NAMES)
    return False


class AbortTracker:
    """H5: invalid when more than ``rate`` of the last ``window`` finished cases failed on the provider."""

    def __init__(self, *, window: int = 10, rate: float = 0.02) -> None:
        if window < 1 or not 0 <= rate < 1:
            raise ValueError("abort window >= 1 and 0 <= rate < 1")
        self.window, self.rate = window, rate
        self._last: deque[bool] = deque(maxlen=window)
        self.tripped = False

    def record(self, provider_error: bool) -> bool:
        self._last.append(bool(provider_error))
        if sum(self._last) > self.rate * self.window:
            self.tripped = True
        return self.tripped


# --- the case as a job --------------------------------------------------------------------------


def case_channel(case: dict, rep: int, run_id: str) -> str:
    digest = hashlib.sha256(f"{run_id}:{case['id']}:{rep}".encode()).hexdigest()[:20]
    return f"harness-{digest}"


def build_sources(case: dict, *, owner: str, site: str, channel: str, now: datetime) -> tuple:
    """The case's history and question as verified Raven sources, oldest first."""
    from scr.integrations.raven_native_source import VerifiedRavenSource

    turns = [*case.get("history", []), ["user", case["question"]]]
    thread = bool((case.get("labels") or {}).get("thread_root"))
    sources = []
    for index, (role, content) in enumerate(turns):
        message_channel = f"{channel}-dm" if thread and index == 0 else channel
        sources.append(VerifiedRavenSource(
            owner_user_id=owner, assigned_bot_id="harness-bot", site=site, conversation_channel_id=channel,
            message_channel_id=message_channel, source_title=None, channel_created_at=now,
            channel_last_activity_at=now, last_activity_is_creation_fallback=False,
            message_id=f"{channel}-m{index:02d}", content=content,
            message_created_at=now.replace(microsecond=0) + _seconds(index - len(turns)),
            role=role, source_key=hashlib.sha256(f"{channel}:{index}".encode()).hexdigest(), source_revision=1,
        ))
    return tuple(sources)


def _seconds(value: int):
    from datetime import timedelta

    return timedelta(seconds=value)


def image_references(prepared: list[bytes], *, message_id: str) -> tuple:
    from scr.integrations.raven_multimodal import NativeImageAttachmentReference

    refs = []
    for index, content in enumerate(prepared):
        media = "image/png" if content[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
        refs.append(NativeImageAttachmentReference(
            attachment_id=f"img{index}", source_message_id=message_id, source_revision=1,
            server_handle=f"harness-{index}-{hashlib.sha256(content).hexdigest()[:12]}", media_type=media,
            byte_size=len(content), sha256=hashlib.sha256(content).hexdigest(),
        ))
    return tuple(refs)


class MaterialNotReady(Exception):
    """The case's files are not staged (``file_map``); it is skipped, not failed."""


def selection_for(case: dict, *, images: tuple, chapters_of, file_map: dict) -> tuple[Any, tuple[str, ...]]:
    """The durable selection of the case, and the idempotency keys of files sent with the question."""
    from scr.DB.schemas.native_library import NativeLibraryCourseSelection, NativeLibrarySelection
    from scr.stores.library.contracts import canonical_lms_course_ref

    material = case["material"]
    kind = material["type"]
    if kind == "none":
        return (NativeLibrarySelection.for_images(images=images) if images else None), ()
    course_ref = (material.get("course_ref") if kind in ("course_ref", "selection")
                  else canonical_lms_course_ref(material["course_id"]))
    values: dict[str, Any] = {"course_ref": course_ref}
    sent_keys: tuple[str, ...] = ()
    if kind in ("course", "course_ref"):
        values["chapter_refs"] = tuple(chapters_of(course_ref))
    elif kind == "selection":
        values["chapter_refs"] = tuple(material["chapter_refs"])
    elif kind == "book":
        values["public_resource_ids"] = (material["resource_id"],)
    elif kind == "files":
        staged = [file_map.get(f["path"]) for f in case.get("files") or []]
        if not all(staged):
            raise MaterialNotReady("file_not_staged")
        selected = tuple(s["resource_id"] for s, f in zip(staged, case["files"]) if f.get("mode") != "sent")
        sent_keys = tuple(s["idempotency_key"] for s, f in zip(staged, case["files"]) if f.get("mode") == "sent")
        if selected:
            values["private_resource_ids"] = selected
        else:
            values["chapter_refs"] = tuple(chapters_of(course_ref))
    entry = NativeLibraryCourseSelection.from_values(**values) if hasattr(
        NativeLibraryCourseSelection, "from_values") else NativeLibraryCourseSelection(**values)
    return NativeLibrarySelection.from_course_selections(course_selections=[entry], images=images), sent_keys


def synthetic_job(case: dict, sources: tuple, *, selection, sent_keys: tuple[str, ...], version: int) -> Any:
    from scr.DB.schemas.pending_files import encode_pending_file_keys

    question = sources[-1]
    return SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question=question.content, question_digest=question.question_digest,
        question_message_id=question.message_id, owner_user_id=question.owner_user_id, site=question.site,
        channel_id=question.conversation_channel_id, source_revision=1, lease_fence=1, attempts=1,
        accepted_at=datetime.now(UTC), answer_reason=None,
        pending_file_keys_json=encode_pending_file_keys(sent_keys) if sent_keys else None,
        rag_library_selection_json=selection.canonical_json if selection is not None else None,
        rag_library_selection_digest=selection.digest if selection is not None else None,
        rag_library_selection_version=version if selection is not None else None,
    )


# --- in-memory edges --------------------------------------------------------------------------


class _NoDatabase:
    """The handler's session factory: any use is a bug of the harness, never a write."""

    def __call__(self, *args, **kwargs):
        raise RuntimeError("the harness handler must not open a database session")


class _Lease:
    async def assert_held(self):
        return None

    async def release(self):
        return None


class _Leases:
    async def acquire(self, **_kwargs):
        return _Lease()


class _History:
    def __init__(self) -> None:
        self.by_channel: dict[str, tuple] = {}
        self.by_message: dict[str, Any] = {}

    def add(self, sources: tuple) -> None:
        self.by_channel[sources[-1].conversation_channel_id] = sources
        self.by_message.update({s.message_id: s for s in sources})

    def drop(self, channel: str) -> None:
        for source in self.by_channel.pop(channel, ()):
            self.by_message.pop(source.message_id, None)

    def history_through_source(self, *, channel_id, **_kwargs):
        return self.by_channel[channel_id]

    def resolve_verified_message(self, *, message_id, **_kwargs):
        return self.by_message[message_id]


class _Store:
    """The native job store, read side: an empty conversation state for the commands, and every
    message of the case's channel in its one selection epoch (the case's history is the
    conversation it was asked in)."""

    def __init__(self, history: _History) -> None:
        self._history = history

    def native_selection_epoch_message_ids(self, *, channel_id, **_kwargs):
        return frozenset(s.message_id for s in self._history.by_channel.get(channel_id, ()))

    def load_course_selection(self, **_kwargs):
        from scr.DB.schemas.course_selection import CourseSelectionState

        return CourseSelectionState()


class _Images:
    def __init__(self) -> None:
        self.content: dict[str, bytes] = {}
        self.references: dict[tuple[str, str], Any] = {}

    def resolve_image_reference(self, *, channel_id, attachment_id, **_kwargs):
        return self.references[(channel_id, attachment_id)]

    def read_verified_image(self, *, reference, **_kwargs):
        from scr.integrations.raven_multimodal import VerifiedNativeImageAttachment

        return VerifiedNativeImageAttachment(reference=reference, content=self.content[reference.sha256])


class _PendingFiles:
    def __init__(self, file_map: dict) -> None:
        self.by_key = {v["idempotency_key"]: v["resource_id"] for v in file_map.values() if v.get("idempotency_key")}

    def pending_file_state(self, *, idempotency_key, **_kwargs):
        from uuid import UUID

        from scr.integrations.pending_file_wait import PendingFileState

        resource = self.by_key.get(idempotency_key)
        return PendingFileState(status="ready", resource_id=UUID(resource)) if resource else None


class _Queue:
    """The dispatcher's queue as the handler sees it: a cold or busy model requeues the case."""

    _stream_publisher = None

    def __init__(self, readiness=None) -> None:
        self._readiness = readiness

    def _schedule_job_preview(self, *_args, **_kwargs):
        return None

    async def _defer_for_cold_model(self, job) -> bool:
        """As the dispatcher: a model reported ``starting`` requeues the job before any work."""
        if self._readiness is None:
            return False
        try:
            state = await self._readiness.state()
        except Exception:  # noqa: BLE001 -- any other answer proceeds, as in production
            return False
        if state != "starting":
            return False
        return await self.wait_for_model(job, failure_kind="model_cold_start")

    async def wait_for_model(self, job, *, failure_kind, generation_started=False):
        record = CURRENT.get()
        if record is not None:
            record["requeued"] = str(failure_kind)
        return True

    async def wait_in_queue(self, job, *, failure_kind, **_kwargs):
        return await self.wait_for_model(job, failure_kind=failure_kind)


class _RecordingAssembler:
    def __init__(self, inner) -> None:
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def prepare(self, **kwargs):
        prepared = self._inner.prepare(**kwargs)
        record = CURRENT.get()
        if record is not None:
            record["_prepared"] = prepared
            record["_prepare_kwargs"] = {k: kwargs.get(k) for k in (
                "search_query", "search_query_source", "sub_queries", "include_page_kinds", "follow_up")}
        return prepared


class _RecordingLLM:
    """The worker's model client; the two short structured calls are recorded."""

    _RECORDED = ("complete_turn_analysis", "complete_attachment_reference")

    def __init__(self, inner) -> None:
        self._inner = inner

    def __getattr__(self, name):
        value = getattr(self._inner, name)
        if name not in self._RECORDED or not callable(value):
            return value

        async def recorded(**kwargs):
            record = CURRENT.get()
            started = time.monotonic()
            try:
                answer = await value(**kwargs)
            except BaseException as error:
                if record is not None:
                    record.setdefault("calls", []).append({"call": name, "error": type(error).__name__,
                                                           "provider_error": is_provider_error(error)})
                raise
            if record is not None:
                record.setdefault("calls", []).append({
                    "call": name, "text": (answer.text or "")[:2000], "finish": answer.finish_reason,
                    "top_logprobs": list(getattr(answer, "first_token_top_logprobs", None) or ())[:20],
                    "seconds": round(time.monotonic() - started, 2),
                })
            return answer

        return recorded


async def _recording_generate(original, retrieval_only: bool, llm, **kwargs):
    from scr.integrations.raven_chat_service import ModelAnswer

    record = CURRENT.get()
    entry = {
        "messages": [{"role": m.role, "chars": len(m.content or ""), "images": len(getattr(m, "images", ()) or ())}
                     for m in kwargs.get("messages") or []],
        "min_tokens": kwargs.get("min_tokens"), "max_tokens": kwargs.get("max_tokens"),
        "sampling": getattr(kwargs.get("sampling"), "name", None),
        "response_format": bool(kwargs.get("response_format")),
    }
    if record is not None:
        record.setdefault("generations", []).append(entry)
        record["_last_messages"] = [(m.role, m.content) for m in kwargs.get("messages") or []]
    started = time.monotonic()
    if retrieval_only:
        entry["stub"] = True
        return ModelAnswer(text=STUB_ANSWER, finish_reason="stop", output_tokens=12)
    try:
        answer = await original(llm, **kwargs)
    except BaseException as error:
        entry.update(error=type(error).__name__, provider_error=is_provider_error(
            error, http_status=getattr(error, "status_code", None)), seconds=round(time.monotonic() - started, 2))
        raise
    entry.update(text=answer.text or "", finish=answer.finish_reason, output_tokens=answer.output_tokens,
                 seconds=round(time.monotonic() - started, 2))
    return answer


# --- facts of one run -----------------------------------------------------------------------


def norm(value: str | None) -> str:
    return " ".join((value or "").lower().split())


def _ref_found(ref: dict | None, sources: list[dict]) -> bool | None:
    """The gold file is among the sources the model saw (and its pages overlap, when named)."""
    if not ref or not ref.get("resource_id"):
        return None
    wanted = {p - 1 for p in ref.get("pages") or ()}  # gold pages are 1-based, the library's 0-based
    accepted = {ref["resource_id"], *(ref.get("also") or ())}
    for source in sources:
        if source["resource_id"] not in accepted:
            continue
        have = set(source.get("pages") or ([] if source.get("page") is None else [source["page"]]))
        if not wanted or wanted & have:
            return True
    return False


class CaseImageRefused(Exception):
    """A case image production refuses (a DICOM since 2026-11-16): the case is ``refused``."""


def retrieval_facts(prepared, gold: list[str], gold_refs: list | None = None) -> dict:
    if prepared is None:
        return {}
    decision = getattr(prepared, "decision", None)
    facts = getattr(decision, "trace_facts", None)
    search = getattr(facts, "search", ()) or ()
    rerank = getattr(facts, "rerank", ()) or ()
    texts = {s.point_id: (s.chunk_text or "") for s in search}
    kept = [r.point_id for r in rerank if r.decision == "kept"]
    prompt = getattr(prepared, "prompt", None)
    sources = [{"label": s.label, "text": (s.text or "")[:2000], "page": getattr(s, "page", None),
                "pages": list(getattr(s, "pages", None) or ()),
                "resource_id": str(getattr(s, "resource_id", "") or ""),
                # Phase 2's gate reads these: what the source is (an LMS note, slides) and its titles.
                "component": getattr(s, "component", None), "resource_title": getattr(s, "resource_title", None),
                "lesson_title": getattr(s, "lesson_title", None), "course_title": getattr(s, "course_title", None)}
               for s in (getattr(prompt, "sources", ()) or ())]
    refs = list(gold_refs or []) + [None] * (len(gold) - len(gold_refs or []))
    joined = " ".join(norm(s["text"]) for s in sources)

    def found(quote, ids):
        q = norm(quote)[:120]
        return bool(q) and any(q in norm(texts.get(i, "")) for i in ids)

    return {
        "search_candidates": getattr(facts, "search_candidate_count", None),
        "gold_in_top20": [found(g, list(texts)) for g in gold],
        "gold_in_kept": [found(g, kept) or (bool(norm(g)) and norm(g)[:120] in joined) for g in gold],
        # Phase 1.1 (2026-11-19 evening): the gold *file* kept, which survives a re-chunk.
        "gold_file_in_kept": [_ref_found(ref, sources) for ref in refs[:len(gold)]],
        "max_relevance": round(max((r.reranker_relevance or 0) for r in rerank), 4) if rerank else None,
        "kept_relevance": [round(r.reranker_relevance or 0, 4) for r in rerank if r.decision == "kept"],
        # The retrieval oracle (plan 2026-11-11, wave 0.2): the exact kept ids and
        # every candidate's relevance, so two runs can be compared item by item.
        "kept_ids": [str(r.point_id) for r in rerank if r.decision == "kept"],
        "rerank": [{"id": str(r.point_id), "relevance": round(r.reranker_relevance or 0, 6), "decision": r.decision,
                    "drop_reason": getattr(r, "drop_reason", None),
                    "decided_by": getattr(r, "decided_by", None)} for r in rerank],
        "no_context": getattr(decision, "no_context", None),
        "prompt_version": getattr(prompt, "prompt_version", None),
        "general_prompt": getattr(prepared, "general_prompt", None) is not None,
        "sources": sources,
    }


def turn_facts(calls: list[dict]) -> dict:
    out: dict[str, Any] = {}
    for call in calls or ():
        if call.get("call") == "complete_turn_analysis" and call.get("text"):
            try:
                parsed = json.loads(call["text"])
            except ValueError:
                out["turn_parse_error"] = True
                continue
            out.update({k: parsed.get(k) for k in ("turn_type", "refers_to_attachment", "refers_to_selected_material",
                                                    "search_query_en", "question_scope", "sub_questions")})
        if call.get("call") == "complete_attachment_reference" and call.get("top_logprobs"):
            try:
                from scr.shared.prompts.attachment import yes_probability

                out["attachment_probability"] = yes_probability(tuple(map(tuple, call["top_logprobs"])))
            except Exception:  # noqa: BLE001 -- a measurement detail
                pass
    return out


def plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def outcome_row(case: dict, record: dict, *, error: BaseException | None) -> dict:
    """One JSON row: status, the delivered answer, every model call, retrieval and failure facts."""
    persisted = record.get("persisted") or []
    transitions = record.get("transitions") or []
    failures = [t for t in transitions if t["method"].startswith(("fail", "mark_ambiguous", "reschedule"))]
    generations = record.get("generations") or []
    provider = (
        any(g.get("provider_error") for g in generations)
        or any(c.get("provider_error") for c in record.get("calls") or [])
        or any(is_provider_error(failure_kind=t.get("failure_kind")) for t in failures)
        or bool(record.get("requeued"))
        or (error is not None and is_provider_error(error))
    )
    row: dict[str, Any] = {"status": "answered", "provider_error": bool(provider)}
    if persisted:
        method, kwargs = persisted[-1]
        row.update(persist=method, answer=kwargs.get("content"), answer_reason=kwargs.get("answer_reason"),
                   decision=plain(kwargs.get("answer_decision")))
    if error is not None or failures or record.get("requeued") or not persisted:
        row["status"] = "error"
        row["answer"] = None if not persisted else row.get("answer")
    if error is not None:
        row["error"] = f"{type(error).__name__}: {error}"[:300]
        row["where"] = traceback.format_exception(error)[-2][:300] if error.__traceback__ else None
    if failures:
        row["failure"] = [{"method": t["method"], "failure_kind": t.get("failure_kind")} for t in failures]
    if record.get("requeued"):
        row["requeued"] = record["requeued"]
    text_generations = [g for g in generations if "text" in g and not g.get("response_format")]
    row["generations"] = generations
    row["raw_answer"] = text_generations[-1]["text"] if text_generations else None
    row["regenerated"] = len([g for g in generations if not g.get("response_format")]) > 1
    row["calls"] = record.get("calls") or []
    row.update(turn_facts(record.get("calls") or []))
    row["retrieval"] = retrieval_facts(record.get("_prepared"), case.get("gold") or [], case.get("gold_refs"))
    row["prepare_kwargs"] = plain(record.get("_prepare_kwargs"))
    return row


# --- the runtime ------------------------------------------------------------------------------


class EvaluationRuntime:
    """The production handler with in-memory edges; one instance runs a whole variant."""

    def __init__(self, *, bundle: dict, assembler, llm, chat_settings, runtime_settings, course_catalog=None,
                 chapters_of=None, readiness=None) -> None:
        import scr.integrations.raven_job_service as jobs
        from scr.stores.Orchestration.memory_store import SQLChatMemoryOrchestrator

        self.bundle = bundle
        self.readiness = readiness
        self.chapters_of = chapters_of or (lambda _ref: ())
        self.history = _History()
        self.store = _Store(self.history)
        self.images = _Images()
        self.file_map = bundle.get("file_map") or {}
        self.handler = jobs.NativeRavenJobGenerationHandler(
            session_factory=_NoDatabase(),
            chat_service=SimpleNamespace(
                _leases=_Leases(), _llm=_RecordingLLM(llm), _settings=chat_settings,
                _memory=SQLChatMemoryOrchestrator(token_budget=getattr(chat_settings, "memory_token_budget", 6_000)),
            ),
            history_provider=self.history,
            native_store_factory=lambda: self.store,
            library_context_assembler=_RecordingAssembler(assembler) if assembler is not None else None,
            image_resolver=self.images,
            course_catalog=course_catalog,
            prompt_settings=getattr(runtime_settings, "prompt", None),
            answer_quality=getattr(runtime_settings, "answer_quality", None),
            turn_analysis=getattr(runtime_settings, "turn_analysis", None),
            citation_support=getattr(runtime_settings, "citation_support", None),
            # Plan 2026-11-19 (4.5): only a release that has the setting takes it.
            **({"citation_attribution": getattr(runtime_settings, "citation_attribution", None)}
               if "citation_attribution" in inspect.signature(jobs.NativeRavenJobGenerationHandler).parameters
               else {}),
            turn_search=getattr(runtime_settings, "turn_search", None),
            answer_pivot=getattr(runtime_settings, "answer_pivot", None),
            pending_files=_PendingFiles(self.file_map),
        )
        self.handler.attach_preview_dispatcher(_Queue(readiness))
        self.handler._repo_call = self._transition
        self.handler._native_call = self._native
        self.handler._load_native_memory = self._memory
        self.handler._touch_native_facts = lambda **_kwargs: None
        self.handler._record_native_library_retrieval = self._ignore
        self.handler._preview = lambda *_args, **_kwargs: None
        original = jobs._generate_with_telemetry
        retrieval_only = bool(bundle.get("retrieval_only"))

        async def generate(llm_client, **kwargs):
            return await _recording_generate(original, retrieval_only, llm_client, **kwargs)

        jobs._generate_with_telemetry = generate
        self._summaries: dict[str, tuple[str, str]] = {}

    async def _ignore(self, **_kwargs):
        return None

    async def _transition(self, method: str, **kwargs):
        record = CURRENT.get()
        if record is not None:
            record.setdefault("transitions", []).append({"method": method, "failure_kind": kwargs.get("failure_kind")})
        return None

    async def _native(self, method: str, **kwargs):
        if method == "reconcile_native_persisted_answer":
            return False
        record = CURRENT.get()
        if record is not None:
            if method.startswith("persist_"):
                record.setdefault("persisted", []).append((method, kwargs))
            else:
                record.setdefault("transitions", []).append({"method": method,
                                                             "failure_kind": kwargs.get("failure_kind")})
        return None

    def _memory(self, *, channel_id: str, **_kwargs):
        summary, watermark = self._summaries.get(channel_id, (None, None))
        return SimpleNamespace(summary=summary, summary_watermark_message_id=watermark, facts=(), summary_version=1)

    def prepare_images(self, case: dict) -> list[bytes]:
        from scr.shared.image_input import ImageInputRefused, prepare_question_image

        prepared = []
        for path in case.get("images") or []:
            try:
                content = prepare_question_image(base64.b64decode(self.bundle["images"][path]))
            except ImageInputRefused as refused:
                raise CaseImageRefused(str(refused)) from None
            self.images.content[hashlib.sha256(content).hexdigest()] = content
            prepared.append(content)
        return prepared

    async def run_case(self, case: dict, rep: int = 0) -> dict:
        started_at = datetime.now(UTC).isoformat(timespec="seconds")
        started = time.monotonic()
        base = {k: case.get(k) for k in ("id", "split", "kind", "lang", "reply_lang")}
        base.update(rep=rep, variant=self.bundle["variant"]["name"], started_at=started_at,
                    harness_commit=self.bundle.get("harness_commit"), server_release=self.bundle.get("server_release"))
        attempts = 0
        while True:
            attempts += 1
            channel = case_channel(case, rep * 10 + attempts, self.bundle.get("run_id", "run"))
            record: dict = {}
            token = CURRENT.set(record)
            error: BaseException | None = None
            try:
                sources = build_sources(case, owner=self.bundle["owner"], site=self.bundle["site"], channel=channel,
                                        now=datetime.now(UTC))
                try:
                    prepared_images = self.prepare_images(case)
                except CaseImageRefused as refused:
                    # Production refuses such an image with the PNG-or-JPEG notice (DICOM since
                    # 2026-11-16); that is the expected outcome, not a runner error.
                    return {**base, "status": "refused", "reason": str(refused)[:200], "seconds": 0.0}
                refs = image_references(prepared_images, message_id=sources[-1].message_id)
                self.images.references.update({(channel, ref.attachment_id): ref for ref in refs})
                selection, sent_keys = selection_for(case, images=refs, chapters_of=self.chapters_of,
                                                     file_map=self.file_map)
                self.history.add(sources)
                if case.get("summary"):
                    last_answer = next((s.message_id for s in reversed(sources[:-1]) if s.role == "assistant"), None)
                    self._summaries[channel] = (case["summary"], last_answer)
                job = synthetic_job(case, sources, selection=selection, sent_keys=sent_keys,
                                    version=self.bundle.get("selection_version", 1))
                await self.handler._generate_answer(job)
            except MaterialNotReady as skipped:
                return {**base, "status": "skipped", "reason": str(skipped), "seconds": 0.0}
            except BaseException as caught:  # noqa: BLE001 -- recorded, never stops the run
                if isinstance(caught, (KeyboardInterrupt, asyncio.CancelledError)):
                    raise
                error = caught
            finally:
                CURRENT.reset(token)
                self.history.drop(channel)
                for key in [k for k in self.images.references if k[0] == channel]:
                    self.images.references.pop(key)
                self._summaries.pop(channel, None)
            row = outcome_row(case, record, error=error)
            if row.get("requeued") and attempts <= self.bundle.get("requeue_retries", 3):
                await self.wait_ready()
                continue
            row.update(base, attempts=attempts, seconds=round(time.monotonic() - started, 2))
            return row

    async def wait_ready(self) -> bool:
        if self.readiness is None:
            return True
        deadline = time.monotonic() + self.bundle.get("ready_timeout_seconds", 900)
        while time.monotonic() < deadline:
            try:
                if await self.readiness.state(require_verified=True) == "ready":
                    return True
            except Exception:  # noqa: BLE001 -- a probe failure is "not ready yet"
                pass
            await asyncio.sleep(10)
        return False


async def run_all(runtime: EvaluationRuntime, cases: list[dict], *, emit, repeat: int = 1, concurrency: int = 3,
                  abort: AbortTracker | None = None) -> dict:
    """Every case ``repeat`` times; stops early (``invalid``) when the abort rule trips."""
    abort = abort or AbortTracker()
    queue = [(case, rep) for rep in range(repeat) for case in cases]
    semaphore = asyncio.Semaphore(concurrency)
    stop = asyncio.Event()
    done = {"rows": 0, "provider_errors": 0}

    async def one(case, rep):
        async with semaphore:
            if stop.is_set():
                return
            row = await runtime.run_case(case, rep)
            done["rows"] += 1
            done["provider_errors"] += bool(row.get("provider_error"))
            emit(row)
            if row.get("status") != "skipped" and abort.record(row.get("provider_error", False)):
                stop.set()

    await asyncio.gather(*(one(case, rep) for case, rep in queue))
    return {**done, "invalid": abort.tripped, "planned": len(queue)}


def runtime_from_environment(bundle: dict) -> EvaluationRuntime:
    """Compose exactly as ``run_native_dispatcher_from_environment`` does (production container only)."""
    apply_env_overrides(bundle["variant"].get("env") or {})
    apply_prompt_overrides(bundle["variant"].get("prompt_overrides") or {})
    from sqlalchemy import text

    import scr.integrations.raven_job_service as jobs
    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory

    # Proof the variant's settings reached retrieval (the 11-19 attribution run did not).
    bundle["retrieval_policy"] = jobs._library_post_processing_policy().evidence()
    from scr.integrations.frappe_rest.composition import raven_integration_from_environment
    from scr.integrations.model_gateway_readiness import ModelGatewayReadiness
    from scr.integrations.raven_chat_service import RavenChatServiceSettings
    from scr.shared.service_auth import ServiceAuthSettings
    from scr.stores.library.contracts import LibraryActor

    chat_settings = RavenChatServiceSettings.from_environment()
    service_auth = ServiceAuthSettings.from_environment()
    runtime_settings = jobs.RavenJobRuntimeSettings.from_environment()
    session_factory = create_session_factory(DatabaseSettings.from_environment())
    integration = raven_integration_from_environment()
    assembler, _pipeline, _reranker = jobs.compose_native_library_context(
        session_factory=session_factory, service_auth_settings=service_auth, expected_site=chat_settings.site,
        identity_client_factory=integration.library_identity_client, integration_mode=integration.mode,
        prompt_settings=runtime_settings.prompt,
    )
    owner = bundle["owner"]
    chosen: set[str] = set()
    # The student's own files are read only by the account that owns them
    # (B10 identity epoch): prove the test student's epoch through the real
    # identity client, once, exactly as production does.
    try:
        owner_epoch = integration.library_identity_client().fetch(owner).identity_epoch
    except Exception:  # noqa: BLE001 - without it only the private-file cases fail, and say so
        owner_epoch = None

    class EvaluationIdentity:
        """Read-only evaluation actor: every course a case names, every lesson readable."""

        def resolve(self, *, owner_user_id):
            return LibraryActor(owner_user_id=owner_user_id, roles=frozenset({"moderator"}),
                                allowed_course_refs=frozenset(chosen),
                                identity_epoch=owner_epoch if owner_user_id == owner else None)

        def authorize_lms_lessons(self, *, lessons, **_kwargs):
            return frozenset(lessons)

    class EvaluationActorResolver:
        def resolve_native_actor(self, *, owner_user_id, site, channel_id, course_ref):
            chosen.add(course_ref)
            return EvaluationIdentity().resolve(owner_user_id=owner_user_id)

        def authorize_native_lms_candidates(self, *, owner_user_id, candidates):
            return tuple(candidates)

    assembler._actor_resolver = EvaluationActorResolver()
    management = getattr(getattr(assembler, "course_catalog", None), "_management", None)
    course_catalog = jobs._NativeLibraryActorResolver(
        identity_resolver=EvaluationIdentity(), expected_site=chat_settings.site, management=management,
    ) if management is not None else None

    def chapters_of(course_ref: str) -> tuple[str, ...]:
        chosen.add(course_ref)
        with session_factory() as session:
            return tuple(session.execute(text(
                "SELECT local_alias FROM rag_library_nodes WHERE course_ref = :c AND kind = 'chapter' ORDER BY sort_order"),
                {"c": course_ref}).scalars().all())

    llm = jobs._worker_model_client(chat_settings, service_auth, jobs.NULL_JOB_TRACE_SINK)
    bundle.setdefault("site", chat_settings.site)
    bundle.setdefault("owner", owner)
    return EvaluationRuntime(
        bundle=bundle, assembler=assembler, llm=llm, chat_settings=chat_settings, runtime_settings=runtime_settings,
        course_catalog=course_catalog, chapters_of=chapters_of,
        readiness=ModelGatewayReadiness(gateway_url=chat_settings.model_gateway_url),
    )


async def main(bundle: dict) -> None:
    def emit(row):
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    runtime = runtime_from_environment(bundle)
    ready = await runtime.wait_ready()
    emit({"event": "start", "ready": ready, "variant": bundle["variant"]["name"], "run_id": bundle.get("run_id"),
          "harness_commit": bundle.get("harness_commit"), "server_release": bundle.get("server_release"),
          "env": bundle["variant"].get("env") or {}, "prompt_overrides": sorted(bundle["variant"].get("prompt_overrides") or {}),
          "retrieval_policy": bundle.get("retrieval_policy"),
          "started_at": datetime.now(UTC).isoformat(timespec="seconds")})
    if not ready:
        emit({"event": "end", "invalid": True, "reason": "model_not_ready"})
        return
    summary = await run_all(runtime, bundle["cases"], emit=emit, repeat=bundle.get("repeat", 1),
                            concurrency=bundle.get("concurrency", 3),
                            abort=AbortTracker(window=bundle.get("abort_window", 10), rate=bundle.get("abort_rate", 0.02)))
    emit({"event": "end", **summary, "finished_at": datetime.now(UTC).isoformat(timespec="seconds")})


if "BUNDLE" in globals():  # pragma: no cover -- the production run
    asyncio.run(main(BUNDLE))  # noqa: F821
