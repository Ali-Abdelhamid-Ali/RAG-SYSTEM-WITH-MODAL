"""Dedicated-VM production topology: security regression tests, fully offline.

Legacy callback/identity/pull-sync/stream/trace assertions are replaced with
proof that those routes, credentials, switches and network access are absent.
The old RUNBOOK is owned by WP8; README.md is the A0 bring-up contract.
"""
import re
import shlex
from ipaddress import ip_address, ip_network
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
PRODUCTION = ROOT / 'infrastructure/production'
TEXT = (PRODUCTION / 'compose.yml').read_text()
COMPOSE = yaml.safe_load(TEXT)
SERVICES = COMPOSE['services']
RUNNING = {'api', 'dispatcher', 'library-worker', 'mediated-writer', 'gateway', 'retrieval', 'mariadb-rag', 'qdrant', 'redis', 'auth-replay'}
BUDGETS = {'api': (1, '2g'), 'dispatcher': (2, '3g'), 'mediated-writer': (.5, '512m'), 'gateway': (.5, '512m'), 'library-worker': (1, '2g'), 'retrieval': (6, '12g'), 'mariadb-rag': (2, '8g'), 'qdrant': (2, '16g'), 'redis': (.25, '2g'), 'auth-replay': (.25, '2g')}


def test_service_set():
    assert set(SERVICES) == RUNNING | {'migrate', 'keys-init', 'originals-init'}
    assert COMPOSE['name'] == 'rag-assistant'


def test_only_tailnet_api_is_published():
    assert {name for name, value in SERVICES.items() if value.get('ports')} == {'api'}
    assert SERVICES['api']['ports'] == [{'target': 8443, 'published': '8443', 'host_ip': '${RAG_API_BIND_IP:?tailnet IPv4 address required}', 'protocol': 'tcp'}]
    assert SERVICES['api']['environment']['RAG_API_BIND_IP'].startswith('${RAG_API_BIND_IP:?')
    assert SERVICES['api']['command'][:2] == ['python', '/opt/rag/runtime_guard.py']
    values = dict(line.split('=', 1) for line in (PRODUCTION / '.env.production.example').read_text().splitlines() if line and not line.startswith('#'))
    assert ip_address(values['RAG_API_BIND_IP']) in ip_network('100.64.0.0/10')
    assert all(not v.get('expose') and v.get('network_mode') != 'host' for v in SERVICES.values())


def test_egress_only_gateway_and_private_segments():
    assert {name for name, value in SERVICES.items() if 'egress' in value.get('networks', [])} == {'gateway'}
    for name, value in COMPOSE['networks'].items():
        assert value.get('internal', False) == (name not in {'egress', 'ingress'})
    for name in ('mariadb-rag', 'redis', 'auth-replay'):
        assert SERVICES[name]['networks'] == ['backend']
    assert SERVICES['qdrant']['networks'] == ['index']
    assert SERVICES['retrieval']['networks'] == ['retrieval']
    assert 'index' not in SERVICES['gateway']['networks']


@pytest.mark.parametrize('name', sorted(SERVICES))
def test_hardening_and_caps(name):
    service = SERVICES[name]
    assert service['read_only'] is True
    assert service['cap_drop'] == ['ALL']
    assert service['security_opt'] == ['no-new-privileges:true']
    assert not service.get('privileged')
    assert set(service.get('cap_add', [])) <= {'CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'SETGID', 'SETUID'}
    assert service['memswap_limit'] == service['mem_limit']
    assert service['cpus'] > 0 and service['pids_limit'] > 0
    assert any('/tmp:rw,noexec,nosuid' in item for item in service['tmpfs'])
    assert service['ulimits']['core'] == 0
    assert service['logging']['options'] == {'max-size': '10m', 'max-file': '3'}
    assert service['pull_policy'] == 'never'
    assert 'build' not in service
    if name in RUNNING:
        assert (service['cpus'], service['mem_limit']) == BUDGETS[name]
        assert service['restart'] == 'unless-stopped'
        assert service['healthcheck']['test'][0] in {'CMD', 'CMD-SHELL'}
    else:
        assert service['restart'] == 'no' and service['profiles']


def test_budget_totals():
    def gib(value):
        return float(value[:-1]) / (1024 if value.endswith('m') else 1)
    assert sum(gib(SERVICES[s]['mem_limit']) for s in RUNNING) <= 48
    assert sum(SERVICES[s]['cpus'] for s in RUNNING) <= 16


def test_library_sandbox_has_no_secrets_or_network():
    sandbox = SERVICES['library-worker']
    assert sandbox['network_mode'] == 'none'
    assert not any(key in sandbox for key in ('networks', 'env_file', 'secrets', 'ports'))
    assert all('/run/secrets' not in str(item) and '/runtime/' not in str(item) for item in sandbox['volumes'])
    assert set(sandbox['environment']) == {'RAG_RUN_MODE', 'HF_HUB_OFFLINE'}
    assert 'sandbox' in sandbox['command'][-1]
    for direction in ('device_read_bps', 'device_write_bps'):
        assert ':?' in sandbox['blkio_config'][direction][0]['rate']


def test_only_mediated_writer_receives_qdrant_write_credential():
    clients = {name for name, value in SERVICES.items() if 'qdrant-write.key' in str(value)}
    assert clients == {'mediated-writer'}
    for name in ('api', 'dispatcher'):
        assert 'qdrant-read.key' in str(SERVICES[name]['volumes'])
        assert 'qdrant.env' not in str(SERVICES[name])
    # Qdrant itself necessarily verifies both secrets; no general app.env exists.
    assert SERVICES['qdrant']['env_file'][0]['path'].endswith('/runtime/qdrant/qdrant.env')
    assert not any('/app.env' in str(value) for value in SERVICES.values())


def test_legacy_native_connections_and_credentials_are_absent():
    for retired in ('RAVEN_BRIDGE_CALLBACK', 'RAVEN_LIBRARY_IDENTITY_URL', 'RAG_BENCH_BASE_URL', 'RAVEN_LMS_SYNC_PRINCIPAL', 'native-read', 'result-write', 'stream-relay', 'langsmith.env', '100.84.70.7', 'db-server'):
        assert retired not in TEXT
    for name in ('api', 'dispatcher', 'mediated-writer', 'migrate'):
        environment = SERVICES[name]['environment']
        for switch in ('RAVEN_STREAM_ENABLED', 'RAVEN_LMS_SYNC_ENABLED', 'RAVEN_FACADE_ENABLED', 'RAVEN_SHARED_ANSWER_CACHE_ENABLED', 'LANGSMITH_TRACING', 'LANGCHAIN_TRACING_V2'):
            assert environment[switch] == 'false'
        assert environment['RAVEN_CHAT_HISTORY_LIMIT'] == '0'
        assert environment['ASSISTANT_RETENTION_DAYS'] == '30'
        assert environment['RAVEN_SERVICE_AUTH_MODE'] == 'signed'
        assert environment['RAVEN_SERVICE_AUTH_ENVIRONMENT'] == 'production'
        assert environment['RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP'] == 'false'


def test_no_secret_values_and_readonly_mounts():
    for name, service in SERVICES.items():
        for key, _value in service.get('environment', {}).items():
            if re.search(r'(PASSWORD|SECRET|TOKEN|API_KEY)$', key):
                pytest.fail(f'{name}: inline secret {key}')
        for mount in service.get('volumes', []):
            if isinstance(mount, dict):
                assert mount['read_only'] is True
                assert mount['bind']['create_host_path'] is False
    assert SERVICES['mariadb-rag']['environment']['MARIADB_PASSWORD_FILE'].startswith('/run/secrets/')


def test_gateway_generation_is_university_modal_and_retrieval_is_local():
    env = SERVICES['gateway']['environment']
    assert env['MODAL_PROXY_TOKEN_FILE'] == '/run/secrets/modal-proxy-token'
    assert env['MEDMO_SERVER_URL'].startswith('${MEDMO_SERVER_URL:?')
    for variable in ('BGE_SERVER_URL', 'RERANKER_SERVER_URL', 'HYBRID_BGE_SERVER_URL'):
        assert env[variable] == 'https://retrieval:8443'
    assert env['GATEWAY_READYZ_PROBE_UPSTREAMS'] == 'false'
    assert '--no-access-log' in SERVICES['api']['command']
    assert '--no-access-log' in SERVICES['gateway']['command']


def test_offline_retrieval_is_pinned_and_gpu_explicit():
    service = SERVICES['retrieval']
    assert service['environment']['RETRIEVAL_DEVICE'] == 'cpu'
    assert service['environment']['HF_HUB_OFFLINE'] == '1'
    assert ':?' in service['environment']['RETRIEVAL_MANIFEST_SHA256']
    overlay = yaml.safe_load((PRODUCTION / 'retrieval-gpu.compose.yml').read_text())
    assert overlay['services']['retrieval']['profiles'] == ['gpu']
    assert overlay['services']['retrieval']['deploy']['resources']['reservations']['devices'][0]['count'] == 1


def test_no_automatic_migration_or_profile_dependencies():
    for service in SERVICES.values():
        assert 'migrate' not in service.get('depends_on', {})
        if not service.get('profiles'):
            for dependency in service.get('depends_on', {}):
                assert dependency in SERVICES and not SERVICES[dependency].get('profiles')
    assert SERVICES['originals-init']['network_mode'] == SERVICES['keys-init']['network_mode'] == 'none'


def test_native_deny_firewall_preserves_inbound_replies():
    rules = (PRODUCTION / 'firewall.rules.example').read_text()
    for host in ('100.114.37.110', '72.60.95.72', '100.84.70.7'):
        assert host in rules
    assert '-d "$destination" -m conntrack --ctstate NEW -j DROP' in rules
    assert 'ESTABLISHED,RELATED' in rules and '--ctdir ORIGINAL' in rules
    assert '-I DOCKER-USER 1' in rules and '-I OUTPUT 1' in rules
    assert '--match-set "$MODAL_APPROVED_IPSET" dst' in rules


def test_restore_startup_guard_on_all_data_readers_and_writers():
    for name in ('api', 'dispatcher', 'mediated-writer', 'library-worker', 'gateway'):
        assert SERVICES[name]['command'][1] == '/opt/rag/runtime_guard.py'
        assert any(isinstance(m, dict) and m['target'] == '/run/rag-dr' and m['read_only'] for m in SERVICES[name]['volumes'])


def assert_runtime_mount_boundary(services):
    """Allow deployment inputs only; read-only source mounts still change code."""
    inputs = {
        '${RAG_DR_STATE_DIR:?external DR state directory required}': '/run/rag-dr',
        '${RAG_MODELS_DIR:?verified offline model directory required}': '/models',
        '${RAG_ASSISTANT_PIN_MANIFEST_FILE:?approved assistant pins required}': '/run/config/pins.json',
        '${RAG_RETRIEVAL_CLIENT_MANIFEST_FILE:?approved retrieval pins required}': '/run/config/retrieval.json',
    }
    operator_inputs = {
        '${ACCEPTANCE_NETWORK_PRIVATE:?private 0600 files}:/operator/private:ro',
        '${ACCEPTANCE_MODAL_PRIVATE:?private 0600 files}:/operator/private:ro',
        '${ACCEPTANCE_GATEWAY_JOURNAL:?gateway owned journal}:/operator/gateway:ro',
        '${ACCEPTANCE_OBSERVATIONS:?private observations}:/operator/observations:rw',
        '${ACCEPTANCE_STATE:?private state}:/operator/state:rw',
    }
    secrets = '${RAG_SECRETS_DIR:?absolute secrets directory required}/'
    for service in services.values():
        for mount in service.get('volumes', []):
            if isinstance(mount, str):
                # Only declared data volumes and exact operator data inputs.
                assert mount in operator_inputs or mount.split(':')[0] in COMPOSE['volumes']
                continue
            assert mount['type'] == 'bind'
            source, target = mount['source'], mount['target']
            assert '..' not in source.split('/')
            if source.startswith(secrets):
                relative = source.removeprefix(secrets)
                assert relative.startswith(('files/', 'runtime/'))
                assert target.startswith('/run/secrets/')
                assert not source.endswith(('.py', '.sh'))
            else:
                assert inputs.get(source) == target


def test_production_services_never_mount_a_source_checkout():
    assert_runtime_mount_boundary(SERVICES)
    # Overlays must not reintroduce mounts hidden by the base configuration.
    for path in PRODUCTION.rglob('*.yml'):
        overlay = yaml.safe_load(path.read_text())
        assert_runtime_mount_boundary(overlay.get('services', {}))


@pytest.mark.parametrize('mount', [
    {'type': 'bind', 'source': '/srv/rag/src/RAG-SYSTEM-MVP-UNI', 'target': '/app'},
    {'type': 'bind', 'source': '/srv/rag/current/infrastructure/production/runtime_guard.py', 'target': '/opt/rag/runtime_guard.py'},
    {'type': 'bind', 'source': '/srv/rag/releases/runtime-e7212ad/runtime_guard.py', 'target': '/opt/rag/runtime_guard.py'},
    {'type': 'bind', 'source': '${RAG_SECRETS_DIR:?absolute secrets directory required}/../current/infrastructure/production/dr.py', 'target': '/opt/rag/dr.py'},
    {'type': 'bind', 'source': '${RAG_DR_STATE_DIR:?external DR state directory required}', 'target': '/opt/rag'},
    '/srv/rag/current:/app:ro',
    './runtime_guard.py:/opt/rag/runtime_guard.py:ro',
])
def test_mount_boundary_refuses_checkout_and_guard_overrides(mount):
    with pytest.raises(AssertionError):
        assert_runtime_mount_boundary({'dispatcher': {'volumes': [mount]}})


@pytest.mark.parametrize('dockerfile', [
    'infrastructure/images/api.Dockerfile', 'scr/gpu_modal/gateway/Dockerfile',
    'infrastructure/raven_isolated/api.Dockerfile',
])
def test_runtime_guard_and_dr_are_packaged_in_each_runtime_image(dockerfile):
    instructions = [shlex.split(line) for line in (ROOT / dockerfile).read_text().splitlines() if line.startswith('COPY ')]
    for name in ('runtime_guard.py', 'dr.py'):
        source = f'infrastructure/production/{name}'
        assert any(source in args[1:-1] and args[-1] == '/opt/rag/' for args in instructions)
        assert (ROOT / source).is_file()


def test_local_build_uses_an_image_with_the_packaged_guard():
    overlay = yaml.safe_load((PRODUCTION / 'compose.build.yml').read_text())
    for service in ('api', 'gateway'):
        test_runtime_guard_and_dr_are_packaged_in_each_runtime_image(overlay['services'][service]['build']['dockerfile'])


def test_ingress_bridge_is_api_only_and_outbound_is_explicitly_denied():
    assert {name for name, value in SERVICES.items() if 'ingress' in value.get('networks', [])} == {'api'}
    rules = (PRODUCTION / 'firewall.rules.example').read_text()
    assert '-s "$RAG_INGRESS_SUBNET" -m conntrack --ctstate NEW -j DROP' in rules
    assert SERVICES['gateway']['networks']['egress']['ipv4_address'].startswith('${RAG_EGRESS_GATEWAY_IP:?')
