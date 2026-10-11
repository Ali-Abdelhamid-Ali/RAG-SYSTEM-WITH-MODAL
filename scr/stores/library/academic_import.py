"""Pure, transaction-owned importer for a read-only academic catalog snapshot."""
from __future__ import annotations

from collections.abc import Iterable
import json
from pathlib import Path

from .contracts import AcademicNodeInput, LibraryActor, LibraryConflict
from .core import LibraryRepository


def import_academic_snapshot(*, repository: LibraryRepository, actor: LibraryActor, nodes: Iterable[AcademicNodeInput]) -> int:
    """Import a prevalidated snapshot without querying or mutating its source system.

    Callers must supply source IDs and source context from the academic export;
    this function never infers a chapter or collapses a Course reused by another
    program.  Parent aliases therefore make missing chapter links explicit.
    """
    seen: set[tuple[str, str, str]] = set()
    count = 0
    for node in nodes:
        identity = (node.source_system, node.source_id, node.source_context)
        if identity in seen:
            raise LibraryConflict("academic snapshot repeats a source identity")
        seen.add(identity)
        repository.import_academic_node(actor=actor, node=node)
        count += 1
    return count


def import_academic_snapshot_file(*, repository: LibraryRepository, actor: LibraryActor, path: Path) -> int:
    """Import the local read-only export only through a verified moderator actor.

    The function has no source-system client and does not construct an actor;
    a route or isolated administration command must first obtain the actor
    from the authoritative resolver in its own transaction.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise LibraryConflict("academic snapshot file is unavailable") from error
    raw_nodes = payload.get("nodes") if isinstance(payload, dict) else None
    if not isinstance(raw_nodes, list):
        raise LibraryConflict("academic snapshot file has no nodes")
    allowed = {
        "source_system", "source_id", "source_context", "local_alias", "kind", "title",
        "course_source_id", "parent_alias", "course_ref", "study_level", "semester_ref",
    }
    nodes: list[AcademicNodeInput] = []
    for raw in raw_nodes:
        if not isinstance(raw, dict) or set(raw) - allowed:
            raise LibraryConflict("academic snapshot node is invalid")
        try:
            nodes.append(AcademicNodeInput(**raw))
        except TypeError as error:
            raise LibraryConflict("academic snapshot node is invalid") from error
    return import_academic_snapshot(repository=repository, actor=actor, nodes=nodes)
