from __future__ import annotations

from hashlib import sha256
from uuid import uuid4

import pytest

from scr.stores.library.contracts import LibraryConflict, LibraryNotFound
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.library import storage


def test_original_read_accepts_configured_large_limit_and_still_enforces_it(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(storage, "MAX_DOCUMENT_SOURCE_BYTES", 500 * 1024 * 1024)
    store = LibraryOriginalStore(tmp_path)
    relative, _ = store.write_private_original(
        resource_id=uuid4(), version_id=uuid4(), filename="notes.txt", content=b"abc"
    )
    assert store.read_original(relative_path=relative, max_bytes=500 * 1024 * 1024) == b"abc"
    with pytest.raises(LibraryConflict, match="read limit is invalid"):
        store.read_original(relative_path=relative, max_bytes=500 * 1024 * 1024 + 1)
    with pytest.raises(LibraryConflict, match="exceeds its read limit"):
        store.read_original(relative_path=relative, max_bytes=2)


def test_original_store_atomically_round_trips_a_bounded_private_original(tmp_path) -> None:
    store = LibraryOriginalStore(tmp_path)
    resource_id, version_id = uuid4(), uuid4()
    relative, digest = store.write_private_original(resource_id=resource_id, version_id=version_id, filename="notes.txt", content=b"medical notes")
    assert digest == sha256(b"medical notes").hexdigest()
    assert store.read_original(relative_path=relative, max_bytes=1024) == b"medical notes"
    with pytest.raises(LibraryConflict):
        store.remove_verified_academic_original(relative)


def test_original_store_refuses_escape_and_compensates_only_exact_uncommitted_path(tmp_path) -> None:
    store = LibraryOriginalStore(tmp_path)
    resource_id, version_id = uuid4(), uuid4()
    relative, _ = store.write_academic_original(resource_id=resource_id, version_id=version_id, filename="chapter.pdf", content=b"x")
    with pytest.raises(LibraryConflict):
        store.remove_uncommitted_original(relative_path=relative, resource_id=uuid4(), version_id=version_id)
    store.remove_uncommitted_original(relative_path=relative, resource_id=resource_id, version_id=version_id)
    with pytest.raises(LibraryNotFound):
        store.read_original(relative_path=relative, max_bytes=32)


def test_original_store_can_plan_a_safe_path_before_the_route_writes_bytes(tmp_path) -> None:
    store = LibraryOriginalStore(tmp_path)
    resource_id, version_id = uuid4(), uuid4()
    planned = store.relative_path_for(
        retention="private", resource_id=resource_id, version_id=version_id, filename="notes.txt"
    )
    assert planned == f"private/{resource_id}/{version_id}/notes.txt"
    with pytest.raises(LibraryConflict):
        store.relative_path_for(retention="private", resource_id=resource_id, version_id=version_id, filename="../escape.txt")
