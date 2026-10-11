from __future__ import annotations

import json

import pytest

from scr.gpu_modal.shared.model_files import validate_model_artifacts


def test_model_artifacts_accepts_a_complete_single_weight_checkpoint(tmp_path) -> None:
    (tmp_path / "config.json").write_text(json.dumps({"model_type": "test"}))
    (tmp_path / "model.safetensors").write_bytes(b"weights")

    validate_model_artifacts(tmp_path)


def test_model_artifacts_rejects_missing_indexed_shard_and_path_escape(tmp_path) -> None:
    (tmp_path / "config.json").write_text('{"model_type":"test"}')
    (tmp_path / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {"x": "../outside"}}))

    with pytest.raises(RuntimeError, match="incomplete"):
        validate_model_artifacts(tmp_path)


@pytest.mark.parametrize('indexed', [False, True])
def test_model_artifacts_rejects_weight_symlink_escape(tmp_path, indexed):
    root = tmp_path / 'model'
    root.mkdir()
    (root / 'config.json').write_text('{"model_type":"test"}')
    outside = tmp_path / 'external.safetensors'
    outside.write_bytes(b'nonempty')
    (root / 'model.safetensors').symlink_to(outside)
    if indexed:
        (root / 'model.safetensors.index.json').write_text(json.dumps({'weight_map': {'tensor': 'model.safetensors'}}))
    with pytest.raises(RuntimeError, match='outside the model directory'):
        validate_model_artifacts(root)


@pytest.mark.parametrize('indexed', [False, True])
def test_model_artifacts_accepts_internal_weight_symlink(tmp_path, indexed):
    (tmp_path / 'config.json').write_text('{"model_type":"test"}')
    nested = tmp_path / 'weights'
    nested.mkdir()
    (nested / 'actual').write_bytes(b'weights')
    (tmp_path / 'model.safetensors').symlink_to(nested / 'actual')
    if indexed:
        (tmp_path / 'model.safetensors.index.json').write_text(json.dumps({'weight_map': {'tensor': 'model.safetensors'}}))
    validate_model_artifacts(tmp_path)


def test_model_artifacts_rejects_directory_named_like_unindexed_weight(tmp_path):
    (tmp_path / 'config.json').write_text('{"model_type":"test"}')
    (tmp_path / 'model.safetensors').mkdir()
    with pytest.raises(RuntimeError, match='No complete model weight files'):
        validate_model_artifacts(tmp_path)


def test_model_artifacts_rejects_missing_indexed_shard_with_valid_config(tmp_path):
    (tmp_path / 'config.json').write_text('{"model_type":"test"}')
    (tmp_path / 'model.safetensors.index.json').write_text(json.dumps({'weight_map': {'tensor': 'missing.safetensors'}}))
    with pytest.raises(RuntimeError, match='Missing or empty weight shard'):
        validate_model_artifacts(tmp_path)


def test_content_manifest_checks_bytes_and_timeout_without_loading_models(tmp_path):
    import hashlib, json
    from scr.gpu_modal.shared.model_files import verify_model_content
    root = tmp_path / 'weights'; root.mkdir(); (root/'shard.bin').write_bytes(b'abc')
    manifest = tmp_path/'expected.json'
    manifest.write_text(json.dumps({'repository':'publisher/model','revision':'a'*40,'expected_files':{'shard.bin':{'size':3,'sha256':hashlib.sha256(b'abc').hexdigest()}}}))
    pin = hashlib.sha256(manifest.read_bytes()).hexdigest()
    result = verify_model_content(root, manifest, expected_sha256=pin, deadline=10, clock=lambda: 0)
    assert result['files_verified'] == 1 and result['bytes_verified'] == 3
    (root/'shard.bin').write_bytes(b'bad')
    with pytest.raises(RuntimeError, match='content verification'):
        verify_model_content(root, manifest, expected_sha256=pin, deadline=10, clock=lambda: 0)
    with pytest.raises(RuntimeError, match='content verification'):
        verify_model_content(root, manifest, expected_sha256=pin, deadline=10, clock=lambda: 10)


def test_content_manifest_rejects_symlink_and_wrong_pin(tmp_path):
    import hashlib, json
    from scr.gpu_modal.shared.model_files import verify_model_content
    root=tmp_path/'weights'; root.mkdir(); outside=tmp_path/'secret'; outside.write_bytes(b'abc')
    (root/'shard.bin').symlink_to(outside)
    manifest=tmp_path/'expected.json'; manifest.write_text(json.dumps({'repository':'publisher/model','revision':'a'*40,'expected_files':{'shard.bin':{'size':3,'sha256':hashlib.sha256(b'abc').hexdigest()}}}))
    for pin in ['0'*64,hashlib.sha256(manifest.read_bytes()).hexdigest()]:
        with pytest.raises(RuntimeError, match='content verification'):
            verify_model_content(root,manifest,expected_sha256=pin,deadline=10,clock=lambda:0)


@pytest.mark.parametrize('invalid', ['duplicate', 'fifo', 'root_symlink', 'zero_size'])
def test_content_manifest_rejects_ambiguous_or_nonregular_inputs(tmp_path, invalid):
    import hashlib,json,os
    from scr.gpu_modal.shared.model_files import verify_model_content
    root=tmp_path/'weights';root.mkdir();target=root/'shard.bin';target.write_bytes(b'abc')
    record={'size':3,'sha256':hashlib.sha256(b'abc').hexdigest()}
    data={'repository':'publisher/model','revision':'a'*40,'expected_files':{'shard.bin':record}}
    if invalid=='fifo':target.unlink();os.mkfifo(target)
    if invalid=='root_symlink':
        link=tmp_path/'link';link.symlink_to(root,target_is_directory=True);root=link
    if invalid=='zero_size':record['size']=0;target.write_bytes(b'')
    payload=json.dumps(data)
    if invalid=='duplicate':payload=payload.replace('"size": 3','"size": 3, "size": 3')
    manifest=tmp_path/'expected.json';manifest.write_text(payload)
    with pytest.raises(RuntimeError,match='content verification'):
        verify_model_content(root,manifest,expected_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),deadline=10,clock=lambda:0)
