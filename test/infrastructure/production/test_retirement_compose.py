"""The packaged Compose service is opt-in and shares the existing storage."""
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[3]


def test_retirement_profile_uses_existing_storage_and_provider_egress():
    compose = yaml.safe_load((ROOT / 'infrastructure/production/compose.yml').read_text())
    services = compose['services']
    worker, api, dispatcher, library = (services[name] for name in ('retirement', 'api', 'dispatcher', 'library-worker'))
    assert worker['profiles'] == ['retirement']
    assert 'retirement' not in {name for name, service in services.items() if not service.get('profiles')}
    assert worker['image'] == api['image'] and worker['pull_policy'] == 'never'
    assert worker['command'] == ['python', '-m', 'scr.stores.access.retirement_process']
    assert (ROOT / 'scr/stores/access/retirement_process.py').is_file()
    assert worker['networks'] == ['backend', 'egress'] and compose['networks']['backend']['internal'] is True
    assert 'ports' not in worker and 'build' not in worker
    assert set(worker['volumes']) == {
        'rag-app-secrets:/run/rag-secrets:ro',
        'rag-library-originals:/var/lib/raven-library/originals',
        'rag-mobile-images:/var/lib/rag-mobile-images'} <= set(api['volumes'])
    env = worker['environment']
    assert set(worker['volumes']) <= set(dispatcher['volumes'])
    assert env['RAVEN_LIBRARY_ORIGINAL_ROOT'] == api['environment']['RAVEN_LIBRARY_ORIGINAL_ROOT']
    assert env['RAVEN_LIBRARY_ORIGINAL_ROOT'] == dispatcher['environment']['RAVEN_LIBRARY_ORIGINAL_ROOT']
    assert env['RAVEN_LIBRARY_ORIGINAL_ROOT'] == library['environment']['RAVEN_LIBRARY_ORIGINAL_ROOT']
    assert env['ASSISTANT_MOBILE_IMAGE_DIR'] == api['environment']['ASSISTANT_MOBILE_IMAGE_DIR']
    assert env['RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT'] == library['environment']['RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT']
    assert all(env[name] == 'false' for name in ('RAG_TRACE_EXPORT_ENABLED', 'LANGSMITH_TRACING', 'LANGCHAIN_TRACING_V2'))
    assert worker['env_file'] == api['env_file']
    assert worker['restart'] == 'no' and worker['read_only'] is True


def test_originals_init_prepares_exact_semantic_root_as_private_app_directory():
    compose = yaml.safe_load((ROOT / 'infrastructure/production/compose.yml').read_text())
    services = compose['services']
    init, retirement = services['originals-init'], services['retirement']
    path = retirement['environment']['RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT']
    install = init['command'][2].split(' && ', 1)[0].split()
    assert install[:7] == ['install', '-d', '-o', '10001', '-g', '10001', '-m']
    assert install[7] == '0700' and path in install[8:]
    assert 'rag-library-originals:/var/lib/raven-library/originals' in init['volumes']
    assert 'originals-init' not in retirement['depends_on']
