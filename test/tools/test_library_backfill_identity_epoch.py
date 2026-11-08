"""``tools/library_backfill_identity_epoch.py`` (B10, release 2026-11-08) on the disposable MariaDB."""
from __future__ import annotations

from hashlib import sha256
import io
import json

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from scr.DB.models.rag_library import RagLibraryResource
from scr.stores.library.contracts import LibraryActor, ResourceDraft, identity_epoch_digest
from scr.stores.library.core import LibraryRepository
from tools import library_backfill_identity_epoch as tool

COURSE = "course/epoch"


def _private(factory, owner: str, title: str, *, epoch: str | None = None):
    actor = LibraryActor(owner, frozenset(), frozenset({COURSE}), identity_epoch=epoch)
    with factory.begin() as session:
        return LibraryRepository(session).create_resource(actor=actor, draft=ResourceDraft(
            "private", COURSE, None, title, sha256(title.encode()).hexdigest(), "private")).id


@pytest.fixture
def factory(migrated_native_schema):
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with factory.begin() as session:
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student'), ('ghost')"))
    return factory


@pytest.mark.non_rag_mariadb
def test_it_prints_the_difference_first_and_binds_only_proven_unbound_files(factory) -> None:
    first = _private(factory, "student", "a")
    _private(factory, "student", "b")
    ghost = _private(factory, "ghost", "c")
    epoch = identity_epoch_digest(owner_user_id="student", created="2026-01-01 10:00:00.000000")
    epochs = {"student": epoch, "ghost": None}
    out = io.StringIO()
    assert tool.main([], stdout=out, session_factory=factory, epoch_of=epochs.get) == tool.EXIT_OK
    report = json.loads(out.getvalue())
    assert report == {"applied": False, "bound_files": 2, "unproven_owners": 1, "owners": [
        {"owner": 1, "files": 1, "proven": False}, {"owner": 2, "files": 2, "proven": True}]}
    assert "student" not in out.getvalue() and "ghost" not in out.getvalue()
    with factory() as session:
        assert session.scalar(select(RagLibraryResource.owner_identity_epoch).where(RagLibraryResource.id == first)) is None
    out = io.StringIO()
    assert tool.main(["--yes"], stdout=out, session_factory=factory, epoch_of=epochs.get) == tool.EXIT_OK
    assert json.loads(out.getvalue())["bound_files"] == 2
    with factory() as session:
        assert session.get(RagLibraryResource, first).owner_identity_epoch == epoch
        assert session.get(RagLibraryResource, ghost).owner_identity_epoch is None
    # A second run binds nothing new.
    assert tool.backfill_identity_epochs(factory, epochs.get, apply=True).bound_files == 0


@pytest.mark.non_rag_mariadb
def test_a_recreated_account_with_the_same_name_cannot_read_the_old_accounts_file(factory) -> None:
    from scr.stores.library.contracts import LibraryAccessDenied

    old = identity_epoch_digest(owner_user_id="student", created="2025-01-01 00:00:00")
    new = identity_epoch_digest(owner_user_id="student", created="2026-11-01 00:00:00")
    resource_id = _private(factory, "student", "old notes", epoch=old)
    with factory() as session:
        repository = LibraryRepository(session)
        assert repository.get_resource_metadata(
            actor=LibraryActor("student", frozenset(), frozenset({COURSE}), identity_epoch=old),
            resource_id=resource_id).id == resource_id
        for actor in (LibraryActor("student", frozenset(), frozenset({COURSE}), identity_epoch=new),
                      LibraryActor("student", frozenset(), frozenset({COURSE}))):
            with pytest.raises(LibraryAccessDenied):
                repository.get_resource_metadata(actor=actor, resource_id=resource_id)
        page = repository.list_private_resources_page(
            actor=LibraryActor("student", frozenset(), frozenset({COURSE}), identity_epoch=new), course_ref=COURSE)
        assert [item for item in page.items] == []


def test_the_epoch_is_one_account_of_one_name() -> None:
    from scr.integrations.frappe_rest.identity import user_account_created
    from scr.integrations.library_access import LibraryIdentityEvidence

    assert user_account_created(" 2026-01-01 10:00:00 ") == "2026-01-01 10:00:00"
    assert user_account_created(None) is None and user_account_created(" ") is None
    evidence = LibraryIdentityEvidence("student", True, frozenset(), None, frozenset(),
                                       account_created="2026-01-01 10:00:00")
    assert evidence.identity_epoch == identity_epoch_digest(owner_user_id="student", created="2026-01-01 10:00:00")
    assert LibraryIdentityEvidence("student", True, frozenset(), None, frozenset()).identity_epoch is None
    assert identity_epoch_digest(owner_user_id="student", created="2026-01-01") != identity_epoch_digest(
        owner_user_id="other", created="2026-01-01")
    actor = LibraryActor("student", frozenset(), frozenset(), identity_epoch="e" * 64)
    assert actor.owns_private_epoch(None) and actor.owns_private_epoch("e" * 64) and not actor.owns_private_epoch("f" * 64)
