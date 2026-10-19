"""Synthetic CPU-only certificate/ACL provisioning. No Docker, sockets or real root."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[3]


def module():
    spec = importlib.util.spec_from_file_location('replay_provision_behavior', ROOT/'tools/production/provision_owned_replay_tls.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def check(argv):
    return subprocess.run(argv, capture_output=True, timeout=30, check=False)


@pytest.fixture
def provisioned(tmp_path, monkeypatch):
    if not shutil.which('openssl'):
        pytest.fail('openssl required for focused replay certificate validation')
    provision = module()
    secrets_root = tmp_path/'synthetic-secrets'
    monkeypatch.setattr(provision, 'ROOT', secrets_root)
    monkeypatch.setattr(provision.os, 'geteuid', lambda: 0)
    owners = []
    monkeypatch.setattr(provision.os, 'chown', lambda path, uid, gid: owners.append((Path(path),uid,gid)))
    # Only server root/ancestor preconditions are mocked. Files, keys, certs and
    # modes below secrets_root are generated and checked by the actual tools.
    ancestors = set(secrets_root.parents)
    actual_stat = Path.stat
    actual_link = Path.is_symlink
    def stat(path, *args, **kwargs):
        value = actual_stat(path,*args,**kwargs)
        if path in ancestors:
            fields = list(value)
            fields[0] &= ~0o022
            fields[4] = fields[5] = 0
            return os.stat_result(fields)
        return value
    monkeypatch.setattr(Path,'stat',stat)
    monkeypatch.setattr(Path,'is_symlink',lambda path: False if path in ancestors else actual_link(path))
    monkeypatch.setattr(sys,'argv',['provision','--uid','999','--gid','999','--bench-ca-path','/private/service-auth/replay-ca.crt'])
    previous = os.umask(0o022)
    try:
        assert provision.main() == 0
    finally:
        os.umask(previous)
    return secrets_root, owners, provision


def test_real_certificate_chain_san_and_wrong_ca_ip_refused(provisioned,tmp_path):
    root, _, _ = provisioned
    ca = root/'tls/replay-ca.crt'
    leaf = root/'tls/replay.crt'
    assert check(['openssl','verify','-CAfile',str(ca),'-verify_ip','100.84.70.7',str(leaf)]).returncode == 0
    assert check(['openssl','verify','-CAfile',str(ca),'-verify_ip','100.84.70.8',str(leaf)]).returncode != 0
    other_key, other_ca = tmp_path/'wrong-ca.key', tmp_path/'wrong-ca.crt'
    wrong = check(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-sha256','-days','1','-subj','/CN=Synthetic Wrong CA','-keyout',str(other_key),'-out',str(other_ca)])
    assert wrong.returncode == 0
    assert check(['openssl','verify','-CAfile',str(other_ca),str(leaf)]).returncode != 0
    public = check(['openssl','x509','-in',str(leaf),'-noout','-text'])
    assert public.returncode == 0 and b'IP Address:100.84.70.7' in public.stdout
    assert check(['openssl','x509','-in',str(leaf),'-noout','-checkend',str(30*86400)]).returncode == 0


def test_private_material_not_mounted_and_modes_acl_tls_settings(provisioned):
    root, owners, _ = provisioned
    mounted = root/'tls'
    assert sorted(p.name for p in mounted.iterdir()) == ['replay-ca.crt','replay.crt','replay.key']
    assert (root/'ca-private/replay-ca.key').is_file()
    assert (root/'ca-private').stat().st_mode & 0o777 == 0o700
    assert (root/'ca-private/replay-ca.key').stat().st_mode & 0o777 == 0o600
    assert mounted.stat().st_mode & 0o777 == 0o500
    assert (mounted/'replay.key').stat().st_mode & 0o777 == 0o400
    for name in ('replay.acl','health-password'):
        assert (root/name).stat().st_mode & 0o777 == 0o400
    for name in ('bench-replay-url','health-auth.json'):
        assert (root/name).stat().st_mode & 0o777 == 0o600
    assert (root/'replay.acl',999,999) in owners
    assert (mounted/'replay.key',999,999) in owners
    acl = (root/'replay.acl').read_text()
    assert 'user default off\n' in acl
    assert '~raven:service-auth:nonce:v1:* +ping +set +config|get +info' in acl
    assert '+@all' not in acl and '+eval' not in acl and '+flush' not in acl
    url = urlsplit((root/'bench-replay-url').read_text().strip())
    assert url.scheme == 'rediss' and url.hostname == '100.84.70.7' and url.port == 16379
    settings = parse_qs(url.query)
    assert settings['ssl_cert_reqs'] == ['required'] and settings['ssl_check_hostname'] == ['true']
    assert settings['ssl_ca_certs'] == ['/private/service-auth/replay-ca.crt']
    health = json.loads((root/'health-auth.json').read_text())
    # Do not include credentials in assertion values or test diagnostics.
    assert bool(url.password) and bool(health.get('password'))
    assert health['username'] == 'rag_replay'


def test_provisioning_refuses_overwrite_existing_secret_root(provisioned):
    root, _, provision = provisioned
    before = (root/'tls/replay.crt').read_bytes()
    with pytest.raises(FileExistsError):
        provision.main()
    assert (root/'tls/replay.crt').read_bytes() == before

@pytest.fixture(autouse=True)
def openssl_cli(monkeypatch):
    monkeypatch.setenv("PATH", "/opt/homebrew/opt/openssl@3/bin:" + os.environ.get("PATH", ""))
