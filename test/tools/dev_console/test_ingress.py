"""The compose ingress forwards bytes to one fixed Unix socket and refuses to run on a host.

Only Unix sockets are used here (``--allow-unix-socket``); the short ``/tmp``
directory keeps the path under the AF_UNIX length limit on macOS.
"""
from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

import pytest

from tools.dev_console import ingress


async def _round_trip(directory: Path) -> bytes:
    backend_path = str(directory / "console.sock")
    front_path = str(directory / "front.sock")

    async def echo(reader, writer):
        data = await reader.read(4096)
        writer.write(b"echo:" + data)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    backend = await asyncio.start_unix_server(echo, path=backend_path)

    async def accepted(reader, writer):
        await ingress.forward(reader, writer, socket_path=backend_path)

    front = await asyncio.start_unix_server(accepted, path=front_path)
    try:
        reader, writer = await asyncio.open_unix_connection(front_path)
        writer.write(b"GET /docs HTTP/1.1\r\nHost: 127.0.0.1:18090\r\n\r\n")
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(4096), 2)
        writer.close()
        await writer.wait_closed()
        return reply
    finally:
        front.close()
        backend.close()
        await front.wait_closed()
        await backend.wait_closed()


def test_bytes_reach_the_console_socket_unchanged_and_come_back() -> None:
    directory = Path(tempfile.mkdtemp(prefix="dc-", dir="/tmp"))
    try:
        assert asyncio.run(_round_trip(directory)) == b"echo:GET /docs HTTP/1.1\r\nHost: 127.0.0.1:18090\r\n\r\n"
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_a_missing_console_socket_closes_the_connection_quietly() -> None:
    directory = Path(tempfile.mkdtemp(prefix="dc-", dir="/tmp"))

    async def go() -> bytes:
        front_path = str(directory / "front.sock")

        async def accepted(reader, writer):
            await ingress.forward(reader, writer, socket_path=str(directory / "absent.sock"))

        front = await asyncio.start_unix_server(accepted, path=front_path)
        try:
            reader, writer = await asyncio.open_unix_connection(front_path)
            reply = await asyncio.wait_for(reader.read(), 2)
            writer.close()
            return reply
        finally:
            front.close()
            await front.wait_closed()

    try:
        assert asyncio.run(go()) == b""
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_the_listener_and_destination_are_fixed() -> None:
    assert (ingress.LISTEN_PORT, ingress.SOCKET_PATH) == (18090, "/run/dev-console/socket/console.sock")


def test_the_ingress_refuses_to_start_on_a_host(tmp_path) -> None:
    dockerenv = tmp_path / ".dockerenv"
    with pytest.raises(ingress.IngressRefused):
        ingress.require_container_ingress({}, dockerenv=dockerenv)
    with pytest.raises(ingress.IngressRefused):
        ingress.require_container_ingress({ingress.CONTAINER_OPT_IN_ENV: ingress.CONTAINER_OPT_IN_VALUE}, dockerenv=dockerenv)
    dockerenv.write_text("", encoding="utf-8")
    with pytest.raises(ingress.IngressRefused):
        ingress.require_container_ingress({ingress.CONTAINER_OPT_IN_ENV: "yes"}, dockerenv=dockerenv)
    ingress.require_container_ingress({ingress.CONTAINER_OPT_IN_ENV: ingress.CONTAINER_OPT_IN_VALUE}, dockerenv=dockerenv)


def test_main_refuses_before_listening_outside_the_container(monkeypatch) -> None:
    def never(*_args, **_kwargs):
        raise AssertionError("the ingress must not start serving on a host")

    monkeypatch.setattr(ingress.asyncio, "run", never)
    with pytest.raises(ingress.IngressRefused):
        ingress.main({})
