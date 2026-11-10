"""``tools/production/prepare_secrets.py`` (M13 P1): the production secrets.

The tool runs on the university server, so these tests run it on a scratch
directory and prove, with the code that will read its output:

* the keyrings keep the isolated generator's ``LAYOUT`` exactly, are bound to
  ``--site`` with ``<prefix>-<purpose>-v<n>`` key ids, and load through
  ``ServiceAuthSettings`` in ``production``; the bench and the API hold the
  same key per purpose, and ``RAG_GATEWAY_KEY_ID`` names the active gateway key;
* the env files carry exactly the names of ``secrets.example/`` and the pairs
  that must agree do;
* the internal CA's certificates complete a TLS handshake for ``--api-host``
  and ``gateway`` (and only those names), and a supplied public certificate is
  used instead, after its key and name are checked;
* every file is 0600 and every directory 0700; a second run changes nothing;
  ``--rotate`` replaces only the named group; ``--final`` refuses placeholders;
* no secret, nor any 12-character piece of one, reaches stdout or stderr.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import re
import shutil
import ssl
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import tools.production.prepare_secrets as tool
from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose

_ROOT = Path(__file__).parents[3]
_PRODUCTION = _ROOT / "infrastructure" / "production"
_OPENSSL = shutil.which("openssl")
needs_openssl = pytest.mark.skipif(_OPENSSL is None, reason="the openssl command line is required")

SITE = "lms.university.test"
API_HOST = "rag-api.university.test"


def _isolated_generator():
    path = _ROOT / "infrastructure" / "raven_isolated" / "prepare_service_auth_keyrings.py"
    spec = importlib.util.spec_from_file_location("isolated_keyrings_for_p1", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _secret_example_names(filename: str) -> set[str]:
    text = (_PRODUCTION / "secrets.example" / f"{filename}.example").read_text(encoding="utf-8")
    return set(tool.parse_env_values(text))


def _env(path: Path) -> dict[str, str]:
    return tool.parse_env_values(path.read_text(encoding="utf-8"))


def _tree_digest(*roots: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                digests[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


class Run:
    def __init__(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.base = tmp_path / "opt"
        self.base.mkdir()
        self.out = self.base / "secrets"
        self.env_path = self.base / "config" / ".env.production"
        self.capsys = capsys
        self.output = ""

    def __call__(self, *extra: str, site: str = SITE, api_host: str = API_HOST, bench: bool = True) -> int:
        argv = ["--site", site, "--api-host", api_host, "--out-dir", str(self.out), *extra]
        # The bench bundle is the retired bridge's and needs --bench-url since
        # 2026-11-03; these tests keep exercising it unless ``bench=False``.
        if bench and "--bench-url" not in extra:
            argv += ["--bench-url", "https://lms.university.test"]
        if _OPENSSL:
            argv += ["--openssl", _OPENSSL]
        code = tool.main(argv)
        captured = self.capsys.readouterr()
        self.output += captured.out + captured.err
        self.last = captured.out + captured.err
        return code

    def secrets(self) -> list[str]:
        """Every secret value the tool wrote, to search the output for."""

        values: list[str] = []
        for filename in ("app.env", "gateway.env", "qdrant.env"):
            path = self.out / filename
            if path.exists():
                for name, value in _env(path).items():
                    if not value or name in {"RAVEN_LMS_SYNC_PRINCIPAL", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD"}:
                        continue
                    if name == "DATABASE_URL":
                        values.append(value.split(":")[2].split("@")[0])
                    elif name == "GATEWAY_API_KEYS":
                        values.extend(value.split(","))
                    else:
                        values.append(value)
        for name in ("mariadb-root-password", "mariadb-app-password"):
            values.append((self.out / "files" / name).read_text().strip())
        for keyring in (self.out / "keyrings").glob("*.json"):
            for record in json.loads(keyring.read_text()):
                values.append(record["secret"])
                values.append(base64.b64decode(record["secret"]).hex())
        for key in [*(self.out / "files").glob("*.key"), *(self.out / "ca").glob("*.key")]:
            body = "".join(line for line in key.read_text().splitlines() if "-----" not in line)
            values.append(body)
        assert len(values) > 20
        return values

    def assert_no_secret_in_output(self) -> None:
        for value in self.secrets():
            assert len(value) >= 12
            for start in range(0, len(value) - 11):
                piece = value[start:start + 12]
                # A Modal URL shares its scheme and domain with any URL.
                if "://" in value and ("modal.run" in piece or "https://" in piece):
                    continue
                assert piece not in self.output


@pytest.fixture
def run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Run:
    return Run(tmp_path, capsys)


def _settings(path: Path, *, authority: str = "rag-api.university.test:8443") -> ServiceAuthSettings:
    return ServiceAuthSettings.from_keyring_file(
        environment="production",
        authority=authority,
        keyring_file=path,
        replay_redis_url="redis://auth-replay:6379/0",
    )


# ---------------------------------------------------------------------------
# The layout is the isolated one
# ---------------------------------------------------------------------------


def test_the_layout_is_the_isolated_generators_exactly() -> None:
    isolated = _isolated_generator()
    assert tool.LAYOUT == isolated.LAYOUT
    assert tool.API_INPUTS == isolated.API_INPUTS
    assert set(tool.BENCH_KEYRINGS) | set(tool.SERVER_KEYRINGS) == set(tool.LAYOUT)
    assert {purpose for purposes in tool.LAYOUT.values() for purpose in purposes} == {p.value for p in ServicePurpose}


def test_the_env_names_are_the_secret_examples_exactly() -> None:
    assert set(tool.APP_ENV_NAMES) == _secret_example_names("app.env")
    assert set(tool.GATEWAY_ENV_NAMES) | set(tool.MODAL_OPTIONAL_NAMES) == _secret_example_names("gateway.env")
    assert set(tool.QDRANT_ENV_NAMES) == _secret_example_names("qdrant.env")


def test_the_files_it_writes_are_the_compose_secrets_exactly() -> None:
    compose = (_PRODUCTION / "compose.yml").read_text(encoding="utf-8")
    named = set(re.findall(r"\$\{RAG_SECRETS_DIR:\?[^}]*\}/files/([a-z0-9.-]+)", compose))
    final_files = {
        "mariadb-root-password", "mariadb-app-password", "api-runtime.json", "gateway-inbound.json",
        "internal-ca.crt", "api-tls.crt", "api-tls.key", "gateway-tls.crt", "gateway-tls.key",
    }
    # The two Frappe API key pairs are the university's (2026-11-03): the tool
    # never writes them, and --final waits for them.
    assert named == final_files | set(tool.FRAPPE_KEY_FILES)
    env_files = set(re.findall(r"\$\{RAG_SECRETS_DIR:\?[^}]*\}/([a-z]+\.env)", compose))
    assert env_files == {"app.env", "gateway.env", "qdrant.env", "langsmith.env"}


# ---------------------------------------------------------------------------
# A fresh run
# ---------------------------------------------------------------------------


@needs_openssl
def test_a_fresh_run_writes_every_file_0600_in_0700_directories(run: Run) -> None:
    assert run() == tool.EXIT_OK
    for path in [run.out, *run.out.rglob("*"), run.env_path.parent, run.env_path]:
        mode = stat.S_IMODE(path.lstat().st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600), path
    files = {path.name for path in (run.out / "files").iterdir()}
    assert files == {
        "mariadb-root-password", "mariadb-app-password", "api-runtime.json", "gateway-inbound.json",
        "internal-ca.crt", "api-tls.crt", "api-tls.key", "gateway-tls.crt", "gateway-tls.key",
    }
    assert {path.name for path in (run.out / "keyrings").iterdir()} == set(tool.SERVER_KEYRINGS)
    assert {path.name for path in (run.out / "bench").iterdir()} == {*tool.BENCH_KEYRINGS, "site-config.json", "ca.crt"}
    assert (run.out / "optional").is_dir() and not any((run.out / "optional").iterdir())
    run.assert_no_secret_in_output()


@needs_openssl
def test_the_keyrings_load_in_production_bound_to_the_site(run: Run) -> None:
    assert run() == tool.EXIT_OK
    api = _settings(run.out / "files" / "api-runtime.json")
    gateway = _settings(run.out / "files" / "gateway-inbound.json", authority="gateway:8443")
    for purpose in ServicePurpose:
        if purpose is ServicePurpose.GATEWAY:
            continue
        key = api.signing_key(purpose=purpose, site=SITE)
        assert key.key_id == f"prod-{purpose.value}-v1"
    gateway_key = gateway.signing_key(purpose=ServicePurpose.GATEWAY, site=SITE)
    assert api.signing_key(purpose=ServicePurpose.GATEWAY, site=SITE).secret == gateway_key.secret
    assert _env(run.env_path)["RAG_GATEWAY_KEY_ID"] == gateway_key.key_id == "prod-gateway-v1"
    # Each bench file holds exactly its purposes, with the API's key for each.
    for filename in tool.BENCH_KEYRINGS:
        bench = _settings(run.out / "bench" / filename)
        assert {key.purpose.value for key in bench.keys} == set(tool.LAYOUT[filename])
        for key in bench.keys:
            assert key.site == SITE
            assert api.key(key.key_id, purpose=key.purpose, site=SITE).secret == key.secret
    # The gateway file never carries anything but the gateway purpose.
    assert {key.purpose for key in gateway.keys} == {ServicePurpose.GATEWAY}


@needs_openssl
def test_the_env_files_hold_consistent_values(run: Run) -> None:
    assert run() == tool.EXIT_OK
    app, gateway, qdrant = (_env(run.out / name) for name in ("app.env", "gateway.env", "qdrant.env"))
    assert set(app) == set(tool.APP_ENV_NAMES)
    assert set(gateway) == set(tool.GATEWAY_ENV_NAMES)
    assert set(qdrant) == set(tool.QDRANT_ENV_NAMES)
    password = (run.out / "files" / "mariadb-app-password").read_text().strip()
    assert app["DATABASE_URL"] == f"mysql+pymysql://rag_app:{password}@mariadb-rag:3306/rag_assistant?charset=utf8mb4"
    assert app["RAVEN_LIBRARY_QDRANT_API_KEY"] == qdrant["QDRANT__SERVICE__API_KEY"]
    assert gateway["GATEWAY_API_KEYS"].split(",") == [app["MODEL_GATEWAY_API_KEY"]]
    generated = [app[name] for name in tool.APP_ENV_NAMES
                 if name not in {"DATABASE_URL", "RAVEN_LMS_SYNC_PRINCIPAL", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD"}]
    assert re.fullmatch(r"rag-lms-sync-[0-9a-f]{32}@service\.invalid", app["RAVEN_LMS_SYNC_PRINCIPAL"])
    assert app["RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD"] == "true"
    assert len(set(generated)) == len(generated)
    for value in generated:
        assert len(value) >= 32 and re.fullmatch(r"[A-Za-z0-9_-]+", value)
    for name in tool.MODAL_NAMES:
        assert gateway[name] == ""
    assert "pending gateway.env:MEDMO_SERVER_URL" in run.last


@needs_openssl
def test_the_bench_bundle_is_the_site_config_the_bridge_reads(run: Run) -> None:
    assert run("--bench-url", "https://lms.university.test") == tool.EXIT_OK
    config = json.loads((run.out / "bench" / "site-config.json").read_text())
    app = _env(run.out / "app.env")
    assert config["raven_chat_bridge_lms_sync_principal"] == app["RAVEN_LMS_SYNC_PRINCIPAL"]
    assert config["raven_chat_bridge_require_student_record"] is True
    assert config["raven_chat_service_token"] == app["RAVEN_CHAT_SERVICE_TOKEN"]
    assert config["raven_chat_callback_token"] == app["RAVEN_BRIDGE_CALLBACK_TOKEN"]
    assert config["raven_chat_service_url"] == "https://rag-api.university.test:8443"
    assert config["raven_service_auth_api_authority"] == _env(run.env_path)["RAG_API_AUTHORITY"] == "rag-api.university.test:8443"
    assert config["raven_service_auth_bridge_authority"] == "lms.university.test"
    assert config["raven_service_auth_mode"] == "signed"
    assert config["raven_service_auth_environment"] == "production"
    assert "raven_service_auth_allow_insecure_same_host_http" not in config
    # Every signed keyring the bridge requires, at an absolute path; admin stays opt-in.
    for filename, key in tool.BENCH_KEYRING_CONFIG.items():
        assert config[key] == f"/home/frappe/frappe-bench/sites/{SITE}/private/service-auth/{filename}"
    assert "raven_service_auth_admin_keyring_file" not in config
    assert (run.out / "bench" / "ca.crt").read_bytes() == (run.out / "files" / "internal-ca.crt").read_bytes()
    run.assert_no_secret_in_output()


@needs_openssl
def test_the_compose_env_starts_from_the_example_with_placeholders(run: Run) -> None:
    assert run() == tool.EXIT_OK
    example = tool.parse_env_values((_PRODUCTION / ".env.production.example").read_text(encoding="utf-8"))
    values = _env(run.env_path)
    assert set(values) == set(example)
    for name in tool.OPERATOR_KEYS:
        assert values[name] == ""
    assert values["RAG_SECRETS_DIR"] == str(run.out)
    assert values["RAG_FRAPPE_SITE"] == SITE
    owned = {"RAG_SECRETS_DIR", "RAG_FRAPPE_SITE", "RAG_API_AUTHORITY", "RAG_GATEWAY_KEY_ID", "RAG_API_PORT", *tool.OPERATOR_KEYS}
    for name in set(example) - owned:
        assert values[name] == example[name], name
    # Still no secret in it.
    secret_name = re.compile(r"(PASSWORD|SECRET|TOKEN|API_KEYS?|DATABASE_URL|_KEY)(_FILE)?$")
    assert not [name for name in values if secret_name.search(name)]


# ---------------------------------------------------------------------------
# TLS
# ---------------------------------------------------------------------------


def _handshake(cert: Path, key: Path, ca: Path, server_name: str) -> None:
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    client = ssl.create_default_context(cafile=str(ca))
    client.load_verify_locations(cafile=str(ca))
    c_in, c_out, s_in, s_out = ssl.MemoryBIO(), ssl.MemoryBIO(), ssl.MemoryBIO(), ssl.MemoryBIO()
    client_side = client.wrap_bio(c_in, c_out, server_hostname=server_name)
    server_side = server.wrap_bio(s_in, s_out, server_side=True)
    done = {"client": False, "server": False}
    for _ in range(20):
        for name, side, outgoing, incoming in (
            ("client", client_side, c_out, s_in), ("server", server_side, s_out, c_in),
        ):
            if not done[name]:
                try:
                    side.do_handshake()
                    done[name] = True
                except ssl.SSLWantReadError:
                    pass
            data = outgoing.read()
            if data:
                incoming.write(data)
        if all(done.values()):
            return
    raise AssertionError("handshake did not finish")


@needs_openssl
def test_the_internal_certificates_serve_their_names_only(run: Run) -> None:
    assert run() == tool.EXIT_OK
    files = run.out / "files"
    ca = files / "internal-ca.crt"
    _handshake(files / "api-tls.crt", files / "api-tls.key", ca, API_HOST)
    _handshake(files / "gateway-tls.crt", files / "gateway-tls.key", ca, "gateway")
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(files / "api-tls.crt", files / "api-tls.key", ca, "gateway")
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(files / "gateway-tls.crt", files / "gateway-tls.key", ca, API_HOST)


@needs_openssl
def test_an_ip_api_host_gets_an_ip_name(run: Run) -> None:
    assert run(api_host="10.20.30.40") == tool.EXIT_OK
    files = run.out / "files"
    _handshake(files / "api-tls.crt", files / "api-tls.key", files / "internal-ca.crt", "10.20.30.40")
    assert _env(run.env_path)["RAG_API_AUTHORITY"] == "10.20.30.40:8443"


def _public_pair(tmp_path: Path, host: str) -> tuple[Path, Path]:
    """A stand-in for a Let's Encrypt pair: a leaf from a CA that is not ours."""

    work = tmp_path / f"public-{host}"
    work.mkdir()
    ssl_tool = tool.OpenSSL(_OPENSSL, work)
    ssl_tool.config("")
    ca_key, ca_cert = work / "pca.key", work / "pca.crt"
    tool._new_ca(ssl_tool, ca_key, ca_cert)
    key, cert = work / "le.key", work / "le.crt"
    tool._issue_leaf(ssl_tool, host=host, ca_key=ca_key, ca_cert=ca_cert, key_out=key, cert_out=cert)
    return cert, key


@needs_openssl
def test_a_public_api_certificate_replaces_the_internal_one(run: Run, tmp_path: Path) -> None:
    cert, key = _public_pair(tmp_path, API_HOST)
    assert run("--api-cert", str(cert), "--api-key", str(key)) == tool.EXIT_OK
    files = run.out / "files"
    assert (files / "api-tls.crt").read_bytes() == cert.read_bytes()
    assert (files / "api-tls.key").read_bytes() == key.read_bytes()
    # The bench needs no CA of ours, but the gateway still uses the internal one.
    assert not (run.out / "bench" / "ca.crt").exists()
    _handshake(files / "gateway-tls.crt", files / "gateway-tls.key", files / "internal-ca.crt", "gateway")
    assert json.loads((run.out / "prepare-secrets.json").read_text())["api_tls"] == "external"
    # Kept on the next run without the options.
    before = _tree_digest(run.out)
    assert run() == tool.EXIT_OK
    assert _tree_digest(run.out) == before
    run.assert_no_secret_in_output()


@needs_openssl
def test_a_public_certificate_is_refused_unless_it_fits(run: Run, tmp_path: Path) -> None:
    cert, key = _public_pair(tmp_path, "other.university.test")
    assert run("--api-cert", str(cert), "--api-key", str(key)) == tool.EXIT_REFUSED
    assert "does not cover --api-host" in run.last
    good_cert, _ = _public_pair(tmp_path, API_HOST)
    assert run("--api-cert", str(good_cert), "--api-key", str(key)) == tool.EXIT_REFUSED
    assert "does not match the certificate" in run.last
    assert not (run.out / "files" / "api-tls.crt").exists()


@needs_openssl
def test_a_different_public_certificate_needs_rotate(run: Run, tmp_path: Path) -> None:
    first_cert, first_key = _public_pair(tmp_path, API_HOST)
    assert run("--api-cert", str(first_cert), "--api-key", str(first_key)) == tool.EXIT_OK
    (tmp_path / "second").mkdir()
    second_cert, second_key = _public_pair(tmp_path / "second", API_HOST)
    assert run("--api-cert", str(second_cert), "--api-key", str(second_key)) == tool.EXIT_REFUSED
    assert (run.out / "files" / "api-tls.crt").read_bytes() == first_cert.read_bytes()
    assert run("--api-cert", str(second_cert), "--api-key", str(second_key), "--rotate", "api-tls") == tool.EXIT_OK
    assert (run.out / "files" / "api-tls.crt").read_bytes() == second_cert.read_bytes()


# ---------------------------------------------------------------------------
# Idempotence, refusals and rotation
# ---------------------------------------------------------------------------


@needs_openssl
def test_a_second_run_changes_nothing(run: Run) -> None:
    assert run() == tool.EXIT_OK
    before = _tree_digest(run.out, run.env_path.parent)
    assert run() == tool.EXIT_OK
    assert _tree_digest(run.out, run.env_path.parent) == before
    assert "created" not in run.last and "rotated" not in run.last
    assert "kept app.env:RAVEN_CHAT_SERVICE_TOKEN" in run.last


@needs_openssl
def test_a_different_site_is_refused(run: Run) -> None:
    assert run() == tool.EXIT_OK
    before = _tree_digest(run.out)
    assert run(site="other.university.test") == tool.EXIT_REFUSED
    assert _tree_digest(run.out) == before


@needs_openssl
def test_a_changed_api_host_needs_a_new_constrained_ca(run: Run) -> None:
    assert run() == tool.EXIT_OK
    before = _tree_digest(run.out, run.env_path.parent)
    assert run(api_host="rag.university.test") == tool.EXIT_REFUSED
    # The CA can only vouch for the old name, so a new leaf alone is refused.
    assert run("--rotate", "api-tls", api_host="rag.university.test") == tool.EXIT_REFUSED
    assert "--rotate internal-ca" in run.last
    assert _tree_digest(run.out, run.env_path.parent) == before
    assert run("--rotate", "internal-ca", api_host="rag.university.test") == tool.EXIT_OK
    assert json.loads((run.out / "prepare-secrets.json").read_text())["ca_names"] == ["gateway", "rag.university.test"]
    files = run.out / "files"
    _handshake(files / "api-tls.crt", files / "api-tls.key", files / "internal-ca.crt", "rag.university.test")
    assert _env(run.env_path)["RAG_API_AUTHORITY"] == "rag.university.test:8443"


@needs_openssl
@pytest.mark.parametrize("target", ["app.env", "files/api-tls.key", "keyrings/api-inbound.json", "files"])
def test_a_group_or_world_accessible_secret_is_refused(run: Run, target: str) -> None:
    assert run() == tool.EXIT_OK
    path = run.out / target
    path.chmod(0o750 if path.is_dir() else 0o640)
    assert run() == tool.EXIT_REFUSED
    assert "refusing" in run.last


def test_a_symlinked_out_dir_is_refused(run: Run, tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    run.out.symlink_to(real)
    assert run() == tool.EXIT_REFUSED
    assert not any(real.iterdir())


@needs_openssl
def test_keyrings_made_another_way_are_never_replaced(run: Run) -> None:
    (run.out / "files").mkdir(parents=True, mode=0o700)
    run.out.chmod(0o700)
    (run.out / "files" / "api-runtime.json").write_text("[]\n")
    (run.out / "files" / "api-runtime.json").chmod(0o600)
    assert run() == tool.EXIT_REFUSED
    assert (run.out / "files" / "api-runtime.json").read_text() == "[]\n"


@needs_openssl
def test_disagreeing_qdrant_keys_are_refused(run: Run) -> None:
    assert run() == tool.EXIT_OK
    qdrant = run.out / "qdrant.env"
    qdrant.write_text("QDRANT__SERVICE__API_KEY=" + "x" * 64 + "\n")
    assert run() == tool.EXIT_REFUSED
    assert "--rotate qdrant-api-key" in run.last
    assert run("--rotate", "qdrant-api-key") == tool.EXIT_OK
    assert _env(qdrant)["QDRANT__SERVICE__API_KEY"] == _env(run.out / "app.env")["RAVEN_LIBRARY_QDRANT_API_KEY"] != "x" * 64


@needs_openssl
def test_rotating_service_auth_keeps_the_old_key_verifying_until_it_retires(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": 1_800_000_000}
    monkeypatch.setattr(tool, "_now", lambda: clock["now"])
    assert run() == tool.EXIT_OK
    others = {name: (run.out / name).read_bytes() for name in ("app.env", "gateway.env", "qdrant.env")}
    tls = (run.out / "files" / "api-tls.crt").read_bytes()
    assert run("--rotate", "service-auth", "--retire-after-hours", "2") == tool.EXIT_OK
    records = json.loads((run.out / "files" / "api-runtime.json").read_text())
    by_id = {record["key_id"]: record for record in records}
    for purpose in ServicePurpose:
        old, new = by_id[f"prod-{purpose.value}-v1"], by_id[f"prod-{purpose.value}-v2"]
        assert (old["status"], old["not_after"]) == ("retiring", clock["now"] + 7200)
        assert (new["status"], new["not_after"]) == ("active", None)
        assert old["secret"] != new["secret"]
    assert _env(run.env_path)["RAG_GATEWAY_KEY_ID"] == "prod-gateway-v2"
    # Only the keyrings moved.
    assert {name: (run.out / name).read_bytes() for name in others} == others
    assert (run.out / "files" / "api-tls.crt").read_bytes() == tls
    # The bench holds the same two keys, so both sides still verify the retiring
    # v1; but the side updated first signs with v2 at once, which the other side
    # refuses until it is updated too (the window RUNBOOK §8 describes).
    bench = json.loads((run.out / "bench" / "bridge-outbound.json").read_text())
    assert {record["key_id"] for record in bench} == {"prod-jobs-v1", "prod-jobs-v2", "prod-chat-metadata-v1", "prod-chat-metadata-v2"}
    # A later rotation, after the retirement time, drops the retired key.
    clock["now"] += 3 * 3600
    assert run("--rotate", "service-auth") == tool.EXIT_OK
    ids = {record["key_id"] for record in json.loads((run.out / "files" / "api-runtime.json").read_text())}
    assert "prod-jobs-v1" not in ids and {"prod-jobs-v2", "prod-jobs-v3"} <= ids
    run.assert_no_secret_in_output()


@needs_openssl
def test_the_rotated_keyring_loads_and_signs_with_the_new_key(run: Run) -> None:
    assert run() == tool.EXIT_OK
    assert run("--rotate", "service-auth") == tool.EXIT_OK
    api = _settings(run.out / "files" / "api-runtime.json")
    assert api.signing_key(purpose=ServicePurpose.JOBS, site=SITE).key_id == "prod-jobs-v2"
    assert api.key("prod-jobs-v1", purpose=ServicePurpose.JOBS, site=SITE).status == "retiring"


@needs_openssl
def test_rotating_the_gateway_key_keeps_the_previous_one_accepted(run: Run) -> None:
    assert run() == tool.EXIT_OK
    old = _env(run.out / "app.env")["MODEL_GATEWAY_API_KEY"]
    service_token = _env(run.out / "app.env")["RAVEN_CHAT_SERVICE_TOKEN"]
    assert run("--rotate", "gateway-api-key") == tool.EXIT_OK
    new = _env(run.out / "app.env")["MODEL_GATEWAY_API_KEY"]
    assert new != old
    assert _env(run.out / "gateway.env")["GATEWAY_API_KEYS"].split(",") == [new, old]
    assert _env(run.out / "app.env")["RAVEN_CHAT_SERVICE_TOKEN"] == service_token
    assert run("--rotate", "gateway-api-key") == tool.EXIT_OK
    newest = _env(run.out / "app.env")["MODEL_GATEWAY_API_KEY"]
    assert _env(run.out / "gateway.env")["GATEWAY_API_KEYS"].split(",") == [newest, new]


@needs_openssl
def test_rotating_a_token_moves_it_in_the_bench_bundle_too(run: Run) -> None:
    assert run() == tool.EXIT_OK
    before = _env(run.out / "app.env")
    assert run("--rotate", "chat-service-token,callback-token") == tool.EXIT_OK
    after = _env(run.out / "app.env")
    config = json.loads((run.out / "bench" / "site-config.json").read_text())
    for name, key in (("RAVEN_CHAT_SERVICE_TOKEN", "raven_chat_service_token"), ("RAVEN_BRIDGE_CALLBACK_TOKEN", "raven_chat_callback_token")):
        assert after[name] != before[name]
        assert config[key] == after[name]
    for name in ("RAVEN_CHAT_CURSOR_SECRET", "DATABASE_URL", "MODEL_GATEWAY_API_KEY", "RAVEN_LIBRARY_QDRANT_API_KEY"):
        assert after[name] == before[name]


@needs_openssl
def test_rotating_the_internal_ca_reissues_both_internal_certificates(run: Run) -> None:
    assert run() == tool.EXIT_OK
    files = run.out / "files"
    before = {name: (files / name).read_bytes() for name in ("internal-ca.crt", "api-tls.crt", "gateway-tls.crt")}
    assert run("--rotate", "internal-ca") == tool.EXIT_OK
    for name, content in before.items():
        assert (files / name).read_bytes() != content, name
    _handshake(files / "api-tls.crt", files / "api-tls.key", files / "internal-ca.crt", API_HOST)
    assert (run.out / "bench" / "ca.crt").read_bytes() == (files / "internal-ca.crt").read_bytes()


@needs_openssl
def test_a_leaf_cannot_be_reissued_once_the_ca_key_went_offline(run: Run) -> None:
    assert run() == tool.EXIT_OK
    (run.out / "ca" / "ca.key").unlink()
    assert run() == tool.EXIT_OK  # nothing to sign: kept
    assert run("--rotate", "gateway-tls") == tool.EXIT_REFUSED
    assert "restore it from its offline copy" in run.last


def test_unknown_rotation_names_are_rejected(run: Run) -> None:
    with pytest.raises(SystemExit):
        tool.main(["--site", SITE, "--api-host", API_HOST, "--out-dir", str(run.out), "--rotate", "mariadb-app-password"])


# ---------------------------------------------------------------------------
# Modal values and --final
# ---------------------------------------------------------------------------


def _modal_file(tmp_path: Path, suffix: str = "") -> Path:
    path = tmp_path / f"modal{suffix}.runtime.env"
    path.write_text(
        "# prepare2\n"
        f"MODAL_PROXY_TOKEN=wk-proxy-token-{suffix}-0123456789abcdef0123456789\n"
        f"MEDMO_SERVER_URL=https://medmo{suffix}.modal.run\n"
        f"BGE_SERVER_URL=https://bge{suffix}.modal.run\n"
        f"RERANKER_SERVER_URL=https://rerank{suffix}.modal.run\n"
        f"HYBRID_BGE_SERVER_URL=https://hybrid{suffix}.modal.run\n"
        "UNRELATED_NAME=not-imported\n"
    )
    path.chmod(0o600)
    return path


@needs_openssl
def test_modal_values_are_imported_by_name_and_kept_without_rotate(run: Run, tmp_path: Path) -> None:
    assert run("--import-env", str(_modal_file(tmp_path))) == tool.EXIT_OK
    gateway = _env(run.out / "gateway.env")
    assert gateway["MEDMO_SERVER_URL"] == "https://medmo.modal.run"
    assert "UNRELATED_NAME" not in gateway
    assert "modal.run" not in run.output and "wk-proxy" not in run.output
    assert run("--import-env", str(_modal_file(tmp_path, "2"))) == tool.EXIT_OK
    assert _env(run.out / "gateway.env")["MEDMO_SERVER_URL"] == "https://medmo.modal.run"
    assert run("--import-env", str(_modal_file(tmp_path, "2")), "--rotate", "modal") == tool.EXIT_OK
    assert _env(run.out / "gateway.env")["MEDMO_SERVER_URL"] == "https://medmo2.modal.run"
    assert "modal.run" not in run.output and "wk-proxy" not in run.output


@needs_openssl
def test_final_refuses_while_a_placeholder_is_left(run: Run) -> None:
    assert run("--final") == tool.EXIT_PENDING
    for name in (*tool.OPERATOR_KEYS, *tool.MODAL_NAMES):
        assert re.search(rf"^pending \S*:{name} ", run.last, re.MULTILINE), name
    assert "final: " in run.last


@needs_openssl
def test_final_refuses_an_example_value_left_in_place(run: Run, tmp_path: Path) -> None:
    args = ("--bench-url", "https://lms.university.test", "--bind-ip", "10.1.2.3", "--release-tag", "2026.10.13-abc1234",
            "--import-env", str(_modal_file(tmp_path)))
    assert run(*args) == tool.EXIT_OK
    text = run.env_path.read_text().replace("RAG_API_BIND_IP=10.1.2.3", "RAG_API_BIND_IP=10.0.0.10")
    run.env_path.write_text(text)
    assert run("--final") == tool.EXIT_PENDING
    assert "pending .env.production:RAG_API_BIND_IP" in run.last


@needs_openssl
def test_final_passes_when_everything_is_supplied_and_compose_has_every_value(run: Run, tmp_path: Path) -> None:
    # The public tokenizer is supplied by the operator after initial generation;
    # --final validates values, while install/startup validate artifact bytes.
    assert run() == tool.EXIT_OK
    text = run.env_path.read_text(encoding="utf-8")
    assert "RAG_BGE_TOKENIZER_FILE=\n" in text
    run.env_path.write_text(text.replace("RAG_BGE_TOKENIZER_FILE=\n", "RAG_BGE_TOKENIZER_FILE=/srv/rag/public/tokenizer-5617.json\n"), encoding="utf-8")
    final = (
        "--final", "--frappe-url", "https://lms.university.test", "--assistant-user", "assistant@lms.university.test",
        "--frappe-timezone", "Africa/Cairo", "--frappe-host-entry", "lms.university.test:10.1.2.4",
        "--bind-ip", "10.1.2.3", "--release-tag", "2026.10.13-abc1234", "--import-env", str(_modal_file(tmp_path)),
    )
    # Without the university's key files the stack is not ready...
    assert run(*final, bench=False) == tool.EXIT_PENDING
    assert "frappe-assistant.key" in run.last and "frappe-service.key" in run.last
    for name in tool.FRAPPE_KEY_FILES:
        key_file = run.out / "files" / name
        key_file.write_text("synthetickey:syntheticsecret\n", encoding="utf-8")
        key_file.chmod(0o600)
    # ...with them it is, and rest mode needs no bench bundle.
    code = run(*final, bench=False)
    assert code == tool.EXIT_OK, run.last
    assert "final: ok" in run.last
    values = _env(run.env_path)
    assert values["RAG_APP_IMAGE"] == "rag-assistant-app:2026.10.13-abc1234"
    assert values["RAG_GATEWAY_IMAGE"] == "rag-assistant-gateway:2026.10.13-abc1234"
    compose = (_PRODUCTION / "compose.yml").read_text(encoding="utf-8")
    for name in set(re.findall(r"\$\{([A-Z0-9_]+):\?", compose)):
        assert values.get(name), name
    run.assert_no_secret_in_output()


@pytest.mark.parametrize(
    "extra",
    [
        ["--bind-ip", "0.0.0.0"],
        ["--bench-url", "http://lms.university.test"],
        ["--bench-url", "https://lms.university.test/path"],
        ["--release-tag", "latest"],
        ["--key-prefix", "Prod"],
        ["--api-cert", "/tmp/x.crt"],
    ],
)
def test_bad_arguments_are_rejected_before_anything_is_written(run: Run, extra: list[str]) -> None:
    with pytest.raises(SystemExit):
        tool.main(["--site", SITE, "--api-host", API_HOST, "--out-dir", str(run.out), *extra])
    assert not run.out.exists()


def test_the_script_runs_with_the_standard_library_only() -> None:
    import ast

    tree = ast.parse(Path(tool.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported - {"__future__"} <= set(sys.stdlib_module_names)


@needs_openssl
def test_the_script_runs_as_a_plain_python3_file(tmp_path: Path) -> None:
    out = tmp_path / "secrets"
    completed = subprocess.run(
        [sys.executable, "-I", str(Path(tool.__file__)), "--site", SITE, "--api-host", API_HOST, "--out-dir", str(out), "--openssl", _OPENSSL],
        capture_output=True, text=True, check=False, cwd=tmp_path, timeout=120,
    )
    assert completed.returncode == tool.EXIT_OK, completed.stderr[-500:]
    assert (out / "files" / "api-runtime.json").exists()


@needs_openssl
def test_no_bench_leaves_a_moved_bench_bundle_moved(run: Run) -> None:
    assert run() == tool.EXIT_OK
    shutil.rmtree(run.out / "bench")
    assert run("--no-bench") == tool.EXIT_OK
    assert not any((run.out / "bench").iterdir())
    # A rotation the bench must follow is refused with --no-bench, before any write.
    before = _tree_digest(run.out)
    for name in sorted(tool.BENCH_ROTATIONS):
        with pytest.raises(SystemExit):
            tool.main(["--site", SITE, "--api-host", API_HOST, "--out-dir", str(run.out), "--no-bench", "--rotate", name])
    assert _tree_digest(run.out) == before
    assert run("--no-bench", "--rotate", "gateway-api-key") == tool.EXIT_OK
    assert not any((run.out / "bench").iterdir())


def _runbook_sections(*headings: tuple[str, str]) -> str:
    runbook = (_PRODUCTION / "RUNBOOK.md").read_text(encoding="utf-8")
    parts = []
    for start, end in headings:
        begin = runbook.index(start)
        parts.append(runbook[begin:runbook.index(end, begin)])
    return "\n".join(parts)


def test_the_runbook_commands_parse_with_this_tool() -> None:
    text = _runbook_sections(("### 2.3 ", "### 2.5 "), ("## 8. ", "## 9. "))
    bash = "\n".join(re.findall(r"```bash\n(.*?)```", text, re.DOTALL))
    (args_block,) = re.findall(r"^ARGS=\((.*?)\)$", bash, re.MULTILINE | re.DOTALL)
    concrete = {
        "<RAG_FRAPPE_SITE>": SITE, "<rag-api.example.edu>": API_HOST, "<bench-host>": "lms.university.test",
        "<RAG_API_BIND_IP>": "10.1.2.3", "<release-tag>": "2026.10.13-abc1234",
    }
    for placeholder, value in concrete.items():
        assert placeholder in args_block, placeholder
        args_block = args_block.replace(placeholder, value)
    parser = tool.build_parser()
    parsed = parser.parse_args(args_block.split())
    assert parsed.out_dir == Path("/opt/rag-assistant/secrets")
    assert parsed.env_file == Path("/opt/rag-assistant/config/.env.production")
    # Every option of this tool that these sections name exists, and so does
    # every rotation group.
    options = {option for action in parser._actions for option in action.option_strings}
    tool_lines = "\n".join(line for line in text.splitlines() if '"$P"' in line or "`--" in line or "ARGS=" in line)
    named = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", tool_lines))
    assert {"--rotate", "--final", "--import-env", "--api-cert", "--no-bench"} <= named
    assert named <= options, named - options
    groups = re.findall(r"--rotate ([a-z][a-z,-]*)", text)
    assert groups
    for group in groups:
        assert set(group.split(",")) <= set(tool.ROTATABLE), group
    # ...and the runbook documents every group the tool offers.
    assert set(tool.ROTATABLE) == {name for group in groups for name in group.split(",")}


# ---------------------------------------------------------------------------
# Review fixes (M13 P1 review)
# ---------------------------------------------------------------------------


@needs_openssl
def test_a_refusal_writes_nothing_even_after_a_rotation_was_planned(run: Run) -> None:
    assert run() == tool.EXIT_OK
    (run.out / "ca" / "ca.key").unlink()
    before = _tree_digest(run.out, run.env_path.parent)
    assert run("--rotate", "service-auth,gateway-tls,gateway-api-key") == tool.EXIT_REFUSED
    assert "restore it from its offline copy" in run.last and "nothing was written" in run.last
    assert _tree_digest(run.out, run.env_path.parent) == before
    # No status line for a write that did not happen.
    assert "rotated" not in run.last and "created" not in run.last
    assert _env(run.env_path)["RAG_GATEWAY_KEY_ID"] == "prod-gateway-v1"


@needs_openssl
def test_a_late_refusal_does_not_leave_the_keyrings_rotated(run: Run) -> None:
    assert run() == tool.EXIT_OK
    (run.out / "qdrant.env").write_text("QDRANT__SERVICE__API_KEY=" + "x" * 64 + "\n")
    before = _tree_digest(run.out, run.env_path.parent)
    assert run("--rotate", "service-auth,gateway-api-key") == tool.EXIT_REFUSED
    assert _tree_digest(run.out, run.env_path.parent) == before


@needs_openssl
@pytest.mark.parametrize("change", [("--db-user", "other_user"), ("--db-name", "otherdb")])
def test_a_changed_database_user_or_name_is_refused(run: Run, change: tuple[str, str]) -> None:
    assert run() == tool.EXIT_OK
    before = _tree_digest(run.out, run.env_path.parent)
    assert run(*change) == tool.EXIT_REFUSED
    assert "RAG_DB_USER/RAG_DB_NAME" in run.last
    assert _tree_digest(run.out, run.env_path.parent) == before
    run.assert_no_secret_in_output()
    # Repeating the names the URL was built with is fine.
    assert run("--db-user", "rag_app", "--db-name", "rag_assistant") == tool.EXIT_OK


@needs_openssl
def test_a_database_user_chosen_on_the_first_run_is_used(run: Run) -> None:
    assert run("--db-user", "rag_prod", "--db-name", "ragdb") == tool.EXIT_OK
    assert _env(run.out / "app.env")["DATABASE_URL"].startswith("mysql+pymysql://rag_prod:")
    assert _env(run.env_path)["RAG_DB_USER"] == "rag_prod"
    assert run() == tool.EXIT_OK  # the env file's names are the default afterwards


@needs_openssl
def test_a_kept_certificate_that_expires_soon_is_pending(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool, "LEAF_DAYS", 10)
    assert run() == tool.EXIT_OK
    assert run() == tool.EXIT_OK
    assert "pending files/gateway-tls.crt:expiry" in run.last and "--rotate gateway-tls" in run.last
    assert "pending files/api-tls.crt:expiry" in run.last
    assert run("--final") == tool.EXIT_PENDING
    monkeypatch.setattr(tool, "LEAF_DAYS", 397)
    assert run("--rotate", "gateway-tls,api-tls") == tool.EXIT_OK
    assert run() == tool.EXIT_OK
    assert "expiry" not in run.last


@needs_openssl
def test_an_expired_kept_certificate_is_refused(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool, "LEAF_DAYS", 0)
    assert run() == tool.EXIT_OK  # a fresh leaf is not re-checked in the run that made it
    assert run() == tool.EXIT_REFUSED
    assert "expired" in run.last and "--rotate gateway-tls" in run.last


@needs_openssl
def test_a_kept_public_certificate_is_checked_for_expiry_and_its_key(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool, "LEAF_DAYS", 10)
    cert, key = _public_pair(tmp_path, API_HOST)
    monkeypatch.setattr(tool, "LEAF_DAYS", 397)
    assert run("--api-cert", str(cert), "--api-key", str(key)) == tool.EXIT_OK
    assert "pending files/api-tls.crt:expiry" in run.last
    assert run() == tool.EXIT_OK
    assert "pending files/api-tls.crt:expiry" in run.last and "--rotate api-tls" in run.last
    # A key that no longer matches the kept certificate is refused.
    (tmp_path / "other").mkdir()
    _, other_key = _public_pair(tmp_path / "other", API_HOST)
    (run.out / "files" / "api-tls.key").write_bytes(other_key.read_bytes())
    assert run() == tool.EXIT_REFUSED
    assert "does not match" in run.last


@needs_openssl
def test_an_unreadable_public_key_is_named_as_unreadable(run: Run, tmp_path: Path) -> None:
    import os

    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    cert, key = _public_pair(tmp_path, API_HOST)
    key.chmod(0o000)
    try:
        assert run("--api-cert", str(cert), "--api-key", str(key)) == tool.EXIT_REFUSED
    finally:
        key.chmod(0o600)
    assert "unreadable by this user" in run.last and "sudo install -o ragsvc -m 0600" in run.last
    assert "does not match" not in run.last
    assert not (run.out / "files").exists() or not any((run.out / "files").iterdir())


@needs_openssl
@pytest.mark.parametrize("content", ["not json", "[]", "null"])
def test_a_malformed_state_file_is_a_refusal(run: Run, content: str) -> None:
    assert run() == tool.EXIT_OK
    (run.out / "prepare-secrets.json").write_text(content)
    assert run() == tool.EXIT_REFUSED
    assert "prepare-secrets.json: malformed" in run.last


@needs_openssl
def test_rest_mode_writes_no_bench_bundle_and_a_bench_url_writes_it_with_its_authority(run: Run) -> None:
    """2026-11-03: no bridge -- the bench bundle exists only for an explicit --bench-url."""
    assert run(bench=False) == tool.EXIT_OK
    assert not (run.out / "bench" / "site-config.json").exists()
    assert not any(path.name.startswith("bridge-") for path in (run.out / "bench").glob("*"))
    assert run("--bench-url", "https://lms.university.test") == tool.EXIT_OK
    config = json.loads((run.out / "bench" / "site-config.json").read_text())
    assert config["raven_service_auth_bridge_authority"] == "lms.university.test"


def _verify(ca: Path, cert: Path) -> bool:
    return subprocess.run(
        [_OPENSSL, "verify", "-CAfile", str(ca), "-purpose", "sslserver", str(cert)],
        capture_output=True, text=True, check=False,
    ).returncode == 0


@needs_openssl
@pytest.mark.parametrize("api_host", [API_HOST, "10.20.30.40", "fd00::10"])
def test_the_internal_ca_can_only_vouch_for_the_api_and_the_gateway(run: Run, tmp_path: Path, api_host: str) -> None:
    assert run(api_host=api_host) == tool.EXIT_OK
    files = run.out / "files"
    ca, ca_key = files / "internal-ca.crt", run.out / "ca" / "ca.key"
    text = subprocess.run([_OPENSSL, "x509", "-in", str(ca), "-noout", "-text"], capture_output=True, text=True, check=True).stdout
    assert "X509v3 Name Constraints: critical" in text
    assert _verify(ca, files / "api-tls.crt") and _verify(ca, files / "gateway-tls.crt")
    work = tmp_path / "mint"
    work.mkdir()
    ssl_tool = tool.OpenSSL(_OPENSSL, work)
    ssl_tool.config("")
    for other in ("evil.example", "10.9.9.9", "2001:db8::1", "www.google.com", "x.gateway.evil.example"):
        key, cert = work / f"{other}.key", work / f"{other}.crt"
        tool._issue_leaf(ssl_tool, host=other, ca_key=ca_key, ca_cert=ca, key_out=key, cert_out=cert)
        assert not _verify(ca, cert), other
    assert json.loads((run.out / "prepare-secrets.json").read_text())["ca_names"] == ["gateway", api_host]


@needs_openssl
def test_a_ca_without_recorded_name_constraints_is_pending(run: Run) -> None:
    assert run() == tool.EXIT_OK
    state_path = run.out / "prepare-secrets.json"
    state = json.loads(state_path.read_text())
    del state["ca_names"]
    state_path.write_text(json.dumps(state))
    assert run() == tool.EXIT_OK
    assert "pending files/internal-ca.crt:nameConstraints" in run.last
    assert run("--rotate", "internal-ca") == tool.EXIT_OK
    assert "nameConstraints" not in run.last


@needs_openssl
def test_key_ids_with_a_hyphenated_purpose_stay_monotone(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1_800_000_000}
    monkeypatch.setattr(tool, "_now", lambda: clock["now"])
    assert run() == tool.EXIT_OK
    for version in (2, 3, 4):
        clock["now"] += 2 * 3600
        assert run("--rotate", "service-auth", "--retire-after-hours", "1") == tool.EXIT_OK
        api = _settings(run.out / "files" / "api-runtime.json")
        for purpose in ("chat-metadata", "library-admin", "result-write", "native-read", "stream-relay", "jobs"):
            key = api.signing_key(purpose=ServicePurpose(purpose), site=SITE)
            assert key.key_id == f"prod-{purpose}-v{version}"
    assert tool._next_version("prod", "chat-metadata", [
        {"key_id": "prod-chat-metadata-v2"}, {"key_id": "prod-chat-metadata-v3"}, {"key_id": "prod-chat-v9"},
    ]) == 4


def test_the_runbook_keeps_no_bench_on_every_rotation_the_bench_does_not_follow() -> None:
    text = _runbook_sections(("## 8. ", "## 9. "))
    bash = "\n".join(re.findall(r"```bash\n(.*?)```", text, re.DOTALL))
    commands = [line for line in bash.splitlines() if '"$P"' in line]
    assert commands
    for line in commands:
        groups = set(",".join(re.findall(r"--rotate ([a-z][a-z,-]*)", line)).split(",")) - {""}
        if groups & tool.BENCH_ROTATIONS:
            assert '"${ARGS[@]}"' in line, line
        else:
            assert '"${ARGS_NB[@]}"' in line, line
    full = (_PRODUCTION / "RUNBOOK.md").read_text(encoding="utf-8")
    (definition,) = re.findall(r"^ARGS_NB=\((.*?)\)$", full, re.MULTILINE)
    assert definition.split() == ['"${ARGS[@]}"', "--no-bench"]


# H1/M2: persisted policy is validated before any output or TLS work.
def _full_tree_state(root: Path) -> dict[str, tuple[int, int, str | None]]:
    return {
        str(path.relative_to(root)): (
            path.lstat().st_mode, path.lstat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
        )
        for path in (root, *sorted(root.rglob("*")))
    }


@pytest.mark.parametrize(("filename", "contents", "reason"), [
    ("app.env", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=false\n", "Student-record policy"),
    ("app.env", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=TRUE\n", "Student-record policy"),
    ("app.env", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=\n", "Student-record policy"),
    ("app.env", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=unexpected-value\n", "Student-record policy"),
    ("app.env", "RAVEN_LMS_SYNC_PRINCIPAL=rag-lms-sync@service.invalid\n", "explicit coordinated migration"),
    ("app.env", "RAVEN_LMS_SYNC_PRINCIPAL=wrong@example.edu\n", "explicit coordinated migration"),
    ("app.env", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=true\nRAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=false\n", "duplicate LMS policy"),
    ("app.env", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=false\nRAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=true\n", "duplicate LMS policy"),
    ("app.env", "RAVEN_LMS_SYNC_PRINCIPAL=custom-one@service.invalid\nRAVEN_LMS_SYNC_PRINCIPAL=custom-two@service.invalid\n", "duplicate LMS policy"),
    ("app.env", "export RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=true\n", "noncanonical LMS policy"),
    ("app.env", "RAVEN_LMS_SYNC_PRINCIPAL\n", "noncanonical LMS policy"),
    ("app.env", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=true\nexport\tRAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=false\n", "noncanonical LMS policy"),
    ("app.env", "RAVEN_LMS_SYNC_PRINCIPAL=valid-one@service.invalid\nexport\tRAVEN_LMS_SYNC_PRINCIPAL=valid-two@service.invalid\n", "noncanonical LMS policy"),
    ("compose", "export\tRAG_LMS_SYNC_PRINCIPAL=valid-one@service.invalid\n", "legacy LMS principal setting"),
    ("compose", "RAG_LMS_SYNC_PRINCIPAL=rag-lms-sync@service.invalid\n", "legacy LMS principal setting"),
    ("compose", "RAG_LMS_SYNC_PRINCIPAL=\n", "legacy LMS principal setting"),
    ("compose", "export RAG_LMS_SYNC_PRINCIPAL=custom-one@service.invalid\n", "legacy LMS principal setting"),
])
def test_unsafe_lms_settings_refuse_before_any_output_change(
    run: Run, monkeypatch: pytest.MonkeyPatch, filename: str, contents: str, reason: str,
) -> None:
    target = run.out / "app.env" if filename == "app.env" else run.env_path
    target.parent.mkdir(mode=0o700, parents=True)
    target.write_text(contents, encoding="utf-8")
    target.chmod(0o600)
    (run.base / "operator-note").write_text("synthetic untouched marker", encoding="utf-8")
    before = _full_tree_state(run.base)

    def unexpected_tls(*args, **kwargs):
        pytest.fail("preflight refusal must precede TLS work")

    monkeypatch.setattr(tool, "ensure_tls", unexpected_tls)
    assert run() == tool.EXIT_REFUSED
    assert reason in run.last
    assert _full_tree_state(run.base) == before
    for value in tool.parse_env_values(contents).values():
        if len(value) > 6:
            assert value not in run.last


@needs_openssl
def test_generated_principal_is_random_once_and_mirrored(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def principal_random(size: int) -> str:
        calls.append(size)
        return "0123456789abcdef" * 2

    monkeypatch.setattr(tool.secrets, "token_hex", principal_random)
    assert run() == tool.EXIT_OK
    principal = _env(run.out / "app.env")["RAVEN_LMS_SYNC_PRINCIPAL"]
    assert principal == "rag-lms-sync-" + "0123456789abcdef" * 2 + "@service.invalid"
    first_calls = list(calls)  # TLS certificate serials also use token_hex(16).
    assert first_calls and set(first_calls) == {16}
    assert run() == tool.EXIT_OK
    assert calls == first_calls
    assert _env(run.out / "app.env")["RAVEN_LMS_SYNC_PRINCIPAL"] == principal
    bundle = json.loads((run.out / "bench" / "site-config.json").read_text())
    assert bundle["raven_chat_bridge_lms_sync_principal"] == principal
    assert bundle["raven_chat_bridge_require_student_record"] is True


@needs_openssl
def test_explicit_valid_custom_principal_is_preserved_and_mirrored(run: Run) -> None:
    run.out.mkdir(mode=0o700)
    app = run.out / "app.env"
    app.write_text("RAVEN_LMS_SYNC_PRINCIPAL=operator-chosen@service.invalid\n"
                   "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=true\n", encoding="utf-8")
    app.chmod(0o600)
    assert run() == tool.EXIT_OK
    assert _env(app)["RAVEN_LMS_SYNC_PRINCIPAL"] == "operator-chosen@service.invalid"
    bundle = json.loads((run.out / "bench" / "site-config.json").read_text())
    assert bundle["raven_chat_bridge_lms_sync_principal"] == "operator-chosen@service.invalid"
    assert bundle["raven_chat_bridge_require_student_record"] is True


@needs_openssl
def test_copying_app_example_generates_empty_principal_once_with_strict_policy(run: Run) -> None:
    run.out.mkdir(mode=0o700)
    app = run.out / "app.env"
    app.write_bytes((_PRODUCTION / "secrets.example" / "app.env.example").read_bytes())
    app.chmod(0o600)
    assert run() == tool.EXIT_OK
    values = _env(app)
    assert re.fullmatch(r"rag-lms-sync-[0-9a-f]{32}@service\.invalid", values["RAVEN_LMS_SYNC_PRINCIPAL"])
    assert values["RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD"] == "true"
    bundle = json.loads((run.out / "bench" / "site-config.json").read_text())
    assert bundle["raven_chat_bridge_lms_sync_principal"] == values["RAVEN_LMS_SYNC_PRINCIPAL"]
    assert bundle["raven_chat_bridge_require_student_record"] is True
    before = _tree_digest(run.base)
    assert run() == tool.EXIT_OK
    assert _tree_digest(run.base) == before


@needs_openssl
@pytest.mark.parametrize("principal", ["", "operator-chosen@service.invalid"])
def test_policy_assignment_spacing_matches_envfile_without_duplicates(run: Run, principal: str) -> None:
    run.out.mkdir(mode=0o700)
    app = run.out / "app.env"
    app.write_text("  RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD = true  \n"
                   f"  RAVEN_LMS_SYNC_PRINCIPAL = {principal}  \n", encoding="utf-8")
    app.chmod(0o600)
    assert run() == tool.EXIT_OK
    env = tool.EnvFile(app)
    assert env.get("RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD") == "true"
    generated = env.get("RAVEN_LMS_SYNC_PRINCIPAL")
    if principal:
        assert generated == principal
    else:
        assert re.fullmatch(r"rag-lms-sync-[0-9a-f]{32}@service\.invalid", generated)
    for key in tool._LMS_CONTROLLED_NAMES:
        assert sum(line.partition("=")[0].strip() == key for line in env.lines) == 1
    assert run() == tool.EXIT_OK
    assert tool.EnvFile(app).lines == env.lines


@needs_openssl
@pytest.mark.parametrize(("key", "value"), [
    ("RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD", "false"),
    ("RAVEN_LMS_SYNC_PRINCIPAL", "rag-lms-sync@service.invalid"),
])
def test_final_refusal_preserves_a_complete_existing_output_tree(run: Run, key: str, value: str) -> None:
    assert run() == tool.EXIT_OK
    app = run.out / "app.env"
    lines = app.read_text().splitlines()
    app.write_text("\n".join(f"{key}={value}" if line.startswith(key + "=") else line for line in lines) + "\n")
    before = _full_tree_state(run.base)
    assert run("--final") == tool.EXIT_REFUSED
    assert _full_tree_state(run.base) == before

@needs_openssl
def test_native_feedback_is_dedicated_and_active_id_matches_both_configs(run: Run) -> None:
    assert run() == tool.EXIT_OK
    first = _env(run.env_path)['RAG_NATIVE_FEEDBACK_KEY_ID']
    site = json.loads((run.out / 'bench/site-config.json').read_text())
    assert site['raven_chat_bridge_native_feedback_key_id'] == first == 'prod-native-feedback-v1'
    assert site['raven_service_auth_native_feedback_keyring_file'].endswith('/bridge-native-feedback.json')
    native = _settings(run.out / 'bench/bridge-native-feedback.json')
    assert {key.purpose for key in native.keys} == {ServicePurpose.NATIVE_FEEDBACK}
    outbound = _settings(run.out / 'bench/bridge-outbound.json')
    assert ServicePurpose.NATIVE_FEEDBACK not in {key.purpose for key in outbound.keys}
    assert run('--rotate', 'service-auth') == tool.EXIT_OK
    second = _env(run.env_path)['RAG_NATIVE_FEEDBACK_KEY_ID']
    site = json.loads((run.out / 'bench/site-config.json').read_text())
    assert second == site['raven_chat_bridge_native_feedback_key_id'] == 'prod-native-feedback-v2'
    verifier = _settings(run.out / 'files/api-runtime.json')
    assert verifier.key(first,purpose=ServicePurpose.NATIVE_FEEDBACK,site=SITE).status == 'retiring'
    assert verifier.key(second,purpose=ServicePurpose.NATIVE_FEEDBACK,site=SITE).status == 'active'
    # Cryptographic overlap is not endpoint exact-key-ID authorization.
    assert first != second
    run.assert_no_secret_in_output()


def test_the_optional_scale_url_is_imported_when_present_and_never_pending() -> None:
    """Plan 2026-11-10: GPU_SCALE_URL is optional; the gateway runs without it."""

    assert tool.MODAL_OPTIONAL_NAMES == ("GPU_SCALE_URL",)
    assert "GPU_SCALE_URL" not in tool.GATEWAY_ENV_NAMES
