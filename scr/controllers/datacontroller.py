"""Private student-file commands and worker-side indexing helpers."""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from langchain_core.documents import Document

from scr.helper import (
    MAX_DOCUMENT_CHUNKS,
    MAX_EMBEDDING_BATCH_SIZE,
    MAX_EXTRACTED_CHARACTERS,
    MAX_IMAGE_BYTES,
    MAX_PDF_PAGES,
    MAX_UPLOAD_BYTES,
    QDRANT_PRIVATE_COLLECTION,
    _integer,
)
from scr.stores.access.backend_client import (
    ChatContext,
    FileCatalog,
    IngestionJobQueue,
    StudentAccessContext,
)
from scr.stores.documents.ingestion_graph import build_document_ingestion_graph
from scr.stores.documents.loader_router import DocumentLoaderRouter
from scr.stores.documents.token_count import count_tokens
from scr.stores.embeddings.EmbeddingInterface import EmbeddingInterface
from scr.stores.embeddings.embeddingprovidorfactory import create_embedding_provider
from scr.stores.llm.medmo_modal_client import MedMoModalClient, get_medmo_client
from scr.stores.vectordb.vectordbinterface import VectorDatabaseInterface
from scr.stores.vectordb.vectordbprovidorefactory import create_vector_database

from .basecontroller import BadRequest, DependencyUnavailable, DomainError, Forbidden, NotFound
from .contracts import JobSubmissionResult, PreparedIndex, UploadCommand, WebImportCommand


class DataController:
    """Private uploads only.

    HTTP routes call ``submit_*`` and return ``202``.  The durable host queue
    calls the ``prepare_*_index`` methods later, so Modal/Qdrant work never
    blocks a request thread.
    """

    image_extensions = {".png", ".jpg", ".jpeg", ".webp"}
    text_extensions = {".txt", ".md", ".csv", ".json", ".html", ".htm", ".xml"}
    office_extensions = {".docx", ".pptx", ".xlsx"}
    allowed_extensions = image_extensions | text_extensions | office_extensions | {".pdf"}

    def __init__(
        self,
        *,
        embedder: EmbeddingInterface | None = None,
        vector_database: VectorDatabaseInterface | None = None,
        medmo_client: MedMoModalClient | None = None,
    ) -> None:
        self._embedder = embedder
        self._vector_database = vector_database
        self._medmo_client = medmo_client
        self.loader_router = DocumentLoaderRouter()
        self.graph = build_document_ingestion_graph(loader_router=self.loader_router)

    @property
    def embedder(self) -> EmbeddingInterface:
        if self._embedder is None:
            self._embedder = create_embedding_provider()
        return self._embedder

    @property
    def vector_database(self) -> VectorDatabaseInterface:
        if self._vector_database is None:
            self._vector_database = create_vector_database()
        return self._vector_database

    @property
    def medmo_client(self) -> MedMoModalClient:
        if self._medmo_client is None:
            self._medmo_client = get_medmo_client()
        return self._medmo_client

    def submit_upload(
        self,
        *,
        access: StudentAccessContext,
        chat_context: ChatContext,
        file_catalog: FileCatalog,
        job_queue: IngestionJobQueue,
        command: UploadCommand,
    ) -> JobSubmissionResult:
        self._validate_chat(command.chat_id, chat_context)
        safe_name = self.validate_upload(
            filename=command.filename,
            content=command.content,
            content_type=command.content_type,
        )
        file_id = str(uuid4())
        job_id = str(uuid4())
        now = datetime.now(UTC).isoformat()
        record = {
            "file_id": file_id,
            "owner_user_id": access.user_id,
            "filename": safe_name,
            "token_count": 0,
            "storage_mode": "pending",
            "origin_chat_id": chat_context.chat_id,
            "created_at": now,
            "status": "pending",
            "source_size_bytes": len(command.content),
            "content_type": command.content_type,
            "extracted_text_reference": None,
            "job_id": job_id,
        }
        self._create_pending(file_catalog, access, record)
        try:
            file_catalog.store_private_source(
                access=access,
                file_id=file_id,
                content=command.content,
                content_type=command.content_type,
            )
        except Exception as error:
            self._mark_source_failed(file_catalog, access, file_id)
            raise DependencyUnavailable("Could not persist the uploaded file") from error
        self._submit_or_mark_failed(
            file_catalog=file_catalog,
            access=access,
            file_id=file_id,
            job_queue=job_queue,
            job_id=job_id,
            payload={
                "job_type": "private_upload",
                "file_id": file_id,
                "owner_user_id": access.user_id,
                "chat_id": chat_context.chat_id,
                "filename": safe_name,
            },
        )
        return JobSubmissionResult(job_id=job_id, subject_id=file_id)

    def submit_web(
        self,
        *,
        access: StudentAccessContext,
        chat_context: ChatContext,
        file_catalog: FileCatalog,
        job_queue: IngestionJobQueue,
        command: WebImportCommand,
    ) -> JobSubmissionResult:
        self._validate_chat(command.chat_id, chat_context)
        self.loader_router.validate_public_http_url(command.url)
        file_id = str(uuid4())
        job_id = str(uuid4())
        now = datetime.now(UTC).isoformat()
        record = {
            "file_id": file_id,
            "owner_user_id": access.user_id,
            "filename": command.url,
            "token_count": 0,
            "storage_mode": "pending",
            "origin_chat_id": chat_context.chat_id,
            "created_at": now,
            "status": "pending",
            "source_size_bytes": 0,
            "content_type": "text/html",
            "job_id": job_id,
        }
        self._create_pending(file_catalog, access, record)
        try:
            file_catalog.store_private_source(
                access=access, file_id=file_id, url=command.url, content_type="text/html"
            )
        except Exception as error:
            self._mark_source_failed(file_catalog, access, file_id)
            raise DependencyUnavailable("Could not persist the web source") from error
        self._submit_or_mark_failed(
            file_catalog=file_catalog,
            access=access,
            file_id=file_id,
            job_queue=job_queue,
            job_id=job_id,
            payload={
                "job_type": "private_web",
                "file_id": file_id,
                "owner_user_id": access.user_id,
                "chat_id": chat_context.chat_id,
            },
        )
        return JobSubmissionResult(job_id=job_id, subject_id=file_id)

    def list_files(
        self, *, access: StudentAccessContext, file_catalog: FileCatalog, cursor: str | None, limit: int
    ) -> dict[str, Any]:
        try:
            return file_catalog.list_my_files(access=access, cursor=cursor, limit=limit)
        except DomainError:
            raise
        except Exception as error:
            raise DependencyUnavailable("Could not list private files") from error

    def delete_file(
        self, *, access: StudentAccessContext, file_catalog: FileCatalog, file_id: str
    ) -> None:
        # The catalog is authoritative for ownership; vectors use the same
        # owner+file filter as a second isolation boundary.
        records = file_catalog.resolve_private_files(access=access, file_ids=[file_id])
        if len(records) != 1:
            raise NotFound("Private file was not found")
        try:
            self.vector_database.delete_by_filter(
                collection_name=QDRANT_PRIVATE_COLLECTION,
                filters={"owner_user_id": access.user_id, "file_id": file_id},
            )
            file_catalog.delete_private_file(access=access, file_id=file_id)
        except (BadRequest, Forbidden, NotFound):
            raise
        except Exception as error:
            raise DependencyUnavailable("Could not delete the file vectors") from error

    def reindex_file(
        self,
        *,
        access: StudentAccessContext,
        file_catalog: FileCatalog,
        job_queue: IngestionJobQueue,
        file_id: str,
    ) -> JobSubmissionResult:
        records = file_catalog.resolve_private_files(access=access, file_ids=[file_id])
        if len(records) != 1:
            raise NotFound("Private file was not found")
        job_id = str(uuid4())
        self._set_status(
            file_catalog, access, file_id, "pending", updates={"job_id": job_id}
        )
        self._submit_or_mark_failed(
            file_catalog=file_catalog,
            access=access,
            file_id=file_id,
            job_queue=job_queue,
            job_id=job_id,
            # The parent worker loads the durable source/object-storage reference
            # from its catalog; arbitrary client data is never accepted for retry.
            payload={
                "job_type": "private_reindex",
                "file_id": file_id,
                "owner_user_id": access.user_id,
                "chat_id": str(self._record_value(records[0], "origin_chat_id") or ""),
                "filename": str(self._record_value(records[0], "filename") or ""),
                "content_type": self._record_value(records[0], "content_type"),
            },
        )
        return JobSubmissionResult(job_id=job_id, subject_id=file_id)

    def prepare_private_upload_index(
        self,
        *,
        access: StudentAccessContext,
        file_id: str,
        chat_id: str,
        filename: str,
        content: bytes,
        content_type: str | None,
        on_stage: Callable[[str], None] | None = None,
    ) -> PreparedIndex:
        if on_stage:
            on_stage("extracting")
        documents, chunks, safe_name, input_kind = self._load_upload(
            filename=filename, content=content, content_type=content_type
        )
        if on_stage:
            on_stage("chunking")
        return self._prepare_private_index(
            access=access,
            file_id=file_id,
            chat_id=chat_id,
            filename=safe_name,
            documents=documents,
            chunks=chunks,
            input_kind=input_kind,
            source_size_bytes=len(content),
            on_stage=on_stage,
        )

    def prepare_private_web_index(
        self,
        *,
        access: StudentAccessContext,
        file_id: str,
        chat_id: str,
        url: str,
        on_stage: Callable[[str], None] | None = None,
    ) -> PreparedIndex:
        self.loader_router.validate_public_http_url(url)
        if on_stage:
            on_stage("extracting")
        result = self.graph.invoke(
            {"source": url, "requested_kind": "auto", "content_type": None}
        )
        if on_stage:
            on_stage("chunking")
        return self._prepare_private_index(
            access=access,
            file_id=file_id,
            chat_id=chat_id,
            filename=url,
            documents=result["normalized_documents"],
            chunks=result["chunks"],
            input_kind=result["input_kind"],
            source_size_bytes=0,
            on_stage=on_stage,
        )

    def prepare_academic_resource_index(
        self,
        *,
        resource_type: str,
        resource_id: str,
        course_offering_id: str,
        title: str,
        published: bool,
        filename: str,
        content: bytes,
        content_type: str | None,
        exam_id: str | None,
        on_stage: Callable[[str], None] | None = None,
    ) -> PreparedIndex:
        """Prepare vectors for a trusted admin resource without committing them."""
        from scr.helper import QDRANT_EXAMS_COLLECTION, QDRANT_MATERIALS_COLLECTION

        if resource_type not in {"course_material", "exam_question"}:
            raise BadRequest("resource_type must be course_material or exam_question")
        if on_stage:
            on_stage("extracting")
        documents, chunks, safe_name, input_kind = self._load_upload(
            filename=filename, content=content, content_type=content_type
        )
        if on_stage:
            on_stage("chunking")
        full_text = self._join_documents(documents)
        self._validate_extracted_text(full_text)
        if len(chunks) > MAX_DOCUMENT_CHUNKS:
            raise BadRequest("Extracted document exceeds MAX_DOCUMENT_CHUNKS")
        metadata = {
            "resource_type": resource_type,
            "resource_id": resource_id,
            "course_offering_id": course_offering_id,
            "published": published,
            "exam_id": exam_id if resource_type == "exam_question" else None,
            "upload_timestamp": datetime.now(UTC).isoformat(),
            "source": {"title": title, "filename": safe_name, "input_kind": input_kind},
        }
        return PreparedIndex(
            collection_name=(
                QDRANT_MATERIALS_COLLECTION
                if resource_type == "course_material"
                else QDRANT_EXAMS_COLLECTION
            ),
            points=self._chunk_points_with_stage(chunks=chunks, metadata=metadata, on_stage=on_stage),
            token_count=count_tokens(full_text),
            storage_mode="chunked_vector",
            extracted_text=None,
            input_kind=input_kind,
            source_size_bytes=len(content),
        )

    def _prepare_private_index(
        self,
        *,
        access: StudentAccessContext,
        file_id: str,
        chat_id: str,
        filename: str,
        documents: list[Document],
        chunks: list[Document],
        input_kind: str,
        source_size_bytes: int,
        on_stage: Callable[[str], None] | None = None,
    ) -> PreparedIndex:
        full_text = self._join_documents(documents)
        self._validate_extracted_text(full_text)
        token_count = count_tokens(full_text)
        threshold = _integer("FULL_TEXT_TOKEN_THRESHOLD", 8_000)
        metadata = {
            "resource_type": "private_upload",
            "owner_user_id": access.user_id,
            "file_id": file_id,
            "origin_chat_id": chat_id,
            "upload_timestamp": datetime.now(UTC).isoformat(),
            "source": {"filename": filename, "input_kind": input_kind},
        }
        if token_count <= threshold:
            if on_stage:
                on_stage("embedding")
            points = self._text_points(
                texts=[full_text], metadata={**metadata, "storage_mode": "hybrid_full_text"}
            )
            return PreparedIndex(
                collection_name=QDRANT_PRIVATE_COLLECTION,
                points=points,
                token_count=token_count,
                storage_mode="hybrid_full_text",
                extracted_text=full_text,
                input_kind=input_kind,
                source_size_bytes=source_size_bytes,
            )
        if len(chunks) > MAX_DOCUMENT_CHUNKS:
            raise BadRequest("Extracted document exceeds MAX_DOCUMENT_CHUNKS")
        if on_stage:
            on_stage("embedding")
        points = self._chunk_points(
            chunks=chunks, metadata={**metadata, "storage_mode": "chunked_vector"}
        )
        return PreparedIndex(
            collection_name=QDRANT_PRIVATE_COLLECTION,
            points=points,
            token_count=token_count,
            storage_mode="chunked_vector",
            extracted_text=None,
            input_kind=input_kind,
            source_size_bytes=source_size_bytes,
        )

    def _load_upload(
        self, *, filename: str, content: bytes, content_type: str | None
    ) -> tuple[list[Document], list[Document], str, str]:
        safe_name = self.validate_upload(
            filename=filename, content=content, content_type=content_type
        )
        suffix = Path(safe_name).suffix.lower()
        with tempfile.TemporaryDirectory(prefix="rag-upload-") as directory:
            path = Path(directory) / safe_name
            if suffix in self.image_extensions:
                extracted = self.medmo_client.image_to_text(
                    image_bytes=content, filename=safe_name
                )
                if not isinstance(extracted, str):
                    raise DependencyUnavailable("Image extraction did not return text")
                path = Path(directory) / f"{safe_name}.txt"
                path.write_text(extracted, encoding="utf-8")
                content_type = "text/plain"
            else:
                path.write_bytes(content)
                if suffix == ".pdf":
                    self._validate_pdf_page_count(path)
            result = self.graph.invoke(
                {
                    "source": str(path),
                    "content_type": content_type,
                    "requested_kind": "auto",
                }
            )
        return (
            result["normalized_documents"],
            result["chunks"],
            safe_name,
            result["input_kind"],
        )

    def validate_upload(
        self, *, filename: str, content: bytes, content_type: str | None
    ) -> str:
        if not content:
            raise BadRequest("Uploaded file is empty")
        if len(content) > MAX_UPLOAD_BYTES:
            raise BadRequest("Uploaded file exceeds MAX_UPLOAD_BYTES")
        if "\x00" in filename:
            raise BadRequest("Filename cannot contain null bytes")
        # Browsers may provide either Windows or POSIX filenames.
        safe_name = Path((filename or "upload").replace("\\", "/")).name
        suffix = Path(safe_name).suffix.lower()
        if suffix not in self.allowed_extensions:
            raise BadRequest("This file type is not supported")
        if suffix in self.image_extensions and len(content) > MAX_IMAGE_BYTES:
            raise BadRequest("Image exceeds MAX_IMAGE_BYTES")
        self._validate_magic_bytes(suffix, content, content_type)
        return safe_name

    @staticmethod
    def _validate_magic_bytes(suffix: str, content: bytes, content_type: str | None) -> None:
        signatures: dict[str, tuple[bytes, ...]] = {
            ".pdf": (b"%PDF-",),
            ".png": (b"\x89PNG\r\n\x1a\n",),
            ".jpg": (b"\xff\xd8\xff",),
            ".jpeg": (b"\xff\xd8\xff",),
        }
        if suffix == ".webp":
            valid = len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
            if not valid:
                raise BadRequest("File signature does not match .webp")
            return
        if suffix in {".docx", ".pptx", ".xlsx"}:
            if not content.startswith(b"PK\x03\x04"):
                raise BadRequest("File signature does not match an Office Open XML document")
            return
        expected = signatures.get(suffix)
        if expected and not any(content.startswith(prefix) for prefix in expected):
            raise BadRequest(f"File signature does not match {suffix}")
        if suffix in DataController.text_extensions:
            try:
                content.decode("utf-8")
            except UnicodeDecodeError as error:
                raise BadRequest("Text uploads must be UTF-8 encoded") from error
            if b"\x00" in content:
                raise BadRequest("Text uploads cannot contain null bytes")
        if content_type and content_type.lower().startswith("image/") and suffix not in DataController.image_extensions:
            raise BadRequest("Declared image MIME type does not match the filename")

    def _validate_extracted_text(self, text: str) -> None:
        if not text.strip():
            raise BadRequest("No indexable text was extracted from the document")
        if len(text) > MAX_EXTRACTED_CHARACTERS:
            raise BadRequest("Extracted document exceeds MAX_EXTRACTED_CHARACTERS")

    @staticmethod
    def _validate_pdf_page_count(path: Path) -> None:
        try:
            from pypdf import PdfReader

            if len(PdfReader(str(path)).pages) > MAX_PDF_PAGES:
                raise BadRequest("PDF exceeds MAX_PDF_PAGES")
        except BadRequest:
            raise
        except Exception as error:
            raise BadRequest("PDF could not be read safely") from error

    @staticmethod
    def _join_documents(documents: list[Document]) -> str:
        return "\n\n".join(document.page_content for document in documents)

    def _text_points(
        self, *, texts: list[str], metadata: dict[str, object]
    ) -> list[tuple[str, list[float], dict[str, object]]]:
        vectors = self._embed_in_batches(texts)
        return [
            (str(uuid4()), vector, {"text": text, **metadata})
            for text, vector in zip(texts, vectors, strict=True)
        ]

    def _chunk_points(
        self, *, chunks: list[Document], metadata: dict[str, object]
    ) -> list[tuple[str, list[float], dict[str, object]]]:
        texts = [chunk.page_content for chunk in chunks]
        vectors = self._embed_in_batches(texts)
        points: list[tuple[str, list[float], dict[str, object]]] = []
        for index, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True)):
            source = {**dict(metadata["source"]), "chunk_index": index, **chunk.metadata}
            points.append(
                (str(uuid4()), vector, {"text": chunk.page_content, **metadata, "source": source})
            )
        return points

    def _chunk_points_with_stage(
        self,
        *,
        chunks: list[Document],
        metadata: dict[str, object],
        on_stage: Callable[[str], None] | None,
    ) -> list[tuple[str, list[float], dict[str, object]]]:
        if on_stage:
            on_stage("embedding")
        return self._chunk_points(chunks=chunks, metadata=metadata)

    def _embed_in_batches(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        batch_size = max(1, MAX_EMBEDDING_BATCH_SIZE)
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            embedded = self.embedder.embed_texts(batch)
            if len(embedded) != len(batch):
                raise DependencyUnavailable("Embedding provider returned an unexpected vector count")
            vectors.extend(embedded)
        return vectors

    @staticmethod
    def _validate_chat(chat_id: str, chat_context: ChatContext) -> None:
        if chat_id != chat_context.chat_id:
            raise Forbidden("The supplied chat does not match the validated chat context")

    @staticmethod
    def _record_value(record: object, field_name: str) -> Any:
        if isinstance(record, dict):
            return record.get(field_name)
        return getattr(record, field_name, None)

    @staticmethod
    def _create_pending(file_catalog: FileCatalog, access: StudentAccessContext, record: dict[str, Any]) -> None:
        try:
            file_catalog.create_pending_private_file(access=access, record=record)
        except AttributeError as error:
            raise DependencyUnavailable("The parent file catalog does not support pending records") from error
        except DomainError:
            raise
        except Exception as error:
            raise DependencyUnavailable("Could not create the private-file catalog record") from error

    @staticmethod
    def _mark_source_failed(
        file_catalog: FileCatalog, access: StudentAccessContext, file_id: str
    ) -> None:
        try:
            DataController._set_status(
                file_catalog, access, file_id, "failed", error_code="source_storage_failed"
            )
        except Exception:
            # Preserve the original source-storage error if the catalog is down too.
            pass

    @staticmethod
    def _set_status(
        file_catalog: FileCatalog,
        access: StudentAccessContext,
        file_id: str,
        status: str,
        *,
        error_code: str | None = None,
        updates: dict[str, Any] | None = None,
    ) -> None:
        file_catalog.set_private_file_status(
            access=access,
            file_id=file_id,
            status=status,
            error_code=error_code,
            updates=updates,
        )

    def _submit_or_mark_failed(
        self,
        *,
        file_catalog: FileCatalog,
        access: StudentAccessContext,
        file_id: str,
        job_queue: IngestionJobQueue,
        job_id: str,
        payload: dict[str, Any],
    ) -> None:
        try:
            job_queue.submit(job_id=job_id, payload={"job_id": job_id, **payload})
        except Exception as error:
            try:
                self._set_status(file_catalog, access, file_id, "failed", error_code="queue_unavailable")
            except Exception:
                pass
            raise DependencyUnavailable("Could not submit the ingestion job") from error
