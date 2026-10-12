"""``python -m tools.dev_console serve|ingress``.

``serve`` starts the console on exactly ``127.0.0.1:18090`` (host mode) or on a
private Unix socket (``--uds``, the compose service).  ``ingress`` is the
compose-only TCP front for that socket (``ingress.py``).  Every refusal is a
fixed sentence on stderr and exit code 2; nothing printed carries a key, a
URL from the environment or a request.
"""
from __future__ import annotations

import argparse
import stat
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import uvicorn

from .app import create_console_app
from .config import BIND_HOST, BIND_PORT, ConsoleConfigurationError, ConsoleSettings, require_loopback_bind
from .ingress import IngressRefused
from .ingress import main as ingress_main
from .signing import ConsoleSigner, SigningUnavailable

EXIT_REFUSED = 2


def require_private_socket_path(value: str) -> Path:
    """A Unix socket in an existing directory only its owner can enter."""

    path = Path(value)
    if not path.is_absolute():
        raise ConsoleConfigurationError("--uds must be an absolute path")
    try:
        parent = path.parent.lstat()
    except OSError:
        raise ConsoleConfigurationError("the --uds directory does not exist") from None
    if not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o077:
        raise ConsoleConfigurationError("the --uds directory must be private (mode 0700)")
    return path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tools.dev_console", description="Raven dev signing console")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help=f"serve the console on {BIND_HOST}:{BIND_PORT} or a private Unix socket")
    serve.add_argument("--host", default=BIND_HOST)
    serve.add_argument("--port", type=int, default=BIND_PORT)
    serve.add_argument("--uds", default=None, help="listen on this Unix socket instead of TCP (compose service)")
    commands.add_parser("ingress", help="compose-only TCP front for the console socket")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    run: Callable[..., Any] = uvicorn.run,
) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "ingress":
            return ingress_main(environ)
        listen: dict[str, Any]
        if arguments.uds is not None:
            listen = {"uds": str(require_private_socket_path(arguments.uds))}
        else:
            require_loopback_bind(arguments.host, arguments.port)
            listen = {"host": BIND_HOST, "port": BIND_PORT}
        settings = ConsoleSettings.from_environment(environ)
        signer = ConsoleSigner.from_keyring_dir(settings.keyring_dir, api_authority=settings.api_authority)
    except (ConsoleConfigurationError, SigningUnavailable, IngressRefused) as refused:
        print(f"raven-dev-console: {refused}", file=sys.stderr)
        return EXIT_REFUSED
    run(
        create_console_app(settings, signer=signer),
        **listen,
        access_log=False,
        proxy_headers=False,
        server_header=False,
        date_header=False,
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
