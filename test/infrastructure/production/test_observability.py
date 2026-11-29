"""Offline security, resource and producer contracts for the last overlay."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[3]
OBS = ROOT / 'infrastructure/production/observability'
BASE = yaml.safe_load((OBS.parent / 'compose.yml').read_text())
OVERLAY = yaml.safe_load((OBS / 'compose.observability.yml').read_text())
APPS = {'api', 'dispatcher', 'raven-inbox', 'library-worker', 'gateway'}
MONITORS = {name: service for name, service in OVERLAY['services'].items() if 'image' in service}


def test_observability_formats_and_image_locks() -> None:
    files = list(OBS.rglob('*'))
    for path in files:
        if path.suffix in {'.yml', '.yaml'}:
            assert yaml.safe_load(path.read_text()) is not None, path
        if path.suffix == '.json':
            assert isinstance(json.loads(path.read_text()), dict), path
    lock = (OBS / 'versions.lock.md').read_text()
    for service in MONITORS.values():
        image = service['image']
        assert re.fullmatch(r'[a-z0-9_./-]+:v?\d+\.\d+\.\d+', image), image
        assert image in lock
    assert 'TO-VERIFY' in lock


def test_observability_no_public_ports_socket_or_root() -> None:
    assert set(MONITORS) == {'prometheus', 'grafana', 'loki', 'tempo', 'otel-collector',
                             'alloy', 'mysqld-exporter', 'redis-exporter', 'replay-exporter'}
    for name, service in MONITORS.items():
        assert service['user'] == ('0:0' if name == 'alloy' else '10001:10001'), name
        assert service['read_only'] is True
        assert service['cap_drop'] == ['ALL']
        assert service['security_opt'] == ['no-new-privileges:true']
        assert service['pids_limit'] == 128
        # Commas in a flow-style YAML sequence must stay inside one mount.
        assert service['tmpfs'] == ['/tmp:rw,noexec,nosuid,size=32m,uid=10001,gid=10001']
        for port in service.get('ports', []):
            assert port.startswith('127.0.0.1:${RAG_'), (name, port)
        assert not service.get('privileged')
        assert service.get('network_mode') != 'host'
    assert {n for n, s in MONITORS.items() if s.get('ports')} == {'grafana', 'prometheus'}
    text = (OBS / 'compose.observability.yml').read_text()
    assert 'docker.sock' not in text
    assert '/var/lib/docker/containers:/var/lib/docker/containers:ro' in text
    assert OVERLAY['networks']['observability']['internal'] is True
    assert not OVERLAY.get('build')


def test_observability_resource_and_disk_bounds() -> None:
    total_cpu = total_mib = 0.0
    for service in MONITORS.values():
        assert 0 < service['cpus'] <= 0.5
        assert re.fullmatch(r'\d+m', service['mem_limit'])
        total_cpu += service['cpus']
        total_mib += int(service['mem_limit'][:-1])
    assert total_cpu <= 2
    assert total_mib <= 4096
    assert round(total_cpu, 2) == 1.8
    assert total_mib == 3520
    budgets = json.loads((OBS / 'storage.json').read_text())['filesystems_mib']
    assert budgets == {'prometheus': 8192, 'loki': 8192, 'tempo': 4096, 'grafana': 1024, 'alloy': 256}
    for name in budgets:
        volume = OVERLAY['volumes']['obs-' + name]
        assert volume['driver_opts']['o'] == 'bind'
        assert volume['driver_opts']['device'].endswith('/data/' + name)
        mount, = [v for v in MONITORS[name]['volumes'] if isinstance(v, dict) and v.get('source') == 'obs-' + name]
        assert mount['volume']['nocopy'] is True
    assert '--storage.tsdb.retention.time=15d' in MONITORS['prometheus']['command']
    assert '--storage.tsdb.retention.size=7GB' in MONITORS['prometheus']['command']
    assert yaml.safe_load((OBS / 'loki.yml').read_text())['limits_config']['retention_period'] == '168h'
    assert yaml.safe_load((OBS / 'tempo.yml').read_text())['compactor']['compaction']['block_retention'] == '72h'


def test_observability_base_defaults_remain_opt_out() -> None:
    expected = {
        'RAG_METRICS_ENABLED': '${RAG_METRICS_ENABLED:-false}',
        'RAG_METRICS_BIND': '${RAG_METRICS_BIND:-127.0.0.1}',
        'RAG_METRICS_PORT': '${RAG_METRICS_PORT:-9108}',
        'RAG_OTEL_EXPORT': '${RAG_OTEL_EXPORT:-off}',
        'OTEL_EXPORTER_OTLP_ENDPOINT': '${OTEL_EXPORTER_OTLP_ENDPOINT:-http://otel-collector:4317}',
        'RAG_OTEL_SAMPLE_RATIO': '${RAG_OTEL_SAMPLE_RATIO:-1.0}',
    }
    for name in APPS:
        service = BASE['services'][name]
        assert expected.items() <= service['environment'].items()
        assert service['environment']['OTEL_SERVICE_NAME'].endswith(':-' + name + '}')
        assert 'RAG_METRICS_TOKEN_FILE' not in service['environment']
        assert not any(':9108' in port for port in service.get('ports', []))
        enabled = OVERLAY['services'][name]['environment']
        assert enabled['RAG_METRICS_ENABLED'] == 'true'
        assert enabled['RAG_OTEL_EXPORT'] == 'otlp'
        assert enabled['RAG_OTEL_SAMPLE_RATIO'] == '1.0'
        assert enabled['RAG_METRICS_PORT'] == '9108'
    assert 'lms-sync' not in BASE['services']
    assert BASE['services']['library-worker']['environment']['RAVEN_LMS_SYNC_ENABLED'] == '${RAG_LMS_SYNC_ENABLED:-true}'


def test_multiworker_services_have_private_ephemeral_metrics_storage() -> None:
    for name in APPS:
        service = OVERLAY['services'][name]
        if '--workers' not in BASE['services'][name].get('command', []):
            continue
        environment = service['environment']
        assert environment['RAG_METRICS_MULTIPROC_DIR'] == '/run/rag-metrics'
        assert environment['PROMETHEUS_MULTIPROC_DIR'] == '/run/rag-metrics'
        assert environment['RAG_METRICS_BIND_RETRY_SECONDS'] == '2'
        mount, = [mount for mount in service['tmpfs'] if mount.startswith('/run/rag-metrics:')]
        assert {'rw', 'noexec', 'nosuid', 'size=32m', 'mode=0700', 'uid=10001', 'gid=10001'} <= set(mount.split(':')[1].split(','))
        assert 'command' not in service  # Preserve the production worker counts.
        assert 'RAG_METRICS_MULTIPROC_DIR' not in BASE['services'][name]['environment']


def test_observability_scrapes_every_replica_and_authenticates() -> None:
    scrapes = {s['job_name']: s for s in yaml.safe_load((OBS / 'prometheus.yml').read_text())['scrape_configs']}
    app = scrapes['application']
    assert app['authorization'] == {'type': 'Bearer', 'credentials_file': '/run/secrets/metrics.token'}
    discovery, = app['dns_sd_configs']
    assert set(discovery['names']) == APPS
    assert discovery['type'] == 'A' and discovery['port'] == 9108
    assert scrapes['gateway-native']['scheme'] == 'https'
    assert scrapes['gateway-native']['tls_config']['server_name'] == 'gateway'
    assert not scrapes['gateway-native']['tls_config'].get('insecure_skip_verify')
    assert scrapes['qdrant']['authorization']['type'] == 'Bearer'
    assert scrapes['qdrant']['static_configs'][0]['targets'] == ['qdrant:6333']
    assert {'mysqld', 'redis', 'otel-collector'} <= scrapes.keys()


def test_observability_rules_reference_real_producers_and_reuse_expressions() -> None:
    # Counter/Histogram expose suffixes generated by prometheus_client.
    producers = set()
    for relative in ('scr/operational_metrics.py', 'scr/gpu_modal/gateway/app.py', 'scr/gpu_modal/gateway/telemetry.py'):
        tree = ast.parse((ROOT / relative).read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id not in {'Counter', 'Histogram', 'Gauge'} or not node.args:
                continue
            if not isinstance(node.args[0], ast.Constant):
                continue
            name = node.args[0].value
            producers.add(name)
            if node.func.id == 'Counter':
                producers.add(name.removesuffix('_total') + '_total')
            if node.func.id == 'Histogram':
                producers.update(name + suffix for suffix in ('_count', '_sum', '_bucket'))
    rules = yaml.safe_load((OBS / 'rules.yml').read_text())['groups']
    recording = {r['record'] for g in rules for r in g['rules'] if 'record' in r}
    # External metrics are explicitly named; no permissive wildcard for rag_*.
    known = producers | recording | {'up', 'prometheus_tsdb_storage_blocks_bytes'}
    for group in rules:
        for rule in group['rules']:
            expr = re.sub(r'\{[^}]*\}', '', rule['expr'])
            names = re.findall(r'\b(?:rag[_:][\w:]*|gateway_\w+|kube_\w+|up|prometheus_\w+)\b', expr)
            assert names and set(names) <= known, (rule, set(names) - known)
    for path in (OBS / 'dashboards').glob('*.json'):
        for panel in json.loads(path.read_text())['panels']:
            for target in panel.get('targets', []):
                expr = re.sub(r'\{[^}]*\}', '', target.get('expr', ''))
                names = re.findall(r'\b(?:rag[_:][\w:]*|gateway_\w+|kube_\w+)\b', expr)
                assert set(names) <= known, (path, set(names) - known)
    source = yaml.safe_load((ROOT / 'infrastructure/k8s/components/observability-stack/rules.yaml').read_text())
    original = {r.get('record', r.get('alert')): r['expr'] for g in source['spec']['groups'] for r in g['rules']}
    for group in rules:
        for rule in group['rules']:
            name = rule.get('record', rule.get('alert'))
            if name in original:
                assert rule['expr'] == original[name]


def test_observability_tail_sampling_and_trace_links() -> None:
    config = yaml.safe_load((OBS / 'collector.yml').read_text())
    policies = {p['name']: p for p in config['processors']['tail_sampling']['policies']}
    assert policies['errors']['status_code']['status_codes'] == ['ERROR']
    assert policies['slow']['latency']['threshold_ms'] == 10000
    assert policies['healthy-including-load-test-ten-percent']['probabilistic']['sampling_percentage'] == 10
    assert config['service']['pipelines']['traces']['processors'] == ['memory_limiter', 'tail_sampling', 'batch']
    assert config['processors']['tail_sampling']['num_traces'] == 5000
    datasources = yaml.safe_load((OBS / 'provisioning/datasources/datasources.yml').read_text())['datasources']
    by_uid = {d['uid']: d for d in datasources}
    assert by_uid['prometheus']['jsonData']['exemplarTraceIdDestinations'][0]['datasourceUid'] == 'tempo'
    assert by_uid['tempo']['jsonData']['tracesToLogsV2']['datasourceUid'] == 'loki'
    assert by_uid['loki']['jsonData']['derivedFields'][0]['datasourceUid'] == 'tempo'
    grafana = MONITORS['grafana']['environment']
    assert grafana['GF_AUTH_ANONYMOUS_ENABLED'] == 'false'
    assert 'GF_SECURITY_ADMIN_PASSWORD' not in grafana
    assert grafana['GF_SECURITY_ADMIN_PASSWORD__FILE'].startswith('/run/secrets/')
    source = ROOT / 'infrastructure/k8s/components/observability-stack/dashboards.yaml'
    for document in yaml.safe_load_all(source.read_text()):
        for name, value in document['data'].items():
            original = json.loads(value)
            actual = json.loads((OBS / 'dashboards' / name).read_text())
            assert actual['uid'] == original['uid']
            changes = {row['panel']: row for row in json.loads((OBS / 'dashboard-adaptations.json').read_text())['panels'] if row['dashboard'] == name}
            for before, after in zip(original['panels'], actual['panels'], strict=True):
                assert after['id'] == before['id'] and after['gridPos'] == before['gridPos']
                if before['id'] not in changes:
                    assert after == before
                    continue
                change = changes[before['id']]
                assert change['original_expr'] == before['targets'][0]['expr']
                if change['compose_expr'] is None:
                    assert after['type'] == 'text' and after['options']['content']
                    assert 'targets' not in after
                else:
                    assert after['targets'][0]['expr'] == change['compose_expr']
    for old in (ROOT / 'infrastructure/monitoring/dashboards').glob('*.json'):
        assert (OBS / 'dashboards' / old.name).is_file()


def test_tempo_data_is_not_mounted_over_its_binary() -> None:
    """grafana/tempo runs /tempo (the binary); a volume there fails container start (2026-11-29, production)."""

    tempo = MONITORS['tempo']
    targets = [volume['target'] if isinstance(volume, dict) else volume.split(':')[1] for volume in tempo['volumes']]
    assert '/tempo' not in targets
    config = (OBS / 'tempo.yml').read_text()
    assert '/var/tempo/wal' in config and '/var/tempo/blocks' in config


def test_only_the_ui_services_join_the_non_internal_bridge_and_it_has_no_masquerade() -> None:
    """Docker publishes nothing for internal-only containers (2026-11-29, production): the UI needs one bridge."""

    compose = yaml.safe_load((OBS / 'compose.observability.yml').read_text())
    ui = compose['networks']['observability-ui']
    assert ui.get('internal') is not True
    assert ui['driver_opts']['com.docker.network.bridge.enable_ip_masquerade'] == 'false'
    members = {name for name, service in MONITORS.items() if 'observability-ui' in service.get('networks', [])}
    assert members == {'prometheus', 'grafana'}
    for name in members:
        assert all(port.startswith('127.0.0.1:') for port in MONITORS[name]['ports'])
