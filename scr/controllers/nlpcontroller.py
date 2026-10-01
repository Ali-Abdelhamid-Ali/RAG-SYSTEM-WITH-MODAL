"""Trusted-context generation controller; no FastAPI schema imports."""

from __future__ import annotations

import base64
import binascii
import json
from threading import BoundedSemaphore
from typing import Any
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from scr.helper import DIRECT_SELECTED_TEXT_TOKEN_BUDGET, MAX_IMAGE_BYTES, _integer
from scr.stores.Orchestration.graph import PromptBudgetError, build_rag_graph
from scr.stores.access.backend_client import ChatContext, FileCatalog, StudentAccessContext
from scr.stores.documents.token_count import count_tokens
from scr.stores.llm.medmo_modal_client import MedMoInputError
from scr.stores.Orchestration.retrieval_telemetry import RetrievalAnalyticsContext
from scr.stores.llm.rag_telemetry import TrustedRagModelCall

from .basecontroller import BadRequest, DependencyUnavailable, DomainError, Forbidden
from .contracts import GenerateCommand, GenerationResult


class NLPController:
    """Application-scoped pipeline using parent-validated user/chat information.

    Reuse one controller per API worker, as ``initialize_rag_services`` does;
    the admission limit bounds retrieval GPUs as well as generation requests.
    """

    def __init__(
        self,
        *,
        graph: Any | None = None,
        use_development_memory: bool = False,
        retrieval_recorder: Any | None = None,
        model_telemetry_adapter: Any | None = None,
    ) -> None:
        self._use_development_memory = use_development_memory
        self._admission = BoundedSemaphore(_integer("RAG_MAX_INFLIGHT_REQUESTS", 8))
        self._retrieval_recorder = retrieval_recorder
        self._model_telemetry_adapter = model_telemetry_adapter
        self.graph = graph or build_rag_graph(
            use_development_memory=use_development_memory,
            model_telemetry_adapter=model_telemetry_adapter,
        )

    @staticmethod
    def _decode_image(value: str | None) -> bytes | None:
        if not value:
            return None
        encoded = value.split(",", 1)[1] if value.startswith("data:") and "," in value else value
        if len(encoded) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
            raise BadRequest("image exceeds MAX_IMAGE_BYTES")
        try:
            image_bytes = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as error:
            raise BadRequest("image_base64 must be valid base64 data") from error
        if not image_bytes:
            raise BadRequest("image_base64 cannot be empty")
        if len(image_bytes) > MAX_IMAGE_BYTES:
            raise BadRequest("image exceeds MAX_IMAGE_BYTES")
        is_png = image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        is_jpeg = image_bytes.startswith(b"\xff\xd8\xff")
        is_webp = len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP"
        if not (is_png or is_jpeg or is_webp):
            raise BadRequest("image_base64 must contain a PNG, JPEG, or WebP image")
        return image_bytes

    def _selected_full_texts(
        self,
        *,
        access: StudentAccessContext,
        file_catalog: FileCatalog,
        file_ids: list[str] | None,
    ) -> tuple[list[dict[str, str]], list[str]]:
        if not file_ids:
            return [], []
        try:
            records = file_catalog.resolve_private_files(access=access, file_ids=file_ids)
        except DomainError:
            raise
        except Exception as error:
            raise DependencyUnavailable("Could not resolve selected private files") from error
        by_id = {self._value(record, "file_id"): record for record in records}
        if set(by_id) != set(file_ids):
            # Catalog resolution is ownership-scoped. A missing id therefore
            # means the student cannot select it, not that it may be searched.
            raise Forbidden("One or more selected files are unavailable")
        selected: list[dict[str, str]] = []
        omitted: list[str] = []
        used_tokens = 0
        for file_id in file_ids:
            record = by_id[file_id]
            status = self._value(record, "status")
            storage_mode = self._value(record, "storage_mode")
            extracted_text = self._value(record, "extracted_text")
            if status != "ready" or storage_mode != "hybrid_full_text":
                omitted.append(file_id)
                continue
            if not isinstance(extracted_text, str):
                try:
                    extracted_text = file_catalog.load_private_extracted_text(
                        access=access, file_id=file_id
                    )
                except Exception as error:
                    raise DependencyUnavailable(
                        "Selected short file is missing persistent extracted text"
                    ) from error
            if not isinstance(extracted_text, str) or not extracted_text.strip():
                raise DependencyUnavailable("Selected short file is missing persistent extracted text")
            tokens = count_tokens(extracted_text)
            if used_tokens + tokens > DIRECT_SELECTED_TEXT_TOKEN_BUDGET:
                omitted.append(file_id)
                continue
            selected.append(
                {
                    "file_id": file_id,
                    "filename": str(self._value(record, "filename") or file_id),
                    "text": extracted_text,
                }
            )
            used_tokens += tokens
        return selected, omitted

    def answer(
        self,
        *,
        command: GenerateCommand,
        access: StudentAccessContext,
        chat_context: ChatContext,
        file_catalog: FileCatalog,
    ) -> GenerationResult:
        # Admission precedes decoding, catalog resolution, embedding and rerank.
        # Waiting here would tie up the API thread pool and still allow paid
        # retrieval work for requests that cannot reach generation promptly.
        if not self._admission.acquire(blocking=False):
            raise DependencyUnavailable("RAG request capacity is busy; retry shortly")
        try:
            return self._answer_admitted(
                command=command, access=access, chat_context=chat_context, file_catalog=file_catalog
            )
        finally:
            self._admission.release()

    def _answer_admitted(
        self,
        *,
        command: GenerateCommand,
        access: StudentAccessContext,
        chat_context: ChatContext,
        file_catalog: FileCatalog,
    ) -> GenerationResult:
        if command.chat_id != chat_context.chat_id:
            raise Forbidden("The supplied chat does not match the validated chat context")
        image_bytes = self._decode_image(command.image_base64)
        if not (command.text and command.text.strip()) and image_bytes is None:
            raise BadRequest("Provide text, image_base64, or both")
        if command.include_private_uploads:
            direct_contexts, omitted_selected_files = self._selected_full_texts(
                access=access, file_catalog=file_catalog, file_ids=command.private_file_ids
            )
        else:
            # A false private flag is absolute: it disables selected full-text
            # injection as well as the private collection search in the graph.
            direct_contexts = []
            omitted_selected_files = list(command.private_file_ids or [])

        messages = self._trusted_messages(chat_context)
        user_content = command.text.strip() if command.text and command.text.strip() else "[User attached an image]"
        messages.append(HumanMessage(content=user_content))
        state = {
            "user_id": access.user_id,
            "thread_id": chat_context.chat_id,
            "access_context": access,
            "text": command.text.strip() if command.text and command.text.strip() else None,
            "image_bytes": image_bytes,
            "image_filename": command.image_filename,
            "use_rag": True,
            "include_private_uploads": command.include_private_uploads,
            "private_file_ids": command.private_file_ids if command.include_private_uploads else None,
            "direct_contexts": direct_contexts,
            "profile": dict(chat_context.preferences),
            "messages": messages,
        }
        # RAG callers may use non-SQL chat identifiers. Attach telemetry only
        # when the parent supplied both a canonical owned chat UUID and the
        # already-persisted user source UUID. The controller never derives a
        # source identity from request text or a client-provided owner.
        if self._retrieval_recorder is not None:
            try:
                analytics_chat_id = UUID(chat_context.chat_id)
            except (TypeError, ValueError):
                analytics_chat_id = None
            source_message_id = chat_context.question_message_id
            if (
                analytics_chat_id is not None
                and isinstance(source_message_id, UUID)
                and self._model_telemetry_adapter is not None
            ):
                run_id = uuid4()
                state["rag_model_telemetry_call"] = TrustedRagModelCall(
                    owner=access,
                    chat_id=analytics_chat_id,
                    question_message_id=source_message_id,
                    run_id=run_id,
                )
                state["retrieval_analytics_context"] = RetrievalAnalyticsContext(
                    owner=access,
                    chat_id=analytics_chat_id,
                    retrieval_request_id=uuid4(),
                    query_message_id=source_message_id,
                    model_run_id=run_id,
                )
                state["retrieval_recorder"] = self._retrieval_recorder
        try:
            invoke_kwargs = (
                {"config": {"configurable": {"thread_id": json.dumps(
                    [access.user_id, chat_context.chat_id], separators=(",", ":")
                )}}}
                if self._use_development_memory
                else {}
            )
            result = self.graph.invoke(state, **invoke_kwargs)
        except (BadRequest, Forbidden):
            raise
        except (PromptBudgetError, MedMoInputError) as error:
            raise BadRequest(str(error)) from error
        except Exception as error:
            raise DependencyUnavailable("RAG retrieval or MedMo generation is unavailable") from error
        counts = result.get("source_counts", {})
        sources = list(result.get("retrieved_sources", []))
        fully_injected_direct_ids = [
            str(source["file_id"])
            for source in sources
            if source.get("direct_selected_file") and not source.get("prompt_truncated")
        ]
        requested_direct_ids = [item["file_id"] for item in direct_contexts]
        omitted_selected_files = list(
            dict.fromkeys(
                omitted_selected_files
                + [file_id for file_id in requested_direct_ids if file_id not in fully_injected_direct_ids]
            )
        )
        return GenerationResult(
            answer=str(result["answer"]),
            chat_id=chat_context.chat_id,
            used_rag=bool(sources),
            retrieved_sources=sources,
            private_chunks=int(counts.get("private_chunks", 0)),
            material_chunks=int(counts.get("material_chunks", 0)),
            exam_chunks=int(counts.get("exam_chunks", 0)),
            selected_full_files=fully_injected_direct_ids,
            omitted_selected_files=omitted_selected_files,
        )

    @staticmethod
    def _trusted_messages(chat_context: ChatContext) -> list[HumanMessage | AIMessage | SystemMessage]:
        messages: list[HumanMessage | AIMessage | SystemMessage] = []
        if chat_context.summary and chat_context.summary.strip():
            messages.append(SystemMessage(content=f"Conversation summary: {chat_context.summary.strip()}"))
        for item in chat_context.history:
            if item.role in {"user", "human"}:
                messages.append(HumanMessage(content=item.content))
            elif item.role in {"assistant", "ai"}:
                messages.append(AIMessage(content=item.content))
        return messages

    @staticmethod
    def _value(record: object, field_name: str) -> Any:
        if isinstance(record, dict):
            return record.get(field_name)
        return getattr(record, field_name, None)
