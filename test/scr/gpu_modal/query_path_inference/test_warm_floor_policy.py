"""Production min0 is retired; an explicit non-serving profile is required."""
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
