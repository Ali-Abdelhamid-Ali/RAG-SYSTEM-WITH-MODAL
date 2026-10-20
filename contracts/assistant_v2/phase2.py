"""Negotiated Phase-2 metadata contracts; no IO, grants, or application imports.

The legacy assistant-v2 transport remains frozen. These documents require an
explicit adapter/negotiation before use in control, files, inference or Vault.
"""
from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from contracts.assistant_v2.models import (
    DERIVATIVE_TTL_SECONDS,
    Binding,
    Deployment,
    Digest,
    Millis,
    Opaque,
    PrivateTuple,
    PromptDependency,
    Revision,
    Site,
    VersionPins,
    WireModel,
)
from contracts.assistant_v2.rules import canonical_json, sha256

PHASE2_REVISION = "assistant-v2-phase2-v1"
PDF_BYTES = 25 * 1024 * 1024
IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_PIXELS = 12_000_000
HISTORY_MESSAGES = 8
HISTORY_TOKENS = 2048
HISTORY_BYTES = 32_768

Feature = Literal["private_resources", "images", "history", "memory", "selection"]


class Phase2Code(StrEnum):
    INVALID_CONTRACT = "invalid_contract"
    CLIENT_OWNER_FORBIDDEN = "client_owner_forbidden"
    PROFILE_DISABLED = "profile_disabled"
    NOT_AUTHORIZED = "not_authorized"
    DEPENDENCY_MISMATCH = "dependency_mismatch"
    SIZE_LIMIT = "size_limit"
    TOMBSTONED = "tombstoned"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    STALE_REVISION = "stale_revision"
    IMAGE_NOT_SANITIZED = "image_not_sanitized"
    HISTORY_WINDOW_LIMIT = "history_window_limit"
    MEMORY_REVOKED = "memory_revoked"


_COMMON = frozenset({
    Phase2Code.INVALID_CONTRACT, Phase2Code.CLIENT_OWNER_FORBIDDEN,
    Phase2Code.PROFILE_DISABLED, Phase2Code.NOT_AUTHORIZED,
    Phase2Code.DEPENDENCY_MISMATCH,
})
REFUSAL_REASONS = {
    "private_resources": _COMMON | {Phase2Code.SIZE_LIMIT, Phase2Code.TOMBSTONED, Phase2Code.DEADLINE_EXCEEDED},
    "images": _COMMON | {Phase2Code.SIZE_LIMIT, Phase2Code.IMAGE_NOT_SANITIZED, Phase2Code.TOMBSTONED, Phase2Code.DEADLINE_EXCEEDED},
    "history": _COMMON | {Phase2Code.HISTORY_WINDOW_LIMIT, Phase2Code.DEADLINE_EXCEEDED},
    "memory": _COMMON | {Phase2Code.MEMORY_REVOKED, Phase2Code.DEADLINE_EXCEEDED, Phase2Code.TOMBSTONED},
    "selection": _COMMON | {Phase2Code.STALE_REVISION, Phase2Code.TOMBSTONED},
}


class Phase2Refusal(WireModel):
    contract: Literal["assistant-v2-phase2-v1"]
    feature: Feature
    code: Phase2Code
    request_id: Opaque
    retryable: Annotated[bool, Field(strict=True)]

    @model_validator(mode="after")
    def closed_reasons(self) -> Self:
        if self.code not in REFUSAL_REASONS[self.feature]:
            raise ValueError("invalid_contract")
        return self


class Capabilities(WireModel):
    private_resources: Annotated[bool, Field(strict=True)] = False
    images: Annotated[bool, Field(strict=True)] = False
    history: Annotated[bool, Field(strict=True)] = False
    memory: Annotated[bool, Field(strict=True)] = False
    selection: Annotated[bool, Field(strict=True)] = False

    @model_validator(mode="after")
    def prerequisites(self) -> Self:
        if self.images and not self.private_resources:
            raise ValueError("profile_disabled")
        return self


class ThreadScope(WireModel):
    site: Site
    owner_pseudonym: Opaque
    channel_id: Opaque
    thread_id: Opaque


class Retained(WireModel):
    """Original creation time survives copying, retry, approval and re-encoding."""
    created_at_ms: Millis
    expires_at_ms: Millis

    @model_validator(mode="after")
    def bounded_retention(self) -> Self:
        if not 0 < self.expires_at_ms - self.created_at_ms <= DERIVATIVE_TTL_SECONDS * 1000:
            raise ValueError("deadline_exceeded")
        return self


class PrivateResource(Retained):
    resource: PrivateTuple
    visibility: Literal["owner-only"]
    source_digest: Digest
    byte_length: Annotated[int, Field(strict=True, ge=1, le=PDF_BYTES)]
    page_count: Annotated[int, Field(strict=True, ge=1, le=200)]
    media_type: Literal["application/pdf"]
    generation: Revision


class ImageInput(Retained):
    dependency_id: Opaque
    resource: PrivateTuple
    file_id: Opaque
    file_revision: Revision
    source_digest: Digest
    digest: Digest  # The exact sanitized bytes consumed by vision, never the original.
    source_byte_length: Annotated[int, Field(strict=True, ge=1, le=IMAGE_BYTES)]
    byte_length: Annotated[int, Field(strict=True, ge=1, le=IMAGE_BYTES)]
    source_width: Annotated[int, Field(strict=True, ge=1, le=IMAGE_PIXELS)]
    source_height: Annotated[int, Field(strict=True, ge=1, le=IMAGE_PIXELS)]
    width: Annotated[int, Field(strict=True, ge=1, le=IMAGE_PIXELS)]
    height: Annotated[int, Field(strict=True, ge=1, le=IMAGE_PIXELS)]
    media_type: Literal["image/jpeg", "image/png", "image/webp"]
    reencoded: Literal[True]
    exif_stripped: Literal[True]
    animated: Literal[False] = False

    @field_validator("reencoded", "exif_stripped", "animated", mode="before")
    @classmethod
    def strict_flags(cls, value: object) -> object:
        if type(value) is not bool:
            raise ValueError("invalid_contract")
        return value

    @model_validator(mode="after")
    def bound_decoded_pixels_and_file(self) -> Self:
        if self.width * self.height > IMAGE_PIXELS or self.source_width * self.source_height > IMAGE_PIXELS:
            raise ValueError("size_limit")
        if self.file_revision != self.resource.resource_version:
            raise ValueError("dependency_mismatch")
        return self


class HistoryEntry(Retained):
    dependency_id: Opaque
    source_id: Opaque
    source_revision: Revision
    role: Literal["user", "assistant", "summary"]
    digest: Digest
    token_count: Annotated[int, Field(strict=True, ge=1, le=HISTORY_TOKENS)]
    byte_length: Annotated[int, Field(strict=True, ge=1, le=HISTORY_BYTES)]
    derived_from: Annotated[list[Opaque], Field(max_length=100)] = Field(default_factory=list)

    @model_validator(mode="after")
    def tracked_answer_ancestors(self) -> Self:
        if self.role in {"assistant", "summary"} and not self.derived_from:
            raise ValueError("dependency_mismatch")
        if len(set(self.derived_from)) != len(self.derived_from):
            raise ValueError("dependency_mismatch")
        return self


class HistoryWindow(WireModel):
    scope: ThreadScope
    entries: Annotated[list[HistoryEntry], Field(min_length=1, max_length=HISTORY_MESSAGES)]

    @model_validator(mode="after")
    def aggregate_caps(self) -> Self:
        if sum(e.token_count for e in self.entries) > HISTORY_TOKENS or sum(e.byte_length for e in self.entries) > HISTORY_BYTES:
            raise ValueError("history_window_limit")
        if len({e.dependency_id for e in self.entries}) != len(self.entries) or len({e.source_id for e in self.entries}) != len(self.entries):
            raise ValueError("dependency_mismatch")
        return self


class MemoryFact(Retained):
    fact_id: Opaque
    version: Revision
    scope: ThreadScope
    digest: Digest
    derived_from: Annotated[list[Opaque], Field(min_length=1, max_length=100)]
    approved: Literal[True]
    revocation_revision: Revision
    revoked_at_ms: Millis | None = None

    @field_validator("approved", mode="before")
    @classmethod
    def strict_approval(cls, value: object) -> object:
        if type(value) is not bool:
            raise ValueError("invalid_contract")
        return value

    @model_validator(mode="after")
    def dependency_uniqueness(self) -> Self:
        if len(set(self.derived_from)) != len(self.derived_from) or self.fact_id in self.derived_from:
            raise ValueError("dependency_mismatch")
        return self


class MemoryRevocation(WireModel):
    scope: ThreadScope
    fact_id: Opaque
    revocation_revision: Revision
    generation: Revision
    reason: Literal["forgotten", "dependency-revoked", "thread-deleted", "expired"]
    occurred_at_ms: Millis


class SelectionChoice(WireModel):
    """Untrusted IDs only; Frappe resolves hierarchy and owner tuples live."""
    course_id: Opaque
    chapter_id: Opaque | None = None
    lesson_id: Opaque | None = None
    private_resource_ids: Annotated[list[Opaque], Field(max_length=20)] = Field(default_factory=list)

    @model_validator(mode="after")
    def hierarchy_and_duplicates(self) -> Self:
        if self.lesson_id is not None and self.chapter_id is None:
            raise ValueError("invalid_contract")
        if len(set(self.private_resource_ids)) != len(self.private_resource_ids):
            raise ValueError("invalid_contract")
        return self


class ClientPhase2Submission(WireModel):
    question: Annotated[str, Field(min_length=1, max_length=16_000)]
    selection: SelectionChoice
    expected_selection_revision: Revision


class SelectionRevision(WireModel):
    scope: ThreadScope
    revision: Revision
    choice: SelectionChoice
    private_resources: Annotated[list[PrivateTuple], Field(max_length=20)] = Field(default_factory=list)

    @model_validator(mode="after")
    def resolved_private_selection(self) -> Self:
        if set(self.choice.private_resource_ids) != {r.resource_id for r in self.private_resources} or len(self.private_resources) != len(self.choice.private_resource_ids):
            raise ValueError("dependency_mismatch")
        if any((r.site, r.owner_pseudonym) != (self.scope.site, self.scope.owner_pseudonym) for r in self.private_resources):
            raise ValueError("not_authorized")
        return self


class Phase2Inputs(WireModel):
    contract: Literal["assistant-v2-phase2-v1"]
    binding: Binding
    thread_id: Opaque
    course_id: Opaque
    profile: Literal["extended"] = "extended"
    capabilities: Capabilities = Field(default_factory=Capabilities)
    private_resources: Annotated[list[PrivateResource], Field(max_length=20)] = Field(default_factory=list)
    images: Annotated[list[ImageInput], Field(max_length=4)] = Field(default_factory=list)
    history: HistoryWindow | None = None
    memory_facts: Annotated[list[MemoryFact], Field(max_length=20)] = Field(default_factory=list)
    selection: SelectionRevision | None = None

    @property
    def thread_scope(self) -> ThreadScope:
        return ThreadScope(site=self.binding.site, owner_pseudonym=self.binding.owner_pseudonym,
                           channel_id=self.binding.channel_id, thread_id=self.thread_id)

    @model_validator(mode="after")
    def explicit_features_and_binding(self) -> Self:
        for feature, content in (("private_resources", self.private_resources), ("images", self.images),
                                 ("history", self.history), ("memory", self.memory_facts), ("selection", self.selection)):
            if content and not getattr(self.capabilities, feature):
                raise ValueError("profile_disabled")
        private = [r.resource for r in self.private_resources] + [i.resource for i in self.images]
        if any((r.site, r.owner_pseudonym) != (self.binding.site, self.binding.owner_pseudonym) for r in private):
            raise ValueError("not_authorized")
        scopes = [f.scope for f in self.memory_facts]
        if self.history is not None:
            scopes.append(self.history.scope)
        if self.selection is not None:
            scopes.append(self.selection.scope)
            if self.selection.choice.course_id != self.course_id:
                raise ValueError("not_authorized")
            if self.selection.private_resources and not self.capabilities.private_resources:
                raise ValueError("profile_disabled")
            available = [r.resource for r in self.private_resources]
            if any(r not in available for r in self.selection.private_resources):
                raise ValueError("dependency_mismatch")
        if any(scope != self.thread_scope for scope in scopes):
            raise ValueError("not_authorized")
        ids = [r.resource.resource_id for r in self.private_resources] + [i.resource.resource_id for i in self.images]
        if len(ids) != len(set(ids)) or len({f.fact_id for f in self.memory_facts}) != len(self.memory_facts):
            raise ValueError("dependency_mismatch")
        input_ids = ([self.binding.source_id] + [i.dependency_id for i in self.images]
                     + [f.fact_id for f in self.memory_facts]
                     + ([e.dependency_id for e in self.history.entries] if self.history else []))
        if len(input_ids) != len(set(input_ids)):
            raise ValueError("dependency_mismatch")
        if any(f.revoked_at_ms is not None for f in self.memory_facts):
            raise ValueError("memory_revoked")
        return self


class Phase2Dependency(PromptDependency):
    kind: Literal["question", "chunk", "neighbor", "history", "summary", "image", "memory"]

    @model_validator(mode="after")
    def tracked_derivatives(self) -> Self:
        if self.kind == "memory" and not self.derived_from:
            raise ValueError("dependency_mismatch")
        if len(set(self.derived_from)) != len(self.derived_from):
            raise ValueError("dependency_mismatch")
        return self


class Phase2PromptManifest(WireModel):
    contract: Literal["assistant-v2-phase2-v1"]
    inputs: Phase2Inputs
    dependencies: Annotated[list[Phase2Dependency], Field(min_length=1, max_length=100)]
    pins: VersionPins
    deployment: Deployment
    assembled_prompt_digest: Digest
    answer_mode: Literal["grounded"] = "grounded"

    @model_validator(mode="after")
    def complete_dependency_graph(self) -> Self:
        inputs = self.inputs
        binding = inputs.binding
        seen: set[str] = set()
        question_count = 0
        history = {e.dependency_id: e for e in inputs.history.entries} if inputs.history else {}
        images = {i.dependency_id: i for i in inputs.images}
        facts = {f.fact_id: f for f in inputs.memory_facts}
        consumed: set[str] = set()
        private = [r.resource for r in inputs.private_resources]
        for d in self.dependencies:
            if d.dependency_id in seen or not set(d.derived_from).issubset(seen):
                raise ValueError("dependency_mismatch")
            seen.add(d.dependency_id)
            if d.kind == "question":
                question_count += 1
                if (d.dependency_id, d.version) != (binding.source_id, binding.source_revision) or d.resource is not None or d.derived_from:
                    raise ValueError("dependency_mismatch")
            if d.resource is not None:
                if d.resource.site != binding.site:
                    raise ValueError("not_authorized")
                if isinstance(d.resource, PrivateTuple):
                    if d.resource.owner_pseudonym != binding.owner_pseudonym:
                        raise ValueError("not_authorized")
                    if not inputs.capabilities.private_resources:
                        raise ValueError("profile_disabled")
                    if d.kind != "image" and d.resource not in private:
                        raise ValueError("dependency_mismatch")
                    if inputs.selection is not None and d.kind != "image" and d.resource not in inputs.selection.private_resources:
                        raise ValueError("not_authorized")
                else:
                    choice = inputs.selection.choice if inputs.selection is not None else None
                    if d.resource.course_id != inputs.course_id or (choice is not None and choice.lesson_id is not None and d.resource.lesson_id != choice.lesson_id):
                        raise ValueError("not_authorized")
            if d.kind == "summary" and not inputs.capabilities.history:
                raise ValueError("profile_disabled")
            item = history.get(d.dependency_id) if d.kind in {"history", "summary"} else images.get(d.dependency_id) if d.kind == "image" else facts.get(d.dependency_id) if d.kind == "memory" else None
            if d.kind in {"history", "summary", "image", "memory"}:
                if item is None or d.digest != item.digest:
                    raise ValueError("dependency_mismatch")
                consumed.add(d.dependency_id)
                expected_version = item.source_revision if isinstance(item, HistoryEntry) else item.file_revision if isinstance(item, ImageInput) else item.version
                if d.version != expected_version:
                    raise ValueError("dependency_mismatch")
                if isinstance(item, ImageInput):
                    if d.resource != item.resource or d.derived_from:
                        raise ValueError("dependency_mismatch")
                elif d.derived_from != item.derived_from or d.resource is not None:
                    raise ValueError("dependency_mismatch")
                if isinstance(item, HistoryEntry) and (d.kind == "summary") != (item.role == "summary"):
                    raise ValueError("dependency_mismatch")
        if question_count != 1 or consumed != set(history) | set(images) | set(facts):
            raise ValueError("dependency_mismatch")
        # A summary/fact/copy cannot outlive the derivative ancestors it uses.
        expiry = {key: item.expires_at_ms for key, item in {**history, **images, **facts}.items()}
        for d in self.dependencies:
            if isinstance(d.resource, PrivateTuple):
                source = next((r for r in inputs.private_resources if r.resource == d.resource), None)
                if source is not None:
                    expiry[d.dependency_id] = source.expires_at_ms
        for d in self.dependencies:
            if d.dependency_id in expiry and any(expiry[d.dependency_id] > expiry[parent] for parent in d.derived_from if parent in expiry):
                raise ValueError("deadline_exceeded")
        return self


class Phase2RefusalError(ValueError):
    """Metadata-only reference refusal, safe to map to Phase2Refusal."""
    def __init__(self, feature: Feature, code: Phase2Code):
        self.feature = feature
        self.code = code
        super().__init__(code.value)


def validate_phase2_live(inputs: Phase2Inputs, *, binding: Binding, thread_id: str, course_id: str,
                         enabled: Capabilities, now_ms: int, selection_revision: int | None) -> None:
    """Reference fresh-state checks; native dependency grants remain mandatory.

    `enabled` is current operator policy, never the document's requested flags.
    Current source/version/tombstone/fact-revocation checks must follow under
    the native policy checkpoint at every operation/delivery/view.
    """
    if inputs.binding != binding or inputs.thread_id != thread_id or inputs.course_id != course_id:
        raise Phase2RefusalError("selection", Phase2Code.NOT_AUTHORIZED)
    for feature in REFUSAL_REASONS:
        if getattr(inputs.capabilities, feature) and not getattr(enabled, feature):
            raise Phase2RefusalError(feature, Phase2Code.PROFILE_DISABLED)
    if inputs.selection is not None and inputs.selection.revision != selection_revision:
        raise Phase2RefusalError("selection", Phase2Code.STALE_REVISION)
    retained = ([("private_resources", r) for r in inputs.private_resources] + [("images", i) for i in inputs.images]
                + [("memory", f) for f in inputs.memory_facts])
    if inputs.history is not None:
        retained += [("history", e) for e in inputs.history.entries]
    for feature, item in retained:
        if not item.created_at_ms <= now_ms < item.expires_at_ms:
            raise Phase2RefusalError(feature, Phase2Code.DEADLINE_EXCEEDED)


def phase2_dependency_hash(manifest: Phase2PromptManifest) -> str:
    """Includes capabilities, selection, all ancestors, TTL/revoke state and pins."""
    return sha256(canonical_json(manifest.model_dump(mode="json")))


def validate_phase2_client(value: object) -> ClientPhase2Submission:
    """Reject supplied ownership even when equal to the native session owner."""
    def check(item: object) -> None:
        if isinstance(item, dict):
            if {"owner", "owner_user_id", "owner_pseudonym"}.intersection(item):
                raise Phase2RefusalError("selection", Phase2Code.CLIENT_OWNER_FORBIDDEN)
            for child in item.values():
                check(child)
        elif isinstance(item, list):
            for child in item:
                check(child)
    check(value)
    return ClientPhase2Submission.model_validate(value)


def validate_phase2_dependencies(manifest: Phase2PromptManifest, *, authorized_dependency_ids: frozenset[str],
                                 memory_revocation_revisions: dict[str, int]) -> None:
    """Compare with a fresh native checkpoint, including every ancestor.

    The caller must derive authorized IDs from exact current tuples/versions,
    owner/thread, tombstones and source digests, never from Qdrant or citations.
    Missing fact revocation state is denial, not revision zero.
    """
    for fact in manifest.inputs.memory_facts:
        if memory_revocation_revisions.get(fact.fact_id) != fact.revocation_revision:
            raise Phase2RefusalError("memory", Phase2Code.MEMORY_REVOKED)
    if any(d.dependency_id not in authorized_dependency_ids for d in manifest.dependencies):
        raise Phase2RefusalError("memory" if manifest.inputs.memory_facts else "selection", Phase2Code.NOT_AUTHORIZED)


PHASE2_SCHEMA_MODELS: dict[str, type[WireModel]] = {
    "phase2_inputs": Phase2Inputs,
    "phase2_prompt_manifest": Phase2PromptManifest,
    "phase2_client_submission": ClientPhase2Submission,
    "phase2_private_resource": PrivateResource,
    "phase2_image": ImageInput,
    "phase2_history_window": HistoryWindow,
    "phase2_memory_fact": MemoryFact,
    "phase2_memory_revocation": MemoryRevocation,
    "phase2_selection_revision": SelectionRevision,
    "phase2_refusal": Phase2Refusal,
}
