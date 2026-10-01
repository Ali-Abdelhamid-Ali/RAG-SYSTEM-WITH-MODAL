"""HTTP-independent commands and results exchanged with RAG controllers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class UploadCommand:
    chat_id: str
    filename: str
    content: bytes
    content_type: str | None = None


@dataclass(frozen=True)
class WebImportCommand:
    chat_id: str
    url: str


@dataclass(frozen=True)
class AcademicResourceCommand:
    resource_type: str
    course_offering_id: str
    title: str
    published: bool
    filename: str
    content: bytes
    content_type: str | None = None
    exam_id: str | None = None


@dataclass(frozen=True)
class GenerateCommand:
    chat_id: str
    text: str | None
    image_base64: str | None
    image_filename: str | None
    include_private_uploads: bool
    private_file_ids: list[str] | None


@dataclass(frozen=True)
class JobSubmissionResult:
    job_id: str
    subject_id: str
    status: str = "pending"


@dataclass(frozen=True)
class GenerationResult:
    answer: str
    chat_id: str
    used_rag: bool
    retrieved_sources: list[dict[str, Any]] = field(default_factory=list)
    private_chunks: int = 0
    material_chunks: int = 0
    exam_chunks: int = 0
    selected_full_files: list[str] = field(default_factory=list)
    omitted_selected_files: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PreparedIndex:
    """Output of extraction/chunking/embedding before vectors are committed."""

    collection_name: str
    points: list[tuple[str, list[float], dict[str, Any]]]
    token_count: int
    storage_mode: str
    extracted_text: str | None
    input_kind: str
    source_size_bytes: int
