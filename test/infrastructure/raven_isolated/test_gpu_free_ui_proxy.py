"""Verify the fixed-target transport handles HTTP/WebSocket bytes unchanged."""
import asyncio
import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[3] / "infrastructure/raven_isolated/gpu_free_ui_proxy.py"
spec = importlib.util.spec_from_file_location("gpu_free_ui_proxy", PATH)
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


async def _transport_forwards_bytes_only_to_supplied_backend():
    async def echo(reader, writer):
        data = await reader.read(4096)
        writer.write(data)
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    try:
        backend = await asyncio.start_server(echo, "127.0.0.1", 0)
    except PermissionError:
        pytest.skip("sandbox refuses local TCP listeners")
    target_port = backend.sockets[0].getsockname()[1]
    async def accept(reader, writer):
        await proxy.forward(reader, writer, host="127.0.0.1", port=target_port)
    front = await asyncio.start_server(accept, "127.0.0.1", 0)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", front.sockets[0].getsockname()[1])
        message = b"GET /socket.io HTTP/1.1\r\nHost: arbitrary.invalid\r\nUpgrade: websocket\r\n\r\n"
        writer.write(message)
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(len(message)), 2) == message
        writer.close()
        await writer.wait_closed()
    finally:
        front.close(); backend.close()
        await front.wait_closed(); await backend.wait_closed()


def test_no_dynamic_or_external_forward_destinations():
    assert proxy.FORWARDS == {18080: ("raven-bridge", 8000), 18081: ("rag-chat-api", 8080), 19000: ("raven-bridge", 9000), 9000: ("raven-bridge", 9000)}


@pytest.mark.enable_socket
@pytest.mark.allow_hosts(["127.0.0.1"])
def test_transport_forwards_bytes_only_to_supplied_backend():
    asyncio.run(_transport_forwards_bytes_only_to_supplied_backend())
