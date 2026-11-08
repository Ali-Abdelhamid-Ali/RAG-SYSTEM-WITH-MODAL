"""Replay runner, executed inside the dispatcher container (plan 2026-11-08, phase 1).

``tools/dev/answer_replay.py`` prepends ``BUNDLE_B64 = '...'`` (the built
prompts and the decoding profiles) and pipes this file to ``python -`` in the
container, where ``scr`` and the gateway credentials already exist.  It sends
each prompt to the production model through the same signed client the
dispatcher uses and prints one JSON line per answer.  It reads no secret
itself and writes nothing.  Every call is a paid model call.  Before the first one it
waits for a verified-ready model (``BUNDLE["ready_timeout_seconds"]``, default 900, 0 = skip).
"""

import asyncio
import base64
import importlib
import json
import time

from scr.integrations.model_gateway_readiness import ModelGatewayReadiness
from scr.integrations.raven_chat_service import MedMoHttpChatClient, RavenChatServiceSettings
from scr.shared.service_auth import ServiceAuthSettings

BUNDLE = json.loads(base64.b64decode(BUNDLE_B64).decode())  # noqa: F821 -- prepended by the builder
_RETRYABLE = (429, 503)


async def _wait_ready(settings):
    """C1: do not send a paid prompt to a cold GPU; wait for a verified ``ready`` first."""

    timeout = BUNDLE.get("ready_timeout_seconds", 900)
    if not timeout:
        return
    try:
        wait_until_ready = importlib.import_module("tools.dev.model_ready").wait_until_ready
    except ImportError:  # the container may carry no ``tools`` package: the same few lines
        probe = ModelGatewayReadiness(gateway_url=settings.model_gateway_url)
        deadline = time.monotonic() + timeout
        try:
            while await probe.state(require_verified=True) != "ready":
                if time.monotonic() + 10 > deadline:
                    raise SystemExit("the model did not become ready in time")
                await asyncio.sleep(10)
        finally:
            await probe.close()
        return
    await wait_until_ready(settings.model_gateway_url, timeout_seconds=timeout)


async def _one(client, settings, semaphore, item):
    payload = {
        "model": settings.medmo_model,
        "messages": item["messages"],
        "max_tokens": settings.max_new_tokens,
        **item["sampling"],
    }
    if item.get("seed") is not None:
        payload["seed"] = item["seed"]
    async with semaphore:
        started = time.monotonic()
        deadline = started + BUNDLE["retry_window_seconds"]
        while True:
            target, headers, body = client._gateway_request(payload=payload, invocation=None)
            response = await client._http.post(target, headers=headers, content=body, timeout=BUNDLE["timeout_seconds"])
            if response.status_code not in _RETRYABLE or time.monotonic() > deadline:
                break
            await asyncio.sleep(BUNDLE["retry_sleep_seconds"])
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    choice = (data.get("choices") or [{}])[0]
    return {
        "case": item["case"], "kind": item["kind"], "path": item["path"], "history": item["history"],
        "profile": item["profile"], "seed": item.get("seed"), "question": item["question"],
        "http": response.status_code, "finish_reason": choice.get("finish_reason"),
        "completion_tokens": (data.get("usage") or {}).get("completion_tokens"),
        "seconds": round(time.monotonic() - started, 1),
        "answer": (choice.get("message") or {}).get("content") or "",
    }


async def main():
    settings = RavenChatServiceSettings.from_environment()
    await _wait_ready(settings)
    client = MedMoHttpChatClient(settings, service_auth_settings=ServiceAuthSettings.from_environment())
    semaphore = asyncio.Semaphore(BUNDLE["concurrency"])
    tasks = [asyncio.create_task(_one(client, settings, semaphore, item)) for item in BUNDLE["items"]]
    for task in asyncio.as_completed(tasks):
        print(json.dumps(await task, ensure_ascii=False), flush=True)


asyncio.run(main())
