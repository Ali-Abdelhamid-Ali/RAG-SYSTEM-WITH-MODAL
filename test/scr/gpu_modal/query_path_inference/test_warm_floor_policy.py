"""Production defaults stay warm; cold starts require explicit versioned approval."""
import pytest

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.deployment import server_options


def test_production_keeps_one_warm_l4():
    options = server_options(QueryPathSettings.from_env({}))
    assert (options['min_containers'], options['max_containers'], options['buffer_containers']) == (1, 4, 0)


@pytest.mark.parametrize('value', ['true', 'yes', '1', 'on', 'false'])
def test_old_scale_to_zero_overrides_cannot_lower_production_floor(value):
    with pytest.raises(ValueError):
        server_options(QueryPathSettings.from_env({'RAG_QUERY_ALLOW_SCALE_TO_ZERO': value, 'RAG_QUERY_MIN_CONTAINERS': '0'}))


def test_min0_requires_named_non_serving_profile(monkeypatch):
    monkeypatch.setenv('ASSISTANT_MODAL_PROFILE', 'non-serving-test')
    manifest = load_manifest()
    assert manifest.min_containers == 0
    assert server_options(QueryPathSettings.from_env({}))['min_containers'] == 0


def test_unrecognized_profile_is_refused(monkeypatch):
    monkeypatch.setenv('ASSISTANT_MODAL_PROFILE', 'quiet-production')
    with pytest.raises(ValueError, match='non-serving-test'):
        load_manifest()


@pytest.mark.parametrize('count', [2, 4])
def test_concurrency_changes_require_manifest_review(approved_manifest, count):
    text = approved_manifest.read_text().replace('target_concurrency = 1', f'target_concurrency = {count}').replace('max_concurrency = 1', f'max_concurrency = {count}')
    approved_manifest.write_text(text)
    options = server_options(QueryPathSettings.from_env({}))
    assert options['target_concurrency'] == options['max_concurrency'] == count


def approve_on_demand(path, extra=''):
    text = path.read_text().replace('min_containers = 1', 'min_containers = 0').replace('max_containers = 4', 'max_containers = 1')
    path.write_text(text + '\ncold_start_policy = "min0-snapshot-wake"\ncold_start_approval_version = "cost-1"\n' + extra)


def test_approved_min0_passes_readers_without_legacy_override(approved_manifest):
    approve_on_demand(approved_manifest, 'gpu_fallback = ["L4"]\n')
    settings = QueryPathSettings.from_env({})
    options = server_options(settings)
    assert (options['min_containers'], options['max_containers']) == (0, 1)
    assert options['gpu'] == ['L4']
    assert options['enable_memory_snapshot'] is False


def test_snapshot_contract_requires_explicit_runtime_activation(approved_manifest):
    approve_on_demand(approved_manifest, 'enable_memory_snapshot = true\nenable_gpu_snapshot = true\nsnapshot_policy_version = "clean-1"\n')
    assert load_manifest().plan()['memory_snapshots'] is True
    with pytest.raises(ValueError, match='snapshot'):
        server_options(QueryPathSettings.from_env({}))


def test_unapproved_production_min0_manifest_is_refused(approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace('min_containers = 1', 'min_containers = 0'))
    with pytest.raises(ValueError, match='explicitly approved'):
        QueryPathSettings.from_env({})


def test_approved_fallback_passes_ordered_allocation_candidates_to_server(approved_manifest):
    approve_on_demand(approved_manifest, 'gpu_fallback = ["L4", "L40S"]\n')
    assert load_manifest().plan()['gpu_fallback'] == ['L4', 'L40S']
    options = server_options(QueryPathSettings.from_env({}))
    assert options['gpu'] == ['L4', 'L40S']
    assert options['compute_region'] == options['routing_region'] == 'eu-west'
    assert options['target_concurrency'] == options['max_concurrency'] == 1
    assert options['unauthenticated'] is False


def test_empty_fallback_preserves_single_gpu_sdk_argument():
    assert server_options(QueryPathSettings.from_env({}))['gpu'] == 'L4'


def test_approved_fallback_preserves_warm_max4_linkage_policy(approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text() + '\ncold_start_policy = "min0-snapshot-wake"\n'
        'cold_start_approval_version = "fallback-1"\ngpu_fallback = ["L4", "L40S"]\n')
    options = server_options(QueryPathSettings.from_env({}))
    assert options['gpu'] == ['L4', 'L40S']
    assert (options['min_containers'], options['max_containers'], options['buffer_containers']) == (1, 4, 0)


def test_approved_snapshot_policy_can_activate_landed_lifecycle(approved_manifest):
    approve_on_demand(approved_manifest, 'enable_memory_snapshot = true\nenable_gpu_snapshot = true\nsnapshot_policy_version = "clean-1"\n')
    approved_manifest.write_text(approved_manifest.read_text().replace('memory_snapshot = false', 'memory_snapshot = true'))
    options = server_options(QueryPathSettings.from_env({}))
    assert options['enable_memory_snapshot'] is True
    assert options['experimental_options'] == {'enable_gpu_snapshot': True}
    assert options['min_containers'] == 0
