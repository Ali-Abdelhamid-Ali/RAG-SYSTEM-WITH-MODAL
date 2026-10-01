"""Durable ingestion-job status, retry, and worker lifecycle orchestration."""

from __future__ import annotations

from time import perf_counter
from typing import Any

from scr.helper import QDRANT_EXAMS_COLLECTION, QDRANT_MATERIALS_COLLECTION, QDRANT_PRIVATE_COLLECTION
from scr.observability import log_metric
from scr.stores.access.backend_client import (
    FileCatalog,
    IngestionJob,
    IngestionJobQueue,
    ResourceCatalog,
    StudentAccessContext,
)

from .basecontroller import BadRequest, DependencyUnavailable, DomainError
from .datacontroller import DataController


class ProcessController:
    """Coordinates pending → extracting → chunking → embedding → indexing → ready.

    The parent application's durable worker calls ``execute_job``.  HTTP routes
    only ask its queue for status or a retry, so they never run Modal or Qdrant.
    """

    def __init__(self, *, data_controller: DataController | None = None) -> None:
        self.data_controller = data_controller or DataController()

    def get_status(
        self, *, access: StudentAccessContext, job_queue: IngestionJobQueue, job_id: str
    ) -> IngestionJob | dict[str, Any]:
        try:
            return job_queue.get(job_id=job_id, access=access)
        except DomainError:
            raise
        except Exception as error:
            raise DependencyUnavailable("Could not retrieve ingestion job status") from error

    def retry(
        self, *, access: StudentAccessContext, job_queue: IngestionJobQueue, job_id: str
    ) -> IngestionJob | dict[str, Any]:
        try:
            return job_queue.retry(job_id=job_id, access=access)
        except DomainError:
            raise
        except Exception as error:
            raise DependencyUnavailable("Could not retry the ingestion job") from error

    def execute_job(
        self,
        *,
        payload: dict[str, Any],
        file_catalog: FileCatalog,
        resource_catalog: ResourceCatalog,
    ) -> None:
        """Execute one trusted queue payload; intended for a parent worker only.

        The worker loads original bytes or a URL through the trusted catalog
        source port. It never accepts arbitrary frontend data. The parent queue
        must serialize jobs and mutations for each file/resource (including
        reindex, publication and deletion); catalog and Qdrant writes are not a
        distributed transaction.
        """
        job_type = payload.get("job_type")
        if job_type in {"private_upload", "private_web", "private_reindex"}:
            self._execute_private(payload=payload, file_catalog=file_catalog)
            return
        if job_type in {"academic_resource", "academic_reindex"}:
            self._execute_resource(payload=payload, resource_catalog=resource_catalog)
            return
        raise BadRequest("Unknown ingestion job type")

    def _execute_private(self, *, payload: dict[str, Any], file_catalog: FileCatalog) -> None:
        file_id = self._required(payload, "file_id")
        owner_user_id = self._required(payload, "owner_user_id")
        access = StudentAccessContext(user_id=owner_user_id, role="student", course_offering_ids=())

        started = perf_counter()
        stage_started = started
        previous_stage = "pending"

        def stage(status: str) -> None:
            nonlocal stage_started, previous_stage
            log_metric(
                "ingestion_stage",
                subject_type="private_file",
                stage=previous_stage,
                duration_ms=int((perf_counter() - stage_started) * 1000),
            )
            file_catalog.set_private_file_status(
                access=access, file_id=file_id, status=status
            )
            previous_stage = status
            stage_started = perf_counter()

        try:
            source = file_catalog.load_private_source(access=access, file_id=file_id)
            working_payload = {**payload, **source}
            if working_payload.get("url"):
                prepared = self.data_controller.prepare_private_web_index(
                    access=access,
                    file_id=file_id,
                    chat_id=self._required(working_payload, "chat_id"),
                    url=self._required(working_payload, "url"),
                    on_stage=stage,
                )
            else:
                content = working_payload.get("content")
                if not isinstance(content, bytes):
                    raise BadRequest("The durable worker did not provide source bytes")
                prepared = self.data_controller.prepare_private_upload_index(
                    access=access,
                    file_id=file_id,
                    chat_id=self._required(working_payload, "chat_id"),
                    filename=self._required(working_payload, "filename"),
                    content=content,
                    content_type=working_payload.get("content_type"),
                    on_stage=stage,
                )
            stage("indexing")
            # Replace the entire subject: each extraction may produce a different
            # number of chunks and random point ids, so upsert alone leaks stale
            # chunks and duplicates into subsequent retrievals/retried jobs.
            self.data_controller.vector_database.delete_by_filter(
                collection_name=QDRANT_PRIVATE_COLLECTION,
                filters={"owner_user_id": access.user_id, "file_id": file_id},
            )
            self.data_controller.vector_database.upsert(
                collection_name=prepared.collection_name, points=prepared.points
            )
            updates = {
                "token_count": prepared.token_count,
                "storage_mode": prepared.storage_mode,
                "source_size_bytes": prepared.source_size_bytes,
                "input_kind": prepared.input_kind,
            }
            if prepared.extracted_text is not None:
                updates["extracted_text_reference"] = file_catalog.store_private_extracted_text(
                    access=access, file_id=file_id, text=prepared.extracted_text
                )
            else:
                updates["extracted_text_reference"] = None
            file_catalog.set_private_file_status(
                access=access,
                file_id=file_id,
                status="ready",
                updates=updates,
            )
            log_metric(
                "ingestion_completed",
                subject_type="private_file",
                duration_ms=int((perf_counter() - started) * 1000),
                status="ready",
            )
        except Exception as error:
            self._cleanup_private(access=access, file_id=file_id)
            self._safe_private_failure(file_catalog, access, file_id, error)
            log_metric(
                "ingestion_failed",
                subject_type="private_file",
                stage=previous_stage,
                duration_ms=int((perf_counter() - started) * 1000),
                error_code=self._safe_error_code(error),
            )
            raise

    def _execute_resource(
        self, *, payload: dict[str, Any], resource_catalog: ResourceCatalog
    ) -> None:
        resource_id = self._required(payload, "resource_id")
        access = StudentAccessContext(user_id="rag-worker", role="admin", course_offering_ids=())

        started = perf_counter()
        stage_started = started
        previous_stage = "pending"

        def stage(status: str) -> None:
            nonlocal stage_started, previous_stage
            log_metric(
                "ingestion_stage",
                subject_type="academic_resource",
                stage=previous_stage,
                duration_ms=int((perf_counter() - stage_started) * 1000),
            )
            resource_catalog.set_resource_status(
                access=access, resource_id=resource_id, status=status
            )
            previous_stage = status
            stage_started = perf_counter()

        try:
            source = resource_catalog.load_resource_source(access=access, resource_id=resource_id)
            working_payload = {**payload, **source}
            content = working_payload.get("content")
            if not isinstance(content, bytes):
                raise BadRequest("The durable worker did not provide source bytes")
            prepared = self.data_controller.prepare_academic_resource_index(
                resource_type=self._required(working_payload, "resource_type"),
                resource_id=resource_id,
                course_offering_id=self._required(working_payload, "course_offering_id"),
                title=self._required(working_payload, "title"),
                published=bool(working_payload.get("published", False)),
                filename=self._required(working_payload, "filename"),
                content=content,
                content_type=working_payload.get("content_type"),
                exam_id=working_payload.get("exam_id"),
                on_stage=stage,
            )
            stage("indexing")
            # Publication may have changed while the job was waiting/embedding.
            # Queue payloads are snapshots, never the authoritative visibility.
            current = resource_catalog.get_resource(access=access, resource_id=resource_id)
            published = bool(self._value(current, "published"))
            points = [
                (point_id, vector, {**metadata, "published": published})
                for point_id, vector, metadata in prepared.points
            ]
            self.data_controller.vector_database.delete_by_filter(
                collection_name=prepared.collection_name, filters={"resource_id": resource_id}
            )
            self.data_controller.vector_database.upsert(
                collection_name=prepared.collection_name, points=points
            )
            resource_catalog.set_resource_status(
                access=access,
                resource_id=resource_id,
                status="ready",
                updates={
                    "token_count": prepared.token_count,
                    "storage_mode": prepared.storage_mode,
                    "source_size_bytes": prepared.source_size_bytes,
                    "input_kind": prepared.input_kind,
                },
            )
            log_metric(
                "ingestion_completed",
                subject_type="academic_resource",
                duration_ms=int((perf_counter() - started) * 1000),
                status="ready",
            )
        except Exception as error:
            self._cleanup_resource(payload=payload, resource_id=resource_id)
            self._safe_resource_failure(resource_catalog, access, resource_id, error)
            log_metric(
                "ingestion_failed",
                subject_type="academic_resource",
                stage=previous_stage,
                duration_ms=int((perf_counter() - started) * 1000),
                error_code=self._safe_error_code(error),
            )
            raise

    def _cleanup_private(self, *, access: StudentAccessContext, file_id: str) -> None:
        try:
            self.data_controller.vector_database.delete_by_filter(
                collection_name=QDRANT_PRIVATE_COLLECTION,
                filters={"owner_user_id": access.user_id, "file_id": file_id},
            )
        except Exception:
            # The failed catalog state remains visible to the parent, which can
            # schedule a later cleanup attempt without exposing vector details.
            pass

    def _cleanup_resource(self, *, payload: dict[str, Any], resource_id: str) -> None:
        resource_type = payload.get("resource_type")
        if resource_type not in {"course_material", "exam_question"}:
            return
        collection = (
            QDRANT_MATERIALS_COLLECTION
            if resource_type == "course_material"
            else QDRANT_EXAMS_COLLECTION
        )
        try:
            self.data_controller.vector_database.delete_by_filter(
                collection_name=collection, filters={"resource_id": resource_id}
            )
        except Exception:
            pass

    @staticmethod
    def _safe_private_failure(
        file_catalog: FileCatalog,
        access: StudentAccessContext,
        file_id: str,
        error: Exception,
    ) -> None:
        try:
            file_catalog.set_private_file_status(
                access=access,
                file_id=file_id,
                status="failed",
                error_code=ProcessController._safe_error_code(error),
            )
        except Exception:
            pass

    @staticmethod
    def _safe_resource_failure(
        resource_catalog: ResourceCatalog,
        access: StudentAccessContext,
        resource_id: str,
        error: Exception,
    ) -> None:
        try:
            resource_catalog.set_resource_status(
                access=access,
                resource_id=resource_id,
                status="failed",
                error_code=ProcessController._safe_error_code(error),
            )
        except Exception:
            pass

    @staticmethod
    def _value(record: object, field_name: str) -> Any:
        return record.get(field_name) if isinstance(record, dict) else getattr(record, field_name, None)

    @staticmethod
    def _safe_error_code(error: Exception) -> str:
        if isinstance(error, BadRequest):
            return "invalid_document"
        if isinstance(error, DependencyUnavailable):
            return "dependency_unavailable"
        return "processing_failed"

    @staticmethod
    def _required(payload: dict[str, Any], field: str) -> str:
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            raise BadRequest(f"Worker payload is missing {field}")
        return value
