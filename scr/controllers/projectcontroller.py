"""Admin commands for academic material and exam resources."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from scr.helper import QDRANT_EXAMS_COLLECTION, QDRANT_MATERIALS_COLLECTION
from scr.stores.access.backend_client import (
    IngestionJobQueue,
    ResourceCatalog,
    StudentAccessContext,
)
from scr.stores.vectordb.vectordbinterface import VectorDatabaseInterface

from .basecontroller import BaseController, DependencyUnavailable, DomainError, NotFound
from .contracts import AcademicResourceCommand, JobSubmissionResult
from .datacontroller import DataController


class ProjectController(BaseController):
    """The only controller that may create or alter shared academic content."""

    def __init__(
        self,
        *,
        data_controller: DataController | None = None,
        vector_database: VectorDatabaseInterface | None = None,
    ) -> None:
        self.data_controller = data_controller or DataController()
        self._vector_database = vector_database

    @property
    def vector_database(self) -> VectorDatabaseInterface:
        if self._vector_database is None:
            self._vector_database = self.data_controller.vector_database
        return self._vector_database

    def submit_resource(
        self,
        *,
        access: StudentAccessContext,
        resource_catalog: ResourceCatalog,
        job_queue: IngestionJobQueue,
        command: AcademicResourceCommand,
    ) -> JobSubmissionResult:
        self.require_admin(access.is_admin)
        resource_type = self.require_nonempty(command.resource_type, "resource_type")
        if resource_type not in {"course_material", "exam_question"}:
            from .basecontroller import BadRequest

            raise BadRequest("resource_type must be course_material or exam_question")
        course_offering_id = self.require_nonempty(
            command.course_offering_id, "course_offering_id"
        )
        title = self.require_nonempty(command.title, "title")
        safe_name = self.data_controller.validate_upload(
            filename=command.filename,
            content=command.content,
            content_type=command.content_type,
        )
        resource_id = str(uuid4())
        job_id = str(uuid4())
        record = {
            "resource_id": resource_id,
            "resource_type": resource_type,
            "course_offering_id": course_offering_id,
            "title": title,
            "filename": safe_name,
            "published": command.published,
            "exam_id": command.exam_id if resource_type == "exam_question" else None,
            "created_at": datetime.now(UTC).isoformat(),
            "status": "pending",
            "source_size_bytes": len(command.content),
            "content_type": command.content_type,
            "job_id": job_id,
        }
        try:
            resource_catalog.create_pending_resource(access=access, record=record)
            resource_catalog.store_resource_source(
                access=access,
                resource_id=resource_id,
                content=command.content,
                content_type=command.content_type,
            )
            job_queue.submit(
                job_id=job_id,
                payload={
                    "job_id": job_id,
                    "job_type": "academic_resource",
                    "resource_id": resource_id,
                    "resource_type": resource_type,
                    "course_offering_id": course_offering_id,
                    "title": title,
                    "published": command.published,
                    "exam_id": command.exam_id,
                    "filename": safe_name,
                    "content_type": command.content_type,
                },
            )
        except Exception as error:
            try:
                resource_catalog.set_resource_status(
                    access=access,
                    resource_id=resource_id,
                    status="failed",
                    error_code="queue_unavailable",
                )
            except Exception:
                pass
            if isinstance(error, DomainError):
                raise
            raise DependencyUnavailable("Could not submit the ingestion job") from error
        return JobSubmissionResult(job_id=job_id, subject_id=resource_id)

    def set_publication(
        self,
        *,
        access: StudentAccessContext,
        resource_catalog: ResourceCatalog,
        resource_id: str,
        published: bool,
    ) -> dict[str, Any] | object:
        self.require_admin(access.is_admin)
        resource = resource_catalog.get_resource(access=access, resource_id=resource_id)
        resource_type = self._value(resource, "resource_type")
        if resource_type not in {"course_material", "exam_question"}:
            raise NotFound("Academic resource was not found")
        collection = self._collection_for(resource_type)
        try:
            if published:
                # Publishing catalog metadata first cannot expose content: the
                # Qdrant filter remains false until the second write succeeds.
                updated = resource_catalog.set_resource_publication(
                    access=access, resource_id=resource_id, published=True
                )
                try:
                    self.vector_database.set_payload_by_filter(
                        collection_name=collection,
                        payload={"published": True},
                        filters={"resource_id": resource_id},
                    )
                except Exception:
                    resource_catalog.set_resource_publication(
                        access=access, resource_id=resource_id, published=False
                    )
                    raise
                return updated
            # Hiding Qdrant first avoids a failed unpublish leaving student-
            # visible vectors behind. A later catalog failure is availability,
            # not data exposure.
            self.vector_database.set_payload_by_filter(
                collection_name=collection,
                payload={"published": False},
                filters={"resource_id": resource_id},
            )
            return resource_catalog.set_resource_publication(
                access=access, resource_id=resource_id, published=False
            )
        except DomainError:
            raise
        except Exception as error:
            raise DependencyUnavailable("Could not update resource publication") from error

    def delete_resource(
        self,
        *,
        access: StudentAccessContext,
        resource_catalog: ResourceCatalog,
        resource_id: str,
    ) -> None:
        self.require_admin(access.is_admin)
        resource = resource_catalog.get_resource(access=access, resource_id=resource_id)
        resource_type = self._value(resource, "resource_type")
        if resource_type not in {"course_material", "exam_question"}:
            raise NotFound("Academic resource was not found")
        try:
            self.vector_database.delete_by_filter(
                collection_name=self._collection_for(resource_type),
                filters={"resource_id": resource_id},
            )
            resource_catalog.delete_resource(access=access, resource_id=resource_id)
        except DomainError:
            raise
        except Exception as error:
            raise DependencyUnavailable("Could not delete the academic resource") from error

    def reindex_resource(
        self,
        *,
        access: StudentAccessContext,
        resource_catalog: ResourceCatalog,
        job_queue: IngestionJobQueue,
        resource_id: str,
    ) -> JobSubmissionResult:
        self.require_admin(access.is_admin)
        resource = resource_catalog.get_resource(access=access, resource_id=resource_id)
        resource_type = self._value(resource, "resource_type")
        if resource_type not in {"course_material", "exam_question"}:
            raise NotFound("Academic resource was not found")
        job_id = str(uuid4())
        try:
            resource_catalog.set_resource_status(
                access=access,
                resource_id=resource_id,
                status="pending",
                updates={"job_id": job_id},
            )
            job_queue.submit(
                job_id=job_id,
                payload={
                    "job_id": job_id,
                    "job_type": "academic_reindex",
                    "resource_id": resource_id,
                    "resource_type": resource_type,
                    "course_offering_id": self._value(resource, "course_offering_id"),
                    "title": self._value(resource, "title"),
                    "published": bool(self._value(resource, "published")),
                    "exam_id": self._value(resource, "exam_id"),
                    "filename": self._value(resource, "filename"),
                    "content_type": self._value(resource, "content_type"),
                },
            )
        except Exception as error:
            try:
                resource_catalog.set_resource_status(
                    access=access,
                    resource_id=resource_id,
                    status="failed",
                    error_code="queue_unavailable",
                )
            except Exception:
                pass
            if isinstance(error, DomainError):
                raise
            raise DependencyUnavailable("Could not submit the reindex job") from error
        return JobSubmissionResult(job_id=job_id, subject_id=resource_id)

    @staticmethod
    def _value(record: object, field_name: str) -> Any:
        if isinstance(record, dict):
            return record.get(field_name)
        return getattr(record, field_name, None)

    @staticmethod
    def _collection_for(resource_type: str) -> str:
        return (
            QDRANT_MATERIALS_COLLECTION
            if resource_type == "course_material"
            else QDRANT_EXAMS_COLLECTION
        )
