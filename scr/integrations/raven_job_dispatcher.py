"""Thin process entrypoint that imports the canonical job-service module once."""

from __future__ import annotations

import asyncio

from scr.integrations.raven_job_service import run_dispatcher_from_environment


if __name__ == "__main__":  # pragma: no cover - supervisor entrypoint
    asyncio.run(run_dispatcher_from_environment())
