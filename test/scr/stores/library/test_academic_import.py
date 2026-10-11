from __future__ import annotations

import pytest
from pathlib import Path
from sqlalchemy import text
from sqlalchemy.orm import Session

from scr.stores.library.academic_import import import_academic_snapshot, import_academic_snapshot_file
from scr.stores.library.contracts import AcademicNodeInput, LibraryActor, LibraryConflict
from scr.stores.library.core import LibraryRepository
from scr.DB.models.rag_library import RagLibraryNode


# A committed, synthetic, structure-preserving derivative of the local MOTC
# catalogue export.  The export itself lives in the gitignored ``output/``
# directory, so a clean CI checkout never has it.  The fixture keeps the
# export's 293 nodes in order, its kinds, its parent tree, every equality
# between values (a course reused by several programmes stays one course id,
# distinct per programme context) and its Arabic text; programme names, course
# names, source record ids and digests are replaced.  It holds no personal data.
CATALOG_FIXTURE = (
    Path(__file__).resolve().parents[3] / "fixtures/library_catalog/motc_library_nodes.synthetic.json"
)

# The first two tests below drive the snapshot parser against a fake
# repository and never open a database; they stay in memory deliberately,
# because their subject is input validation, not schema behaviour.  Only the
# third test persists rows, and it is the one that moved to MariaDB.


class _Repository:
    def __init__(self) -> None:
        self.nodes = []

    def import_academic_node(self, *, actor, node):
        self.nodes.append((actor, node))


def test_snapshot_import_preserves_explicit_source_context_and_rejects_duplicate_identity() -> None:
    repository = _Repository()
    actor = object()
    imported = import_academic_snapshot(
        repository=repository, actor=actor,
        nodes=(
            AcademicNodeInput("motc", "course-1", "course-a", "course", "Course", source_context="program-a"),
            AcademicNodeInput("motc", "course-1", "course-b", "course", "Course", source_context="program-b"),
        ),
    )
    assert imported == 2
    with pytest.raises(LibraryConflict, match="repeats"):
        import_academic_snapshot(repository=_Repository(), actor=actor, nodes=(
            AcademicNodeInput("motc", "course-1", "course-a", "course", "Course", source_context="program-a"),
            AcademicNodeInput("motc", "course-1", "course-b", "course", "Course", source_context="program-a"),
        ))


def test_local_snapshot_file_import_requires_a_preconstructed_actor_and_exact_node_shape(tmp_path) -> None:
    path = tmp_path / "catalog.json"
    path.write_text('{"nodes":[{"source_system":"motc","source_id":"row","source_context":"program","local_alias":"course:row","kind":"course","title":"Course"}]}')
    repository = _Repository()
    actor = LibraryActor("moderator", frozenset({"moderator"}), frozenset())
    assert import_academic_snapshot_file(repository=repository, actor=actor, path=path) == 1
    path.write_text('{"nodes":[{"unexpected":true}]}')
    with pytest.raises(LibraryConflict, match="invalid"):
        import_academic_snapshot_file(repository=repository, actor=actor, path=path)


def test_the_committed_catalog_fixture_parses_into_the_full_ordered_tree() -> None:
    """Offline guard for the fixture the MariaDB test below persists.

    Runs on every checkout, so a fixture that went missing, lost its marker,
    or stopped parsing fails here rather than only in the MariaDB job.
    """

    assert CATALOG_FIXTURE.is_file()
    assert "RAG-CATALOG-FIXTURE-V1" in CATALOG_FIXTURE.read_text(encoding="utf-8")
    repository = _Repository()
    actor = LibraryActor("moderator", frozenset({"moderator"}), frozenset())

    assert import_academic_snapshot_file(repository=repository, actor=actor, path=CATALOG_FIXTURE) == 293

    nodes = [node for _, node in repository.nodes]
    assert sum(node.kind == "program" for node in nodes) == 5
    seen: set[str] = set()
    for node in nodes:
        # The repository resolves a parent by alias, so a parent must precede its children.
        assert node.parent_alias is None or node.parent_alias in seen
        seen.add(node.local_alias)
    assert len(seen) == 293
    assert any(not node.title.isascii() for node in nodes)


@pytest.mark.non_rag_mariadb
def test_exported_motc_reference_imports_all_nodes_only_with_a_verified_fixture_moderator(
    migrated_native_schema,
) -> None:
    """The 5-programme catalogue fixture is imported into an isolated transaction only.

    This asserts persistence of 293 rows with a self-referential parent FK, a
    unique `local_alias` and declared column lengths.  SQLite enforced none of
    those three: it skips foreign keys unless `PRAGMA foreign_keys=ON` is set
    per connection, and it ignores VARCHAR lengths entirely.  The import now
    runs against the guarded disposable MariaDB schema at the migrated head.
    """

    snapshot = CATALOG_FIXTURE
    assert snapshot.is_file()
    with Session(migrated_native_schema) as session:
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('fixture-moderator')"))
        actor = LibraryActor("fixture-moderator", frozenset({"moderator"}), frozenset())
        count = import_academic_snapshot_file(repository=LibraryRepository(session), actor=actor, path=snapshot)
        assert count == 293
        assert session.query(RagLibraryNode).count() == 293
        assert session.query(RagLibraryNode).filter_by(kind="program").count() == 5
