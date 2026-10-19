"""Fixed TCP forwards for loopback UI access to internal-only acceptance apps.

There is no client-controlled destination and no HTTP CONNECT support. The
proxy alone has an ordinary bridge interface; application containers do not.
"""
from __future__ import annotations
import asyncio

FORWARDS = {
    18080: ("raven-bridge", 8000),
    18081: ("rag-chat-api", 8080),
    19000: ("raven-bridge", 9000),
    9000: ("raven-bridge", 9000),
}

async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await asyncio.wait_for(reader.read(65536), timeout=600):
        writer.write(data)
        await writer.drain()

async def forward(reader, writer, *, host: str, port: int) -> None:
    upstream = None
    tasks = []
    try:
        upstream_reader, upstream = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5)
        tasks = [asyncio.create_task(relay(reader, upstream)), asyncio.create_task(relay(upstream_reader, writer))]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (OSError, TimeoutError, ConnectionError):
        pass  # Do not log private HTTP or websocket content.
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

async def main() -> None:
    servers = []
    for listen_port, (target, target_port) in FORWARDS.items():
        async def accepted(reader, writer, host=target, port=target_port):
            await forward(reader, writer, host=host, port=port)
        servers.append(await asyncio.start_server(accepted, "0.0.0.0", listen_port))
    try:
        await asyncio.gather(*(server.serve_forever() for server in servers))
    finally:
        for server in servers:
            server.close()
        await asyncio.gather(*(server.wait_closed() for server in servers))

if __name__ == "__main__":
    asyncio.run(main())
