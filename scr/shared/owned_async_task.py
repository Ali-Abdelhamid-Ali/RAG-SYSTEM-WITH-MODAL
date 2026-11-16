"""Keep an owned async operation alive until its side effects have ended."""
import asyncio

import anyio


async def finish_owned(operation, *, cancellation_wins=False):
    """Return the result and whether cancellation arrived while draining."""
    async def capture():
        try:
            return await operation, None
        except BaseException as error:
            return None, error

    task = asyncio.create_task(capture())
    cancelled = False
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        result, error = task.result()
    if error is not None:
        if cancelled and cancellation_wins:
            raise asyncio.CancelledError from None
        raise error
    return result, cancelled


async def run_owned(operation, *, cancellation_wins=False):
    """Propagate cancellation after the owned operation has finished."""
    result, cancelled = await finish_owned(operation, cancellation_wins=cancellation_wins)
    if cancelled:
        raise asyncio.CancelledError
    return result
