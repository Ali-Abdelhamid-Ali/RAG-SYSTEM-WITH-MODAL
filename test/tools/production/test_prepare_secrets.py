"""A0 secret separation, offline TLS, rotation and legacy-refusal regressions."""
import base64
import hashlib
import json
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from tools.production import prepare_secrets as tool

OPENSSL = next((p for p in ('/opt/homebrew/opt/openssl@3/bin/openssl', '/usr/local/opt/openssl@3/bin/openssl') if Path(p).is_file()), shutil.which('openssl'))

pytestmark = pytest.mark.skipif(not shutil.which('openssl'), reason='openssl unavailable')


@pytest.fixture
def prepared(tmp_path, capsys):
    out = tmp_path / 'secrets'
    argv = ['--site', 'lms.test', '--api-host', 'rag.test', '--out-dir', str(out), '--bind-ip', '100.100.100.10']
    assert tool.main(argv) == 0, capsys.readouterr()
    return out, argv


def test_every_file_private_and_output_contains_no_secrets(prepared, capsys):
    out, _ = prepared
    output = capsys.readouterr().out
    for path in [out, *out.rglob('*')]:
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)
        if path.name.endswith('.json') and path.parent.name == 'keys':
            secret = json.loads(path.read_text())[0]['secret']
            assert secret not in output and base64.b64decode(secret).hex() not in output
    assert not (out / 'app.env').exists()
    assert not (out / 'gateway.env').exists()


def test_purpose_separation_and_bench_only_vault(prepared):
    out, _ = prepared
    values = []
    for purpose in tool.PURPOSES:
        (record,) = json.loads((out / ('bench' if purpose == 'vault' else 'keys') / f'{purpose}.json').read_text())
        assert record['purpose'] == purpose and record['site'] == 'lms.test'
        assert len(base64.b64decode(record['secret'])) == 32
        values.append(record['secret'])
    assert len(set(values)) == len(values)
    for name, purposes in tool.RUNTIME.items():
        directory = out / ('bench' if name == 'bench' else f'runtime/{name}')
        assert {p.stem for p in directory.glob('*.json')} == set(purposes)
        for purpose in purposes:
            assert (directory / f'{purpose}.json').read_bytes() == (out / ('bench' if purpose == 'vault' else 'keys') / f'{purpose}.json').read_bytes()
    assert not list((out / 'runtime').rglob('vault.json'))
    assert not any(any(word in p.name for word in ('native-read', 'callback', 'stream')) for p in out.rglob('*'))
    read = (out / 'runtime/api/qdrant-read.key').read_bytes()
    write = (out / 'runtime/mediated-writer/qdrant-write.key').read_bytes()
    assert read != write and (out / 'runtime/dispatcher/qdrant-read.key').read_bytes() == read
    assert {p.parent.name for p in (out / 'runtime').rglob('qdrant-write.key')} == {'mediated-writer'}
    assert len((out / 'backup/backup.key').read_text().strip()) == 128
    assert not list((out / 'runtime').rglob('backup.key'))


def digest(out):
    return {str(p.relative_to(out)): hashlib.sha256(p.read_bytes()).hexdigest() for p in out.rglob('*') if p.is_file()}


def test_idempotence_and_one_purpose_rotation(prepared):
    out, argv = prepared
    before = digest(out)
    assert tool.main(argv) == 0
    assert digest(out) == before
    assert tool.main([*argv, '--rotate', 'control']) == 0
    changed = {name for name, value in digest(out).items() if before[name] != value}
    assert changed == {'keys/control.json', 'runtime/api/control.json', 'runtime/dispatcher/control.json', 'bench/control.json', 'runtime/api/inbound.keyring', 'bench/outbound.keyring'}
    records = json.loads((out / 'keys/control.json').read_text())
    assert [r['key_id'] for r in records] == ['prod-control-v1', 'prod-control-v2']
    assert records[0]['status'] == 'retiring' and records[0]['not_after'] > 0
    assert records[1]['status'] == 'active'
    assert tool.main(argv) == 0


@pytest.mark.parametrize('host', ['api', 'gateway', 'retrieval'])
def test_certificate_chain_key_name_and_wrong_name(prepared, host):
    out, _ = prepared
    name = 'rag.test' if host == 'api' else host
    command = [OPENSSL, 'verify', '-CAfile', str(out / 'files/internal-ca.crt'), '-verify_hostname', name, str(out / f'files/{host}-tls.crt')]
    assert subprocess.run(command, capture_output=True).returncode == 0
    command[command.index(name)] = 'evil.test'
    assert subprocess.run(command, capture_output=True).returncode != 0


def test_final_requires_university_runtime_token(prepared):
    out, argv = prepared
    assert tool.main([*argv, '--final']) == tool.EXIT_PENDING
    (out / 'runtime/gateway/modal-proxy-token').write_text('synthetic-runtime-token')
    assert tool.main([*argv, '--final']) == 0
    assert not any('MODAL_TOKEN_ID' in p.read_text(errors='ignore') for p in out.rglob('*') if p.is_file())


@pytest.mark.parametrize('change', ['site', 'db', 'bind', 'mode', 'symlink', 'legacy', 'malformed'])
def test_refusals_leave_existing_secret_bytes_unchanged(prepared, change, tmp_path):
    out, argv = prepared
    if change == 'site':
        argv[argv.index('lms.test')] = 'other.test'
    elif change == 'db':
        argv += ['--db-name', 'other']
    elif change == 'bind':
        argv[-1] = '0.0.0.0'
    elif change == 'mode':
        (out / 'keys/control.json').chmod(0o644)
    elif change == 'symlink':
        (out / 'keys/control.json').unlink()
        (out / 'keys/control.json').symlink_to(out / 'keys/files.json')
    elif change == 'legacy':
        (out / 'app.env').write_text('RAVEN_BRIDGE_CALLBACK_TOKEN=synthetic\n')
    else:
        (out / 'keys/control.json').write_text('{}')
    before = digest(out)
    assert tool.main(argv) == tool.EXIT_REFUSED
    assert digest(out) == before


def test_tls_key_tamper_refused_without_rewriting_any_secrets(prepared):
    out, argv = prepared
    (out / 'files/api-tls.key').write_bytes((out / 'files/gateway-tls.key').read_bytes())
    before = digest(out)
    assert tool.main(argv) == tool.EXIT_REFUSED
    assert digest(out) == before


def test_vault_export_never_leaves_a_canonical_copy_or_regenerates_silently(prepared):
    out, argv = prepared
    assert not (out / 'keys/vault.json').exists()
    shutil.rmtree(out / 'bench')
    before = digest(out)
    assert tool.main(argv) == tool.EXIT_REFUSED
    assert digest(out) == before
    assert tool.main([*argv, '--no-bench']) == 0
    assert not list(out.rglob('vault.json'))


def test_runtime_keyrings_are_canonical_and_aes_capabilities_are_separate(prepared):
    from scr.shared.secret_keys import load_keys
    from scr.shared.service_auth import ServiceAuthSettings
    out, _ = prepared
    settings = ServiceAuthSettings.from_keyring_file(environment='production', authority='rag.test',
        keyring_file=out / 'runtime/api/inbound.keyring', replay_redis_url='redis://replay.invalid/0')
    assert {key.purpose.value for key in settings.keys} == {'jobs', 'chat-metadata', 'library-admin'}
    assert len({key.secret for key in settings.keys}) == 3
    aes = []
    for path in ('runtime/api/parts.keyring', 'runtime/dispatcher/text.keyring', 'runtime/gateway/sealing.keyring'):
        key_id, key = load_keys(out / path)('lms.test')
        assert len(key) == 32
        aes.append(key)
    assert len(set(aes)) == 3 and not set(aes).intersection(key.secret for key in settings.keys)
    native = json.loads((out / 'bench/answer-vault.keyring').read_text())
    assert base64.b64decode(native['keys'][key_id]) == aes[-1]


@pytest.mark.parametrize('relative', ['keys/result-sealing.key', 'keys/text-aes.key', 'keys/control.json'])
def test_restart_never_regenerates_missing_purpose_or_cipher_material(prepared, relative):
    out, argv = prepared
    (out / relative).unlink()
    before = digest(out)
    assert tool.main(argv) == tool.EXIT_REFUSED
    assert digest(out) == before
