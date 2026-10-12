"""Sign a relayed request exactly as the Raven bridge does, from bridge keyrings.

Nothing here implements cryptography: the envelope is built by the shared
``scr.shared.service_auth.sign_service_request`` the bridge and the tooling
already use, and the purpose and the claims a route needs come from the API's
own gate, ``scr.integrations.service_auth.service_route_policy``.

Key material stays inside ``ServiceAuthSettings`` (whose ``ServiceKey.secret``
has ``repr=False``).  Every failure is reported with a fixed sentence and its
cause is dropped (``from None``), because a parser's message could quote a
keyring line.
"""
from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import httpx

from scr.integrations.service_auth import service_route_policy
from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose, sign_service_request

from .config import REPLAY_REDIS_URL, SITE, Identity

#: The bridge-side keyrings ``prepare_service_auth_keyrings.py`` writes, and the
#: exact purposes each must hold.  The console plays the bridge, so it holds the
#: keys the bridge *signs* with -- never the API's verifier aggregate.
KEYRING_FILES: Mapping[str, frozenset[ServicePurpose]] = {
    "bridge-outbound.json": frozenset({ServicePurpose.JOBS, ServicePurpose.CHAT_METADATA}),
    "bridge-library.json": frozenset({ServicePurpose.LIBRARY, ServicePurpose.LIBRARY_ADMIN}),
    "bridge-admin.json": frozenset({ServicePurpose.ADMIN}),
}


class SigningUnavailable(RuntimeError):
    """A keyring is unusable.  The message is fixed and never quotes the file."""


class ClaimsRefused(ValueError):
    """The selected identity cannot supply the claims this route needs."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class Claims:
    owner_user_id: str | None
    channel_id: str | None


def purpose_for_path(path: str) -> ServicePurpose | None:
    """The purpose the API's gate demands for ``path``; ``None`` if ungated."""

    policy = service_route_policy(path)
    return None if policy is None else policy.purpose


def claims_for(path: str, identity: Identity | None, channel: str | None) -> Claims:
    """The routing claims the gate requires for ``path``, and no more.

    * owner + channel where the gate requires both (jobs, chat metadata);
    * owner only where it requires an owner (library, library-admin);
    * nothing where it requires neither (the administrator purpose).
    """

    policy = service_route_policy(path)
    if policy is None:
        return Claims(None, None)
    if policy.require_owner_channel:
        if identity is None:
            raise ClaimsRefused("dev_console_identity_required")
        if channel is None:
            raise ClaimsRefused("dev_console_channel_required")
        return Claims(identity.user_id, channel)
    if policy.require_owner:
        if identity is None:
            raise ClaimsRefused("dev_console_identity_required")
        return Claims(identity.user_id, None)
    return Claims(None, None)


def _load_keyring(path: Path, expected: frozenset[ServicePurpose], *, authority: str) -> ServiceAuthSettings:
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise SigningUnavailable(f"{path.name} must be a private regular file (mode 0600)")
        settings = ServiceAuthSettings.from_keyring_file(
            environment="isolated",
            authority=authority,
            keyring_file=path,
            replay_redis_url=REPLAY_REDIS_URL,
            allow_insecure_same_host_http=True,
        )
        if {key.site for key in settings.keys} != {SITE}:
            raise SigningUnavailable(f"{path.name} holds a key for a site other than {SITE}")
        if frozenset(key.purpose for key in settings.keys) != expected:
            raise SigningUnavailable(f"{path.name} holds the wrong purposes")
        for purpose in expected:
            settings.signing_key(purpose=purpose, site=SITE)
    except SigningUnavailable:
        raise
    except Exception:  # noqa: BLE001 - one fixed refusal; the cause may quote key material
        raise SigningUnavailable(f"{path.name} could not be loaded") from None
    return settings


class ConsoleSigner:
    """Purpose-scoped bridge signing for the one local site."""

    def __init__(self, settings_by_purpose: Mapping[ServicePurpose, ServiceAuthSettings], *, api_authority: str) -> None:
        self._settings = dict(settings_by_purpose)
        self._authority = api_authority

    @classmethod
    def from_keyring_dir(cls, directory: Path, *, api_authority: str) -> "ConsoleSigner":
        """Load every bridge keyring present.  A missing file only disables its purposes.

        A file that is present but unsafe, malformed, for another site or for
        other purposes stops the console: that is a broken setup, not a
        purpose the user simply did not provision.
        """

        settings_by_purpose: dict[ServicePurpose, ServiceAuthSettings] = {}
        for name, purposes in KEYRING_FILES.items():
            path = directory / name
            if not path.exists() and not path.is_symlink():
                continue
            settings = _load_keyring(path, purposes, authority=api_authority)
            for purpose in purposes:
                settings_by_purpose[purpose] = settings
        return cls(settings_by_purpose, api_authority=api_authority)

    @property
    def purposes(self) -> frozenset[ServicePurpose]:
        return frozenset(self._settings)

    def sign(
        self,
        *,
        purpose: ServicePurpose,
        method: str,
        url: httpx.URL,
        body: bytes,
        claims: Claims,
        content_type: str | None,
    ) -> dict[str, str]:
        """RFC 9421 headers for exactly these bytes, bound to the API's authority."""

        settings = self._settings.get(purpose)
        if settings is None:
            raise SigningUnavailable(f"no keyring holds the {purpose.value} purpose")
        transport_authority = url.netloc.decode("ascii")
        transport_url = f"{url.scheme}://{transport_authority}{url.raw_path.decode('ascii')}"
        try:
            headers = sign_service_request(
                settings=settings,
                purpose=purpose,
                site=SITE,
                method=method,
                transport_url=transport_url,
                body=body,
                owner_user_id=claims.owner_user_id,
                channel_id=claims.channel_id,
                effective_authority=None if transport_authority == self._authority else self._authority,
            )
        except Exception:  # noqa: BLE001 - one fixed refusal; never echo a cause
            raise SigningUnavailable(f"the {purpose.value} request could not be signed") from None
        # The transport sets the length of the exact bytes it sends; the media
        # type is the caller's (a multipart boundary must survive).  Neither is
        # a covered component, so replacing them leaves the signature intact.
        headers = {name: value for name, value in headers.items() if name.lower() not in {"content-type", "content-length"}}
        if content_type is not None:
            headers["content-type"] = content_type
        return headers
