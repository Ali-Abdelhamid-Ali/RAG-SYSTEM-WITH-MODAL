"""Public generation schemas; identity and history never come from the client."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from scr.helper import MAX_IMAGE_BYTES


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: str = Field(min_length=1, max_length=128)
    text: str | None = Field(default=None, max_length=20_000)
    # The small allowance accommodates the optional data:image/...;base64, header.
    image_base64: str | None = Field(default=None, max_length=4 * ((MAX_IMAGE_BYTES + 2) // 3) + 128)
    image_filename: str | None = Field(default=None, max_length=255)
    include_private_uploads: bool = True
    private_file_ids: list[str] | None = Field(default=None, max_length=100)

    @field_validator("private_file_ids")
    @classmethod
    def selected_files_must_be_unique(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        if not value or any(not file_id.strip() or len(file_id) > 128 for file_id in value):
            raise ValueError("private_file_ids must contain non-empty ids of at most 128 characters")
        if len(set(value)) != len(value):
            raise ValueError("private_file_ids must not contain duplicates")
        return value

    @model_validator(mode="after")
    def require_text_or_image(self) -> "GenerateRequest":
        if not (self.text and self.text.strip()) and not self.image_base64:
            raise ValueError("Provide text, image_base64, or both")
        return self


class GenerateResponse(BaseModel):
    answer: str
    chat_id: str
    used_rag: bool
    retrieved_sources: list[dict[str, Any]] = Field(default_factory=list)
    private_chunks: int = 0
    material_chunks: int = 0
    exam_chunks: int = 0
    selected_full_files: list[str] = Field(default_factory=list)
    omitted_selected_files: list[str] = Field(default_factory=list)
