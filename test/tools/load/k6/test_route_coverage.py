"""Bidirectional coverage of the actual application schema, method AND path."""
import json
from pathlib import Path

from scr.main import create_app

SUITE = Path(__file__).resolve().parents[4] / 'tools/load/k6'


def test_route_coverage(monkeypatch):
    monkeypatch.setenv('ASSISTANT_MOBILE_API_ENABLED', 'true')
    monkeypatch.setenv('LEGACY_BRIDGE_ROUTES_ENABLED', 'false')
    schema = create_app().openapi()
    actual = {(method.upper(), path) for path, methods in schema['paths'].items() for method in methods if method in {'get','post','put','patch','delete','options','head'}}
    rows = json.loads((SUITE / 'coverage.json').read_text())['operations']
    declared = {(r['method'], r['path']) for r in rows}
    assert len(rows) == len(declared), 'duplicate operations'
    assert len(actual) >= 35, 'vacuous OpenAPI schema'
    assert declared == actual, f'missing={actual-declared}; stale={declared-actual}'
    for row in rows:
        assert row['status'] in {'covered', 'excluded'}
        if row['status'] == 'excluded':
            assert len(row.get('reason', '')) >= 25
        else:
            assert (SUITE / 'scenarios' / (row['scenario'] + '.js')).is_file()
            assert (SUITE / row['journey']).is_file()
            assert row['scenario'] == 'contract-all'
