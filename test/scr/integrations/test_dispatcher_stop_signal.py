"""SIGTERM stops the dispatcher gracefully (2026-11-10).

As PID 1 in its container the dispatcher had no handler, the kernel ignored
``docker stop``'s SIGTERM, and every restart waited the whole 660 s grace.
"""
from __future__ import annotations

import asyncio
import os
import signal

from scr.integrations.raven_job_service import _stop_on_signals


def test_sigterm_and_sigint_call_stop_and_the_handlers_are_removed() -> None:
    async def scenario() -> list[str]:
        loop = asyncio.get_running_loop()
        stopped: list[str] = []
        event = asyncio.Event()

        def stop() -> None:
            stopped.append("stop")
            event.set()

        remove = _stop_on_signals(loop, stop)
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.wait_for(event.wait(), timeout=5)
            event.clear()
            os.kill(os.getpid(), signal.SIGINT)
            await asyncio.wait_for(event.wait(), timeout=5)
        finally:
            remove()
        # Removed: the loop no longer owns SIGTERM.
        assert loop.remove_signal_handler(signal.SIGTERM) is False
        return stopped

    assert asyncio.run(scenario()) == ["stop", "stop"]
