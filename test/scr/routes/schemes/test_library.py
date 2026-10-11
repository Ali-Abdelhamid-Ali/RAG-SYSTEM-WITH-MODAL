"""``scr/routes/schemes/library.py``: the academic-library HTTP contract.

Mirror of the scheme module (``test/inventory/non_rag_inventory.py``'s 1:1 rule).
The three command models are the only ones a caller's body is parsed into, so
they are closed (``extra="forbid"``) and bounded; the response models are
built by the routes from storage values and must not share mutable defaults.
"""
from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from scr.routes.schemes.library import (
    LibraryChapterCreateRequest,
    LibraryDisplayTitleRequest,
    LibraryNodeResponse,
    LibraryResourceListResponse,
    LibraryResourceResponse,
    LibraryTreeResponse,
    LibraryVersionListResponse,
    LibraryVersionPreviewChunkResponse,
    LibraryVersionPreviewResponse,
    LibraryVersionPreviewSourceSpanResponse,
    LibraryVersionResponse,
    LibraryWebStageRequest,
)

_WEB = {
    "course_ref": "course/abc",
    "chapter_ref": "chapter-1",
    "title": "Glaucoma fact sheet",
    "url": "https://example.invalid/glaucoma",
    "idempotency_key": "k" * 16,
}


def test_the_three_command_models_are_closed_and_the_responses_are_not() -> None:
    for model in (LibraryChapterCreateRequest, LibraryDisplayTitleRequest, LibraryWebStageRequest):
        assert model.model_config.get("extra") == "forbid", model.__name__
    with pytest.raises(ValidationError):
        LibraryDisplayTitleRequest.model_validate({"title": "t", "owner_user_id": "someone-else"})
    with pytest.raises(ValidationError):
        LibraryChapterCreateRequest.model_validate(
            {"course_ref": "c", "parent_alias": "p", "title": "t", "published": True}
        )
    with pytest.raises(ValidationError):
        LibraryWebStageRequest.model_validate({**_WEB, "chat_id": "c-1"})


@pytest.mark.parametrize("body", [
    {"course_ref": "", "parent_alias": "p", "title": "t"},
    {"course_ref": "c" * 256, "parent_alias": "p", "title": "t"},
    {"course_ref": "c", "parent_alias": "", "title": "t"},
    {"course_ref": "c", "parent_alias": "p", "title": ""},
    {"course_ref": "c", "parent_alias": "p", "title": "t" * 513},
    {"course_ref": "c", "parent_alias": "p"},
])
def test_chapter_create_bounds_every_field(body: dict) -> None:
    with pytest.raises(ValidationError):
        LibraryChapterCreateRequest.model_validate(body)


def test_chapter_create_and_display_title_accept_their_upper_bounds() -> None:
    accepted = LibraryChapterCreateRequest.model_validate(
        {"course_ref": "c" * 255, "parent_alias": "p" * 255, "title": "ع" * 512}
    )
    assert len(accepted.title) == 512
    assert LibraryDisplayTitleRequest.model_validate({"title": "t" * 512}).title == "t" * 512
    with pytest.raises(ValidationError):
        LibraryDisplayTitleRequest.model_validate({"title": "t" * 513})
    with pytest.raises(ValidationError):
        LibraryDisplayTitleRequest.model_validate({"title": ""})


def test_web_stage_requires_an_http_url_and_a_bounded_idempotency_key() -> None:
    accepted = LibraryWebStageRequest.model_validate(_WEB)
    assert accepted.resource_id is None
    assert str(accepted.url).startswith("https://example.invalid/")
    resource_id = uuid4()
    assert LibraryWebStageRequest.model_validate({**_WEB, "resource_id": str(resource_id)}).resource_id == resource_id
    for override in (
        {"url": "ftp://example.invalid/file"},
        {"url": "not a url"},
        {"idempotency_key": "k" * 15},
        {"idempotency_key": "k" * 129},
        {"chapter_ref": ""},
        {"resource_id": "not-a-uuid"},
    ):
        with pytest.raises(ValidationError):
            LibraryWebStageRequest.model_validate({**_WEB, **override})
    for required in _WEB:
        body = dict(_WEB)
        body.pop(required)
        with pytest.raises(ValidationError):
            LibraryWebStageRequest.model_validate(body)


def test_list_and_tree_responses_default_to_independent_empty_lists() -> None:
    for model in (LibraryTreeResponse, LibraryResourceListResponse, LibraryVersionListResponse):
        first, second = model(), model()
        assert first.items == [] and first.items is not second.items, model.__name__


def test_node_resource_and_version_responses_parse_ids_and_leave_optionals_unset() -> None:
    node_id = uuid4()
    node = LibraryNodeResponse(id=str(node_id), local_alias="a", kind="chapter", title="t")
    assert node.id == node_id and isinstance(node.id, UUID)
    assert (node.display_title, node.parent_id, node.course_ref) == (None, None, None)
    resource = LibraryResourceResponse(
        id=uuid4(), scope="public", course_ref="course/abc", title="t",
        publication_state="draft", created_at="2026-10-06T00:00:00Z",
    )
    assert (resource.chapter_ref, resource.active_version_id) == (None, None)
    version = LibraryVersionResponse(
        id=uuid4(), version_number=1, state="indexed", source_kind="file",
        indexed=True, created_at="2026-10-06T00:00:00Z",
    )
    assert (version.source_name, version.source_media_type) == (None, None)
    with pytest.raises(ValidationError):
        LibraryNodeResponse(id="not-a-uuid", local_alias="a", kind="chapter", title="t")


def test_version_preview_nests_chunks_and_source_spans_and_defaults_to_untruncated() -> None:
    preview = LibraryVersionPreviewResponse.model_validate({
        "resource_id": str(uuid4()), "version_id": str(uuid4()), "version_number": 2,
        "state": "indexed", "indexed": True, "preview_text": "p",
        "chunks": [{"index": 0, "text": "c", "pages": [1, 2], "source_spans": [{"page": 1, "start": 0, "end": 4}]}],
    })
    assert preview.truncated is False
    assert (preview.chunking, preview.chunking_fingerprint) == (None, None)
    chunk = preview.chunks[0]
    assert isinstance(chunk, LibraryVersionPreviewChunkResponse)
    assert isinstance(chunk.source_spans[0], LibraryVersionPreviewSourceSpanResponse)
    assert (chunk.page, chunk.token_count, chunk.boundary_reason) == (None, None, None)
    bare = LibraryVersionPreviewChunkResponse(index=1, text="t")
    assert bare.pages == [] and bare.source_spans == []
    assert bare.pages is not LibraryVersionPreviewChunkResponse(index=2, text="u").pages
    with pytest.raises(ValidationError):
        LibraryVersionPreviewSourceSpanResponse.model_validate({"page": 1, "start": 0})
