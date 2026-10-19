"""V2 dispatcher process. Missing adapters/configuration refuse startup."""
from __future__ import annotations

import asyncio
import importlib
import logging
import os
import signal
import time
from pathlib import Path
from urllib.parse import urlsplit

from prometheus_client import Counter

from contracts.assistant_v2.models import Deployment, VersionPins
from contracts.assistant_v2.rules import parse_json
from scr.DB.database import create_session_factory
from scr.permits.service import PermitService
from scr.runner.dispatcher import Dispatcher
from scr.runner.gateway import HttpGenerationGateway
from scr.runner.maintenance import sweep
from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose
from scr.trace_export import refuse_trace_configuration

SWEEPS = Counter('assistant_retention_sweeps_total', 'Dispatcher housekeeping attempts', ('outcome',))


async def run(dispatcher, *, stop):
    last_sweep = time.monotonic()
    while not stop.is_set():
        if time.monotonic() - last_sweep >= 60:
            try:
                await asyncio.to_thread(sweep, dispatcher.sessions)
            except Exception:  # noqa: BLE001 -- housekeeping must not stop dispatch or log SQL parameters
                SWEEPS.labels('error').inc()
                logging.getLogger('rag.api').warning('assistant_retention_sweep_failed retry_seconds=60')
            else:
                SWEEPS.labels('success').inc()
            finally:
                # Retry failures at the normal cadence, avoiding a hot loop.
                last_sweep = time.monotonic()
        worked = await dispatcher.run_once()
        if not worked:
            await asyncio.sleep(.25)


def compose():
    refuse_trace_configuration()
    # WP4 owns this adapter, imported only in the worker process, never the
    # private API or shared auth wheel. No legacy/Raven fallback is allowed.
    try:
        adapter = importlib.import_module('scr.stores.library.v2_runtime')
    except ModuleNotFoundError as error:
        raise RuntimeError('v2_retrieval_adapter_unavailable') from error
    path = Path(os.environ['ASSISTANT_PIN_MANIFEST_FILE'])
    if path.stat().st_size > 65_536:
        raise RuntimeError('pin_manifest_too_large')
    manifest = parse_json(path.read_bytes())
    if not isinstance(manifest, dict) or set(manifest) != {'pins', 'deployment'}:
        raise RuntimeError('pin_manifest_invalid')
    pins = VersionPins.model_validate(manifest['pins'])
    deployment = Deployment.model_validate(manifest['deployment'])
    endpoint = os.environ['ASSISTANT_GATEWAY_URL']
    auth = ServiceAuthSettings.from_keyring_file(
        environment=os.getenv('RAVEN_SERVICE_AUTH_ENVIRONMENT', 'production'),
        authority=urlsplit(endpoint).netloc, keyring_file=os.environ['ASSISTANT_GATEWAY_KEYRING_FILE'],
        replay_redis_url=os.environ['RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL'])
    if any(key.purpose != ServicePurpose.GATEWAY for key in auth.keys):
        raise RuntimeError('gateway_keyring_scope_invalid')
    gateway = HttpGenerationGateway(endpoint, auth)
    sessions = create_session_factory()
    try:
        ports = adapter.build_ports(session_factory=sessions, permit_consumer=PermitService(sessions), pins=pins)
        dispatcher = Dispatcher(sessions, retrieval=ports['retrieval'], text_store=ports['text_store'],
                                gateway=gateway, pins=pins, deployment=deployment)
    except Exception:  # noqa: BLE001 -- release resources on any adapter/configuration failure
        gateway.close()
        sessions.kw['bind'].dispose()
        raise
    return dispatcher, gateway, sessions


async def _main():
    dispatcher, gateway, sessions = compose()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    try:
        await run(dispatcher, stop=stop)
    finally:
        gateway.close()
        sessions.kw['bind'].dispose()


def main():
    try:
        asyncio.run(_main())
    except Exception as error:  # noqa: BLE001 -- startup/provider errors never print content or secrets
        logging.getLogger('rag.api').error('assistant_worker_failed type=%s', type(error).__name__)
        raise SystemExit(2) from None


if __name__ == '__main__':
    main()
