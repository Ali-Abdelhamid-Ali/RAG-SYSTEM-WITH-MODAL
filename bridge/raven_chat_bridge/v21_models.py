"""Pure full-r1 wire types. Validation is not authorization or replay storage.

Generated Bridge mirror must have identical bytes. No Frappe, SDK, application,
settings, network, ORM, cryptographic-key or model-runtime imports are permitted.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Literal, Self, get_args, get_origin
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTROL_BYTES = 1_048_576
MAX_DEPENDENCIES = 100
MAX_RESOURCES = 100
MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_PDF_PAGES = 200
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_TOTAL_IMAGE_BYTES = 16 * 1024 * 1024
MAX_IMAGES = 4
PART_BODY_BYTES = 2 * 1024 * 1024
MAX_PROMPT_BYTES = 512_000
INFERENCE_BYTES = 25 * 1024 * 1024
MAX_DERIVATIVE_MS = 30 * 24 * 60 * 60 * 1000

Id = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Site = Annotated[str, Field(min_length=3, max_length=253, pattern=r"^[a-z0-9]+(?:[.-][a-z0-9]+)*$")]
Revision = Annotated[int, Field(strict=True, ge=1, le=9_223_372_036_854_775_807)]
Millis = Annotated[int, Field(strict=True, ge=0, le=9_223_372_036_854_775_807)]
Count = Annotated[int, Field(strict=True, ge=0, le=1_000_000)]
Page = Annotated[int, Field(strict=True, ge=1, le=100_000)]
OpaqueSecret = Annotated[str, Field(min_length=43, max_length=128, pattern=r"^[A-Za-z0-9_-]+$", repr=False)]
Uuid = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]
Title = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f<>]+$")]
Blob = Annotated[str, Field(min_length=4, max_length=1_000_000, pattern=r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$")]
Role = Literal["embedding", "rerank", "text-generation", "vision", "summary", "memory"]
Stage = Literal["scope", "ingest", "text-rerank", "compute-start", "generation", "delivery", "view", "history", "trace-export", "file-read", "feedback", "inference-stage"]
Purpose = Literal["jobs", "chat-metadata", "library", "library-admin", "native-feedback", "result-write"]


def fail(code: str) -> None:
    raise ValueError(code)


def unique(values: list, code: str = "duplicate_identity") -> None:
    if len(values) != len(set(values)):
        fail(code)


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, validate_default=True, hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def exact_literal_types(cls, value):
        # Python bool == int must not make false/0 or true/1 interchangeable.
        if isinstance(value, dict):
            for name, field in cls.model_fields.items():
                if name in value and get_origin(field.annotation) is Literal:
                    if type(value[name]) not in {type(item) for item in get_args(field.annotation)}:
                        fail("literal_type")
        return value


class Full(Wire):
    contract: Literal["assistant-v2.1"]
    profile: Literal["full-r1"]


class Owner(Wire):
    site: Site
    owner_pseudonym: Id
    assistant_id: Uuid
    ownership_version: Revision
    parent_channel_id: Id


class SessionAuthority(Wire):
    """Ephemeral login authority; never part of a permanent resource fingerprint."""
    owner: Owner
    session_epoch: Revision
    family_id: Uuid
    authority_id: Id
    issued_at_ms: Millis
    expires_at_ms: Millis

    @model_validator(mode="after")
    def window(self) -> Self:
        if not 0 < self.expires_at_ms - self.issued_at_ms <= 120_000:
            fail("authority_window")
        return self


class Conversation(Wire):
    owner: Owner
    conversation_id: Uuid
    conversation_version: Revision
    root_message_id: Id
    channel_id: Id
    native_kind: Literal["ordinary-private-dm-thread"]
    is_ai_thread: Literal[False]
    thread_bot: Literal[None]

    @model_validator(mode="after")
    def child(self) -> Self:
        if self.channel_id == self.owner.parent_channel_id:
            fail("thread_closure")
        return self


class Limits(Wire):
    """Versioned fixed profile, not deployment defaults silently raised by callers."""
    limits_id: Literal["full-r1-limits-1"]
    pdf_max_bytes: Literal[26_214_400]
    pdf_max_pages: Literal[200]
    image_max_count: Literal[4]
    image_max_bytes: Literal[8_388_608]
    image_total_bytes: Literal[16_777_216]
    image_max_pixels: Literal[20_000_000]
    control_bytes: Literal[1_048_576]
    part_bytes: Literal[1_048_576]
    part_body_bytes: Literal[2_097_152]
    native_part_bytes: Literal[524_288]
    native_part_body_bytes: Literal[1_048_576]
    gateway_part_bytes: Literal[65_536]
    gateway_http_body_bytes: Literal[98_304]
    staging_max_parts: Literal[400]
    staging_ttl_ms: Literal[300_000]
    staging_upload_window_ms: Literal[30_000]
    prompt_max_bytes: Literal[512_000]
    inference_body_bytes: Literal[26_214_400]
    activation: Literal["requires-explicit-full-profile-activation"]


class Binding(Wire):
    limits: Limits
    conversation: Conversation
    job_id: Uuid
    source_id: Id
    source_revision: Revision
    selection_id: Uuid
    selection_version: Revision
    submission_session_epoch: Revision
    native_turn_authority_id: Id


class AcademicResource(Wire):
    kind: Literal["academic"]
    site: Site
    resource_id: Id
    resource_version: Revision
    course_id: Id
    chapter_id: Id
    lesson_id: Id
    placement_id: Id
    source_kind: Literal["native-pdf", "native-lesson-text"]
    native_file_id: Id | None
    public_field: Literal["content", "body"] | None
    canonicalizer_digest: Digest | None
    text_codepoint_count: Annotated[int, Field(strict=True, ge=1, le=MAX_PDF_BYTES)] | None
    original_sha256: Digest
    media_type: Literal["application/pdf", "text/plain; charset=utf-8"]
    byte_length: Annotated[int, Field(strict=True, ge=1, le=MAX_PDF_BYTES)]
    page_count: Annotated[int, Field(strict=True, ge=1, le=MAX_PDF_PAGES)] | None
    catalog_generation: Revision

    @model_validator(mode="after")
    def native_source(self) -> Self:
        if self.source_kind == "native-pdf":
            if self.native_file_id is None or self.page_count is None or self.media_type != "application/pdf" or any(value is not None for value in (self.public_field, self.canonicalizer_digest, self.text_codepoint_count)):
                fail("academic_pdf_variant")
        elif self.native_file_id is not None or self.page_count is not None or self.media_type != "text/plain; charset=utf-8" or any(value is None for value in (self.public_field, self.canonicalizer_digest, self.text_codepoint_count)):
            fail("academic_lesson_variant")
        elif self.text_codepoint_count > self.byte_length:
            fail("lesson_text_bounds")
        return self


class PrivateResource(Wire):
    kind: Literal["private"]
    site: Site
    owner_pseudonym: Id
    ownership_version: Revision
    resource_id: Uuid
    resource_version: Revision
    original_sha256: Digest
    media_type: Literal["application/pdf"]
    byte_length: Annotated[int, Field(strict=True, ge=1, le=MAX_PDF_BYTES)]
    page_count: Annotated[int, Field(strict=True, ge=1, le=MAX_PDF_PAGES)]
    storage_receipt_id: Id
    original_authority: Literal["own-rag-encrypted-original"]
    native_ownership_ack_id: Id


class QuestionImage(Wire):
    kind: Literal["question-image"]
    site: Site
    owner_pseudonym: Id
    ownership_version: Revision
    resource_id: Id
    resource_version: Revision
    native_file_id: Id
    source_id: Id
    source_revision: Revision
    original_sha256: Digest
    media_type: Literal["image/jpeg", "image/png", "image/webp"]
    byte_length: Annotated[int, Field(strict=True, ge=1, le=MAX_IMAGE_BYTES)]
    width: Annotated[int, Field(strict=True, ge=1, le=20_000)]
    height: Annotated[int, Field(strict=True, ge=1, le=20_000)]
    frame_count: Literal[1]
    original_authority: Literal["native-private-file"]

    @model_validator(mode="after")
    def pixels(self) -> Self:
        if self.width * self.height > MAX_IMAGE_PIXELS:
            fail("image_pixel_limit")
        return self


Resource = Annotated[AcademicResource | PrivateResource | QuestionImage, Field(discriminator="kind")]


def resource_key(resource: Resource) -> tuple:
    return resource.kind, resource.resource_id, resource.resource_version


def check_resource_owner(resource: Resource, owner: Owner) -> None:
    if resource.site != owner.site:
        fail("cross_site")
    if isinstance(resource, (PrivateResource, QuestionImage)) and (
        resource.owner_pseudonym != owner.owner_pseudonym or resource.ownership_version != owner.ownership_version
    ):
        fail("cross_owner")


class Selection(Wire):
    owner: Owner
    selection_id: Uuid
    selection_version: Revision
    resources: Annotated[list[Resource], Field(min_length=1, max_length=MAX_RESOURCES)]
    native_acl_checked_at_ms: Millis
    native_authority_id: Id

    @model_validator(mode="after")
    def exact_scope(self) -> Self:
        keys = [resource_key(r) for r in self.resources]
        unique(keys)
        if keys != sorted(keys):
            fail("unsorted_scope")
        for resource in self.resources:
            check_resource_owner(resource, self.owner)
        images = [resource for resource in self.resources if isinstance(resource, QuestionImage)]
        if len(images) > MAX_IMAGES or sum(image.byte_length for image in images) > MAX_TOTAL_IMAGE_BYTES:
            fail("image_total_limit")
        return self


class TextSpan(Wire):
    kind: Literal["pdf-span"]
    page_start: Page
    page_end: Page
    text_start: Count
    text_end: Count
    extracted_text_sha256: Digest
    parser_digest: Digest

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.page_start > self.page_end or self.text_start >= self.text_end:
            fail("span_bounds")
        return self


class LessonSpan(Wire):
    kind: Literal["lesson-span"]
    unit: Literal["unicode-codepoint"]
    text_start: Count
    text_end: Count
    section_id: Id | None
    canonical_text_sha256: Digest
    canonicalizer_digest: Digest

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.text_start >= self.text_end:
            fail("span_bounds")
        return self


class ImageSpan(Wire):
    kind: Literal["image-span"]
    image_sha256: Digest
    processor_digest: Digest
    # Integer millionths avoid ambiguous floating-point canonicalization.
    x0: Annotated[int, Field(strict=True, ge=0, le=1_000_000)]
    y0: Annotated[int, Field(strict=True, ge=0, le=1_000_000)]
    x1: Annotated[int, Field(strict=True, ge=0, le=1_000_000)]
    y1: Annotated[int, Field(strict=True, ge=0, le=1_000_000)]

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.x0 >= self.x1 or self.y0 >= self.y1:
            fail("span_bounds")
        return self


Span = Annotated[TextSpan | LessonSpan | ImageSpan, Field(discriminator="kind")]


def validate_lesson_span(resource: AcademicResource, span: Span) -> None:
    if not isinstance(span, LessonSpan) or span.canonical_text_sha256 != resource.original_sha256 or span.canonicalizer_digest != resource.canonicalizer_digest or span.text_end > resource.text_codepoint_count:
        fail("lesson_span_mismatch")


class Taxonomy(Wire):
    document_title: Title
    file_display_name: Title | None
    course_title: Title | None
    chapter_title: Title | None
    lesson_title: Title | None


class SourceCitation(Wire):
    citation_id: Id
    dependency_id: Id
    resource: Resource
    span: Span
    taxonomy: Taxonomy
    native_authority_id: Id

    @model_validator(mode="after")
    def provenance(self) -> Self:
        if isinstance(self.resource, QuestionImage):
            if not isinstance(self.span, ImageSpan) or self.span.image_sha256 != self.resource.original_sha256:
                fail("citation_image_mismatch")
        elif isinstance(self.resource, AcademicResource) and self.resource.source_kind == "native-lesson-text":
            validate_lesson_span(self.resource, self.span)
        elif not isinstance(self.span, TextSpan) or self.span.page_end > self.resource.page_count:
            fail("citation_page_mismatch")
        if (self.taxonomy.file_display_name is None) != (isinstance(self.resource, AcademicResource) and self.resource.source_kind == "native-lesson-text"):
            fail("citation_file_identity")
        academic_names = (self.taxonomy.course_title, self.taxonomy.chapter_title, self.taxonomy.lesson_title)
        if isinstance(self.resource, AcademicResource):
            if any(value is None for value in academic_names):
                fail("taxonomy_missing")
        elif any(value is not None for value in academic_names):
            fail("taxonomy_cross_scope")
        return self


class Dependency(Wire):
    dependency_id: Id
    kind: Literal["question", "chunk", "neighbor", "history", "summary", "memory", "image"]
    digest: Digest
    version: Revision
    resource: Resource | None
    origin_binding: Binding | None = None
    ancestor_manifest_digest: Digest | None = None
    provenance_ref: Id | None = None
    derived_from: Annotated[list[Id], Field(max_length=MAX_DEPENDENCIES)]
    span: Span | None

    @model_validator(mode="after")
    def ancestry_shape(self) -> Self:
        unique(self.derived_from)
        certificate_fields = (self.origin_binding, self.ancestor_manifest_digest, self.provenance_ref)
        if self.kind in {"history", "summary", "memory"}:
            if any(value is None for value in certificate_fields):
                fail("certificate_reference_missing")
        elif any(value is not None for value in certificate_fields):
            fail("unexpected_certificate_reference")
        if self.kind in {"chunk", "neighbor", "image"}:
            if self.resource is None or self.span is None:
                fail("source_provenance_missing")
        elif self.resource is not None or self.span is not None:
            fail("unexpected_source")
        if self.kind in {"history", "summary", "memory"} and not self.derived_from:
            fail("ancestry_missing")
        if self.kind in {"question", "chunk", "image"} and self.derived_from:
            fail("unexpected_ancestry")
        if self.kind == "neighbor" and not self.derived_from:
            fail("ancestry_missing")
        if self.kind == "image" and not isinstance(self.resource, QuestionImage):
            fail("image_source_mismatch")
        if self.kind in {"chunk", "neighbor"} and isinstance(self.resource, QuestionImage):
            fail("source_kind_mismatch")
        if self.resource is not None:
            # Reuse citation span validation without accepting arbitrary page claims.
            if isinstance(self.resource, QuestionImage):
                if not isinstance(self.span, ImageSpan) or self.span.image_sha256 != self.resource.original_sha256:
                    fail("source_digest_mismatch")
            elif isinstance(self.resource, AcademicResource) and self.resource.source_kind == "native-lesson-text":
                validate_lesson_span(self.resource, self.span)
            elif not isinstance(self.span, TextSpan) or self.span.page_end > self.resource.page_count:
                fail("span_bounds")
        return self


class ModelDeployment(Wire):
    role: Role
    modalities: Annotated[list[Literal["image", "text"]], Field(min_length=1, max_length=2)]
    model_id: Id
    model_digest: Digest
    tokenizer_digest: Digest
    processor_digest: Digest
    image_digest: Digest
    deployment_id: Id
    workspace_id: Id
    region: Id
    compute_class: Id
    approval_version: Id
    min_containers: Literal[0]
    max_containers: Literal[1]
    buffer_containers: Literal[0]
    max_concurrency: Literal[1]
    target_concurrency: Literal[1]
    load_policy: Literal["on_required_invocation"]
    prewarm: Literal[False]
    idle_shutdown_seconds: Literal[60]


    @model_validator(mode="after")
    def supported_modalities(self) -> Self:
        unique(self.modalities)
        if self.modalities != sorted(self.modalities):
            fail("unsorted_modalities")
        if self.role == "vision" and "image" not in self.modalities:
            fail("vision_modality_required")
        if self.role in {"text-generation", "summary", "memory"} and "text" not in self.modalities:
            fail("text_modality_required")
        return self


class DeploymentManifest(Full):
    limits: Limits
    deployment_manifest_id: Id
    roles: Annotated[list[ModelDeployment], Field(min_length=1, max_length=6)]
    sdk_mapping_digest: Digest

    @model_validator(mode="after")
    def exact_roles(self) -> Self:
        roles = [entry.role for entry in self.roles]
        unique(roles)
        if roles != sorted(roles):
            fail("unsorted_roles")
        # Aliases may share ONE actual deployment/model; contradictory pins are forbidden.
        deployments = {}
        for entry in self.roles:
            physical = entry.model_dump(exclude={"role"})
            previous = deployments.setdefault(entry.deployment_id, physical)
            if previous != physical:
                fail("shared_deployment_conflict")
        return self


class PromptManifest(Full):
    binding: Binding
    intent: Literal["text-answer", "image-answer", "summary", "memory"]
    selection: Selection
    dependencies: Annotated[list[Dependency], Field(min_length=1, max_length=MAX_DEPENDENCIES)]
    citations: Annotated[list[SourceCitation], Field(max_length=MAX_DEPENDENCIES)]
    deployments: DeploymentManifest
    required_roles: Annotated[list[Role], Field(min_length=1, max_length=6)]
    template_digest: Digest
    policy_digest: Digest
    assembled_prompt_digest: Digest
    consent_version: Revision
    forget_revision: Revision
    certificate_bundle_digest: Digest

    @model_validator(mode="after")
    def closure(self) -> Self:
        owner = self.binding.conversation.owner
        if self.deployments.limits != self.binding.limits:
            fail("limits_mismatch")
        if (self.selection.owner, self.selection.selection_id, self.selection.selection_version) != (
            owner, self.binding.selection_id, self.binding.selection_version
        ):
            fail("selection_mismatch")
        ids = [dep.dependency_id for dep in self.dependencies]
        unique(ids)
        if sum(dep.kind == "question" for dep in self.dependencies) != 1:
            fail("question_count")
        seen: set[str] = set()
        selected = {resource_key(resource): resource for resource in self.selection.resources}
        for dep in self.dependencies:
            # Topological order rejects cycles, forward references and missing ancestors.
            if not set(dep.derived_from).issubset(seen):
                fail("ancestry_cycle_or_missing")
            seen.add(dep.dependency_id)
            if dep.origin_binding is not None:
                if dep.origin_binding.job_id == self.binding.job_id:
                    fail("ancestry_job_cycle")
                if dep.origin_binding.conversation.owner != owner:
                    fail("cross_owner")
                if dep.kind in {"history", "summary"} and dep.origin_binding.conversation != self.binding.conversation:
                    fail("history_conversation_mismatch")
            if dep.resource is not None:
                check_resource_owner(dep.resource, owner)
                if selected.get(resource_key(dep.resource)) != dep.resource:
                    fail("resource_outside_selection")
                if isinstance(dep.resource, QuestionImage) and (
                    dep.resource.source_id != self.binding.source_id or dep.resource.source_revision != self.binding.source_revision
                ):
                    fail("image_question_revision_mismatch")
        unique([citation.citation_id for citation in self.citations])
        by_id = {dep.dependency_id: dep for dep in self.dependencies}
        for citation in self.citations:
            dep = by_id.get(citation.dependency_id)
            if dep is None or dep.resource != citation.resource or dep.span != citation.span:
                fail("citation_dependency_mismatch")
        unique(self.required_roles)
        if self.required_roles != sorted(self.required_roles):
            fail("unsorted_roles")
        available = {entry.role for entry in self.deployments.roles}
        if not set(self.required_roles).issubset(available):
            fail("deployment_missing")
        question = next(dep for dep in self.dependencies if dep.kind == "question")
        if question.version != self.binding.source_revision:
            fail("question_revision_mismatch")
        image_resources = [r for r in self.selection.resources if isinstance(r, QuestionImage)]
        if sum(r.byte_length for r in image_resources) > MAX_TOTAL_IMAGE_BYTES:
            fail("image_total_limit")
        images = any(dep.kind == "image" for dep in self.dependencies)
        if images != (self.intent == "image-answer"):
            fail("image_intent_mismatch")
        required = {"text-generation"} if self.intent in {"text-answer", "image-answer"} else {self.intent}
        if images:
            text_model = next((entry for entry in self.deployments.roles if entry.role == "text-generation"), None)
            if text_model is None or "image" not in text_model.modalities:
                required.add("vision")
                vision_model = next((entry for entry in self.deployments.roles if entry.role == "vision"), None)
                if vision_model is None or "image" not in vision_model.modalities:
                    fail("vision_modality_required")
        # Embedding/rerank are distinct pipeline calls, never implicitly loaded by inference.
        if set(self.required_roles) != required:
            fail("unexpected_required_role")
        return self


class NativeTurnAuthority(Full):
    domain: Literal["native.turn-authority"]
    authority_id: Id
    binding: Binding
    session: SessionAuthority
    selection: Selection
    question_sha256: Digest
    question_byte_length: Annotated[int, Field(strict=True, ge=1, le=64_000)]
    image_resource_ids: Annotated[list[Id], Field(max_length=MAX_IMAGES)]
    issued_at_ms: Millis
    expires_at_ms: Millis
    single_use: Literal[True]

    @model_validator(mode="after")
    def bound(self) -> Self:
        if self.session.owner != self.binding.conversation.owner or self.selection.owner != self.session.owner:
            fail("cross_owner")
        if self.binding.submission_session_epoch != self.session.session_epoch:
            fail("session_mismatch")
        if (self.selection.selection_id, self.selection.selection_version) != (self.binding.selection_id, self.binding.selection_version):
            fail("selection_mismatch")
        if not self.issued_at_ms <= self.expires_at_ms <= self.session.expires_at_ms or not 0 < self.expires_at_ms - self.issued_at_ms <= 30_000:
            fail("authority_window")
        if self.issued_at_ms < self.session.issued_at_ms:
            fail("authority_window")
        for resource in self.selection.resources:
            if isinstance(resource, QuestionImage) and (resource.source_id, resource.source_revision) != (self.binding.source_id, self.binding.source_revision):
                fail("image_question_revision_mismatch")
        unique(self.image_resource_ids)
        if set(self.image_resource_ids) != {r.resource_id for r in self.selection.resources if isinstance(r, QuestionImage)}:
            fail("image_selection_mismatch")
        return self


class BrowserJobSubmit(Full):
    """IDs only. Server derives binding, owner, plaintext and grants from native authority."""
    domain: Literal["browser.job-submit"]
    authority_id: Id
    job_id: Uuid
    conversation_id: Uuid
    source_id: Id
    source_revision: Revision
    selection_id: Uuid
    selection_version: Revision
    request_id: Uuid


class BrowserAuthStart(Full):
    domain: Literal["browser.auth-start"]
    pkce_challenge: Annotated[str, Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$")]
    pkce_method: Literal["S256"]
    state_digest: Digest


class BrowserAuthAuthority(Full):
    """Outbound registration carries a code digest, NEVER a raw bootstrap code."""
    domain: Literal["browser.bootstrap", "browser.renew"]
    owner: Owner
    session_epoch: Revision
    transaction_id: Uuid
    family_id: Uuid
    code_digest: Digest
    pkce_challenge: Annotated[str, Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$")]
    nonce_digest: Digest
    state_digest: Digest
    audience: Literal["assistant-api"]
    origin_site: Site
    issued_at_ms: Millis
    expires_at_ms: Millis
    single_use: Literal[True]

    @model_validator(mode="after")
    def authority(self) -> Self:
        if self.owner.site != self.origin_site:
            fail("cross_site")
        if not 0 < self.expires_at_ms - self.issued_at_ms <= 60_000:
            fail("code_window")
        return self


class BrowserAuthExchange(Full):
    """Browser-to-API only; never a FullControl payload."""
    domain: Literal["browser.auth-exchange"]
    transaction_id: Uuid
    code: OpaqueSecret
    verifier: Annotated[str, Field(min_length=43, max_length=128, pattern=r"^[A-Za-z0-9._~-]+$", repr=False)]
    state: OpaqueSecret


class BrowserTokenReceipt(Full):
    domain: Literal["browser.token-receipt"]
    family_id: Uuid
    access_token: OpaqueSecret
    rotation_revision: Revision
    issued_at_ms: Millis
    access_expires_at_ms: Millis
    family_expires_at_ms: Millis
    access_expires_in_seconds: Annotated[int, Field(strict=True, ge=1, le=120)]
    refresh_absolute_lifetime_seconds: Literal[900]
    csrf_token: OpaqueSecret
    refresh_transport: Literal["HttpOnly-Secure-SameSiteStrict-__Host-cookie-Path-/"]


    @model_validator(mode="after")
    def token_window(self) -> Self:
        if not self.issued_at_ms < self.access_expires_at_ms <= self.family_expires_at_ms or self.access_expires_at_ms - self.issued_at_ms != self.access_expires_in_seconds * 1000:
            fail("token_window")
        if not 0 < self.family_expires_at_ms - self.issued_at_ms <= 900_000:
            fail("family_window")
        return self


class SessionRevoke(Full):
    domain: Literal["session.revoke"]
    owner: Owner
    session_epoch: Revision
    family_id: Uuid
    revocation_id: Id
    revoked_at_ms: Millis
    reason: Literal["logout", "expired", "password-reset", "account-disabled", "role-loss"]
    preserve_durable_data: Literal[True]


class ViewAuthority(Full):
    domain: Literal["history.view", "result.view"]
    current_session: SessionAuthority
    original_binding: Binding
    original_job_binding_digest: Digest
    result_id: Id
    result_version: Revision
    dependency_hash: Digest
    authority_id: Id
    issued_at_ms: Millis
    expires_at_ms: Millis

    @model_validator(mode="after")
    def current_owner(self) -> Self:
        if self.current_session.owner != self.original_binding.conversation.owner:
            fail("cross_owner")
        # Deliberately no comparison of old submission epoch with current session epoch.
        if not self.current_session.issued_at_ms <= self.issued_at_ms < self.expires_at_ms <= self.current_session.expires_at_ms or self.expires_at_ms - self.issued_at_ms > 1000:
            fail("authority_window")
        return self


class StagePermit(Full):
    compute_mode: Literal["not-compute", "allocate", "reuse-ready"] = "not-compute"
    domain: Literal["stage.permit"]
    permit_id: Id
    checkpoint_id: Id
    binding: Binding
    current_session: SessionAuthority
    stage: Stage
    payload_digest: Digest | None
    dependency_hash: Digest
    deployment_manifest_digest: Digest
    required_roles: Annotated[list[Role], Field(max_length=6)]
    issued_at_ms: Millis
    start_before_ms: Millis
    consumer: Literal["runner", "gateway", "bridge", "trace-worker", "library-worker"]
    single_use: Literal[True]

    @model_validator(mode="after")
    def permit(self) -> Self:
        if self.current_session.owner != self.binding.conversation.owner:
            fail("cross_owner")
        if self.stage in {"inference-stage", "compute-start", "generation", "ingest", "text-rerank"} and self.current_session.session_epoch != self.binding.submission_session_epoch:
            fail("pending_start_session_changed")
        if not self.current_session.issued_at_ms <= self.issued_at_ms < self.start_before_ms <= self.current_session.expires_at_ms or self.start_before_ms - self.issued_at_ms > 1000:
            fail("permit_window")
        if (self.stage == "compute-start") != (self.compute_mode in {"allocate", "reuse-ready"}):
            fail("compute_mode_mismatch")
        expected = {"scope": "runner", "ingest": "library-worker", "text-rerank": "runner", "compute-start": "gateway", "generation": "gateway", "delivery": "bridge", "view": "bridge", "history": "bridge", "trace-export": "trace-worker", "file-read": "bridge", "feedback": "bridge", "inference-stage": "gateway"}
        if self.consumer != expected[self.stage]:
            fail("consumer_mismatch")
        unique(self.required_roles)
        if self.required_roles != sorted(self.required_roles):
            fail("unsorted_roles")
        if self.stage in {"compute-start", "generation", "ingest", "text-rerank"}:
            if not self.required_roles:
                fail("required_role_missing")
        elif self.required_roles:
            fail("unexpected_required_role")
        if (self.payload_digest is not None) != (self.stage in {"inference-stage", "compute-start", "generation"}):
            fail("stage_payload_binding")
        if self.stage == "ingest" and self.required_roles != ["embedding"]:
            fail("unexpected_required_role")
        if self.stage == "text-rerank" and self.required_roles != ["rerank"]:
            fail("unexpected_required_role")
        return self


class PrivateUploadIntent(Full):
    domain: Literal["private.upload"]
    owner: Owner
    session: SessionAuthority
    upload_id: Uuid
    resource_id: Uuid
    resource_version: Revision
    authority_id: Id
    media_type: Literal["application/pdf"]
    expected_sha256: Digest
    expected_bytes: Annotated[int, Field(strict=True, ge=1, le=MAX_PDF_BYTES)]
    max_parts: Annotated[int, Field(strict=True, ge=1, le=25)]
    part_bytes: Literal[1_048_576]
    issued_at_ms: Millis
    expires_at_ms: Millis
    original_authority: Literal["own-rag-encrypted-original"]

    @model_validator(mode="after")
    def upload(self) -> Self:
        if self.owner != self.session.owner:
            fail("cross_owner")
        if not self.issued_at_ms < self.expires_at_ms <= self.session.expires_at_ms:
            fail("authority_window")
        if (self.expected_bytes + self.part_bytes - 1) // self.part_bytes != self.max_parts:
            fail("part_count_mismatch")
        return self


class PrivateStorageReceipt(Full):
    domain: Literal["private.storage-receipt"]
    owner: Owner
    upload_id: Uuid
    resource_id: Uuid
    resource_version: Revision
    storage_receipt_id: Id
    original_sha256: Digest
    byte_length: Annotated[int, Field(strict=True, ge=1, le=MAX_PDF_BYTES)]
    page_count: Annotated[int, Field(strict=True, ge=1, le=MAX_PDF_PAGES)]
    media_type: Literal["application/pdf"]
    encrypted_at_rest: Literal[True]
    file_validation: Literal["server-verified-pdf"]
    ready_for_reuse: Literal[False]


class PrivateReady(Full):
    domain: Literal["private.ready"]
    resource: PrivateResource
    parser_digest: Digest
    chunker_digest: Digest
    embedding_digest: Digest
    tokenizer_digest: Digest
    schema_version: Revision
    artifact_fingerprint: Digest
    derivative_generation: Revision
    indexed_chunk_count: Annotated[int, Field(strict=True, ge=1, le=100_000)]


class ResourceTombstone(Full):
    domain: Literal["resource.delete", "resource.forget"]
    owner: Owner
    resource_id: Id
    resource_version: Revision
    generation: Revision
    revocation_id: Id
    forget_revision: Revision
    effective_at_ms: Millis
    scope: Literal["resource-and-descendants"]


class ConversationMetadata(Full):
    domain: Literal["conversation.register", "conversation.rename", "conversation.archive"]
    conversation: Conversation
    authority_id: Id
    request_id: Uuid
    title: Title
    revision: Revision


class HistoryRead(Full):
    domain: Literal["history.read"]
    conversation: Conversation
    current_session: SessionAuthority
    authority_id: Id
    cursor_id: Id | None
    limit: Annotated[int, Field(strict=True, ge=1, le=50)]

    @model_validator(mode="after")
    def owner(self) -> Self:
        if self.current_session.owner != self.conversation.owner:
            fail("cross_owner")
        return self


class Feedback(Full):
    gate: StagePermit
    authority_id: Id
    domain: Literal["feedback.record"]
    binding: Binding
    current_session: SessionAuthority
    feedback_id: Uuid
    feedback_revision: Revision
    result_id: Id
    result_version: Revision
    answer_digest: Digest
    rating: Literal["helpful", "unhelpful"]
    trace_id: Uuid | None
    occurred_at_ms: Millis
    export_answer_again: Literal[False]

    @model_validator(mode="after")
    def owner(self) -> Self:
        if self.gate.binding != self.binding or self.gate.stage != "feedback":
            fail("feedback_gate_mismatch")
        if self.current_session.owner != self.binding.conversation.owner:
            fail("cross_owner")
        return self


class TraceIntent(Full):
    domain: Literal["trace.export"]
    binding: Binding
    trace_id: Uuid
    dependency_hash: Digest
    consent_version: Revision
    forget_revision: Revision
    mode: Literal["full-text-owner-authorized"]
    export_gate: StagePermit
    queue_policy: Literal["async-bounded-drop-with-accounting"]

    @model_validator(mode="after")
    def gate(self) -> Self:
        if self.export_gate.binding != self.binding or self.export_gate.stage != "trace-export" or self.export_gate.dependency_hash != self.dependency_hash:
            fail("trace_gate_mismatch")
        return self


class Capabilities(Full):
    domain: Literal["capabilities.advertise"]
    bridge_release: Digest
    consumer_release: Digest
    contract_set_digest: Digest
    deployment_manifest_digest: Digest
    limits_digest: Digest
    required_features: Literal["browser-private-images-history-memory-citations-feedback-tracing-personal-thread"]
    sdk_version: Literal["0.2.1"]
    negotiation: Literal["exact-full-r1-or-deny"]
    issued_at_ms: Millis
    expires_at_ms: Millis

    @model_validator(mode="after")
    def window(self) -> Self:
        if not 0 < self.expires_at_ms - self.issued_at_ms <= 300_000:
            fail("capabilities_window")
        return self


class EncryptedResult(Full):
    artifact_kind: Literal["answer", "summary", "memory"]
    domain: Literal["result.encrypted"]
    result_id: Id
    result_version: Revision
    binding: Binding
    manifest: PromptManifest
    dependency_hash: Digest
    algorithm: Literal["AES-256-GCM"]
    key_id: Id
    nonce_b64: Annotated[str, Field(pattern=r"^[A-Za-z0-9+/]{16}$")]
    ciphertext_b64: Blob
    ciphertext_digest: Digest
    aad_digest: Digest
    created_at_ms: Millis
    expires_at_ms: Millis

    @model_validator(mode="after")
    def result(self) -> Self:
        if self.binding != self.manifest.binding:
            fail("binding_mismatch")
        expected_kind = self.manifest.intent if self.manifest.intent in {"summary", "memory"} else "answer"
        if self.artifact_kind != expected_kind:
            fail("artifact_kind_mismatch")
        if not 0 < self.expires_at_ms - self.created_at_ms <= MAX_DERIVATIVE_MS:
            fail("derivative_window")
        return self



class FileReadAuthority(Full):
    domain: Literal["private.file-read"]
    current_session: SessionAuthority
    resource: PrivateResource
    authority_id: Id
    issued_at_ms: Millis
    expires_at_ms: Millis
    download_intent: Literal["original-pdf"]

    @model_validator(mode="after")
    def owner_and_time(self) -> Self:
        check_resource_owner(self.resource, self.current_session.owner)
        if not self.current_session.issued_at_ms <= self.issued_at_ms < self.expires_at_ms <= self.current_session.expires_at_ms or self.expires_at_ms - self.issued_at_ms > 1000:
            fail("authority_window")
        return self


class PrivateFilePart(Full):
    """Browser upload port body. Identity comes from access + stored native intent."""
    domain: Literal["private.file-part"]
    upload_id: Uuid
    resource_id: Uuid
    resource_version: Revision
    authority_id: Id
    part_index: Annotated[int, Field(strict=True, ge=0, le=24)]
    part_count: Annotated[int, Field(strict=True, ge=1, le=25)]
    offset: Annotated[int, Field(strict=True, ge=0, le=MAX_PDF_BYTES)]
    byte_length: Annotated[int, Field(strict=True, ge=1, le=1_048_576)]
    part_sha256: Digest
    data_b64: Annotated[str, Field(min_length=4, max_length=1_398_104, pattern=r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$", repr=False)]

    @model_validator(mode="after")
    def part_position(self) -> Self:
        if self.part_index >= self.part_count or self.offset != self.part_index * 1_048_576:
            fail("part_position")
        if self.part_index < self.part_count - 1 and self.byte_length != 1_048_576:
            fail("part_size")
        return self


class NativeJobEnvelope(Full):
    domain: Literal["native.turn"]
    authority: NativeTurnAuthority
    question: Annotated[str, Field(min_length=1, max_length=16_000, repr=False)]
    deadline_ms: Millis

    @model_validator(mode="after")
    def question_bytes(self) -> Self:
        data = self.question.encode("utf-8")
        if len(data) != self.authority.question_byte_length or hashlib.sha256(data).hexdigest() != self.authority.question_sha256:
            fail("question_digest_mismatch")
        if not self.authority.issued_at_ms < self.deadline_ms <= self.authority.issued_at_ms + 300_000:
            fail("deadline_window")
        return self


class InferenceImage(Wire):
    resource: QuestionImage
    data_b64: Annotated[str, Field(min_length=4, max_length=11_184_812, pattern=r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$", repr=False)]


class InferenceRequest(Full):
    certificates: CertificateBundle
    domain: Literal["inference.full", "inference.staged"]
    manifest: PromptManifest
    dependency_hash: Digest
    permit: StagePermit | None
    prompt: Annotated[str, Field(min_length=1, max_length=128_000, repr=False)]
    images: Annotated[list[InferenceImage], Field(max_length=MAX_IMAGES)]
    deadline_ms: Millis

    @model_validator(mode="after")
    def request_binding(self) -> Self:
        if self.domain == "inference.staged":
            if self.permit is not None:
                fail("staging_has_generation_permit")
        else:
            if self.permit is None or self.permit.stage != "generation" or self.permit.binding != self.manifest.binding:
                fail("generation_permit_mismatch")
            if self.permit.dependency_hash != self.dependency_hash:
                fail("dependency_mismatch")
        expected = {resource_key(dep.resource): dep.resource for dep in self.manifest.dependencies if dep.kind == "image"}
        actual = {resource_key(image.resource): image.resource for image in self.images}
        if len(actual) != len(self.images) or actual != expected:
            fail("image_set_mismatch")
        return self


class ComputeStartRequest(Full):
    compute_mode: Literal["allocate", "reuse-ready"] = "allocate"
    payload_digest: Digest
    staging_receipt: StagingReceipt
    """IDs/pins only. No prompt, images, history or other content at cold start."""
    domain: Literal["compute.start"]
    binding: Binding
    dependency_hash: Digest
    deployments: DeploymentManifest
    permit: StagePermit
    deadline_ms: Millis

    @model_validator(mode="after")
    def compute(self) -> Self:
        if self.permit.compute_mode != self.compute_mode:
            fail("compute_mode_mismatch")
        if self.permit.stage != "compute-start" or self.permit.binding != self.binding or self.permit.dependency_hash != self.dependency_hash or self.permit.payload_digest != self.payload_digest:
            fail("compute_permit_mismatch")
        if self.staging_receipt.validated_at_ms > self.permit.issued_at_ms:
            fail("compute_before_staging_validation")
        if self.staging_receipt.binding != self.binding or self.staging_receipt.payload_digest != self.payload_digest:
            fail("compute_staging_binding")
        if not set(self.permit.required_roles).issubset({role.role for role in self.deployments.roles}):
            fail("deployment_missing")
        return self


class AnswerPayload(Full):
    """Plaintext exists only INSIDE authenticated encrypted result ciphertext."""
    domain: Literal["answer.payload"]
    binding: Binding
    result_id: Id
    result_version: Revision
    dependency_hash: Digest
    answer: Annotated[str, Field(min_length=1, max_length=64_000, repr=False)]
    citations: Annotated[list[SourceCitation], Field(max_length=MAX_DEPENDENCIES)]
    answer_sha256: Digest

    @model_validator(mode="after")
    def answer_bytes(self) -> Self:
        if hashlib.sha256(self.answer.encode("utf-8")).hexdigest() != self.answer_sha256:
            fail("answer_digest_mismatch")
        unique([citation.citation_id for citation in self.citations])
        for citation in self.citations:
            check_resource_owner(citation.resource, self.binding.conversation.owner)
        return self


class SourceRevocation(Full):
    domain: Literal["source.revoke"]
    binding: Binding
    revocation_id: Id
    source_revision: Revision
    selection_version: Revision
    forget_revision: Revision
    effective_at_ms: Millis
    invalidation: Literal["source-and-descendants"]

    @model_validator(mode="after")
    def newer(self) -> Self:
        if self.source_revision < self.binding.source_revision or self.selection_version < self.binding.selection_version:
            fail("revocation_revision")
        return self


class BrowserHistoryQuery(Full):
    domain: Literal["browser.history-query"]
    conversation_id: Uuid
    cursor_id: Id | None
    limit: Annotated[int, Field(strict=True, ge=1, le=50)]
    authority_id: Id


class BrowserFeedbackSubmit(Full):
    domain: Literal["browser.feedback-submit"]
    authority_id: Id
    conversation_id: Uuid
    job_id: Uuid
    result_id: Id
    result_version: Revision
    feedback_revision: Revision
    rating: Literal["helpful", "unhelpful"]
    request_id: Uuid


class IdentityRetirement(Full):
    domain: Literal["identity.retire"]
    owner: Owner
    retirement_id: Id
    next_ownership_version: Revision
    forget_revision: Revision
    effective_at_ms: Millis
    scope: Literal["assistant-and-descendants"]
    irreversible: Literal[True]

    @model_validator(mode="after")
    def retired_version(self) -> Self:
        if self.next_ownership_version <= self.owner.ownership_version:
            fail("retirement_version")
        return self


class SDKPrincipal(Wire):
    """Only verified SDK 0.2.1 routing claims; never constructed from the body."""
    site: Site
    purpose: Purpose
    owner_pseudonym: Id | None
    channel_id: Id | None


class RetryDirective(Wire):
    mode: Literal["never", "retry-identical-transport", "new-checkpoint", "dead-letter"]
    remaining_attempts: Annotated[int, Field(strict=True, ge=0, le=2)]
    retry_after_ms: Annotated[int, Field(strict=True, ge=0, le=5000)]
    automatic_paid_dispatch: Literal[False]

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if self.mode in {"never", "dead-letter"} and (self.remaining_attempts or self.retry_after_ms):
            fail("retry_shape")
        if self.mode in {"retry-identical-transport", "new-checkpoint"} and self.remaining_attempts == 0:
            fail("retry_shape")
        return self


RefusalCode = Literal["invalid-contract", "not-authorized", "replay", "conflict", "expired", "revoked", "profile-disabled", "tombstoned", "source-changed", "unavailable", "deadline", "budget", "uncertain"]


class CheckpointRequest(Full):
    compute_mode: Literal["not-compute", "allocate", "reuse-ready"] = "not-compute"
    certificates: CertificateBundle
    staging_receipt: StagingReceipt | None
    compute_receipt: ComputeReceipt | None
    payload_digest: Digest | None
    domain: Literal["checkpoint.request"]
    checkpoint_id: Id
    manifest: PromptManifest
    current_session: SessionAuthority
    stage: Stage
    required_roles: Annotated[list[Role], Field(max_length=6)]
    consumer: Literal["runner", "gateway", "bridge", "trace-worker", "library-worker"]
    requested_at_ms: Millis
    deadline_ms: Millis
    transport_attempt: Annotated[int, Field(strict=True, ge=1, le=3)]

    @model_validator(mode="after")
    def checkpoint(self) -> Self:
        if (self.stage == "compute-start") != (self.compute_mode in {"allocate", "reuse-ready"}):
            fail("compute_mode_mismatch")
        if self.current_session.owner != self.manifest.binding.conversation.owner or self.certificates.binding != self.manifest.binding:
            fail("cross_owner")
        if self.stage in {"compute-start", "generation"}:
            if self.staging_receipt is None or (self.staging_receipt.binding, self.staging_receipt.payload_digest, self.staging_receipt.session_epoch) != (self.manifest.binding, self.payload_digest, self.current_session.session_epoch):
                fail("checkpoint_staging_required")
            if self.staging_receipt.validated_at_ms > self.requested_at_ms:
                fail("checkpoint_before_decoder")
        elif self.staging_receipt is not None:
            fail("unexpected_staging_receipt")
        if self.stage == "generation":
            if self.compute_receipt is None or self.compute_receipt.payload_digest != self.payload_digest or self.compute_receipt.binding != self.manifest.binding or self.compute_receipt.ready_at_ms > self.requested_at_ms:
                fail("checkpoint_compute_required")
        elif self.compute_receipt is not None:
            fail("unexpected_compute_receipt")
        if not self.current_session.issued_at_ms <= self.requested_at_ms < self.deadline_ms <= self.current_session.expires_at_ms or self.deadline_ms - self.requested_at_ms > 30_000:
            fail("checkpoint_window")
        expected = {"scope": "runner", "ingest": "library-worker", "text-rerank": "runner", "compute-start": "gateway", "generation": "gateway", "delivery": "bridge", "view": "bridge", "history": "bridge", "trace-export": "trace-worker", "file-read": "bridge", "feedback": "bridge", "inference-stage": "gateway"}
        if self.consumer != expected[self.stage]:
            fail("consumer_mismatch")
        if (self.payload_digest is not None) != (self.stage in {"inference-stage", "compute-start", "generation"}):
            fail("stage_payload_binding")
        roles = self.manifest.required_roles if self.stage in {"compute-start", "generation"} else ["embedding"] if self.stage == "ingest" else ["rerank"] if self.stage == "text-rerank" else []
        if self.required_roles != roles:
            fail("checkpoint_roles")
        return self


class CheckpointDecision(Full):
    compute_mode: Literal["not-compute", "allocate", "reuse-ready"] = "not-compute"
    domain: Literal["checkpoint.decision"]
    checkpoint_id: Id
    binding: Binding
    stage: Stage
    payload_digest: Digest | None
    dependency_hash: Digest
    deployment_manifest_digest: Digest
    outcome: Literal["allow", "deny"]
    permit: StagePermit | None
    code: RefusalCode | None
    retry: RetryDirective
    decided_at_ms: Millis

    @model_validator(mode="after")
    def decision(self) -> Self:
        if self.outcome == "allow":
            if self.permit is None or self.code is not None or self.retry.mode != "never":
                fail("decision_shape")
            permit = self.permit
            if permit.compute_mode != self.compute_mode:
                fail("compute_mode_mismatch")
            if (permit.binding, permit.checkpoint_id, permit.stage, permit.dependency_hash, permit.deployment_manifest_digest, permit.payload_digest) != (
                self.binding, self.checkpoint_id, self.stage, self.dependency_hash, self.deployment_manifest_digest, self.payload_digest
            ) or permit.issued_at_ms != self.decided_at_ms:
                fail("decision_binding")
        elif self.permit is not None or self.code is None:
            fail("decision_shape")
        elif self.retry.mode == "retry-identical-transport" and self.code != "unavailable":
            fail("denial_not_retryable")
        elif self.retry.mode == "new-checkpoint" and self.code not in {"expired", "source-changed"}:
            fail("denial_not_retryable")
        return self


class JobStatus(Full):
    domain: Literal["job.status"]
    binding: Binding
    revision: Revision
    state: Literal["queued", "running", "succeeded", "failed", "cancelled", "uncertain"]
    result_id: Id | None
    result_version: Revision | None
    code: RefusalCode | None
    retry: RetryDirective
    updated_at_ms: Millis

    @model_validator(mode="after")
    def state_shape(self) -> Self:
        if (self.result_id is None) != (self.result_version is None):
            fail("result_reference_shape")
        if self.state == "succeeded" and (self.result_id is None or self.code is not None):
            fail("job_status_shape")
        if self.state != "succeeded" and self.result_id is not None:
            fail("job_status_shape")
        if self.state in {"failed", "cancelled", "uncertain"} and self.code is None:
            fail("job_status_shape")
        if self.state in {"queued", "running"} and self.code is not None:
            fail("job_status_shape")
        if self.state in {"running", "succeeded", "uncertain"} and self.retry.mode != "never":
            fail("paid_retry_forbidden")
        return self


class DeadLetterReceipt(Full):
    domain: Literal["transport.dead-letter"]
    binding: Binding
    event_id: Id
    request_digest: Digest
    attempts: Annotated[int, Field(strict=True, ge=1, le=3)]
    state: Literal["exhausted-failed-closed"]
    code: RefusalCode
    automatic_paid_dispatch: Literal[False]
    created_at_ms: Millis


def model_digest(value: Wire) -> str:
    """Canonical hash of strictly typed wire data; no application state."""
    return hashlib.sha256(json.dumps(value.model_dump(mode="json"), ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


class AncestorReference(Wire):
    item_id: Id
    manifest_digest: Digest
    native_message_id: Id
    native_revision: Revision
    kind: Literal["question", "answer"]
    result_id: Id | None
    result_version: Revision | None
    content_sha256: Digest
    created_at_ms: Millis


class AncestryDerivationLink(Wire):
    receipt_id: Id
    kind: Literal["summary", "memory"]
    content_sha256: Digest
    generation: Revision
    forget_revision: Revision
    parents: Annotated[list[AncestorReference], Field(min_length=1, max_length=100)]
    ancestry_digest: Digest

    @model_validator(mode="after")
    def link(self) -> Self:
        unique([parent.item_id for parent in self.parents])
        if [parent.item_id for parent in self.parents] != sorted(parent.item_id for parent in self.parents):
            fail("ancestry_reference_order")
        value = [parent.model_dump(mode="json") for parent in self.parents]
        expected = hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if self.ancestry_digest != expected:
            fail("ancestry_derivation_digest")
        return self


class AncestorNode(Wire):
    manifest: PromptManifest
    items: Annotated[list[AncestorReference], Field(min_length=1, max_length=100)]
    derivations: Annotated[list[AncestryDerivationLink], Field(max_length=100)]

    @model_validator(mode="after")
    def node(self) -> Self:
        unique([item.item_id for item in self.items])
        unique([link.receipt_id for link in self.derivations])
        for item in self.items:
            if item.manifest_digest != model_digest(self.manifest):
                fail("ancestry_item_manifest")
            if item.kind == "question":
                question = next(dep for dep in self.manifest.dependencies if dep.kind == "question")
                if (item.native_message_id, item.native_revision, item.content_sha256, item.result_id, item.result_version) != (
                    self.manifest.binding.source_id, self.manifest.binding.source_revision, question.digest, None, None
                ):
                    fail("history_question_mismatch")
            elif item.result_id is None or item.result_version is None:
                fail("history_item_shape")
        return self


class AncestryProof(Wire):
    root_manifest_digest: Digest
    nodes: Annotated[list[AncestorNode], Field(min_length=1, max_length=100)]

    @model_validator(mode="after")
    def closed_dag(self) -> Self:
        seen = {}
        edges = {}
        unique([node.manifest.binding.job_id for node in self.nodes])
        for node in self.nodes:
            key = model_digest(node.manifest)
            if key in seen:
                fail("ancestry_duplicate_node")
            owner = node.manifest.binding.conversation.owner
            parents = set()
            links = {link.receipt_id: link for link in node.derivations}
            used_links = set()
            for dep in node.manifest.dependencies:
                if dep.kind == "history":
                    parent = seen.get(dep.ancestor_manifest_digest)
                    if parent is None or parent.manifest.binding != dep.origin_binding:
                        fail("ancestry_node_missing_or_cycle")
                    if parent.manifest.binding.conversation != node.manifest.binding.conversation:
                        fail("history_conversation_mismatch")
                    reference = next((item for item in parent.items if item.item_id == dep.provenance_ref), None)
                    if reference is None or (reference.content_sha256, reference.native_revision) != (dep.digest, dep.version):
                        fail("ancestry_history_reference")
                    parents.add(dep.ancestor_manifest_digest)
                elif dep.kind in {"summary", "memory"}:
                    link = links.get(dep.provenance_ref)
                    if link is None or (link.kind, link.content_sha256, link.generation, link.ancestry_digest) != (
                        dep.kind, dep.digest, dep.version, dep.ancestor_manifest_digest
                    ):
                        fail("ancestry_derivation_reference")
                    used_links.add(link.receipt_id)
                    bindings = []
                    for reference in link.parents:
                        parent = seen.get(reference.manifest_digest)
                        if parent is None or reference not in parent.items:
                            fail("ancestry_node_missing_or_cycle")
                        if dep.kind == "summary" and parent.manifest.binding.conversation != node.manifest.binding.conversation:
                            fail("history_conversation_mismatch")
                        bindings.append(parent.manifest.binding)
                        parents.add(reference.manifest_digest)
                    if dep.origin_binding not in bindings:
                        fail("derivation_origin_binding")
            if used_links != set(links):
                fail("unused_ancestry_link")
            if any(seen[parent].manifest.binding.conversation.owner != owner for parent in parents):
                fail("cross_owner")
            seen[key] = node
            edges[key] = parents
        if self.root_manifest_digest != model_digest(self.nodes[-1].manifest):
            fail("ancestry_root_missing")
        reachable, pending = set(), [self.root_manifest_digest]
        while pending:
            key = pending.pop()
            if key not in reachable:
                reachable.add(key)
                pending.extend(edges[key])
        if reachable != set(seen):
            fail("unused_ancestry_node")
        return self

    def bindings(self) -> list[Binding]:
        return sorted((node.manifest.binding for node in self.nodes), key=lambda binding: binding.job_id)

    def resources(self) -> list[Resource]:
        result = {}
        for node in self.nodes:
            for resource in node.manifest.selection.resources:
                key = resource_key(resource)
                if key in result and result[key] != resource:
                    fail("ancestry_resource_version_conflict")
                result[key] = resource
        return [result[key] for key in sorted(result)]


class HistoryItem(Wire):
    proof: AncestryProof
    item_id: Id
    native_message_id: Id
    native_revision: Revision
    kind: Literal["question", "answer"]
    original_manifest: PromptManifest
    source_bindings: Annotated[list[Binding], Field(min_length=1, max_length=100)]
    source_closure: Annotated[list[Resource], Field(max_length=100)]
    ancestry_complete: Literal[True]
    result_id: Id | None
    result_version: Revision | None
    content_sha256: Digest
    created_at_ms: Millis

    @model_validator(mode="after")
    def item(self) -> Self:
        if self.proof.root_manifest_digest != model_digest(self.original_manifest) or self.proof.nodes[-1].manifest != self.original_manifest:
            fail("ancestry_root_binding")
        if self.source_bindings != self.proof.bindings():
            fail("history_source_bindings")
        if self.source_closure != self.proof.resources():
            fail("history_source_closure")
        if history_reference(self) not in self.proof.nodes[-1].items:
            fail("history_reference_missing")
        if self.kind == "question":
            if self.result_id is not None or self.result_version is not None:
                fail("history_item_shape")
            binding = self.original_manifest.binding
            question = next(dep for dep in self.original_manifest.dependencies if dep.kind == "question")
            if (self.native_message_id, self.native_revision, self.content_sha256) != (binding.source_id, binding.source_revision, question.digest):
                fail("history_question_mismatch")
        elif self.result_id is None or self.result_version is None:
            fail("history_item_shape")
        return self


def history_reference(item: HistoryItem) -> AncestorReference:
    return AncestorReference.model_validate({"item_id": item.item_id, "manifest_digest": model_digest(item.original_manifest),
        "native_message_id": item.native_message_id, "native_revision": item.native_revision, "kind": item.kind,
        "result_id": item.result_id, "result_version": item.result_version, "content_sha256": item.content_sha256,
        "created_at_ms": item.created_at_ms})


def derivation_ancestry_digest(items: list[HistoryItem]) -> str:
    references = sorted((history_reference(item) for item in items), key=lambda reference: reference.item_id)
    return hashlib.sha256(json.dumps([reference.model_dump(mode="json") for reference in references],
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class HistoryCertificate(Full):
    domain: Literal["history.certificate"]
    conversation: Conversation
    certificate_id: Id
    transcript_version: Revision
    items: Annotated[list[HistoryItem], Field(max_length=50)]
    next_cursor_id: Id | None
    forget_revision: Revision
    issued_at_ms: Millis
    expires_at_ms: Millis

    @model_validator(mode="after")
    def certificate(self) -> Self:
        unique([item.item_id for item in self.items])
        unique([item.native_message_id for item in self.items])
        if any(item.original_manifest.binding.conversation != self.conversation for item in self.items):
            fail("history_conversation_mismatch")
        if not 0 < self.expires_at_ms - self.issued_at_ms <= 30_000:
            fail("history_window")
        if [item.created_at_ms for item in self.items] != sorted(item.created_at_ms for item in self.items):
            fail("history_order")
        return self


class DerivationReceipt(Full):
    domain: Literal["summary.ready", "memory.ready"]
    owner: Owner
    conversation: Conversation | None
    receipt_id: Id
    generation: Revision
    result_id: Id
    result_version: Revision
    content_sha256: Digest
    ancestors: Annotated[list[HistoryItem], Field(min_length=1, max_length=100)]
    ancestry_digest: Digest
    forget_revision: Revision
    encrypted_at_rest: Literal[True]
    created_at_ms: Millis

    @model_validator(mode="after")
    def derivation(self) -> Self:
        unique([item.item_id for item in self.ancestors])
        if self.ancestry_digest != derivation_ancestry_digest(self.ancestors):
            fail("derivation_ancestry_digest")
        if self.domain == "summary.ready" and self.conversation is None:
            fail("summary_conversation_required")
        if self.conversation is not None and self.conversation.owner != self.owner:
            fail("cross_owner")
        for item in self.ancestors:
            conversation = item.original_manifest.binding.conversation
            if conversation.owner != self.owner or (self.domain == "summary.ready" and conversation != self.conversation):
                fail("derivation_ancestor_mismatch")
        return self


class DeletionReceipt(Full):
    domain: Literal["derivative.deletion"]
    owner: Owner
    revocation_id: Id
    generation: Revision
    forget_revision: Revision
    affected_ids: Annotated[list[Id], Field(min_length=1, max_length=100)]
    state: Literal["pending", "complete"]
    remaining_derivatives: Count
    scope: Literal["derivatives-only", "original-and-descendants"]
    original_retained: bool
    observed_at_ms: Millis

    @model_validator(mode="after")
    def deletion(self) -> Self:
        unique(self.affected_ids)
        if self.original_retained != (self.scope == "derivatives-only"):
            fail("deletion_scope")
        if self.state == "complete" and self.remaining_derivatives != 0:
            fail("deletion_not_complete")
        return self


class AuthStartReceipt(Full):
    domain: Literal["browser.auth-start-receipt"]
    transaction_id: Uuid
    nonce: OpaqueSecret
    issued_at_ms: Millis
    expires_at_ms: Millis
    transaction_transport: Literal["HttpOnly-Secure-SameSiteStrict-__Host-cookie-Path-/"]

    @model_validator(mode="after")
    def window(self) -> Self:
        if not 0 < self.expires_at_ms - self.issued_at_ms <= 300_000:
            fail("transaction_window")
        return self


class BrowserRefreshRequest(Full):
    domain: Literal["browser.refresh"]
    family_id: Uuid
    rotation_revision: Revision
    request_id: Uuid
    exchange: BrowserAuthExchange
    refresh_transport: Literal["HttpOnly-cookie-not-JSON"]


class RefreshReuseReceipt(Full):
    domain: Literal["browser.refresh-reuse"]
    family_id: Uuid
    consumed_rotation: Revision
    revocation_id: Id
    family_revoked: Literal[True]
    rebootstrap_required: Literal[True]
    preserve_durable_data: Literal[True]


class BrowserLogoutRequest(Full):
    domain: Literal["browser.logout"]
    family_id: Uuid
    request_id: Uuid
    csrf_transport: Literal["family-bound-header"]


class BrowserLogoutReceipt(Full):
    domain: Literal["browser.logout-receipt"]
    family_id: Uuid
    request_id: Uuid
    revocation_id: Id
    clear_refresh_cookie: Literal[True]
    pending_starts_revoked: Literal[True]
    preserve_durable_data: Literal[True]


class RefusalResponse(Full):
    domain: Literal["protocol.refusal"]
    request_id: Id
    code: RefusalCode
    retry: RetryDirective
    content_returned: Literal[False]


    @model_validator(mode="after")
    def refusal_retry(self) -> Self:
        if self.retry.mode == "retry-identical-transport" and self.code != "unavailable":
            fail("denial_not_retryable")
        if self.retry.mode == "new-checkpoint" and self.code not in {"expired", "source-changed"}:
            fail("denial_not_retryable")
        return self


class TraceReceipt(Full):
    domain: Literal["trace.receipt"]
    binding: Binding
    trace_id: Uuid
    export_event_id: Id
    dependency_hash: Digest
    consent_version: Revision
    forget_revision: Revision
    state: Literal["exported", "dropped-before-export", "remote-uncertain"]
    reason: Literal["queue-full", "revoked", "deadline", "remote-error"] | None
    delivery_confirmed: bool
    observed_at_ms: Millis

    @model_validator(mode="after")
    def trace_state(self) -> Self:
        if self.state == "exported":
            if not self.delivery_confirmed or self.reason is not None:
                fail("trace_state")
        elif self.delivery_confirmed or self.reason is None:
            fail("trace_state")
        if self.state == "dropped-before-export" and self.reason not in {"queue-full", "revoked", "deadline"}:
            fail("trace_state")
        return self


class TraceRetraction(Full):
    domain: Literal["trace.retract"]
    binding: Binding
    request_id: Id
    trace_ids: Annotated[list[Uuid], Field(min_length=1, max_length=100)]
    forget_revision: Revision
    reason: Literal["forget", "source-revoked", "consent-revoked"]
    effective_at_ms: Millis

    @model_validator(mode="after")
    def distinct(self) -> Self:
        unique(self.trace_ids)
        return self


class TraceRetractionReceipt(Full):
    domain: Literal["trace.retraction-receipt"]
    binding: Binding
    request_id: Id
    trace_ids: Annotated[list[Uuid], Field(min_length=1, max_length=100)]
    forget_revision: Revision
    state: Literal["pending", "provider-confirmed", "remote-uncertain"]
    deleted_count: Annotated[int, Field(strict=True, ge=0, le=100)]
    remaining_count: Annotated[int, Field(strict=True, ge=0, le=100)]
    observed_at_ms: Millis

    @model_validator(mode="after")
    def counts(self) -> Self:
        unique(self.trace_ids)
        if self.deleted_count + self.remaining_count != len(self.trace_ids):
            fail("retraction_counts")
        if self.state == "provider-confirmed" and self.remaining_count:
            fail("retraction_not_confirmed")
        if self.state != "provider-confirmed" and self.remaining_count == 0:
            fail("retraction_confirmation_missing")
        return self


class NativeImagePart(Full):
    """Dedicated outbound file port, not a 1 MiB control JSON event."""
    domain: Literal["native.image-part"]
    binding: Binding
    resource: QuestionImage
    transfer_id: Id
    part_index: Annotated[int, Field(strict=True, ge=0, le=15)]
    part_count: Annotated[int, Field(strict=True, ge=1, le=16)]
    offset: Annotated[int, Field(strict=True, ge=0, le=8_388_608)]
    byte_length: Annotated[int, Field(strict=True, ge=1, le=524_288)]
    part_sha256: Digest
    data_b64: Annotated[str, Field(min_length=4, max_length=699_052, pattern=r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$", repr=False)]

    @model_validator(mode="after")
    def image_part(self) -> Self:
        check_resource_owner(self.resource, self.binding.conversation.owner)
        if (self.resource.source_id, self.resource.source_revision) != (self.binding.source_id, self.binding.source_revision):
            fail("image_question_revision_mismatch")
        count = (self.resource.byte_length + 524_287) // 524_288
        if self.part_count != count or self.part_index >= count or self.offset != self.part_index * 524_288:
            fail("part_position")
        if self.byte_length != min(524_288, self.resource.byte_length - self.offset):
            fail("part_size")
        return self


class PrivateOwnershipAck(Full):
    domain: Literal["private.ownership-ack"]
    owner: Owner
    upload_id: Uuid
    resource_id: Uuid
    resource_version: Revision
    storage_receipt_id: Id
    storage_receipt_digest: Digest
    native_ownership_ack_id: Id
    accepted: bool
    code: RefusalCode | None

    @model_validator(mode="after")
    def ack(self) -> Self:
        if self.accepted == (self.code is not None):
            fail("ownership_ack_shape")
        return self


class PrivateReuseAuthority(Full):
    domain: Literal["private.reuse"]
    current_session: SessionAuthority
    resource: PrivateResource
    artifact_fingerprint: Digest
    derivative_generation: Revision
    authority_id: Id
    issued_at_ms: Millis
    expires_at_ms: Millis
    ingest_again: Literal[False]
    embed_again: Literal[False]

    @model_validator(mode="after")
    def reuse(self) -> Self:
        check_resource_owner(self.resource, self.current_session.owner)
        if not self.current_session.issued_at_ms <= self.issued_at_ms < self.expires_at_ms <= self.current_session.expires_at_ms or self.expires_at_ms - self.issued_at_ms > 1000:
            fail("authority_window")
        return self


class AcademicCatalog(Full):
    domain: Literal["academic.catalog"]
    site: Site
    resource: AcademicResource
    taxonomy: Taxonomy
    catalog_event_id: Id
    original_authority: Literal["native-lms-private-file", "native-lms-public-lesson-body"]
    content_grant: Literal[False]

    @model_validator(mode="after")
    def scope(self) -> Self:
        if self.site != self.resource.site or any(name is None for name in (self.taxonomy.course_title, self.taxonomy.chapter_title, self.taxonomy.lesson_title)):
            fail("catalog_scope")
        lesson = self.resource.source_kind == "native-lesson-text"
        if (self.original_authority == "native-lms-public-lesson-body") != lesson or (self.taxonomy.file_display_name is None) != lesson:
            fail("catalog_original_authority")
        return self


class AcademicTombstone(Full):
    domain: Literal["academic.tombstone"]
    site: Site
    resource: AcademicResource
    tombstone_id: Id
    generation: Revision
    reason: Literal["unpublished", "missing", "cross-course", "ambiguous", "placement-changed"]
    effect: Literal["deny-and-withdraw-before-restage"]

    @model_validator(mode="after")
    def scope(self) -> Self:
        if self.site != self.resource.site or self.generation < self.resource.catalog_generation:
            fail("catalog_scope")
        return self


class AcademicFilePart(Full):
    domain: Literal["academic.file-part"]
    site: Site
    resource: AcademicResource
    transfer_id: Id
    part_index: Annotated[int, Field(strict=True, ge=0, le=49)]
    part_count: Annotated[int, Field(strict=True, ge=1, le=50)]
    offset: Annotated[int, Field(strict=True, ge=0, le=26_214_400)]
    byte_length: Annotated[int, Field(strict=True, ge=1, le=524_288)]
    part_sha256: Digest
    data_b64: Annotated[str, Field(min_length=4, max_length=699_052, pattern=r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$", repr=False)]

    @model_validator(mode="after")
    def academic_part(self) -> Self:
        if self.site != self.resource.site:
            fail("cross_site")
        count = (self.resource.byte_length + 524_287) // 524_288
        if self.part_count != count or self.part_index >= count or self.offset != self.part_index * 524_288:
            fail("part_position")
        if self.byte_length != min(524_288, self.resource.byte_length - self.offset):
            fail("part_size")
        return self


class ComputeReceipt(Full):
    payload_digest: Digest
    domain: Literal["compute.ready"]
    binding: Binding
    compute_permit_id: Id
    dependency_hash: Digest
    deployment_manifest_digest: Digest
    loaded_deployment_ids: Annotated[list[Id], Field(min_length=1, max_length=6)]
    ready_at_ms: Millis
    generation_started: Literal[False]

    @model_validator(mode="after")
    def unique_deployments(self) -> Self:
        unique(self.loaded_deployment_ids)
        if self.loaded_deployment_ids != sorted(self.loaded_deployment_ids):
            fail("unsorted_deployments")
        return self


class CertificateBundle(Full):
    domain: Literal["prompt.certificates"]
    binding: Binding
    history: Annotated[list[HistoryCertificate], Field(max_length=50)]
    derivations: Annotated[list[DerivationReceipt], Field(max_length=100)]

    @model_validator(mode="after")
    def certificates(self) -> Self:
        unique([certificate.certificate_id for certificate in self.history])
        unique([receipt.receipt_id for receipt in self.derivations])
        owner = self.binding.conversation.owner
        if any(certificate.conversation.owner != owner for certificate in self.history) or any(receipt.owner != owner for receipt in self.derivations):
            fail("cross_owner")
        return self


class GatewayPrincipal(Wire):
    site: Site
    purpose: Literal["gateway"]
    owner_pseudonym: Id
    channel_id: Id


class StagingLease(Full):
    restage_index: Annotated[int, Field(strict=True, ge=0, le=1)] = 0
    predecessor_lease_id: Id | None = None
    upload_before_ms: Millis
    domain: Literal["inference.staging-lease"]
    lease_id: Id
    transfer_id: Id
    binding: Binding
    current_session: SessionAuthority
    dependency_hash: Digest
    payload_digest: Digest
    total_bytes: Annotated[int, Field(strict=True, ge=1, le=INFERENCE_BYTES)]
    part_count: Annotated[int, Field(strict=True, ge=1, le=400)]
    fencing_token: Revision
    issued_at_ms: Millis
    expires_at_ms: Millis
    permit: StagePermit
    no_gpu_before_validation: Literal[True]

    @model_validator(mode="after")
    def lease(self) -> Self:
        if self.restage_index == 0 and self.predecessor_lease_id is not None:
            fail("restage_identity")
        if self.restage_index == 1 and (self.predecessor_lease_id is None or self.predecessor_lease_id == self.lease_id):
            fail("restage_identity")
        if self.current_session.owner != self.binding.conversation.owner:
            fail("cross_owner")
        if not self.current_session.issued_at_ms <= self.issued_at_ms < self.upload_before_ms <= self.current_session.expires_at_ms or self.upload_before_ms - self.issued_at_ms > 30_000:
            fail("staging_window")
        if not self.upload_before_ms <= self.expires_at_ms <= self.issued_at_ms + 300_000:
            fail("staging_window")
        if self.part_count != (self.total_bytes + 65535) // 65536:
            fail("part_count_mismatch")
        if (self.permit.stage, self.permit.binding, self.permit.current_session, self.permit.dependency_hash, self.permit.payload_digest) != (
            "inference-stage", self.binding, self.current_session, self.dependency_hash, self.payload_digest
        ):
            fail("staging_permit_binding")
        if not self.permit.issued_at_ms <= self.issued_at_ms < self.permit.start_before_ms:
            fail("staging_permit_expired")
        return self


class InferenceTransportPart(Full):
    domain: Literal["inference.transport-part"]
    lease_id: Id
    transfer_id: Id
    fencing_token: Revision
    binding_digest: Digest
    session_epoch: Revision
    payload_digest: Digest
    total_bytes: Annotated[int, Field(strict=True, ge=1, le=INFERENCE_BYTES)]
    part_index: Annotated[int, Field(strict=True, ge=0, le=399)]
    part_count: Annotated[int, Field(strict=True, ge=1, le=400)]
    offset: Annotated[int, Field(strict=True, ge=0, le=INFERENCE_BYTES)]
    byte_length: Annotated[int, Field(strict=True, ge=1, le=65536)]
    part_sha256: Digest
    data_b64: Annotated[str, Field(min_length=4, max_length=87384, pattern=r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$", repr=False)]

    @model_validator(mode="after")
    def position(self) -> Self:
        if self.part_count != (self.total_bytes + 65535) // 65536 or self.part_index >= self.part_count:
            fail("part_count_mismatch")
        if self.offset != self.part_index * 65536 or self.byte_length != min(65536, self.total_bytes - self.offset):
            fail("part_position")
        return self


class ImageVerification(Wire):
    resource: QuestionImage
    decoder_digest: Digest
    decoded_sha256: Digest
    verified_width: Annotated[int, Field(strict=True, ge=1, le=20_000)]
    verified_height: Annotated[int, Field(strict=True, ge=1, le=20_000)]
    verified_media_type: Literal["image/jpeg", "image/png", "image/webp"]
    verified_frames: Literal[1]

    @model_validator(mode="after")
    def decoded(self) -> Self:
        if (self.decoded_sha256, self.verified_width, self.verified_height, self.verified_media_type) != (
            self.resource.original_sha256, self.resource.width, self.resource.height, self.resource.media_type
        ):
            fail("image_decoder_mismatch")
        return self


class StagingReceipt(Full):
    domain: Literal["inference.staged-ready"]
    lease_id: Id
    transfer_id: Id
    binding: Binding
    session_epoch: Revision
    fencing_token: Revision
    payload_digest: Digest
    total_bytes: Annotated[int, Field(strict=True, ge=1, le=INFERENCE_BYTES)]
    part_count: Annotated[int, Field(strict=True, ge=1, le=400)]
    image_verifications: Annotated[list[ImageVerification], Field(max_length=MAX_IMAGES)]
    validation: Literal["complete-hash-canonical-json-image-decoder-source-binding"]
    validated_at_ms: Millis
    expires_at_ms: Millis
    no_gpu_started: Literal[True]

    @model_validator(mode="after")
    def receipt(self) -> Self:
        unique([resource_key(item.resource) for item in self.image_verifications])
        if self.part_count != (self.total_bytes + 65535) // 65536 or not 0 < self.expires_at_ms - self.validated_at_ms <= 300_000:
            fail("staging_receipt_shape")
        return self


class InferenceCommit(Full):
    domain: Literal["inference.commit"]
    lease_id: Id
    transfer_id: Id
    fencing_token: Revision
    binding_digest: Digest
    payload_digest: Digest
    permit: StagePermit
    compute_receipt: ComputeReceipt

    @model_validator(mode="after")
    def commit(self) -> Self:
        if self.permit.stage != "generation" or self.permit.payload_digest != self.payload_digest:
            fail("commit_generation_permit")
        if (self.compute_receipt.binding, self.compute_receipt.payload_digest, self.compute_receipt.dependency_hash, self.compute_receipt.deployment_manifest_digest) != (
            self.permit.binding, self.payload_digest, self.permit.dependency_hash, self.permit.deployment_manifest_digest
        ) or self.permit.permit_id == self.compute_receipt.compute_permit_id:
            fail("commit_compute_binding")
        return self


class StagingAbort(Full):
    domain: Literal["inference.staging-abort"]
    lease_id: Id
    transfer_id: Id
    binding_digest: Digest
    fencing_token: Revision
    tombstone_generation: Revision
    reason: Literal["expired", "revoked", "part-conflict", "hash-mismatch", "decoder-failed", "cancelled"]
    irreversible_for_lease: Literal[True]
    effective_at_ms: Millis


class StagingCleanupReceipt(Full):
    domain: Literal["inference.staging-cleanup"]
    lease_id: Id
    transfer_id: Id
    fencing_token: Revision
    tombstone_generation: Revision
    remaining_bytes: Annotated[int, Field(strict=True, ge=0, le=INFERENCE_BYTES)]
    state: Literal["pending", "complete"]
    observed_at_ms: Millis

    @model_validator(mode="after")
    def cleanup(self) -> Self:
        if self.state == "complete" and self.remaining_bytes != 0:
            fail("staging_cleanup_incomplete")
        return self


class ReadyAllocationProof(Full):
    """Origin must be a trusted live Gateway allocation registry, not client claims."""
    domain: Literal["compute.owned-ready-proof"]
    proof_id: Id
    binding: Binding
    family_id: Uuid
    session_epoch: Revision
    original_lease_id: Id
    original_payload_digest: Digest
    allocated_compute_permit_id: Id
    deployment_manifest_digest: Digest
    physical_deployment_ids: Annotated[list[Id], Field(min_length=1, max_length=6)]
    allocation_handle_digest: Digest
    state: Literal["ready-owned-before-generation"]
    issued_at_ms: Millis
    expires_at_ms: Millis
    origin: Literal["trusted-gateway-owned-allocation-registry"]

    @model_validator(mode="after")
    def proof(self) -> Self:
        unique(self.physical_deployment_ids)
        if self.physical_deployment_ids != sorted(self.physical_deployment_ids):
            fail("unsorted_deployments")
        if not 0 < self.expires_at_ms - self.issued_at_ms <= 1000:
            fail("ready_proof_window")
        return self


class CpuRestageRequest(Full):
    domain: Literal["inference.cpu-restage"]
    restage_id: Id
    binding: Binding
    old_lease_id: Id
    old_payload_digest: Digest
    new_lease_id: Id
    new_payload_digest: Digest
    original_deadline_ms: Millis
    restage_index: Literal[1]
    old_abort: StagingAbort
    ready_proof: ReadyAllocationProof

    @model_validator(mode="after")
    def request(self) -> Self:
        if self.old_lease_id == self.new_lease_id or self.old_payload_digest == self.new_payload_digest:
            fail("restage_identity")
        if self.old_abort.lease_id != self.old_lease_id or self.old_abort.binding_digest != model_digest(self.binding) or self.old_abort.reason != "expired":
            fail("restage_abort_binding")
        if (self.ready_proof.binding, self.ready_proof.original_lease_id, self.ready_proof.original_payload_digest) != (
            self.binding, self.old_lease_id, self.old_payload_digest
        ):
            fail("restage_ready_binding")
        return self


class ReadinessRebindRequest(Full):
    domain: Literal["compute.readiness-rebind"]
    restage: CpuRestageRequest
    compute_request: ComputeStartRequest
    operation: Literal["cpu-readiness-rebind-only"]

    @model_validator(mode="after")
    def rebind(self) -> Self:
        request = self.compute_request
        if request.compute_mode != "reuse-ready" or request.permit.compute_mode != "reuse-ready":
            fail("readiness_rebind_mode")
        if (request.binding, request.payload_digest, request.staging_receipt.lease_id) != (
            self.restage.binding, self.restage.new_payload_digest, self.restage.new_lease_id
        ):
            fail("readiness_rebind_binding")
        if request.permit.permit_id == self.restage.ready_proof.allocated_compute_permit_id:
            fail("readiness_rebind_needs_fresh_permit")
        return self


class ReadinessRebindReceipt(Full):
    domain: Literal["compute.ready-rebound"]
    restage_id: Id
    old_ready_proof_id: Id
    new_lease_id: Id
    allocation_handle_digest: Digest
    compute_receipt: ComputeReceipt
    operation: Literal["cpu-readiness-rebind-only"]
    fresh_generation_required: Literal[True]


# Additive academic service extension. No native session or student-shaped Owner.
def _native_part_receipt_shape(receipt):
    accepted = receipt.outcome in {"accepted", "duplicate"}
    if accepted != receipt.persisted or accepted != (receipt.refusal_code is None):
        fail("native_part_receipt_shape")
    if accepted and receipt.retry.mode != "never":
        fail("native_part_receipt_retry")
    if not accepted:
        if receipt.retry.mode == "retry-identical-transport" and receipt.refusal_code != "unavailable":
            fail("native_part_receipt_retry")
        if receipt.retry.mode == "new-checkpoint" and receipt.refusal_code not in {"expired", "source-changed"}:
            fail("native_part_receipt_retry")
    if receipt.part_index >= receipt.part_count:
        fail("part_position")
    return receipt


class AcademicPartReceipt(Full):
    domain: Literal["academic.part-receipt"]
    site: Site
    transfer_id: Id
    part_index: Annotated[int, Field(strict=True, ge=0, le=49)]
    part_count: Annotated[int, Field(strict=True, ge=1, le=50)]
    resource_digest: Digest
    part_sha256: Digest
    byte_length: Annotated[int, Field(strict=True, ge=1, le=524_288)]
    request_digest: Digest
    request_nonce: Id
    outcome: Literal["accepted", "duplicate", "refused"]
    refusal_code: RefusalCode | None
    retry: RetryDirective
    persisted: bool
    original_complete: Literal[False]
    native_ack: Literal[False]
    index_ready: Literal[False]

    @model_validator(mode="after")
    def receipt(self) -> Self:
        return _native_part_receipt_shape(self)


class NativeImagePartReceipt(Full):
    domain: Literal["native.image-part-receipt"]
    site: Site
    binding_digest: Digest
    transfer_id: Id
    part_index: Annotated[int, Field(strict=True, ge=0, le=15)]
    part_count: Annotated[int, Field(strict=True, ge=1, le=16)]
    resource_digest: Digest
    part_sha256: Digest
    byte_length: Annotated[int, Field(strict=True, ge=1, le=524_288)]
    request_digest: Digest
    request_nonce: Id
    outcome: Literal["accepted", "duplicate", "refused"]
    refusal_code: RefusalCode | None
    retry: RetryDirective
    persisted: bool
    original_complete: Literal[False]
    native_ack: Literal[False]
    index_ready: Literal[False]

    @model_validator(mode="after")
    def receipt(self) -> Self:
        return _native_part_receipt_shape(self)


class AcademicCheckpointRequest(Full):
    domain: Literal["academic.checkpoint-request"]
    site: Site
    service_identity: Literal["academic-library-worker"]
    activation: Literal["requires-C5-activation"]
    ingest_id: Uuid
    checkpoint_id: Id
    resource: AcademicResource
    catalog_event_id: Id
    catalog_digest: Digest
    source_observation_digest: Digest
    transfer_manifest_digest: Digest
    deployments: DeploymentManifest
    deployment_manifest_digest: Digest
    stage: Literal["compute-start", "embedding"]
    required_roles: Annotated[list[Literal["embedding"]], Field(min_length=1, max_length=1)]
    consumer: Literal["gateway"]
    original_deadline_ms: Millis
    requested_at_ms: Millis
    deadline_ms: Millis
    transport_attempt: Annotated[int, Field(strict=True, ge=1, le=3)]
    automatic_paid_dispatch: Literal[False]
    readiness_origin: Literal["requires-C5-trusted-ready-registry"]
    ready_receipt_digest: Digest | None
    allocation_handle_digest: Digest | None
    compute_permit_id: Id | None

    @model_validator(mode="after")
    def request(self) -> Self:
        if self.resource.site != self.site:
            fail("academic_service_site")
        if self.deployment_manifest_digest != model_digest(self.deployments) or [role.role for role in self.deployments.roles] != ["embedding"]:
            fail("academic_service_deployments")
        if not self.requested_at_ms < self.deadline_ms <= self.original_deadline_ms <= self.requested_at_ms + 300_000 or self.deadline_ms - self.requested_at_ms > 30_000:
            fail("academic_service_window")
        ready = (self.ready_receipt_digest, self.allocation_handle_digest, self.compute_permit_id)
        if (self.stage == "embedding" and any(value is None for value in ready)) or (self.stage == "compute-start" and any(value is not None for value in ready)):
            fail("academic_service_readiness_shape")
        return self


class AcademicServicePermit(Full):
    domain: Literal["academic.service-permit"]
    site: Site
    service_identity: Literal["academic-library-worker"]
    activation: Literal["requires-C5-activation"]
    permit_id: Id
    checkpoint_id: Id
    ingest_id: Uuid
    request_digest: Digest
    resource: AcademicResource
    catalog_digest: Digest
    source_observation_digest: Digest
    transfer_manifest_digest: Digest
    deployment_manifest_digest: Digest
    stage: Literal["compute-start", "embedding"]
    required_roles: Annotated[list[Literal["embedding"]], Field(min_length=1, max_length=1)]
    consumer: Literal["gateway"]
    original_deadline_ms: Millis
    issued_at_ms: Millis
    start_before_ms: Millis
    single_use: Literal[True]
    readiness_origin: Literal["requires-C5-trusted-ready-registry"]
    ready_receipt_digest: Digest | None
    allocation_handle_digest: Digest | None
    compute_permit_id: Id | None

    @model_validator(mode="after")
    def permit(self) -> Self:
        if self.site != self.resource.site:
            fail("academic_service_site")
        if not self.issued_at_ms < self.start_before_ms <= self.original_deadline_ms or self.start_before_ms - self.issued_at_ms > 1000:
            fail("academic_service_window")
        ready = (self.ready_receipt_digest, self.allocation_handle_digest, self.compute_permit_id)
        if (self.stage == "embedding" and any(value is None for value in ready)) or (self.stage == "compute-start" and any(value is not None for value in ready)):
            fail("academic_service_readiness_shape")
        if self.compute_permit_id == self.permit_id:
            fail("academic_service_fresh_permit")
        return self


class AcademicCheckpointDecision(Full):
    domain: Literal["academic.checkpoint-decision"]
    site: Site
    ingest_id: Uuid
    checkpoint_id: Id
    request_digest: Digest
    stage: Literal["compute-start", "embedding"]
    outcome: Literal["allow", "deny"]
    permit: AcademicServicePermit | None
    code: RefusalCode | None
    retry: RetryDirective
    decided_at_ms: Millis

    @model_validator(mode="after")
    def decision(self) -> Self:
        if self.outcome == "allow":
            if self.permit is None or self.code is not None or self.retry.mode != "never":
                fail("academic_service_decision")
            permit = self.permit
            if (permit.site, permit.ingest_id, permit.checkpoint_id, permit.request_digest, permit.stage, permit.issued_at_ms) != (
                self.site, self.ingest_id, self.checkpoint_id, self.request_digest, self.stage, self.decided_at_ms
            ):
                fail("academic_service_decision_binding")
        elif self.permit is not None or self.code is None:
            fail("academic_service_decision")
        if self.outcome == "deny":
            if self.retry.mode == "retry-identical-transport" and self.code != "unavailable":
                fail("academic_service_retry")
            if self.retry.mode == "new-checkpoint" and self.code not in {"expired", "source-changed"}:
                fail("academic_service_retry")
        return self


# Additive resource-lifecycle extension. Models never establish physical facts.
class PrivateIngestRequest(Full):
    domain: Literal["private.ingest-request"]
    owner: Owner
    family_id: Uuid
    session_epoch: Revision
    resource: PrivateResource
    upload_id: Uuid
    ingest_id: Uuid
    checkpoint_id: Id
    storage_receipt_digest: Digest
    ownership_ack_digest: Digest
    extraction_manifest_digest: Digest
    deployments: DeploymentManifest
    deployment_manifest_digest: Digest
    stage: Literal["compute-start", "embedding"]
    required_roles: Annotated[list[Literal["embedding"]], Field(min_length=1, max_length=1)]
    consumer: Literal["gateway"]
    original_deadline_ms: Millis
    requested_at_ms: Millis
    deadline_ms: Millis
    transport_attempt: Annotated[int, Field(strict=True, ge=1, le=3)]
    activation: Literal["requires-C5-activation"]
    readiness_origin: Literal["requires-C5-trusted-ready-registry"]
    ready_receipt_digest: Digest | None
    allocation_handle_digest: Digest | None
    compute_permit_id: Id | None
    automatic_paid_dispatch: Literal[False]

    @model_validator(mode="after")
    def request(self) -> Self:
        check_resource_owner(self.resource, self.owner)
        if self.deployment_manifest_digest != model_digest(self.deployments) or [role.role for role in self.deployments.roles] != ["embedding"]:
            fail("private_ingest_deployments")
        if not self.requested_at_ms < self.deadline_ms <= self.original_deadline_ms <= self.requested_at_ms + 300_000 or self.deadline_ms - self.requested_at_ms > 30_000:
            fail("private_ingest_window")
        ready = (self.ready_receipt_digest, self.allocation_handle_digest, self.compute_permit_id)
        if (self.stage == "embedding" and any(value is None for value in ready)) or (self.stage == "compute-start" and any(value is not None for value in ready)):
            fail("private_ingest_readiness_shape")
        return self


class PrivateIngestPermit(Full):
    domain: Literal["private.ingest-permit"]
    current_session: SessionAuthority
    resource: PrivateResource
    upload_id: Uuid
    ingest_id: Uuid
    checkpoint_id: Id
    permit_id: Id
    request_digest: Digest
    storage_receipt_digest: Digest
    ownership_ack_digest: Digest
    extraction_manifest_digest: Digest
    deployment_manifest_digest: Digest
    stage: Literal["compute-start", "embedding"]
    required_roles: Annotated[list[Literal["embedding"]], Field(min_length=1, max_length=1)]
    consumer: Literal["gateway"]
    original_deadline_ms: Millis
    issued_at_ms: Millis
    start_before_ms: Millis
    single_use: Literal[True]
    activation: Literal["requires-C5-activation"]
    readiness_origin: Literal["requires-C5-trusted-ready-registry"]
    ready_receipt_digest: Digest | None
    allocation_handle_digest: Digest | None
    compute_permit_id: Id | None

    @model_validator(mode="after")
    def permit(self) -> Self:
        check_resource_owner(self.resource, self.current_session.owner)
        if not self.current_session.issued_at_ms <= self.issued_at_ms < self.start_before_ms <= min(self.current_session.expires_at_ms, self.original_deadline_ms) or self.start_before_ms - self.issued_at_ms > 1000:
            fail("private_ingest_window")
        ready = (self.ready_receipt_digest, self.allocation_handle_digest, self.compute_permit_id)
        if (self.stage == "embedding" and any(value is None for value in ready)) or (self.stage == "compute-start" and any(value is not None for value in ready)):
            fail("private_ingest_readiness_shape")
        if self.permit_id == self.compute_permit_id:
            fail("private_ingest_fresh_permit")
        return self


class PrivateIngestDecision(Full):
    domain: Literal["private.ingest-decision"]
    owner: Owner
    family_id: Uuid
    session_epoch: Revision
    resource: PrivateResource
    ingest_id: Uuid
    checkpoint_id: Id
    request_digest: Digest
    stage: Literal["compute-start", "embedding"]
    outcome: Literal["allow", "deny"]
    permit: PrivateIngestPermit | None
    code: RefusalCode | None
    retry: RetryDirective
    decided_at_ms: Millis

    @model_validator(mode="after")
    def decision(self) -> Self:
        check_resource_owner(self.resource, self.owner)
        if self.outcome == "allow":
            if self.permit is None or self.code is not None or self.retry.mode != "never":
                fail("private_ingest_decision")
            permit = self.permit
            if (permit.current_session.owner, permit.current_session.family_id, permit.current_session.session_epoch,
                permit.resource, permit.ingest_id, permit.checkpoint_id, permit.request_digest, permit.stage, permit.issued_at_ms) != (
                self.owner, self.family_id, self.session_epoch, self.resource, self.ingest_id, self.checkpoint_id,
                self.request_digest, self.stage, self.decided_at_ms
            ):
                fail("private_ingest_decision_binding")
        elif self.permit is not None or self.code is None:
            fail("private_ingest_decision")
        if self.outcome == "deny":
            if self.retry.mode == "retry-identical-transport" and self.code != "unavailable":
                fail("private_ingest_retry")
            if self.retry.mode == "new-checkpoint" and self.code not in {"expired", "source-changed"}:
                fail("private_ingest_retry")
        return self


class AcademicCleanupReceipt(Full):
    domain: Literal["academic.cleanup-receipt"]
    site: Site
    service_identity: Literal["academic-library-worker"]
    receipt_id: Id
    resource: AcademicResource
    source_event_id: Id
    source_idempotency_key: Digest
    operation_id: Id
    operation_fence: Revision
    tombstone_digest: Digest
    state: Literal["complete"]
    remaining_old_vectors: Literal[0]
    remaining_active_resource_rows: Literal[0]
    remaining_readable_parts: Literal[0]
    observed_at_ms: Millis

    @model_validator(mode="after")
    def scope(self) -> Self:
        if self.site != self.resource.site or self.operation_fence < self.resource.catalog_generation:
            fail("academic_cleanup_scope")
        return self


class AcademicIndexReadyReceipt(Full):
    domain: Literal["academic.index-ready"]
    site: Site
    service_identity: Literal["academic-library-worker"]
    receipt_id: Id
    ingest_id: Uuid
    resource: AcademicResource
    source_event_id: Id
    source_idempotency_key: Digest
    operation_id: Id
    operation_fence: Revision
    catalog_digest: Digest
    transfer_manifest_digest: Digest
    extraction_manifest_digest: Digest
    parser_digest: Digest
    chunker_digest: Digest
    embedding_digest: Digest
    tokenizer_digest: Digest
    schema_version: Revision
    artifact_fingerprint: Digest
    indexed_chunk_count: Annotated[int, Field(strict=True, ge=1, le=100_000)]
    remaining_index_tasks: Literal[0]
    state: Literal["ready"]
    observed_at_ms: Millis

    @model_validator(mode="after")
    def scope(self) -> Self:
        if self.site != self.resource.site or self.operation_fence != self.resource.catalog_generation:
            fail("academic_index_scope")
        return self


ControlPayload = Annotated[
    BrowserAuthAuthority | SessionRevoke | NativeJobEnvelope | ConversationMetadata |
    HistoryRead | HistoryCertificate | ViewAuthority | FileReadAuthority | SourceRevocation |
    PrivateUploadIntent | PrivateStorageReceipt | PrivateOwnershipAck | PrivateReady | PrivateReuseAuthority |
    ResourceTombstone | IdentityRetirement | Feedback | TraceIntent | Capabilities | StagePermit | EncryptedResult |
    CheckpointRequest | CheckpointDecision | JobStatus | DeadLetterReceipt | DerivationReceipt |
    DeletionReceipt | TraceReceipt | TraceRetraction | TraceRetractionReceipt | AcademicCatalog |
    AcademicTombstone | ComputeReceipt | AcademicCheckpointRequest | AcademicCheckpointDecision |
    PrivateIngestRequest | PrivateIngestDecision | AcademicCleanupReceipt | AcademicIndexReadyReceipt,
    Field(discriminator="domain"),
]

PURPOSE_BY_DOMAIN = {
    "browser.bootstrap": "chat-metadata", "browser.renew": "chat-metadata",
    "session.revoke": "chat-metadata", "conversation.register": "chat-metadata",
    "conversation.rename": "chat-metadata", "conversation.archive": "chat-metadata",
    "history.read": "chat-metadata", "history.certificate": "chat-metadata",
    "history.view": "chat-metadata", "result.view": "chat-metadata", "source.revoke": "chat-metadata",
    "summary.ready": "chat-metadata", "memory.ready": "chat-metadata", "derivative.deletion": "chat-metadata",
    "native.turn": "jobs", "stage.permit": "jobs", "trace.export": "jobs",
    "checkpoint.request": "jobs", "checkpoint.decision": "jobs", "job.status": "jobs",
    "transport.dead-letter": "jobs", "compute.ready": "jobs",
    "private.upload": "library", "private.storage-receipt": "library", "private.ownership-ack": "library",
    "private.ready": "library", "private.reuse": "library", "private.file-read": "library",
    "resource.delete": "library", "resource.forget": "library", "identity.retire": "chat-metadata",
    "feedback.record": "native-feedback", "trace.receipt": "chat-metadata", "trace.retract": "chat-metadata",
    "trace.retraction-receipt": "chat-metadata", "capabilities.advertise": "library-admin",
    "academic.catalog": "library-admin", "academic.tombstone": "library-admin", "result.encrypted": "result-write",
    "academic.checkpoint-request": "library-admin", "academic.checkpoint-decision": "library-admin",
    "private.ingest-request": "library", "private.ingest-decision": "library",
    "academic.cleanup-receipt": "library-admin", "academic.index-ready": "library-admin",
}
RAG_TO_NATIVE = {"checkpoint.request", "job.status", "transport.dead-letter", "history.read", "summary.ready",
    "memory.ready", "derivative.deletion", "private.storage-receipt", "private.ready", "trace.export",
    "trace.receipt", "trace.retraction-receipt", "compute.ready", "result.encrypted", "academic.checkpoint-request",
    "private.ingest-request", "academic.cleanup-receipt", "academic.index-ready"}


def payload_binding(payload):
    if isinstance(payload, NativeJobEnvelope):
        return payload.authority.binding
    if isinstance(payload, CheckpointRequest):
        return payload.manifest.binding
    if isinstance(payload, ViewAuthority):
        return payload.original_binding
    return getattr(payload, "binding", None)


def payload_owner(payload) -> Owner | None:
    if isinstance(payload, (Capabilities, AcademicCatalog, AcademicTombstone, AcademicCheckpointRequest, AcademicCheckpointDecision, AcademicCleanupReceipt, AcademicIndexReadyReceipt)):
        return None
    binding = payload_binding(payload)
    if binding is not None:
        return binding.conversation.owner
    owner = getattr(payload, "owner", None)
    if owner is not None:
        return owner
    session = getattr(payload, "current_session", None)
    if session is not None:
        return session.owner
    conversation = getattr(payload, "conversation", None)
    return conversation.owner if conversation is not None else None


class ControlEvent(Wire):
    event_id: Id
    idempotency_key: Digest
    payload: ControlPayload


class FullControl(Full):
    direction: Literal["native-to-rag", "rag-to-native"]
    domain: Literal["control.full"]
    site: Site
    purpose: Purpose
    owner: Owner | None
    channel_id: Id | None
    poll_nonce: Id
    events: Annotated[list[ControlEvent], Field(max_length=25)]

    @model_validator(mode="after")
    def route(self) -> Self:
        unique([event.event_id for event in self.events])
        unique([event.idempotency_key for event in self.events])
        if self.purpose == "library-admin":
            if self.owner is not None or self.channel_id is not None:
                fail("admin_scope_mismatch")
        elif self.owner is None or self.owner.site != self.site or self.channel_id is None:
            fail("owner_scope_missing")
        for event in self.events:
            payload = event.payload
            if PURPOSE_BY_DOMAIN[payload.domain] != self.purpose:
                fail("purpose_domain_mismatch")
            if payload.domain != "capabilities.advertise":
                expected_direction = "rag-to-native" if payload.domain in RAG_TO_NATIVE else "native-to-rag"
                if self.direction != expected_direction:
                    fail("event_direction")
            if isinstance(payload, (Capabilities, AcademicCatalog, AcademicTombstone, AcademicCheckpointRequest, AcademicCheckpointDecision, AcademicCleanupReceipt, AcademicIndexReadyReceipt)):
                if hasattr(payload, "site") and payload.site != self.site:
                    fail("cross_site")
                continue
            if isinstance(payload, PrivateReady):
                resource = payload.resource
                if self.owner is None:
                    fail("owner_scope_missing")
                check_resource_owner(resource, self.owner)
            elif payload_owner(payload) != self.owner:
                fail("cross_owner")
            # Job-bound payloads use the child channel; owner-level metadata uses parent.
            binding = payload_binding(payload)
            conversation = getattr(payload, "conversation", None)
            expected = binding.conversation.channel_id if binding is not None else conversation.channel_id if conversation is not None else self.owner.parent_channel_id
            if self.channel_id != expected:
                fail("cross_channel")
        return self


class EventAck(Wire):
    event_id: Id
    idempotency_key: Digest
    outcome: Literal["accepted", "duplicate", "refused"]
    refusal_code: RefusalCode | None
    retry: RetryDirective

    @model_validator(mode="after")
    def refusal(self) -> Self:
        if (self.outcome == "refused") != (self.refusal_code is not None):
            fail("ack_shape")
        if self.outcome != "refused" and self.retry.mode != "never":
            fail("ack_retry_shape")
        if self.outcome == "refused" and self.retry.mode == "retry-identical-transport" and self.refusal_code != "unavailable":
            fail("ack_retry_shape")
        if self.outcome == "refused" and self.retry.mode == "new-checkpoint" and self.refusal_code not in {"expired", "source-changed"}:
            fail("ack_retry_shape")
        return self


class FullResponse(Full):
    direction: Literal["rag-to-native"]
    owner: Owner | None
    channel_id: Id | None
    events: Annotated[list[ControlEvent], Field(max_length=25)]
    domain: Literal["control.response"]
    site: Site
    purpose: Purpose
    poll_nonce: Id
    request_digest: Digest
    acks: Annotated[list[EventAck], Field(max_length=25)]

    @model_validator(mode="after")
    def distinct(self) -> Self:
        FullControl.model_validate({"contract": self.contract, "profile": self.profile, "domain": "control.full",
            "direction": self.direction, "site": self.site, "purpose": self.purpose, "owner": self.owner,
            "channel_id": self.channel_id, "poll_nonce": self.poll_nonce, "events": self.events})
        unique([ack.event_id for ack in self.acks])
        unique([ack.idempotency_key for ack in self.acks])
        return self


SCHEMA_MODELS = {
    "private_ingest_request": PrivateIngestRequest, "private_ingest_permit": PrivateIngestPermit,
    "private_ingest_decision": PrivateIngestDecision, "academic_cleanup_receipt": AcademicCleanupReceipt,
    "academic_index_ready_receipt": AcademicIndexReadyReceipt,
    "binding": Binding, "session_authority": SessionAuthority, "conversation": Conversation,
    "selection": Selection, "citation": SourceCitation, "deployment_manifest": DeploymentManifest,
    "prompt_manifest": PromptManifest, "native_turn_authority": NativeTurnAuthority,
    "browser_job_submit": BrowserJobSubmit, "browser_auth_start": BrowserAuthStart,
    "browser_auth_authority": BrowserAuthAuthority, "browser_auth_exchange": BrowserAuthExchange,
    "browser_token_receipt": BrowserTokenReceipt, "session_revoke": SessionRevoke,
    "view_authority": ViewAuthority, "stage_permit": StagePermit, "private_upload_intent": PrivateUploadIntent,
    "private_storage_receipt": PrivateStorageReceipt, "private_ready": PrivateReady,
    "resource_tombstone": ResourceTombstone, "conversation_metadata": ConversationMetadata,
    "history_read": HistoryRead, "feedback": Feedback, "trace_intent": TraceIntent,
    "capabilities": Capabilities, "encrypted_result": EncryptedResult,
    "file_read_authority": FileReadAuthority, "private_file_part": PrivateFilePart,
    "native_job_envelope": NativeJobEnvelope, "inference_request": InferenceRequest,
    "compute_start_request": ComputeStartRequest, "answer_payload": AnswerPayload,
    "source_revocation": SourceRevocation, "control": FullControl, "response": FullResponse,
}

# Every concrete wire class has a schema and generated valid/negative vectors.
for _name, _model in tuple(globals().items()):
    if isinstance(_model, type) and issubclass(_model, Wire) and _model not in {Wire, Full} and _model not in SCHEMA_MODELS.values():
        _schema_name = re.sub(r"(?<!^)(?=[A-Z])", "_", _name).lower()
        SCHEMA_MODELS[_schema_name] = _model

for _model in SCHEMA_MODELS.values():
    _model.model_rebuild()
