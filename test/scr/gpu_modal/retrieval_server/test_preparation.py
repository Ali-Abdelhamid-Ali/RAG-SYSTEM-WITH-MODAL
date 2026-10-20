import hashlib
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from scr.gpu_modal.retrieval_server import engine, preparation
from scr.gpu_modal.retrieval_server.config import VOLUME


@pytest.mark.parametrize('existing', ['absent', 'verified', 'corrupt'])
def test_prepare_only_pinned_inventory_and_publish_after_verification(tmp_path, monkeypatch, existing):
    root = tmp_path / 'volume' / 'reranker'
    root.parent.mkdir()
    raw = b'synthetic-weight-bytes'
    files = {name: hashlib.sha256(raw).hexdigest() for name in ('model.safetensors', 'config.json', 'tokenizer.json')}
    spec = {'repository': 'synthetic/reviewed-model', 'revision': 'a' * 40, 'files': files}
    monkeypatch.setattr(preparation, 'WEIGHTS_PATH', root)
    monkeypatch.setattr(preparation, 'reranker_spec', lambda: spec)
    monkeypatch.setattr(engine, 'reranker_spec', lambda: spec)
    calls = []
    monkeypatch.setitem(sys.modules, 'modal', SimpleNamespace(Volume=SimpleNamespace(
        from_name=lambda name: SimpleNamespace(commit=lambda: calls.append(('commit', name))))))

    def download(**kwargs):
        calls.append(('download', kwargs))
        target = Path(kwargs['local_dir'])
        target.mkdir()
        for name in files:
            (target / name).write_bytes(raw)
        (target / '.cache').mkdir()
        (target / '.cache' / 'download-metadata').write_text('no request data')

    monkeypatch.setitem(sys.modules, 'huggingface_hub', SimpleNamespace(snapshot_download=download))
    if existing != 'absent':
        root.mkdir()
        for name in files:
            (root / name).write_bytes(raw)
        if existing == 'corrupt':
            (root / 'model.safetensors').write_bytes(b'corrupt')
            with pytest.raises(ValueError): preparation.prepare_weights()
            assert not calls
            return
    preparation.prepare_weights()
    engine.verify_weights(root)
    if existing == 'verified':
        assert not calls
    else:
        assert calls[0][0] == 'download'
        assert calls[0][1]['revision'] == spec['revision']
        assert set(calls[0][1]['allow_patterns']) == set(files)
        assert calls[1] == ('commit', VOLUME)
        assert not root.with_name('.staging-reranker').exists()


def test_prepare_download_tamper_never_publishes(tmp_path, monkeypatch):
    target = tmp_path / 'reranker'
    monkeypatch.setattr(preparation, 'WEIGHTS_PATH', target)
    monkeypatch.setattr(preparation, 'reranker_spec', lambda: {'repository': 'synthetic/model', 'revision': 'a' * 40, 'files': {}})
    monkeypatch.setitem(sys.modules, 'modal', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'huggingface_hub', SimpleNamespace(snapshot_download=lambda **kwargs: Path(kwargs['local_dir']).mkdir()))
    with pytest.raises(ValueError): preparation.prepare_weights()
    assert not target.exists()


def test_preparation_is_separate_cpu_weight_only_function(retrieval_manifest, monkeypatch):
    calls = []

    class App:
        def __init__(self, name):
            assert name == retrieval_manifest.app_name + '-prepare'
        def function(self, **kwargs):
            calls.append(kwargs)
            return lambda _f: SimpleNamespace(remote=lambda: calls.append('remote-no-inputs'))
        def run(self): return nullcontext()

    sdk = SimpleNamespace(App=App, Volume=SimpleNamespace(from_name=lambda name, **kwargs: (name, kwargs)))
    monkeypatch.setitem(sys.modules, 'modal', sdk)
    monkeypatch.setattr(preparation, 'policy_image', lambda *_: 'pinned-image')
    preparation.prepare(retrieval_manifest)
    options = calls[0]
    assert 'gpu' not in options
    assert options['region'] == retrieval_manifest.compute_region
    assert options['max_containers'] == 1
    assert options['volumes'] == {'/weights/reranker': (VOLUME, {'create_if_missing': True})}
    assert options['env']['HF_HUB_OFFLINE'] == '0'
    assert options['include_source'] is options['enable_memory_snapshot'] is False
    assert calls[1] == 'remote-no-inputs'
