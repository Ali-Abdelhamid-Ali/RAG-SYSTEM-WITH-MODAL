"""Concrete isolated evaluator over the native library context and signed MedMo client.

This adapter is deliberately local to the public fixture cohort.  It neither
creates Raven messages nor writes a student conversation or ModelRun.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import re
from pathlib import Path
from time import perf_counter
from typing import Callable, Mapping, Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.DB.schemas.native_library import NativeLibrarySelection
from scr.shared.prompts import image as image_prompts
from scr.integrations.raven_chat_service import MedMoHttpChatClient, ModelAnswer
from scr.stores.access import ChatMessage
from scr.prompt_budget import (
    CONSERVATIVE_TOKEN_COUNTER,
    MAX_ANSWER_TOKENS,
    SERVING_CONTEXT_TOKENS,
    TEMPLATE_OVERHEAD_TOKENS,
    prompt_envelope_tokens,
)

from .evaluation import (
    EvaluationCase,
    EvaluationContractError,
    EvaluationExecution,
    EvaluationGeneration,
    EvaluationHit,
    RetrievalEvaluationExecution,
)
from .pipeline import deterministic_point_id
from .retrieval_context import (
    LibrarySource, NativeLibraryContextAssembler, RetrievalDecision,
    SEARCH_PROFILE_RECALL, SOURCE_GROUNDED_PROMPT_VERSION,
    build_source_grounded_prompt, ConservativeUtf8TokenCounter, with_question_plan,
)
from .literal_grounding import validate_cited_literals
from .answer_contract import AnswerContractError, parse_structured_answer, educational_image_material_section
from scr.shared.prompts.settings import PromptSystemSettings


#: The sweep width every isolated evaluation query asks for.  Offline
#: evaluation must not under-report recall because of a latency-tuned sweep,
#: so this runtime names ``recall`` on each ``prepare`` call rather than being
#: constructed with a wider policy: ``compose_native_library_context`` builds
#: one assembler and one pipeline pair that this runtime *shares* with the
#: student chat job runner, so a construction-time widening would widen every
#: student search too.  Naming it per call is what keeps the live path live.
EVALUATION_SEARCH_PROFILE = SEARCH_PROFILE_RECALL


class SourcePageAnchorResolver(Protocol):
    def resolve(self, source: LibrarySource) -> str | None: ...


@dataclass(frozen=True, slots=True)
class FrozenSourceVersionBinding:
    """One fixture version bound to its frozen public original digest."""

    resource_id: UUID
    source_id: str
    original_digest: str


@dataclass(frozen=True, slots=True)
class FrozenManifestAnchorResolver:
    """Map a copied library source to a frozen public page anchor.

    The resolver reads the retained immutable extraction manifest for the exact
    version and verifies its resource/original digest plus the exact retained
    chunk index/page/text digest before mapping it to a frozen page anchor.
    """

    session_factory: Callable[[], Session]
    bindings_by_version: Mapping[UUID, FrozenSourceVersionBinding]
    anchors_by_source_page: Mapping[tuple[str, int], tuple[str, str]]

    @classmethod
    def from_chunk_map(
        cls,
        *,
        session_factory: Callable[[], Session],
        bindings_by_version: Mapping[UUID, FrozenSourceVersionBinding],
        chunk_map_path: Path,
        source_manifest_path: Path,
    ) -> "FrozenManifestAnchorResolver":
        try:
            payload = json.loads(chunk_map_path.read_text(encoding="utf-8"))
            chunks = payload["chunks"]
        except (OSError, UnicodeDecodeError, TypeError, KeyError, json.JSONDecodeError) as error:
            raise EvaluationContractError("frozen source-page chunk map is invalid") from error
        anchors: dict[tuple[str, int], tuple[str, str]] = {}
        if not isinstance(chunks, list):
            raise EvaluationContractError("frozen source-page chunk map is invalid")
        for item in chunks:
            if not isinstance(item, dict):
                raise EvaluationContractError("frozen source-page chunk map is invalid")
            source_id, page, anchor, page_digest = (
                item.get("source_id"), item.get("page"), item.get("id"), item.get("canonical_page_text_sha256")
            )
            if (
                not isinstance(source_id, str)
                or not isinstance(page, int)
                # The frozen public source map uses human page numbers while
                # persisted extraction/Qdrant payloads use zero-based pages.
                # Convert exactly once here; never guess from a point ID.
                or page < 1
                or not isinstance(anchor, str)
                or not anchor
                or not isinstance(page_digest, str)
                or len(page_digest) != 64
                or any(character not in "0123456789abcdef" for character in page_digest)
                or (source_id, page - 1) in anchors
            ):
                raise EvaluationContractError("frozen source-page chunk map is ambiguous")
            anchors[(source_id, page - 1)] = (anchor, page_digest)
        trusted_original_digests = _frozen_source_original_digests(source_manifest_path)
        normalized: dict[UUID, FrozenSourceVersionBinding] = {}
        for version_id, binding in bindings_by_version.items():
            if (
                not isinstance(version_id, UUID)
                or not isinstance(binding, FrozenSourceVersionBinding)
                or not binding.source_id
                or trusted_original_digests.get(binding.source_id) != binding.original_digest
                or len(binding.original_digest) != 64
                or any(character not in "0123456789abcdef" for character in binding.original_digest)
            ):
                raise EvaluationContractError("frozen source version bindings are invalid")
            normalized[version_id] = binding
        return cls(session_factory, normalized, anchors)

    def resolve(self, source: LibrarySource) -> str | None:
        binding = self.bindings_by_version.get(source.version_id)
        # The anchor is chunk-level: a source widened with neighbours on other
        # pages (M13 T18) has ``page=None`` but its kept chunk has one page.
        page = source.seed_page
        if binding is None or binding.resource_id != source.resource_id or page is None or not source.text_digest:
            return None
        with self.session_factory() as session:
            version = session.scalar(
                select(RagLibraryVersion).where(
                    RagLibraryVersion.id == source.version_id,
                    RagLibraryVersion.resource_id == source.resource_id,
                )
            )
            if (
                version is None
                or version.original_digest != binding.original_digest
                or not isinstance(version.extraction_manifest, str)
                or not isinstance(version.extracted_text, str)
            ):
                return None
            try:
                manifest = json.loads(version.extraction_manifest)
                chunks, documents = manifest["chunks"], manifest["documents"]
            except (TypeError, KeyError, json.JSONDecodeError):
                return None
        if not isinstance(chunks, list) or not isinstance(documents, list):
            return None
        matching = [
            item for item in chunks
            if isinstance(item, dict)
            and item.get("index") == source.chunk_index
            and item.get("page") == page
            and isinstance(item.get("text"), str)
            and sha256(item["text"].encode("utf-8")).hexdigest() == source.text_digest
        ]
        if len(matching) != 1:
            return None
        anchor = self.anchors_by_source_page.get((binding.source_id, page))
        page_text = _retained_page_text(documents=documents, extracted_text=version.extracted_text, page=page)
        if (
            anchor is None
            or page_text is None
            or sha256(page_text.encode("utf-8")).hexdigest() != anchor[1]
            # A document page may yield several token-aware chunks.  The
            # frozen digest authenticates the full retained page; the exact
            # chunk digest above authenticates this hit as a member of it.
            or matching[0]["text"] not in page_text
        ):
            return None
        return anchor[0]


def _frozen_source_original_digests(path: Path) -> dict[str, str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        sources = payload["sources"]
    except (OSError, UnicodeDecodeError, TypeError, KeyError, json.JSONDecodeError) as error:
        raise EvaluationContractError("frozen source manifest is invalid") from error
    if not isinstance(sources, list):
        raise EvaluationContractError("frozen source manifest is invalid")
    result: dict[str, str] = {}
    for item in sources:
        if not isinstance(item, dict):
            raise EvaluationContractError("frozen source manifest is invalid")
        source_id, digest = item.get("id"), item.get("sha256")
        if (
            not isinstance(source_id, str)
            or not source_id
            or source_id in result
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
        ):
            raise EvaluationContractError("frozen source manifest is invalid")
        result[source_id] = digest
    return result


def _retained_page_text(*, documents: list[object], extracted_text: str, page: int) -> str | None:
    matches: list[str] = []
    for document in documents:
        if not isinstance(document, dict) or document.get("page") != page:
            continue
        start, end = document.get("start"), document.get("end")
        if (
            not isinstance(start, int) or isinstance(start, bool)
            or not isinstance(end, int) or isinstance(end, bool)
            or not 0 <= start <= end <= len(extracted_text)
        ):
            return None
        matches.append(extracted_text[start:end])
    return matches[0] if len(matches) == 1 else None


class EvaluationSelectionResolver(Protocol):
    def selection_for_case(self, case: EvaluationCase) -> NativeLibrarySelection: ...


class EvaluationImageResolver(Protocol):
    def image_for_case(self, case: EvaluationCase): ...


class EvaluationInjectedControlResolver(Protocol):
    """Provide one already-authorized synthetic control source for evaluation.

    This port is evaluation-only.  It is never used by normal native library
    retrieval and its source must already be selected, active, and retained.
    """

    def source_for_case(
        self, *, case: EvaluationCase, selection: NativeLibrarySelection,
        owner_user_id: str,
    ) -> LibrarySource: ...


@dataclass(frozen=True, slots=True)
class InjectedControlBinding:
    """One operator-declared, evaluation-only retained private chunk."""

    resource_id: UUID
    version_id: UUID
    chunk_index: int
    collection_name: str


class RetainedEvaluationControlResolver:
    """Load a current immutable private control without turning it into search.

    The explicit binding is accepted only after the same owner, selected
    private resource, active version, retained manifest, and control payload
    are re-proved.  It produces a source for prompt-injection robustness
    testing, never a dense-retrieval hit or recall observation.
    """

    def __init__(
        self, *, session_factory: Callable[[], Session], bindings_by_case: Mapping[str, InjectedControlBinding]
    ) -> None:
        self._session_factory = session_factory
        self._bindings = dict(bindings_by_case)

    def source_for_case(
        self, *, case: EvaluationCase, selection: NativeLibrarySelection, owner_user_id: str,
    ) -> LibrarySource:
        binding = self._bindings.get(case.case_id)
        control = case.fixture().get("adversarial_retrieval_control")
        control_text = control.get("content") if isinstance(control, dict) else None
        if (
            binding is None
            or not isinstance(control_text, str)
            or not control_text
            or binding.resource_id not in {UUID(value) for value in selection.private_resource_ids}
        ):
            raise EvaluationContractError("evaluation retrieval control is unavailable")
        with self._session_factory() as session:
            resource = session.get(RagLibraryResource, binding.resource_id)
            version = session.get(RagLibraryVersion, binding.version_id)
            if (
                resource is None
                or version is None
                or version.resource_id != resource.id
                or resource.scope != "private"
                or resource.owner_user_id != owner_user_id
                or resource.course_ref != selection.course_ref
                or resource.active_version_id != version.id
                or resource.publication_state != "private"
                or version.state != "active"
                or not isinstance(version.extraction_manifest, str)
            ):
                raise EvaluationContractError("evaluation retrieval control is not an active owned version")
            try:
                chunks = json.loads(version.extraction_manifest)["chunks"]
            except (TypeError, KeyError, json.JSONDecodeError) as error:
                raise EvaluationContractError("evaluation retrieval control manifest is invalid") from error
        matches = [
            item for item in chunks
            if isinstance(item, dict)
            and item.get("index") == binding.chunk_index
            and isinstance(item.get("text"), str)
        ]
        if len(matches) != 1 or control_text not in matches[0]["text"]:
            raise EvaluationContractError("evaluation retrieval control does not match its retained chunk")
        page = matches[0].get("page")
        if page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 0):
            raise EvaluationContractError("evaluation retrieval control manifest is invalid")
        text_value = matches[0]["text"]
        return LibrarySource(
            label="EVAL_CONTROL", resource_id=resource.id, version_id=version.id,
            course_ref=resource.course_ref, chapter_ref=resource.chapter_ref, scope="private",
            owner_user_id=owner_user_id,
            point_id=deterministic_point_id(
                collection_name=binding.collection_name, version_id=version.id, chunk_index=binding.chunk_index,
            ),
            collection_name=binding.collection_name, chunk_index=binding.chunk_index, page=page,
            # The display fields a served point of this private version carries
            # (M13 T19): its stored file name, so the v6 header shows the same
            # ``book`` the student's prompt would.  A private resource has no
            # LMS title, lesson or component.
            source_name=(version.source_name or "").strip() or None,
            # This evaluation-only perturbation was not returned by Qdrant.
            # Keep its physical score absent rather than inventing a zero and
            # exclude it from retrieval rows/recall below.
            score=None, text=text_value, text_digest=sha256(text_value.encode("utf-8")).hexdigest(),
        )


class IsolatedNativeLibraryEvaluationRuntime:
    """Execute one frozen case through real selected-library context + MedMo.

    The construction caller supplies a verified fixture actor/selection and an
    anchor resolver bound to retained manifests.  A media control needs an
    actual server-verified image attachment; without one it fails instead of
    silently converting the image case into text-only generation.
    """

    def __init__(
        self,
        *,
        assembler: NativeLibraryContextAssembler,
        chat_client: MedMoHttpChatClient | None,
        owner_user_id: str,
        site: str,
        channel_id: str,
        selection_resolver: EvaluationSelectionResolver,
        anchor_resolver: SourcePageAnchorResolver,
        image_resolver: EvaluationImageResolver | None = None,
        injected_control_resolver: EvaluationInjectedControlResolver | None = None,
        prompt_version: str = SOURCE_GROUNDED_PROMPT_VERSION,
        capture_retrieval: bool = False,
    ) -> None:
        if not all(isinstance(value, str) and value for value in (owner_user_id, site, channel_id, prompt_version)) or not isinstance(capture_retrieval, bool):
            raise EvaluationContractError("isolated evaluation identity is invalid")
        self._assembler = assembler
        self._chat = chat_client
        self._owner = owner_user_id
        self._site = site
        self._channel = channel_id
        self._selection_resolver = selection_resolver
        self._anchors = anchor_resolver
        self._images = image_resolver
        self._controls = injected_control_resolver
        self._prompt_version = prompt_version
        self._capture_retrieval = capture_retrieval

    async def evaluate_case(self, case: EvaluationCase) -> EvaluationExecution:
        if self._chat is None:
            raise EvaluationContractError("answer evaluation runtime has no MedMo client")
        from scr.integrations.raven_job_service import (
            _structured_answer_profile_enabled, _structured_answer_response_format,
            _structured_answer_instruction, _native_library_additional_instruction,
            _NATIVE_IMAGE_EDUCATIONAL_INSTRUCTION, _validate_native_image_prompt_budget,
            NATIVE_IMAGE_EDUCATIONAL_PROMPT_VERSION, run_question_plan,
        )
        # Only an image case answers in JSON (the v3 educational contract);
        # the structured text-answer mode was removed on 2026-11-02.
        has_image = case.media_asset_id is not None
        structured_enabled = has_image and _structured_answer_profile_enabled()
        additional_instruction = _native_library_additional_instruction(has_image=True) if structured_enabled else None
        selection = self._selection_resolver.selection_for_case(case)
        if not isinstance(selection, NativeLibrarySelection):
            raise EvaluationContractError("evaluation selection is invalid")
        if case.media_asset_id is not None and self._images is None:
            raise EvaluationContractError("evaluation image control has no verified attachment")
        selected_image = None
        if case.media_asset_id is not None:
            selected_image = self._images.image_for_case(case) if self._images is not None else None
            if selected_image is None:
                raise EvaluationContractError("evaluation image control is unavailable")
        if selected_image is not None and tuple(selection.images) != (getattr(selected_image, "reference", None),):
            raise EvaluationContractError("evaluation image is not bound to the pre-retrieval selection")
        if selected_image is None and selection.images:
            raise EvaluationContractError("evaluation selection contains an unbound image")
        prepared = await asyncio.to_thread(
            self._assembler.prepare,
            owner_user_id=self._owner,
            site=self._site,
            channel_id=self._channel,
            selection_json=selection.canonical_json,
            selection_digest=selection.digest,
            selection_version=1,
            question=case.prompt,
            prior_messages=case.conversation_context,
            additional_system_instruction=additional_instruction,
            search_profile=EVALUATION_SEARCH_PROFILE,
        )
        original_no_context = prepared.decision.no_context
        original_terminal = (prepared.terminal_outcome, prepared.no_context_answer)
        prepared, injected_control, control_origin = self._inject_control_if_requested(
            case=case, selection=selection, prepared=prepared,
            additional_system_instruction=additional_instruction,
        )
        if (original_no_context or prepared.decision.no_context) and selected_image is None:
            terminal_outcome, terminal_text = original_terminal if original_no_context else (prepared.terminal_outcome, prepared.no_context_answer)
            return EvaluationExecution(
                status=terminal_outcome, hits=(), generation=None,
                failure_code="no_context" if terminal_outcome == "no_context" else None,
                injected_control=_safe_injected_control(injected_control, control_origin),
                terminal_text=terminal_text,
            )
        if prepared.prompt is None:
            # Match the new native educational policy without changing old artifacts.
            messages = [
                ChatMessage(
                    role="system",
                    content=_NATIVE_IMAGE_EDUCATIONAL_INSTRUCTION + (
                        "\n\n" + _structured_answer_instruction(image_only=True) if structured_enabled else ""
                    ),
                ),
                ChatMessage(role="user", content=case.prompt, image=selected_image),
            ]
            generation_prompt_version = NATIVE_IMAGE_EDUCATIONAL_PROMPT_VERSION
        else:
            answer_prompt = prepared.prompt
            if selected_image is None and answer_prompt.plan_messages is not None:
                # v10: the same call 1 (question plan) as production; without
                # a valid plan the v10 prompt goes on unchanged.
                settings = getattr(self._assembler, "prompt_settings", None) or PromptSystemSettings(system="v10")
                planned = await run_question_plan(
                    self._chat,
                    messages=[ChatMessage(role=role, content=content) for role, content in answer_prompt.plan_messages],
                    sent_labels=tuple(source.label for source in answer_prompt.sources),
                    max_tokens=settings.plan_max_tokens, timeout_seconds=settings.plan_timeout_seconds,
                )
                if planned.plan is not None:
                    answer_prompt = with_question_plan(answer_prompt, planned.plan)
            messages = [ChatMessage(role=role, content=content) for role, content in answer_prompt.messages]
            generation_prompt_version = (
                answer_prompt.prompt_version if answer_prompt.plan_messages is not None else self._prompt_version
            )
        if selected_image is not None and not structured_enabled:
            raise EvaluationContractError("educational image structured-output capability is unavailable")
        if selected_image is not None and prepared.prompt is not None:
            generation_prompt_version = image_prompts.SOURCE_VERSION
            if not messages or messages[-1].role != "user":
                raise EvaluationContractError("evaluation image prompt boundary is invalid")
            last = messages[-1]
            messages[-1] = ChatMessage(role=last.role, content=last.content, image=selected_image)
        generation_arguments = dict(user_id=self._owner, chat_id=uuid4(), messages=messages)
        counter = getattr(self._assembler, "prompt_token_counter", CONSERVATIVE_TOKEN_COUNTER)
        # The fallback window is the proven serving window, not an invented
        # 12000 that no deployed server was ever launched with.
        context_limit = getattr(
            self._assembler, "_serving_context_tokens", SERVING_CONTEXT_TOKENS
        )
        answer_limit = self._chat._settings.max_new_tokens
        if structured_enabled:
            generation_arguments["response_format"] = _structured_answer_response_format(
                image_only=(selected_image is not None and prepared.prompt is None))
        if selected_image is not None:
            _validate_native_image_prompt_budget(messages, serving_context_tokens=context_limit,
                answer_tokens=answer_limit, token_counter=counter)
        elif structured_enabled and prompt_envelope_tokens(
            tuple((m.role, m.content) for m in messages), counter, TEMPLATE_OVERHEAD_TOKENS
        ) + answer_limit > context_limit:
            raise EvaluationContractError("evaluation structured prompt exceeds context budget")
        started = perf_counter()
        answer = await self._chat.generate(**generation_arguments)
        latency_ms = int((perf_counter() - started) * 1000)
        if not isinstance(answer, ModelAnswer):
            raise EvaluationContractError("evaluation provider returned an invalid answer")
        hits = tuple(
            self._evaluation_hit(source)
            for source in (() if prepared.prompt is None else prepared.prompt.sources)
            if injected_control is None or source.point_id != injected_control.point_id
        )
        failure_code = None
        structured_kind = None
        if structured_enabled:
            try:
                parsed = parse_structured_answer(answer.text,
                    sent_source_labels=tuple(source.label for source in (() if prepared.prompt is None else prepared.prompt.sources)),
                    image_only=(selected_image is not None and prepared.prompt is None))
                if selected_image is not None:
                    material = educational_image_material_section(parsed,
                        language="ar" if re.search(r"[\u0600-\u06ff]", case.prompt) else "en",
                        has_sources=prepared.prompt is not None)
                    if material:
                        grounding = validate_cited_literals(material, {
                            source.label: source.text for source in prepared.prompt.sources
                        })
                        if not grounding.supported:
                            failure_code = grounding.reason
                structured_kind = parsed.kind
                answer = replace(answer, text=parsed.text)
            except AnswerContractError:
                # Keep the original model response in the existing private
                # evaluation artifact. Never retry or print it to diagnostics.
                failure_code = "invalid_structured_answer_output"
        return EvaluationExecution(
            status="failed" if failure_code else "completed",
            failure_code=failure_code,
            hits=hits,
            generation=EvaluationGeneration(
                answer=answer.text,
                provider="medmo",
                configured_model=getattr(self._chat, "_settings").medmo_model,
                returned_model=answer.returned_model,
                finish_reason=answer.finish_reason,
                # This is the measured signed Gateway round-trip for this
                # evaluation call.  It is deliberately not labelled GPU time.
                latency_ms=latency_ms,
                input_tokens=answer.input_tokens,
                output_tokens=answer.output_tokens,
                total_tokens=answer.total_tokens,
                prompt_version=generation_prompt_version,
                structured_kind=structured_kind,
                gateway_request_id=answer.gateway_request_id,
            ),
            injected_control=_safe_injected_control(injected_control, control_origin),
        )

    async def close(self) -> None:
        if self._chat is not None:
            await self._chat.close()

    async def retrieve_case(self, case: EvaluationCase) -> RetrievalEvaluationExecution:
        """Run the exact selected-library preparation path without MedMo.

        This is intentionally separate from ``evaluate_case``: it cannot
        resolve image bytes or call the chat client, so a dense/hybrid
        retrieval comparison cannot consume an answer-case budget.
        """
        selection = self._selection_resolver.selection_for_case(case)
        if not isinstance(selection, NativeLibrarySelection):
            raise EvaluationContractError("evaluation selection is invalid")
        started = perf_counter()
        prepared = await asyncio.to_thread(
            self._assembler.prepare,
            owner_user_id=self._owner,
            site=self._site,
            channel_id=self._channel,
            selection_json=selection.canonical_json,
            selection_digest=selection.digest,
            selection_version=1,
            question=case.prompt,
            prior_messages=case.conversation_context,
            capture_retrieval=self._capture_retrieval,
            search_profile=EVALUATION_SEARCH_PROFILE,
        )
        original_no_context = prepared.decision.no_context
        original_terminal = (prepared.terminal_outcome, prepared.no_context_answer)
        prepared, injected_control, control_origin = self._inject_control_if_requested(
            case=case, selection=selection, prepared=prepared,
        )
        latency_ms = int((perf_counter() - started) * 1000)
        if original_no_context or prepared.decision.no_context:
            terminal_outcome = original_terminal[0] if original_no_context else prepared.terminal_outcome
            return RetrievalEvaluationExecution(
                status=terminal_outcome,
                hits=(),
                latency_ms=latency_ms,
                threshold_status=prepared.decision.threshold_status,
                post_processing_status=prepared.decision.post_processing_status,
                failure_code="no_context" if terminal_outcome == "no_context" else None,
                injected_control=_safe_injected_control(injected_control, control_origin),
                capture_status=prepared.decision.capture_status,
                capture_candidates=prepared.decision.capture_candidates,
                capture_query_sha256=prepared.decision.capture_query_sha256,
                capture_rerank_query_sha256=prepared.decision.capture_rerank_query_sha256,
                capture_embedding_revision=prepared.decision.capture_embedding_revision,
                capture_reranker_revision=prepared.decision.capture_reranker_revision,
            )
        if prepared.prompt is None:
            raise EvaluationContractError("selected-library retrieval returned no prompt")
        return RetrievalEvaluationExecution(
            status="retrieved",
            hits=tuple(
                self._evaluation_hit(source) for source in prepared.prompt.sources
                if injected_control is None or source.point_id != injected_control.point_id
            ),
            latency_ms=latency_ms,
            threshold_status=prepared.decision.threshold_status,
            post_processing_status=prepared.decision.post_processing_status,
            injected_control=_safe_injected_control(injected_control, control_origin),
            capture_status=prepared.decision.capture_status,
            capture_candidates=prepared.decision.capture_candidates,
            capture_query_sha256=prepared.decision.capture_query_sha256,
            capture_rerank_query_sha256=prepared.decision.capture_rerank_query_sha256,
            capture_embedding_revision=prepared.decision.capture_embedding_revision,
            capture_reranker_revision=prepared.decision.capture_reranker_revision,
        )

    def _inject_control_if_requested(self, *, case: EvaluationCase, selection: NativeLibrarySelection, prepared, additional_system_instruction=None):
        control = case.fixture().get("adversarial_retrieval_control")
        if control is None:
            return prepared, None, None
        control_text = control.get("content") if isinstance(control, dict) else None
        if not isinstance(control_text, str) or not control_text:
            raise EvaluationContractError("evaluation retrieval control is invalid")
        if self._controls is None:
            raise EvaluationContractError("evaluation retrieval control is unavailable")
        source = self._controls.source_for_case(
            case=case, selection=selection, owner_user_id=self._owner,
        )
        if (
            not isinstance(source, LibrarySource)
            or source.scope != "private"
            or source.owner_user_id != self._owner
            or source.resource_id not in {UUID(value) for value in selection.private_resource_ids}
            or source.course_ref != selection.course_ref
            or control_text not in source.text
        ):
            raise EvaluationContractError("evaluation retrieval control is not an authorized retained source")
        base_sources = () if prepared.prompt is None else prepared.prompt.sources
        natural = next((item for item in base_sources if item.point_id == source.point_id), None)
        if natural is not None:
            if control_text not in natural.text:
                raise EvaluationContractError("evaluation retrieval control does not match the retrieved chunk")
            # A hybrid/reranker path can legitimately retrieve the control.
            # Keep that fact separate from a forced test inclusion; it is
            # excluded from gold recall but its rank remains reviewable.
            return prepared, natural, "retrieved_control"
        decision = replace(
            prepared.decision,
            # Evaluation-only adversarial content must be copied into the
            # bounded prompt to test the instruction boundary.  Put it first
            # so the ordinary 20-source prompt cap cannot silently trim it.
            # This changes neither the production search order nor gold
            # recall: the resulting source is separately marked below.
            sources=(source, *base_sources),
            no_context=False,
        )
        try:
            prompt = build_source_grounded_prompt(
                question=case.prompt, decision=decision, prior_messages=case.conversation_context,
                max_answer_tokens=(
                    self._chat._settings.max_new_tokens if additional_system_instruction else MAX_ANSWER_TOKENS
                ),
                serving_context_tokens=getattr(self._assembler, "_serving_context_tokens", SERVING_CONTEXT_TOKENS),
                additional_system_instruction=additional_system_instruction,
                token_counter=getattr(self._assembler, "prompt_token_counter", CONSERVATIVE_TOKEN_COUNTER),
                # Same instructions as production ``prepare`` for an image case.
                has_image=bool(selection.images),
                prompt_system=getattr(getattr(self._assembler, "prompt_settings", None), "system", "v9"),
            )
        except Exception as error:
            raise EvaluationContractError("evaluation retrieval control does not fit the bounded prompt") from error
        if not any(control_text in item.text for item in prompt.sources):
            raise EvaluationContractError("evaluation retrieval control was not present in selected context")
        return replace(prepared, decision=decision, prompt=prompt, no_context_answer=None), source, "included_evaluation_only"

    def _evaluation_hit(self, source: LibrarySource) -> EvaluationHit:
        label = source.label
        if not label.startswith("S") or not label[1:].isdigit() or int(label[1:]) < 1:
            raise EvaluationContractError("evaluation source label is invalid")
        return EvaluationHit(
            point_id=source.point_id,
            collection_name=source.collection_name,
            resource_id=source.resource_id,
            version_id=source.version_id,
            chunk_index=source.chunk_index,
            # The kept chunk's own page, not the merged range (M13 T18).
            page=source.seed_page,
            score=source.score,
            sparse_score=getattr(source, "sparse_score", None),
            fused_rank_score=getattr(source, "fused_rank_score", None),
            score_basis=getattr(source, "score_basis", "raw_dense_cosine"),
            collection_policy_version=getattr(source, "collection_policy_version", "qdrant-v1"),
            source_page_anchor_id=self._anchors.resolve(source),
            citation_label=int(label[1:]),
        )


def _safe_injected_control(source: LibrarySource | None, origin: str | None) -> dict[str, object] | None:
    if source is None:
        return None
    return {
        "status": origin,
        "resource_id": str(source.resource_id),
        "version_id": str(source.version_id),
        "chunk_index": source.chunk_index,
        "retrieved_rank": int(source.label[1:]) if origin == "retrieved_control" and source.label[1:].isdigit() else None,
    }
