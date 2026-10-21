"""Cold-start evidence is external, metadata-only and never invents timings."""
import json
import stat

import pytest

from scr.gpu_modal import prepare2_coldstart as coldstart
from scr.gpu_modal.manifest import load_manifest


def observation():
    manifest = load_manifest()
    return {'schema': coldstart.SCHEMA, 'deployment_id': manifest.deployment_id,
        'runtime_image_digest': manifest.runtime_image_digest, 'memory_snapshot': manifest.memory_snapshot,
        'snapshot_observation': 'disabled', 'events_ms': dict(zip(coldstart.EVENTS,
            (1000, 101000, 105000, 125000, 127000, 129000, 130000), strict=True))}


def test_separates_capacity_boot_engine_and_first_token(tmp_path):
    timeline, output = tmp_path / 'timeline.json', tmp_path / 'evidence.json'
    timeline.write_text(json.dumps(observation()))
    result = coldstart.record(timeline, output, load_manifest(), repository=tmp_path / 'repo')
    assert result['seconds'] == {'capacity_wait': 100, 'container_boot': 4, 'restore_or_weights_load': 20,
        'transport_ready': 2, 'cold_to_ready': 126, 'ready_to_generation': 2, 'first_token': 1}
    assert result['platform_verified_by_helper'] is False and result['complete'] is True
    assert json.loads(output.read_text()) == result
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        coldstart.record(timeline, output, load_manifest(), repository=tmp_path / 'repo')


@pytest.mark.parametrize('generation_sent', [129000, None])
def test_missing_first_token_remains_null(generation_sent):
    value = observation()
    value['events_ms'].update(generation_sent=generation_sent, first_token=None)
    result = coldstart.summarize(value, load_manifest())
    assert result['complete'] is False and result['seconds']['first_token'] is None


@pytest.mark.parametrize('damage', ['extra', 'identity', 'pin', 'snapshot', 'boolean', 'missing', 'nan', 'infinity', 'negative', 'reversed', 'send'])
def test_invalid_observations_are_refused(damage):
    value = observation()
    if damage == 'extra':
        value['prompt'] = 'synthetic-private-canary'
    elif damage == 'identity':
        value['deployment_id'] = 'other'
    elif damage == 'pin':
        value['runtime_image_digest'] = 'a' * 64
    elif damage == 'snapshot':
        value['snapshot_observation'] = 'restored'
    elif damage == 'boolean':
        value['memory_snapshot'] = 0
    elif damage == 'missing':
        value['events_ms'].pop('allocated')
    elif damage == 'send':
        value['events_ms']['generation_sent'] = None
    else:
        value['events_ms']['init_started'] = {'nan': float('nan'), 'infinity': float('inf'), 'negative': -1, 'reversed': 2}[damage]
    with pytest.raises(ValueError):
        coldstart.summarize(value, load_manifest())


@pytest.mark.parametrize('position', ['input', 'output', 'symlink'])
def test_evidence_and_inputs_cannot_resolve_into_repository(tmp_path, position):
    repo = tmp_path / 'repo'
    repo.mkdir()
    timeline, output = tmp_path / 'timeline.json', tmp_path / 'evidence.json'
    if position == 'input':
        timeline = repo / 'timeline.json'
    elif position == 'output':
        output = repo / 'evidence.json'
    else:
        link = tmp_path / 'link'
        link.symlink_to(repo, target_is_directory=True)
        output = link / 'evidence.json'
    timeline.write_text(json.dumps(observation()))
    with pytest.raises(ValueError, match='outside'):
        coldstart.record(timeline, output, load_manifest(), repository=repo)
    assert not output.exists()


def test_no_raw_input_or_exception_echo(tmp_path):
    timeline = tmp_path / 'input.json'
    timeline.write_text('synthetic-private-canary' * 1000)
    with pytest.raises(ValueError) as error:
        coldstart.record(timeline, tmp_path / 'output', load_manifest(), repository=tmp_path / 'repo')
    assert 'synthetic-private-canary' not in str(error.value)


@pytest.mark.parametrize('mode', ['captured', 'restored', 'unconfirmed'])
def test_enabled_snapshot_observation(approved_manifest, mode):
    approved_manifest.write_text(approved_manifest.read_text().replace('memory_snapshot = false', 'memory_snapshot = true'))
    value = observation()
    value['snapshot_observation'] = mode
    assert coldstart.summarize(value, load_manifest())['snapshot_observation'] == mode
