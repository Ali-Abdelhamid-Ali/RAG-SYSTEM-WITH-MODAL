"""Retain the existing subject lease across all inbox side effects."""
import asyncio
from datetime import datetime
from scr.integrations.frappe_rest.job_identity_epoch import job_account_evidence
from scr.integrations.frappe_rest.errors import FrappeNotFound


class InboxIdentityBlocked(RuntimeError):
    """The account is retired, stale, disabled, or unproven."""


class InboxIdentityUnavailable(RuntimeError):
    """Identity or its shared barrier could not be checked."""


class InboxIdentityBarrier:
    def __init__(self, *, barrier, identity_client, site):
        self._barrier, self._client, self._site = barrier, identity_client, site

    async def message(self, *, owner, created_at, action):
        if not isinstance(created_at, datetime) or created_at.tzinfo is None or created_at.utcoffset() is None:
            raise InboxIdentityBlocked('message creation evidence unavailable')
        return await self._run(owner=owner, created_at=created_at, epoch=None, action=action)

    async def job(self, *, owner, epoch, action):
        if not isinstance(epoch, str) or len(epoch) != 64:
            raise InboxIdentityBlocked('job identity requires reconciliation')
        return await self._run(owner=owner, created_at=None, epoch=epoch, action=action)

    async def _run(self, *, owner, created_at, epoch, action):
        # The child remains alive after cancellation until any in-flight I/O
        # really returns; otherwise its thread could publish after flock closes.
        task = asyncio.create_task(self._guarded(owner, created_at, epoch, action))
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                cancelled = True
                if task.done():
                    result = task.result()
                    break
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def _guarded(self, owner, created_at, epoch, action):
        try:
            evidence = await asyncio.to_thread(job_account_evidence, self._client, owner)
        except (ValueError, FrappeNotFound) as error:
            raise InboxIdentityBlocked('account identity unavailable') from error
        except Exception as error:
            raise InboxIdentityUnavailable('account lookup unavailable') from error
        if ((created_at is not None and created_at < evidence.created_at)
                or (epoch is not None and epoch != evidence.epoch)):
            raise InboxIdentityBlocked('identity epoch changed')
        try:
            token = await asyncio.to_thread(self._barrier.acquire_worker, site=self._site, owner_user_id=owner, identity_epoch=evidence.epoch)
        except Exception as error:
            raise InboxIdentityUnavailable('identity barrier unavailable') from error
        if token is None:
            raise InboxIdentityBlocked('identity retirement active')
        try:
            return await action()
        finally:
            token.close()
