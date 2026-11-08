"""Wait for a verified-ready model before a paid probe or replay (release 2026-11-08, C1).

A paid call sent to a cold GPU is refused (503) or burns the cold start in the
middle of a measurement.  ``wait_until_ready`` polls the gateway's readiness
route (``ModelGatewayReadiness.state(require_verified=True)``: only a verified
``ready`` counts) every ``poll_seconds`` until ``timeout_seconds``.  The probe
itself wakes the scale-to-zero GPU, so call it only when the paid work is about
to run.  It sends no credentials and no prompt.

Used by ``answer_replay_runner.py`` and the probe scripts.  The runner executes
inside the dispatcher container, where ``tools`` may be absent, so it keeps a
fallback of the same few lines.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

if __package__ in (None, ""):  # ``python tools/dev/model_ready.py``
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scr.integrations.model_gateway_readiness import ModelGatewayReadiness

__all__ = ["ModelNotReady", "wait_until_ready", "wait_until_ready_sync"]

DEFAULT_TIMEOUT_SECONDS = 900.0
DEFAULT_POLL_SECONDS = 10.0


class ModelNotReady(RuntimeError):
    """The model was not verified ready within the timeout (``last_state`` says what the gateway said)."""

    def __init__(self, last_state: str) -> None:
        super().__init__(f"the model is not ready (last state: {last_state})")
        self.last_state = last_state


class _Readiness(Protocol):
    async def state(self, *, require_verified: bool = False) -> str: ...


async def wait_until_ready(
    gateway_url: str | None = None, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    poll_seconds: float = DEFAULT_POLL_SECONDS, readiness: _Readiness | None = None,
    clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    log: Callable[[str], None] | None = None,
) -> str:
    """Poll until a verified ``ready``; returns ``"ready"`` or raises ``ModelNotReady``.

    ``unavailable`` (circuit open) is polled like ``starting`` -- the circuit
    closes on its own -- but the last state is kept for the error.
    """

    if timeout_seconds <= 0 or poll_seconds <= 0:
        raise ValueError("timeout and poll must be positive")
    owned = readiness is None
    if readiness is None:
        if not gateway_url:
            raise ValueError("a gateway URL or a readiness probe is required")
        readiness = ModelGatewayReadiness(gateway_url=gateway_url)
    deadline = clock() + timeout_seconds
    last = "unknown"
    try:
        while True:
            last = await readiness.state(require_verified=True)
            if last == "ready":
                return "ready"
            if log is not None:
                log(f"model not ready yet: {last}")
            if clock() + poll_seconds > deadline:
                raise ModelNotReady(last)
            await sleep(poll_seconds)
    finally:
        close = getattr(readiness, "close", None) if owned else None
        if close is not None:
            await close()


def wait_until_ready_sync(gateway_url: str, **kwargs) -> str:
    """The same for a synchronous script."""

    return asyncio.run(wait_until_ready(gateway_url, **kwargs))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gateway-url", required=True)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--poll", type=float, default=DEFAULT_POLL_SECONDS)
    args = parser.parse_args(argv)
    try:
        wait_until_ready_sync(args.gateway_url, timeout_seconds=args.timeout, poll_seconds=args.poll,
                              log=lambda line: print(line, file=sys.stderr, flush=True))
    except ModelNotReady as error:
        print(error, file=sys.stderr)
        return 3
    print("ready")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
