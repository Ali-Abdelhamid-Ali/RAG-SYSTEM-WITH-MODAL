"""The `env` subcommand's output must survive `eval` for any path.

`CLAUDE.md` section 5.1 and `test/conftest.py` both tell a developer to run

    eval "$(python tools/dev/provision_non_rag_mariadb.py env)"

The output used to be unquoted, and this repository's own checkout path is
`.../ali's file/...`, so the documented command failed here with an
unterminated quote.  These tests drive the real `main(["env"])` with the
module's `CONFIG_PATH` pointed at a directory whose name holds each hostile
character, then evaluate the captured output in a real POSIX `sh` and read the
variables back.  A round-trip is the only honest check: asserting on the
escaping text would only restate the implementation.

They also pin the other half of the contract: `env` prints the two pointer
variables and nothing else -- never the URL, never the password.

Nothing here starts a container, opens a socket or reads a `.env` file.  The
config file is a synthetic one written under `tmp_path`, holding canary
credentials that exist only to prove they are never printed.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from tools.dev import provision_non_rag_mariadb as provision

SH = shutil.which("sh")

CANARY_PASSWORD = "canary-pw-0f3e9b1d-never-print-me"
CANARY_URL = f"mysql+pymysql://root:{CANARY_PASSWORD}@127.0.0.1:13306/rag_nonrag_test_local"

# One directory name per hostile character, plus one holding all of them at
# once (the `ali's file` case is the one that actually broke).
HOSTILE_NAMES = {
    "apostrophe": "ali's file",
    "space": "two  spaces here",
    "dollar": "cost$HOME${PATH}",
    "backtick": "run`id`now",
    "double_quote": 'say "hi"',
    "all_at_once": "a'b c$d`e`\"f\"$(g)\\h",
}


@pytest.fixture(autouse=True)
def _no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """`env` has no reason to touch docker; make an accidental call fail loudly."""

    def _forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("`env` must not invoke docker")

    monkeypatch.setattr(provision, "_docker", _forbidden)


def _point_config_at(monkeypatch: pytest.MonkeyPatch, directory) -> str:
    directory.mkdir(parents=True)
    config = directory / ".non_rag_mariadb.json"
    config.write_text(
        json.dumps(
            {
                "url": CANARY_URL,
                "container": provision.CONTAINER,
                "database": provision.DEFAULT_SCHEMA,
                "password": CANARY_PASSWORD,
                "port": provision.DEFAULT_PORT,
                "purpose": provision.CONFIRMATION,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(provision, "CONFIG_PATH", config)
    return str(config)


def _run_env(capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    assert provision.main(["env"]) == 0
    captured = capsys.readouterr()
    return captured.out, captured.err


def _eval_in_sh(output: str) -> tuple[str, str]:
    """`eval` the output exactly as the documented command does, in a real sh.

    The output arrives as `$1`, so this is `eval "$(... env)"` with the command
    substitution already performed -- no Python-side quoting of our own sits
    between the emitted text and the shell's parser.
    """

    assert SH is not None, "no POSIX sh on PATH"
    script = (
        'eval "$1" || exit 97\n'
        'printf "%s" "$NON_RAG_MARIADB_CONFIG"; printf "\\0"\n'
        'printf "%s" "$NON_RAG_MARIADB_CONFIRM"\n'
    )
    result = subprocess.run(
        [SH, "-c", script, "sh", output],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent-home"},
    )
    assert result.returncode == 0, (
        f"eval failed (exit {result.returncode}); stderr={result.stderr!r}; output={output!r}"
    )
    config, _, confirm = result.stdout.partition("\0")
    return config, confirm


@pytest.mark.parametrize("name", list(HOSTILE_NAMES.values()), ids=list(HOSTILE_NAMES))
def test_env_output_round_trips_through_a_real_posix_shell(
    name: str,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected = _point_config_at(monkeypatch, tmp_path / name)
    output, _ = _run_env(capsys)

    config, confirm = _eval_in_sh(output)

    assert config == expected
    assert confirm == provision.CONFIRMATION == "synthetic-only"


def test_the_repository_checkout_path_itself_round_trips(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The real default `CONFIG_PATH`, derived from this checkout's location.

    The file need not exist for the shell half of the check, so `_load_config`
    is stubbed to a truthy synthetic dict rather than reading the real 0600
    credential file.
    """

    monkeypatch.setattr(provision, "_load_config", lambda: {"purpose": provision.CONFIRMATION})
    output, _ = _run_env(capsys)

    config, confirm = _eval_in_sh(output)

    assert config == str(provision.ROOT / "test/.non_rag_mariadb.json")
    assert confirm == provision.CONFIRMATION


def test_env_prints_only_the_two_pointer_exports_and_never_a_credential(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _point_config_at(monkeypatch, tmp_path / HOSTILE_NAMES["all_at_once"])
    output, error = _run_env(capsys)

    lines = output.splitlines()
    assert [line.split("=", 1)[0] for line in lines] == [
        "export NON_RAG_MARIADB_CONFIG",
        "export NON_RAG_MARIADB_CONFIRM",
    ]
    for stream in (output, error):
        assert CANARY_PASSWORD not in stream
        assert CANARY_URL not in stream
        assert "mysql+pymysql" not in stream
        assert "root:" not in stream


def test_env_refuses_without_a_config_and_prints_no_export(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(provision, "CONFIG_PATH", tmp_path / "absent.json")

    assert provision.main(["env"]) == 2
    captured = capsys.readouterr()

    assert captured.out == ""
    assert "run `up` first" in captured.err
