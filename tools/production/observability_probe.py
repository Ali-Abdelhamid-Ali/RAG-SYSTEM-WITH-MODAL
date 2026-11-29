#!/usr/bin/env python3
"""Run inside api; only fixed labels reach stdout, never response bodies."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import ssl
import sys
import urllib.request

APPS = ('api', 'dispatcher', 'raven-inbox', 'library-worker', 'gateway')


def get(url: str, *, token: str = '', context: ssl.SSLContext | None = None) -> str:
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    request = urllib.request.Request(url, headers=headers)
    # Explicitly ignore proxy env: these endpoints are on Docker's private DNS.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                        urllib.request.HTTPSHandler(context=context))
    with opener.open(request, timeout=5) as response:
        return response.read(8 * 1024 * 1024).decode()


def check() -> None:
    token = Path('/run/observability/metrics.token').read_text().strip()
    for service in APPS:
        addresses = {row[4][0] for row in socket.getaddrinfo(service, 9108, family=socket.AF_INET)}
        if not addresses:
            raise RuntimeError('no application replicas')
        for address in addresses:
            get(f'http://{address}:9108/metrics', token=token)
        print(f'{service}: PASS')
    context = ssl.create_default_context(cafile=os.environ['SSL_CERT_FILE'])
    get('https://gateway:8443/metrics', context=context)
    for label, url in (
        ('prometheus', 'http://prometheus:9090/-/ready'),
        ('grafana', 'http://grafana:3000/api/health'),
        ('loki', 'http://loki:3100/ready'),
        ('tempo', 'http://tempo:3200/ready'),
        ('otel-collector', 'http://otel-collector:13133/'),
        ('alloy', 'http://alloy:12345/-/ready'),
    ):
        payload = get(url)
        if label == 'grafana' and json.loads(payload).get('database') != 'ok':
            raise RuntimeError('Grafana database unavailable')
        print(f'{label}: PASS')
    for service, port, metric in (
        ('mysqld-exporter', 9104, 'mysql_up 1'),
        ('redis-exporter', 9121, 'redis_up 1'),
        ('replay-exporter', 9121, 'redis_up 1'),
    ):
        if metric not in get(f'http://{service}:{port}/metrics').splitlines():
            raise RuntimeError('exporter cannot reach its database')
        print(f'{service}: PASS')
    targets = json.loads(get('http://prometheus:9090/api/v1/targets'))['data']['activeTargets']
    expected = set(APPS) | {'gateway-native', 'qdrant', 'mysqld', 'redis', 'otel-collector',
                            'prometheus', 'loki', 'tempo', 'alloy'}
    if expected - {target['labels']['job'] for target in targets}:
        raise RuntimeError('expected scrape job missing')
    if any(target['health'] != 'up' for target in targets):
        raise RuntimeError('scrape target unavailable')
    groups = json.loads(get('http://prometheus:9090/api/v1/rules'))['data']['groups']
    if not groups or any(rule.get('health') != 'ok' for group in groups for rule in group['rules']):
        raise RuntimeError('recording/alert rule evaluation failed')
    print('scrapes/rules/qdrant: PASS')


def main() -> int:
    try:
        check()
    except Exception:
        print('probe: FAIL', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
