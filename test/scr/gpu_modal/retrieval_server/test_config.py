import builtins
import hashlib
import io
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from scr.gpu_modal import prepare_retrieval
from scr.gpu_modal.gateway.retrieval_policy import cloud_configuration
from scr.gpu_modal.retrieval_server import config
from scr.gpu_modal.retrieval_server.config import read_manifest as load_retrieval_manifest
from scr.gpu_modal.retrieval_server.config import wire_pins


def test_real_model_pins_and_shared_manifest_match_gateway(retrieval_manifest):
    pins = wire_pins()
    assert pins == {'model': 'bge-reranker-v2-m3', 'model_digest': '51bc76d63441742f1add6fe37d31caaf519d91a84b32aad2f8f904cfc41a802d',
                    'tokenizer_digest': '69564b696052886ed0ac63fa393e928384e0f8caada38c1f4864a9bfbf379c15'}
    assert retrieval_manifest.require_ready() == cloud_configuration()
    assert load_retrieval_manifest() == retrieval_manifest


@pytest.mark.parametrize('name', ['bad secret', 'user:password', 'x' * 254])
def test_invalid_image_pull_secret_names_refuse(retrieval_manifest, name):
    with pytest.raises(ValueError, match='Modal Secret name'):
        replace(retrieval_manifest, image_pull_secret=name).validate()


def test_private_registry_requires_pull_secret_but_public_registry_does_not(retrieval_manifest):
    with pytest.raises(ValueError, match='image_pull_secret is required'):
        replace(retrieval_manifest, image_pull_secret='').require_ready()
    public = replace(retrieval_manifest, image_pull_secret='',
                     image_ref='docker.io/university/reranker@sha256:' + retrieval_manifest.image_digest)
    public.require_ready()
    assert public.plan()['image_pull_secret'] == ''


@pytest.mark.parametrize('field,value', [('gpu', 'A100'), ('min_containers', 0), ('max_containers', 3), ('buffer_containers', 1),
    ('target_concurrency', 2), ('max_concurrency', 2), ('max_concurrency', True), ('request_bytes', 262145), ('request_timeout', 0),
    ('startup_timeout', 1801), ('rerank_max_length', 513), ('model_pins_sha256', '0' * 64), ('model_id', 'bge-m3')])
def test_unapproved_limits_refuse(retrieval_manifest, field, value):
    with pytest.raises(ValueError):
        replace(retrieval_manifest, **{field: value}).validate()


@pytest.mark.parametrize('field,value', [('workspace', 'other'), ('data_class', 'unknown'), ('compute_region', 'us-east'),
    ('routing_region', 'us-east'), ('approval_version', 'other'), ('policy_digest', '0' * 64), ('image_digest', ''),
    ('image_ref', 'unpinned'), ('modal_url', 'https://other--reranker.modal.run'), ('modal_url', 'https://university--reranker.modal.run/x'),
    ('modal_url', 'https://user@university--reranker.modal.run'), ('modal_url', 'http://university--reranker.modal.run')])
def test_cloud_approval_changes_refuse(retrieval_manifest, field, value):
    with pytest.raises(ValueError):
        replace(retrieval_manifest, **{field: value}).require_ready()


@pytest.mark.parametrize('gpu,minimum,maximum', [('L4', 1, 2), ('T4', 1, 1), ('L4', 2, 2)])
def test_explicit_bounded_pool_configuration(retrieval_manifest, gpu, minimum, maximum):
    replace(retrieval_manifest, gpu=gpu, min_containers=minimum, max_containers=maximum).require_ready()


@pytest.mark.parametrize('damage', ['missing-pin', 'changed-bytes', 'repinned-model', 'repinned-cloud'])
def test_shared_manifest_tampering_refuses(retrieval_manifest, monkeypatch, damage):
    path = Path(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE'])
    if damage == 'missing-pin':
        monkeypatch.delenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256')
    else:
        value = json.loads(path.read_bytes())
        if damage == 'repinned-cloud':
            value['cloud']['deployment_id'] = 'different'
        else:
            value['reranker']['tokenizer_digest'] = 'a' * 64
        path.write_text(json.dumps(value))
        if damage.startswith('repinned'):
            monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256', hashlib.sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError):
        retrieval_manifest.require_ready()


def test_inventory_changes_are_refused(tmp_path, monkeypatch):
    path = tmp_path / 'pins.json'
    path.write_bytes(config.MODEL_PINS.read_bytes() + b'\n')
    monkeypatch.setattr(config, 'MODEL_PINS', path)
    with pytest.raises(ValueError, match='pins changed'):
        wire_pins()


def test_offline_plan_without_modal_or_ml_import(retrieval_manifest, monkeypatch):
    original = builtins.__import__

    def guarded(name, *args, **kwargs):
        if name.split('.')[0] in {'modal', 'torch', 'transformers', 'huggingface_hub'}:
            pytest.fail('offline plan imported a runtime library')
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', guarded)
    out = io.StringIO()
    assert prepare_retrieval.main(['plan', '--json'], out=out) == 0
    plan = json.loads(out.getvalue())
    assert plan['deployment']['unauthenticated'] is False
    assert plan['deployment']['routes'] == ['/v1/rerank', '/health', '/readyz']
    assert plan['deployment']['max_concurrency'] == 1


def test_incomplete_plan_and_unconfirmed_run_contact_nothing(monkeypatch):
    monkeypatch.delenv('ASSISTANT_MODAL_RETRIEVAL_MANIFEST', raising=False)
    output = io.StringIO()
    assert prepare_retrieval.main(['plan', '--json'], out=output) == 2
    assert json.loads(output.getvalue())['readiness'] == 'approval_required'
    assert prepare_retrieval.main(['run', '--yes'], execute=lambda _: pytest.fail('contacted'), out=io.StringIO()) == 2


def test_run_requires_yes_and_redacts_sdk_errors(retrieval_manifest):
    assert prepare_retrieval.main(['run'], execute=lambda _: pytest.fail('contacted'), out=io.StringIO()) == 2
    calls = []
    assert prepare_retrieval.main(['run', '--yes'], execute=calls.append, out=io.StringIO()) == 0
    assert calls == [retrieval_manifest]
    output = io.StringIO()

    def fails(_manifest):
        raise RuntimeError('synthetic-sensitive-marker')

    assert prepare_retrieval.main(['run', '--yes'], execute=fails, out=output) == 2
    assert 'synthetic-sensitive-marker' not in output.getvalue()


@pytest.mark.parametrize('host,accepted', [
    ('university--university-assistant-reranker-prod-server.eu-west.modal.direct', True),
    ('other--university-assistant-reranker-prod-server.eu-west.modal.direct', False),
    ('university--university-assistant-reranker-prod-server.us-east.modal.direct', False),
    ('university--other-server.eu-west.modal.direct', False),
    ('university--university-assistant-reranker-prod-server.eu-west.modal.direct:443', False),
    ('university--university-assistant-reranker-prod-server.eu-west.modal.direct/', False),
])
def test_retrieval_server_direct_origin_requires_identity_and_shared_pin(retrieval_manifest, monkeypatch, host, accepted):
    url = 'https://' + host
    manifest = replace(retrieval_manifest, modal_url=url)
    path = Path(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE'])
    configuration = json.loads(path.read_bytes())
    configuration['cloud']['reranker_url'] = url
    path.write_text(json.dumps(configuration))
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256', hashlib.sha256(path.read_bytes()).hexdigest())
    if accepted:
        assert manifest.require_ready() == cloud_configuration()
    else:
        with pytest.raises(ValueError):
            manifest.require_ready()
