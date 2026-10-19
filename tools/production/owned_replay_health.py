#!/usr/bin/env python3
"""Authenticated TLS health/durability check; no credential argv or log output."""
import json
from pathlib import Path
import socket
import ssl
import sys
import time

AUTH = Path("/opt/rag-bridge-replay/secrets/health-auth.json")
CA = "/opt/rag-bridge-replay/secrets/tls/replay-ca.crt"


def read_reply(stream, depth=0):
    if depth > 4: raise ValueError("reply nesting too deep")
    line = stream.readline(8192)
    if not line.endswith(b"\r\n"):
        raise ValueError("bad Redis reply")
    kind, value = line[:1], line[1:-2]
    if kind == b"+": return value.decode()
    if kind == b"-": raise ValueError("Redis refused")
    if kind == b":": return int(value)
    if kind == b"$":
        size = int(value)
        if size == -1: return None
        if not 0 <= size <= 65536: raise ValueError("oversized reply")
        data = stream.read(size + 2)
        if len(data) != size + 2 or data[-2:] != b"\r\n": raise ValueError("truncated reply")
        return data[:-2].decode()
    if kind == b"*":
        count = int(value)
        if not 0 <= count <= 32: raise ValueError("bad array")
        return [read_reply(stream, depth + 1) for _ in range(count)]
    raise ValueError("unknown reply")


def request(connection, stream, *values):
    encoded = [str(v).encode() for v in values]
    data = f"*{len(encoded)}\r\n".encode()
    for value in encoded:
        data += f"${len(value)}\r\n".encode() + value + b"\r\n"
    connection.sendall(data)
    return read_reply(stream)


def main():
    auth = json.loads(AUTH.read_text())
    if set(auth) != {"username", "password"} or auth["username"] != "rag_replay":
        raise ValueError("unexpected auth file")
    context = ssl.create_default_context(cafile=CA)
    with socket.create_connection(("100.84.70.7", 16379), timeout=3) as raw:
        with context.wrap_socket(raw, server_hostname="100.84.70.7") as connection:
            connection.settimeout(3)
            if ssl.cert_time_to_seconds(connection.getpeercert()["notAfter"]) - time.time() < 14 * 86400:
                raise ValueError("replay certificate renewal required")
            stream = connection.makefile("rb")
            if request(connection, stream, "AUTH", auth["username"], auth["password"]) != "OK":
                raise ValueError("auth failed")
            if request(connection, stream, "PING") != "PONG": raise ValueError("ping failed")
            for key, expected in [("appendonly", "yes"), ("appendfsync", "always"), ("maxmemory-policy", "noeviction")]:
                if request(connection, stream, "CONFIG", "GET", key) != [key, expected]:
                    raise ValueError("durability configuration mismatch")
            info = request(connection, stream, "INFO", "persistence")
            values = dict(line.split(":", 1) for line in info.splitlines() if ":" in line and not line.startswith("#"))
            for key, expected in [("aof_enabled", "1"), ("aof_last_write_status", "ok"), ("aof_last_bgrewrite_status", "ok")]:
                if values.get(key) != expected: raise ValueError("durability state mismatch")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, ssl.SSLError):
        print("replay health refused; details suppressed", file=sys.stderr)
        sys.exit(1)
