#!/usr/bin/env python3
"""Explicit, no-persistence MedMo streaming probe.

It intentionally does nothing unless called with ``--live``.  Credentials are
read from the process environment and are never emitted.  It creates no chat,
user, analytics, or database records.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

# Direct execution starts with ``tools`` on sys.path, not the project root.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from langchain_core.messages import HumanMessage

from scr.integrations.model_telemetry import ModelInvocation, NullModelRunRecorder
from scr.integrations.chat_graph import build_chat_stream_graph
from scr.integrations.raven_chat_service import MedMoHttpChatClient, RavenChatServiceSettings
from scr.stores.llm.medmo_chat_model import MedMoChatModel


PROMPT = "Explain, for medical education, the difference between type 1 and type 2 diabetes in two short general points."


def _settings(*, timeout_seconds: float, max_tokens: int) -> RavenChatServiceSettings:
    url = os.environ.get("MODEL_GATEWAY_URL", "").strip().rstrip("/")
    api_key = os.environ.get("MODEL_GATEWAY_API_KEY", "").strip()
    if not url or not api_key:
        raise SystemExit("MODEL_GATEWAY_URL and MODEL_GATEWAY_API_KEY must be set in the environment")
    # These unused values satisfy the client settings shape only. The probe
    # never constructs Redis/SQL clients or invokes a persistence recorder.
    return RavenChatServiceSettings(
        site="stream-probe.local",
        service_token="x" * 32,
        database_url="mysql+pymysql://probe:probe@localhost/probe",
        redis_url="redis://localhost:6379/0",
        model_gateway_url=url,
        model_gateway_api_key=api_key,
        medmo_model=os.environ.get("MEDMO_SERVED_MODEL_NAME", "medmo-8b-fp8").strip() or "medmo-8b-fp8",
        request_timeout_seconds=timeout_seconds,
        connect_timeout_seconds=min(15.0, timeout_seconds),
        max_new_tokens=max_tokens,
        lock_lease_seconds=timeout_seconds + 10,
    )


async def _probe(*, timeout_seconds: float, max_tokens: int) -> dict[str, object]:
    settings = _settings(timeout_seconds=timeout_seconds, max_tokens=max_tokens)
    chat_id, run_id = uuid4(), uuid4()
    client = MedMoHttpChatClient(settings, model_run_recorder=NullModelRunRecorder())
    model = MedMoChatModel(
        client=client,
        user_id="synthetic-stream-probe",
        chat_id=chat_id,
        invocation=ModelInvocation(
            run_id=run_id,
            chat_id=chat_id,
            kind="answer",
            configured_model=settings.medmo_model,
            owner=object(),
            logical_request_id="explicit-stream-probe",
        ),
    )
    graph = build_chat_stream_graph(model=model)
    started = time.monotonic()
    first_delta_ms: int | None = None
    delta_count = 0
    answer_parts: list[str] = []
    try:
        async for event in graph.astream({"messages": [HumanMessage(content=PROMPT)]}, stream_mode="custom"):
            if event.get("event") != "delta":
                continue
            delta = event.get("delta")
            if not isinstance(delta, str):
                continue
            if first_delta_ms is None:
                first_delta_ms = int((time.monotonic() - started) * 1000)
            delta_count += 1
            answer_parts.append(delta)
    finally:
        await client.close()
    answer = model.last_answer
    return {
        "status": "completed",
        "analytics": "disabled_no_persistence",
        "first_delta_ms": first_delta_ms,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "delta_count": delta_count,
        "model": answer.returned_model if answer else None,
        "reported_usage": {
            "input_tokens": answer.input_tokens if answer else None,
            "output_tokens": answer.output_tokens if answer else None,
            "total_tokens": answer.total_tokens if answer else None,
            "cached_tokens": answer.cached_tokens if answer else None,
            "source": answer.usage_source if answer else None,
        },
        "synthetic_response": "".join(answer_parts)[:320],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one explicit, synthetic MedMo SSE probe without persistence.")
    parser.add_argument("--live", action="store_true", help="Required acknowledgement that this makes one paid Gateway request.")
    parser.add_argument("--timeout-seconds", type=float, default=300.0)
    parser.add_argument("--max-tokens", type=int, default=96)
    arguments = parser.parse_args()
    if not arguments.live:
        raise SystemExit("Refusing to make a model request without --live")
    if not 1 <= arguments.timeout_seconds <= 300:
        raise SystemExit("--timeout-seconds must be between 1 and 300")
    if not 1 <= arguments.max_tokens <= 96:
        raise SystemExit("--max-tokens must be between 1 and 96")
    try:
        print(json.dumps(asyncio.run(_probe(timeout_seconds=arguments.timeout_seconds, max_tokens=arguments.max_tokens)), ensure_ascii=False))
    except Exception as error:
        # Do not print endpoints, headers, prompts, or provider response bodies.
        print(json.dumps({"status": "failed", "error_type": type(error).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
