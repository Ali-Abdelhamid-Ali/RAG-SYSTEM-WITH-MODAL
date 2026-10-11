"""LangGraph's read-only view of explicitly approved native MariaDB facts.

Approval, expiry and deletion remain owned by the authenticated memory API.
The graph cannot turn generated text into an approval. No fact copies, vector
index, TTL refreshes or conversation summaries are persisted by this adapter.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import ClassVar
from uuid import UUID

import anyio
from langgraph.store.base import (
    BaseStore, GetOp, Item, ListNamespacesOp, Op, PutOp, Result,
    SearchItem, SearchOp,
)

from scr.DB.crud.memory import ChatMemoryRepository, MAX_ACTIVE_MEMORY_FACTS
from scr.DB.schemas.raven_provenance import RavenConversationRef
from scr.stores.access import StudentAccessContext


@dataclass(frozen=True)
class NativeApprovedFactStore(BaseStore):
    """A single immutable, server-authorized owner/site Store capability.

    Create after native authorization and pass to ``graph.compile(store=...)``.
    Nodes read ``runtime.store.search(store.namespace, limit=24)``. Reads span
    that owner's channels on that site. All mutation operations fail closed.
    """

    session_factory: Callable = field(repr=False)
    access: StudentAccessContext = field(kw_only=True, repr=False)
    site: str = field(kw_only=True, repr=False)
    channel_id: str = field(kw_only=True, repr=False)
    supports_ttl: ClassVar[bool] = False
    ttl_config: ClassVar[dict] = {"refresh_on_read": False}

    def __post_init__(self) -> None:
        if not isinstance(self.access, StudentAccessContext):
            raise TypeError("native fact store requires verified access")
        RavenConversationRef(
            owner_user_id=self.access.user_id, site=self.site, channel_id=self.channel_id,
        )

    @property
    def namespace(self) -> tuple[str, ...]:
        return ("raven", "approved-facts", self.site, self.access.user_id)

    def _validate(self, op: Op) -> None:
        if isinstance(op, PutOp):
            raise PermissionError("native facts require the authenticated approval/deletion API")
        if isinstance(op, (GetOp, SearchOp)):
            namespace = op.namespace if isinstance(op, GetOp) else op.namespace_prefix
            if namespace != self.namespace:
                raise PermissionError("native fact namespace is not accessible")
            if op.refresh_ttl:
                raise ValueError("native fact TTL refresh is unsupported")
            if isinstance(op, GetOp):
                if not isinstance(op.key, str) or str(UUID(op.key)) != op.key:
                    raise ValueError("native fact key must be a canonical UUID")
            else:
                if op.query is not None or op.filter not in (None, {}):
                    raise ValueError("native fact semantic queries and filters are unsupported")
                self._validate_page(op.limit, op.offset)
        elif isinstance(op, ListNamespacesOp):
            self._validate_page(op.limit, op.offset)
            if op.max_depth is not None and (
                type(op.max_depth) is not int or op.max_depth < 1
            ):
                raise ValueError("namespace max_depth must be positive")
            for condition in op.match_conditions or ():
                if condition.match_type not in ("prefix", "suffix") or (
                    not isinstance(condition.path, tuple)
                    or not all(isinstance(part, str) and part != "*" for part in condition.path)
                ):
                    raise ValueError("namespace wildcard matching is unsupported")
        else:
            raise TypeError("unsupported native fact store operation")

    @staticmethod
    def _validate_page(limit: int, offset: int) -> None:
        if type(limit) is not int or limit < 0 or type(offset) is not int or offset < 0:
            raise ValueError("native fact pagination must be non-negative integers")

    def batch(self, ops: Iterable[Op]) -> list[Result]:
        operations = tuple(ops)
        # Reject the entire batch before opening SQL, including mixed read/write
        # batches. This view never flushes, commits or refreshes approval expiry.
        for op in operations:
            self._validate(op)
        if not operations:
            return []
        with self.session_factory() as session:
            with session.no_autoflush:
                rows = ChatMemoryRepository(session).list_active_native_facts(
                    access=self.access, site=self.site, channel_id=self.channel_id,
                    limit=MAX_ACTIVE_MEMORY_FACTS,
                )
                items = [
                    Item(
                        namespace=self.namespace, key=str(row.id),
                        value={"kind": row.kind, "content": row.content},
                        created_at=row.approved_at, updated_at=row.approved_at,
                    )
                    for row in rows
                    if row.approved_at is not None
                    and row.approved_by_user_id == self.access.user_id
                    and isinstance(row.content, str) and row.content.strip()
                ]
        return [self._read(op, items) for op in operations]

    def _read(self, op: Op, items: list[Item]) -> Result:
        if isinstance(op, GetOp):
            return next((item for item in items if item.key == op.key), None)
        if isinstance(op, SearchOp):
            return [SearchItem(
                namespace=item.namespace, key=item.key, value=item.value,
                created_at=item.created_at, updated_at=item.updated_at,
            ) for item in items[op.offset:op.offset + min(op.limit, MAX_ACTIVE_MEMORY_FACTS)]]
        assert isinstance(op, ListNamespacesOp)
        namespaces = [self.namespace] if items else []
        for condition in op.match_conditions or ():
            path = condition.path
            namespaces = [namespace for namespace in namespaces if (
                namespace[:len(path)] == path if condition.match_type == "prefix"
                else not path or namespace[-len(path):] == path
            )]
        return [namespace[:op.max_depth] for namespace in namespaces][op.offset:op.offset + op.limit]

    async def abatch(self, ops: Iterable[Op]) -> list[Result]:
        return await anyio.to_thread.run_sync(self.batch, tuple(ops))
