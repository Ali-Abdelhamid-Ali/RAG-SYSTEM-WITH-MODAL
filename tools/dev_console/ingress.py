"""TCP ingress for the containerised console: one fixed port to one fixed Unix socket.

Inside Docker a process bound to ``127.0.0.1`` cannot receive a published
port, and a console bound to ``0.0.0.0`` on the ``raven-isolated`` network
would be a signing oracle for every container on that network.  So the
compose overlay splits the two:

* ``raven-dev-console`` (on ``raven-isolated``, to reach the API, Qdrant and
  the database) listens on **no TCP port at all**, only on a Unix socket in a
  private volume;
* this ingress runs in a separate container whose *only* network is the
  dedicated ``raven-dev-console-ui`` network (no other member) and whose port
  is published to ``127.0.0.1:18090`` alone.  It forwards bytes to that socket.

Like ``infrastructure/raven_isolated/gpu_free_ui_proxy.py`` it has no
client-controlled destination and logs no traffic.  It refuses to start
outside its container, where ``0.0.0.0`` would mean the host's network.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Mapping

LISTEN_HOST = "0.0.0.0"  # inside the dedicated ingress container only; see the module docstring
LISTEN_PORT = 18090
SOCKET_PATH = "/run/dev-console/socket/console.sock"
CONTAINER_OPT_IN_ENV = "RAVEN_DEV_CONSOLE_INGRESS"
CONTAINER_OPT_IN_VALUE = "dedicated-network-only"
IDLE_TIMEOUT_SECONDS = 600
CONNECT_TIMEOUT_SECONDS = 5


class IngressRefused(RuntimeError):
    """The ingress may not start here."""


def require_container_ingress(environ: Mapping[str, str] | None = None, *, dockerenv: Path = Path("/.dockerenv")) -> None:
    """Start only inside the compose ingress container, never on a host."""

    env = os.environ if environ is None else environ
    if env.get(CONTAINER_OPT_IN_ENV) != CONTAINER_OPT_IN_VALUE or not dockerenv.exists():
        raise IngressRefused(
            "the dev console ingress runs only inside its compose container; on a host run "
            "`python -m tools.dev_console serve`, which listens on 127.0.0.1:18090"
        )


async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await asyncio.wait_for(reader.read(65_536), timeout=IDLE_TIMEOUT_SECONDS):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def forward(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, socket_path: str) -> None:
    upstream = None
    tasks: list[asyncio.Task] = []
    try:
        upstream_reader, upstream = await asyncio.wait_for(
            asyncio.open_unix_connection(socket_path), timeout=CONNECT_TIMEOUT_SECONDS
        )
        tasks = [asyncio.create_task(relay(reader, upstream)), asyncio.create_task(relay(upstream_reader, writer))]
        await asyncio.gather(*tasks)
    except (OSError, TimeoutError, ConnectionError):
        pass  # Never log private request or response bytes.
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for stream in (upstream, writer):
            if stream is not None:
                stream.close()
                try:
                    await stream.wait_closed()
                except (OSError, ConnectionError):
                    pass


async def serve(*, socket_path: str = SOCKET_PATH) -> None:
    async def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await forward(reader, writer, socket_path=socket_path)

    server = await asyncio.start_server(accepted, LISTEN_HOST, LISTEN_PORT)
    async with server:
        await server.serve_forever()


def main(environ: Mapping[str, str] | None = None) -> int:
    require_container_ingress(environ)
    asyncio.run(serve())
    return 0
