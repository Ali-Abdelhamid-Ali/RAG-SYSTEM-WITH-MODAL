"""Serialize account admission across workers using the shared image root."""
import asyncio
from contextlib import asynccontextmanager
import json
from uuid import NAMESPACE_URL, uuid5

import anyio

from scr.stores.library.semantic_scope_lock import SemanticLockBusy, semantic_version_lock
from scr.shared.owned_async_task import finish_owned


@asynccontextmanager
async def question_request_scope(root: str, *, site, owner, request_id):
    binding = json.dumps(['mobile-account-admission-v1', site, owner],
                         ensure_ascii=True, separators=(',', ':'))
    # Each attempt is nonblocking; waiting never occupies a worker thread.
    while True:
        lock = semantic_version_lock(root, uuid5(NAMESPACE_URL, binding), blocking=False)
        with anyio.CancelScope(shield=True):
            try:
                _, cancelled = await finish_owned(anyio.to_thread.run_sync(lock.__enter__), cancellation_wins=True)
            except SemanticLockBusy:
                cancelled = False
            else:
                if cancelled:
                    await finish_owned(anyio.to_thread.run_sync(lock.__exit__, None, None, None))
                    raise asyncio.CancelledError
                break
        await anyio.sleep(0.05)
    try:
        yield
    finally:
        with anyio.CancelScope(shield=True):
            _, cancelled = await finish_owned(anyio.to_thread.run_sync(lock.__exit__, None, None, None))
            if cancelled:
                raise asyncio.CancelledError
