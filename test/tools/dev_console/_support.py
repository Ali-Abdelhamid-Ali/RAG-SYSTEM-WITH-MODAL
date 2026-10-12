"""Throwaway keyrings and the API's real signed gate, in process, for console tests.

The verifier app is not a model of the API: it is ``SignedServiceAuthMiddleware``
and ``verify_http_request`` exactly as ``scr.main`` installs them, in front of
an echo route that reports the verified principal.  Nothing here opens a
socket; every client runs over ``httpx.ASGITransport``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, Request

from scr.integrations.service_auth import SignedServiceAuthMiddleware
from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES, ServiceAuthSettings, ServiceKey, ServicePurpose
from tools.dev_console.config import DEFAULT_API_AUTHORITY, SITE
from tools.dev_console.signing import KEYRING_FILES

#: One fresh secret per purpose for the whole test session; never printed.
SECRETS: dict[ServicePurpose, bytes] = {purpose: secrets.token_bytes(32) for purpose in ServicePurpose}


def secret_forms() -> list[str]:
    """Every textual form a leaked key could take in a log or a response."""

    forms: list[str] = []
    for secret in SECRETS.values():
        forms += [base64.b64encode(secret).decode("ascii"), secret.hex(), repr(secret)[2:-1]]
    return forms


def _entry(purpose: ServicePurpose, *, site: str = SITE) -> dict[str, Any]:
    return {
        "key_id": f"isolated-{purpose.value}-v1",
        "purpose": purpose.value,
        "site": site,
        "secret": base64.b64encode(SECRETS[purpose]).decode("ascii"),
        "status": "active",
        "not_after": None,
    }


def write_keyring(path: Path, purposes, *, site: str = SITE, mode: int = 0o600) -> Path:
    path.write_text(json.dumps([_entry(purpose, site=site) for purpose in sorted(purposes)]), encoding="utf-8")
    path.chmod(mode)
    return path


def write_bridge_keyrings(directory: Path, *, skip: tuple[str, ...] = ()) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name, purposes in KEYRING_FILES.items():
        if name not in skip:
            write_keyring(directory / name, purposes)
    return directory


class OneShotReplayStore:
    """Like the Redis store: a nonce is accepted once and refused after."""

    def __init__(self) -> None:
        self.seen: set[str] = set()

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        if key in self.seen:
            return False
        self.seen.add(key)
        return True


def verifier_app(*, authority: str = DEFAULT_API_AUTHORITY, site: str = SITE) -> tuple[FastAPI, list[dict[str, Any]]]:
    """The API's real pre-parse gate in front of an echo route; returns (app, entered)."""

    entered: list[dict[str, Any]] = []
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority=authority,
        keys=tuple(
            ServiceKey(key_id=f"isolated-{purpose.value}-v1", purpose=purpose, site=site, secret=SECRETS[purpose])
            for purpose in ServicePurpose
        ),
        replay_redis_url="redis://raven-service-auth-replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = OneShotReplayStore()
    app.state.raven_chat_settings = SimpleNamespace(site=site, service_token=None)
    app.state.raven_analytics_admin_settings = SimpleNamespace(token=None)

    @app.api_route("/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def echo(request: Request, rest: str) -> dict[str, Any]:
        body = await request.body()
        principal = getattr(request.state, "raven_service_auth_principal", None)
        record = {
            "path": "/" + rest,
            "query": request.url.query,
            "purpose": None if principal is None else principal.purpose.value,
            "owner": None if principal is None else principal.owner_user_id,
            "channel": None if principal is None else principal.channel_id,
            "sha256": hashlib.sha256(body).hexdigest(),
            "content_type": request.headers.get("content-type"),
            "headers": sorted(request.headers.keys()),
        }
        entered.append(record)
        return record

    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    return app, entered
