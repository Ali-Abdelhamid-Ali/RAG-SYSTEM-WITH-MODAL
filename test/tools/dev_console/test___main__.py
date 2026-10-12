"""The CLI refuses every listener but 127.0.0.1:18090 or a private Unix socket."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from test.tools.dev_console._support import secret_forms, write_bridge_keyrings
from tools.dev_console.__main__ import EXIT_REFUSED, main, require_private_socket_path
from tools.dev_console.config import ConsoleConfigurationError


class _Run:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, app, **kwargs) -> None:
        self.calls.append(kwargs)


def _environ(tmp_path) -> dict[str, str]:
    return {"RAVEN_DEV_CONSOLE_KEYRING_DIR": str(write_bridge_keyrings(tmp_path / "keys"))}


@pytest.mark.parametrize(
    "argv",
    [
        ["serve", "--host", "0.0.0.0"],
        ["serve", "--host", "::"],
        ["serve", "--host", "localhost"],
        ["serve", "--port", "8080"],
        ["serve", "--host", "192.168.1.5", "--port", "18090"],
    ],
)
def test_a_non_loopback_or_other_port_bind_never_reaches_uvicorn(tmp_path, capsys, argv) -> None:
    run = _Run()
    assert main(argv, environ=_environ(tmp_path), run=run) == EXIT_REFUSED
    assert run.calls == []
    assert "only on 127.0.0.1:18090" in capsys.readouterr().err


def test_the_default_serve_binds_exactly_loopback_18090_without_access_logs(tmp_path) -> None:
    run = _Run()
    assert main(["serve"], environ=_environ(tmp_path), run=run) == 0
    (call,) = run.calls
    assert (call["host"], call["port"]) == ("127.0.0.1", 18090)
    assert "uds" not in call
    assert call["access_log"] is False and call["proxy_headers"] is False


def test_the_compose_mode_listens_on_a_private_unix_socket_only(tmp_path) -> None:
    directory = Path(tempfile.mkdtemp(prefix="dc-", dir="/tmp"))
    try:
        os.chmod(directory, 0o700)
        run = _Run()
        socket_path = str(directory / "console.sock")
        assert main(["serve", "--uds", socket_path], environ=_environ(tmp_path), run=run) == 0
        (call,) = run.calls
        assert call["uds"] == socket_path
        assert "host" not in call and "port" not in call
    finally:
        directory.rmdir()


def test_a_socket_directory_others_can_enter_is_refused(tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    with pytest.raises(ConsoleConfigurationError, match="private"):
        require_private_socket_path(str(shared / "console.sock"))
    with pytest.raises(ConsoleConfigurationError, match="absolute"):
        require_private_socket_path("console.sock")
    with pytest.raises(ConsoleConfigurationError, match="does not exist"):
        require_private_socket_path(str(tmp_path / "absent" / "console.sock"))


def test_a_foreign_site_keyring_stops_startup_without_printing_it(tmp_path, capsys) -> None:
    from test.tools.dev_console._support import write_keyring
    from tools.dev_console.signing import KEYRING_FILES

    environ = _environ(tmp_path)
    write_keyring(tmp_path / "keys" / "bridge-outbound.json", KEYRING_FILES["bridge-outbound.json"], site="erp.university.edu")
    run = _Run()
    assert main(["serve"], environ=environ, run=run) == EXIT_REFUSED
    assert run.calls == []
    err = capsys.readouterr().err
    assert "site other than raven.localhost" in err
    assert not any(form in err for form in secret_forms())


def test_a_foreign_site_setting_stops_startup(tmp_path) -> None:
    run = _Run()
    environ = {**_environ(tmp_path), "RAVEN_DEV_CONSOLE_SITE": "erp.university.edu"}
    assert main(["serve"], environ=environ, run=run) == EXIT_REFUSED
    assert run.calls == []


def test_the_ingress_subcommand_refuses_on_a_host(capsys) -> None:
    assert main(["ingress"], environ={}) == EXIT_REFUSED
    assert "only inside its compose container" in capsys.readouterr().err
