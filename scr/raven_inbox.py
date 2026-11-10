"""Process entry point of the Raven REST inbox (WS2): ``python -m scr.raven_inbox``.

A composition root, like ``scr/main.py``: it builds the API application with
``create_app()`` and runs its lifespan (so every port -- database, Redis
leases, library runtime, the Raven REST integration -- is wired exactly as in
the API process), then runs the inbox poller and reconciler inside it until
SIGTERM/SIGINT.  It serves no HTTP.

It needs ``RAVEN_INTEGRATION_MODE=rest`` and refuses to start otherwise;
``RAVEN_INBOX_ENABLED=false`` makes it exit at once.  Several replicas are
safe: the cursor row's lease (``rag_raven_inbox_cursors``) lets one poll at a
time.  The settings are ``RAVEN_POLL_*`` / ``RAVEN_RECONCILE_*``
(``scr/integrations/frappe_rest/settings.py`` ``RavenInboxSettings``).
"""

from __future__ import annotations

import logging
import os
import signal

import anyio

from scr.integrations.frappe_rest.composition import raven_integration_for
from scr.integrations.frappe_rest.inbox_runtime import build_raven_inbox
from scr.main import create_app
from scr.observability import configure_observability_identity

__all__ = ["INBOX_SERVICE_NAME", "run_raven_inbox_from_environment"]

LOGGER = logging.getLogger("rag.raven.inbox")
#: This process's name in every log line (the API lifespan names its own ``rag-chat-api``).
INBOX_SERVICE_NAME = "raven-inbox"


async def run_raven_inbox_from_environment() -> None:
    """The API composition, its lifespan, then the inbox loop until a stop signal."""

    app = create_app()
    stop = anyio.Event()
    async with app.router.lifespan_context(app):
        # The API lifespan just named the process ``rag-chat-api``; this one is the inbox.
        configure_observability_identity(
            service_name=INBOX_SERVICE_NAME,
            environment=os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip().lower(),
        )
        integration = raven_integration_for(app)
        if integration.mode != "rest":
            raise RuntimeError("the Raven inbox runs only with RAVEN_INTEGRATION_MODE=rest")
        if not integration.inbox_settings.enabled:
            LOGGER.warning("raven_inbox_disabled RAVEN_INBOX_ENABLED=false")
            return
        runtime = build_raven_inbox(app, integration=integration)
        async with anyio.create_task_group() as group:
            group.start_soon(_stop_on_signal, stop)
            await runtime.service.run(stop)
            group.cancel_scope.cancel()


async def _stop_on_signal(stop: anyio.Event) -> None:
    with anyio.open_signal_receiver(signal.SIGTERM, signal.SIGINT) as signals:
        async for _ in signals:
            stop.set()
            return


if __name__ == "__main__":  # pragma: no cover - supervisor entrypoint
    anyio.run(run_raven_inbox_from_environment)
