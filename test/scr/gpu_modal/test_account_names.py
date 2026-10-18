import json
from pathlib import Path

from scr.gpu_modal import account_names as names
from scr.gpu_modal.manifest import load_manifest


def test_names_follow_manifest_and_only_generation_is_deployed():
    assert names.SERVING_APPS == (load_manifest().app_name,)
    assert names.ENDPOINT_VARIABLES == {'MEDMO_SERVER_URL': load_manifest().app_name}
    assert names.ENDPOINT_ROUTES == {'MEDMO_SERVER_URL': '/v1/chat/completions'}
    assert names.VOLUMES == ('medmo-model',)
    assert names.AUXILIARY_APPS == ()
    assert names.VOLUME_FOLDERS == {'medmo-model': ('MedMO-8B-FP8',)}


def test_medmo_files_are_all_content_pinned():
    root = Path(__file__).resolve().parents[3]
    manifest = json.loads((root / 'scr/gpu_modal/query_path_inference/medmo_content_manifest.json').read_text())
    assert set(names.VOLUME_FILES[('medmo-model', 'MedMO-8B-FP8')]) == set(manifest['expected_files'])
    assert set(names.VOLUME_FILES) == {('medmo-model', 'MedMO-8B-FP8')}


def test_legacy_account_generic_production_app_is_retired():
    assert 'rag-query-path-inference' in names.RETIRED_APPS
    assert names.UNSERVED_PATHS['rag-models']['source/bge-m3'] == 'local retrieval only'
