"""Fixed facts and environment settings of the local dev signing console.

Everything that decides *where* the console may listen, *which* site it signs
for and *who* it may sign as lives here, so each rule has one home and one
test.  No value read from the environment is ever echoed in an error: the
messages are fixed sentences that name the variable, never its content.
"""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

#: The only Raven site this console signs for: the synthetic isolated Frappe
#: site (``infrastructure/raven_isolated/prepare_service_auth_keyrings.py`` SITE).
SITE = "raven.localhost"
#: The one TCP listener the console accepts (host mode).  Anything else is refused.
BIND_HOST = "127.0.0.1"
BIND_PORT = 18090
#: The isolated API as the bridge reaches it on the ``raven-isolated`` network,
#: and the authority its verifier is configured with (``auth.activate.compose.yml``).
DEFAULT_API_URL = "http://rag-chat-api:8080"
DEFAULT_API_AUTHORITY = "rag-chat-api:8080"
DEFAULT_KEYRING_DIR = "/run/dev-console/service-auth"
#: ``ServiceAuthSettings`` validates a replay URL even for a signer; a signer
#: never contacts it.  The value is the isolated replay service's own name.
REPLAY_REDIS_URL = "redis://raven-service-auth-replay:6379/0"
#: Synthetic identities only, the rule ``tools/student_simulation/questions.py`` uses.
SYNTHETIC_OWNER_SUFFIX = "@example.invalid"
_SYNTHETIC_LOCAL_PART = re.compile(r"[a-z0-9][a-z0-9._-]{0,120}")
#: A Raven channel name as the isolated site mints it (``questions.py`` ``_CHANNEL``).
_CHANNEL = re.compile(r"[a-z0-9]{1,140}")
_SERVICE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
_API_HOSTS = frozenset({"rag-chat-api", "127.0.0.1", "localhost"})

ENV_API_URL = "RAVEN_DEV_CONSOLE_API_URL"
ENV_API_AUTHORITY = "RAVEN_DEV_CONSOLE_API_AUTHORITY"
ENV_KEYRING_DIR = "RAVEN_DEV_CONSOLE_KEYRING_DIR"
ENV_QDRANT_URL = "RAVEN_DEV_CONSOLE_QDRANT_URL"
ENV_DATABASE_URL = "RAVEN_DEV_CONSOLE_DATABASE_URL"
ENV_SITE = "RAVEN_DEV_CONSOLE_SITE"


class ConsoleConfigurationError(RuntimeError):
    """A console setting is refused.  The message never carries the value."""


def require_loopback_bind(host: str, port: int) -> None:
    """Refuse every TCP listener except exactly ``127.0.0.1:18090``.

    ``0.0.0.0``, ``::``, ``localhost`` (which may resolve to more than one
    address) and every other port are refused, so a typo can never put a
    signing oracle on the network.
    """

    if host != BIND_HOST or port != BIND_PORT or isinstance(port, bool):
        raise ConsoleConfigurationError(f"the dev console listens only on {BIND_HOST}:{BIND_PORT}")


def require_local_site(site: str) -> str:
    if site != SITE:
        raise ConsoleConfigurationError(f"the dev console signs only for the local site {SITE}")
    return site


def _is_local_host(host: str | None) -> bool:
    """Loopback, Docker Desktop's host alias, or a single-label service name.

    A dotted name or a non-loopback address is refused, so the console can
    never be pointed at a university server (CLAUDE.md §1.2).
    """

    if not host:
        return False
    if host in {"localhost", "host.docker.internal"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return _SERVICE_NAME.fullmatch(host) is not None


def require_api_url(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in _API_HOSTS
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ConsoleConfigurationError(f"{ENV_API_URL} must be http://rag-chat-api:8080 or a loopback URL")
    return url.rstrip("/")


def require_api_authority(authority: str) -> str:
    parsed = urlsplit("//" + authority)
    if parsed.hostname not in _API_HOSTS or parsed.username or parsed.password or parsed.path or authority.strip() != authority:
        raise ConsoleConfigurationError(f"{ENV_API_AUTHORITY} must name the isolated API")
    return authority


def require_local_qdrant_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or not _is_local_host(parsed.hostname):
        raise ConsoleConfigurationError(f"{ENV_QDRANT_URL} must point at a local Qdrant")
    return url


def require_local_database_url(url: str) -> str:
    try:
        parsed = make_url(url)
    except (ArgumentError, ValueError):
        raise ConsoleConfigurationError(f"{ENV_DATABASE_URL} is not a database URL") from None
    if parsed.get_backend_name() == "sqlite":
        return url
    if not _is_local_host(parsed.host):
        raise ConsoleConfigurationError(f"{ENV_DATABASE_URL} must point at the local synthetic database")
    return url


def validate_synthetic_user(value: str) -> str:
    local = value[: -len(SYNTHETIC_OWNER_SUFFIX)] if value.endswith(SYNTHETIC_OWNER_SUFFIX) else ""
    if not local or _SYNTHETIC_LOCAL_PART.fullmatch(local) is None:
        raise ValueError("only a synthetic @example.invalid identity may be used")
    return value


def validate_channel(value: str) -> str:
    if _CHANNEL.fullmatch(value) is None:
        raise ValueError("a Raven channel id is 1-140 lowercase letters or digits")
    return value


@dataclass(frozen=True, slots=True)
class Identity:
    """One synthetic user the console may sign as."""

    key: str
    user_id: str
    role: str
    label: str
    default_channel: str | None = None

    def __post_init__(self) -> None:
        validate_synthetic_user(self.user_id)
        if self.default_channel is not None:
            validate_channel(self.default_channel)


_COHORT = "rag-library-cohort-20261001"
#: The isolated cohort the library fixtures and the six-student live gate use
#: (``tools/activate_isolated_hybrid_fixture.py``,
#: ``test/end_to_end/test_library_six_cohort_live.py``).  Student 1's channel is
#: the one ``tools/student_simulation/questions/smoke-5.yaml`` drives.
IDENTITIES: tuple[Identity, ...] = (
    Identity("student-1", f"{_COHORT}-student-1{SYNTHETIC_OWNER_SUFFIX}", "student", "طالب تجريبي 1", "5shl6i2gsq"),
    *(
        Identity(f"student-{number}", f"{_COHORT}-student-{number}{SYNTHETIC_OWNER_SUFFIX}", "student", f"طالب تجريبي {number}")
        for number in range(2, 7)
    ),
    Identity("library-admin", f"{_COHORT}-moderator{SYNTHETIC_OWNER_SUFFIX}", "library-admin", "مشرف المكتبة (Moderator)"),
)
_IDENTITY_BY_KEY = {identity.key: identity for identity in IDENTITIES}


def identity_by_key(key: str) -> Identity:
    try:
        return _IDENTITY_BY_KEY[key]
    except KeyError:
        raise KeyError("unknown identity") from None


@dataclass(frozen=True, slots=True)
class ConsoleSettings:
    api_url: str = DEFAULT_API_URL
    api_authority: str = DEFAULT_API_AUTHORITY
    keyring_dir: Path = Path(DEFAULT_KEYRING_DIR)
    qdrant_url: str | None = field(default=None, repr=False)
    database_url: str | None = field(default=None, repr=False)
    site: str = SITE
    #: Chunk sources whose configured URL was not local and is therefore not
    #: used at all (``"qdrant"``, ``"database"``).  Signing stays available.
    refused_sources: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require_api_url(self.api_url)
        require_api_authority(self.api_authority)
        require_local_site(self.site)
        if self.qdrant_url is not None:
            require_local_qdrant_url(self.qdrant_url)
        if self.database_url is not None:
            require_local_database_url(self.database_url)

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "ConsoleSettings":
        """Read the console settings.

        The API URL, its authority and the site are hard requirements: a wrong
        one stops the console.  A chunk source that is not local is dropped
        and recorded in ``refused_sources`` instead -- it is never contacted,
        and the signing relay, the main purpose, still starts.
        """

        env = os.environ if environ is None else environ

        def optional(name: str) -> str | None:
            value = (env.get(name) or "").strip()
            return value or None

        refused: list[str] = []
        qdrant_url = optional(ENV_QDRANT_URL)
        if qdrant_url is not None:
            try:
                require_local_qdrant_url(qdrant_url)
            except ConsoleConfigurationError:
                qdrant_url = None
                refused.append("qdrant")
        database_url = optional(ENV_DATABASE_URL)
        if database_url is not None:
            try:
                require_local_database_url(database_url)
            except ConsoleConfigurationError:
                database_url = None
                refused.append("database")
        return cls(
            api_url=require_api_url(optional(ENV_API_URL) or DEFAULT_API_URL),
            api_authority=optional(ENV_API_AUTHORITY) or DEFAULT_API_AUTHORITY,
            keyring_dir=Path(optional(ENV_KEYRING_DIR) or DEFAULT_KEYRING_DIR),
            qdrant_url=qdrant_url,
            database_url=database_url,
            site=optional(ENV_SITE) or SITE,
            refused_sources=tuple(refused),
        )
