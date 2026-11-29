"""The override never inherits paid upstream env files or .cache mounts."""
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[3]


def test_rig_uses_repository_fakes_and_isolated_signed_gateway():
    class Loader(yaml.SafeLoader):
        pass
    Loader.add_constructor('!reset',lambda loader,node:loader.construct_sequence(node))
    data = yaml.load((ROOT / 'tools/load/rig/compose.override.yml').read_text(),Loader=Loader)
    services = data['services']
    assert '.cache' not in (ROOT / 'tools/load/rig/compose.override.yml').read_text()
    for name in ('fake-frappe','fake-modal'):
        assert '/app/tools/load:ro' in services[name]['volumes'][0]
        assert services[name]['command'][services[name]['command'].index('--workers')+1] == '1'
    gateway = services['gateway']
    assert gateway['env_file'] == []
    assert gateway['networks'] == ['load-isolated']
    assert data['networks']['load-isolated']['internal'] is True
    for name in ('MEDMO_SERVER_URL','BGE_SERVER_URL','HYBRID_BGE_SERVER_URL','RERANKER_SERVER_URL','GPU_SCALE_URL'):
        assert gateway['environment'][name].startswith('https://fake-modal:8443')
    assert gateway['environment']['GATEWAY_SERVICE_AUTH_MODE'] == 'signed'
    assert gateway['environment']['RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL'] == 'redis://load-replay:6379/0'
