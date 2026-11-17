"""HTTP lease lifetime when an asyncio task is cancelled during thread work."""
import asyncio
import threading
from types import SimpleNamespace

import anyio
import pytest

from scr.integrations.retirement_http_barrier import (
    RetirementHttpAdmission, RetirementHttpBarrierMiddleware, acquire_http_identity,
)


async def wait_event(event):
    async with asyncio.timeout(3):
        while not event.is_set():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize("during_acquire", [False, True])
def test_direct_cancellation_drains_owned_thread_before_closing_lease(during_acquire):
    async def scenario():
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        token = SimpleNamespace(closed=False)
        token.close = lambda: setattr(token, "closed", True)

        def blocked():
            entered.set()
            try:
                assert release.wait(3)
                return token
            finally:
                finished.set()

        barrier = SimpleNamespace(acquire_worker=lambda **kwargs: blocked() if during_acquire else token)
        state = SimpleNamespace(raven_chat_settings=SimpleNamespace(site="site"),
            raven_chat_session_factory=lambda: None, retirement_http_barrier=barrier,
            retirement_http_admission=RetirementHttpAdmission(), retirement_http_configured=True)
        scope = {"type": "http", "app": SimpleNamespace(state=state)}

        async def app(scope, receive, send):
            await acquire_http_identity(scope, owner="student@example.com", epoch="a" * 64)
            if not during_acquire:
                await anyio.to_thread.run_sync(blocked)

        task = asyncio.create_task(RetirementHttpBarrierMiddleware(app)(scope, None, None))
        try:
            await wait_event(entered)
            task.cancel()
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()
            assert not token.closed
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            await wait_event(finished)
            assert token.closed
        finally:
            release.set()
            await wait_event(finished)
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_anyio_cancellation_waits_for_thread_and_closes_lease():
    async def scenario():
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        token = SimpleNamespace(closed=False)
        token.close = lambda: setattr(token, "closed", True)

        def work():
            entered.set()
            try:
                assert release.wait(3)
            finally:
                finished.set()

        async def app(scope, receive, send):
            scope["retirement_http_leases"].append(token)
            await anyio.to_thread.run_sync(work)

        async def request():
            with anyio.CancelScope() as cancel:
                holder.append(cancel)
                await RetirementHttpBarrierMiddleware(app)({"type": "http"}, None, None)

        holder = []
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(request)
                await wait_event(entered)
                holder[0].cancel()
                await asyncio.sleep(0.05)
                assert not token.closed and not finished.is_set()
                release.set()
            assert finished.is_set() and token.closed
        finally:
            release.set()
            await wait_event(finished)

    asyncio.run(scenario())


@pytest.mark.parametrize("scope", [{"type": "http"}, {"type": "websocket"},
                                    {"type": "http", "retirement_http_leases": []}])
def test_exception_identity_and_pass_through(scope):
    async def scenario():
        error = ValueError("original")

        async def app(scope, receive, send):
            raise error

        with pytest.raises(ValueError) as caught:
            await RetirementHttpBarrierMiddleware(app)(scope, None, None)
        assert caught.value is error

    asyncio.run(scenario())


def test_response_and_background_work_finish_before_close():
    async def scenario():
        events = []
        token = SimpleNamespace(close=lambda: events.append("close"))

        async def send(message):
            events.append(message["type"])

        async def app(scope, receive, send):
            scope["retirement_http_leases"].append(token)
            await send({"type": "http.response.start"})
            await send({"type": "http.response.body"})
            await anyio.sleep(0)
            events.append("background")

        await RetirementHttpBarrierMiddleware(app)({"type": "http"}, None, send)
        assert events == ["http.response.start", "http.response.body", "background", "close"]

    asyncio.run(scenario())
