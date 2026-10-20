import builtins
import hashlib
import math
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from infrastructure.retrieval.models import Engine as LocalEngine
from scr.gpu_modal.retrieval_server import engine as module
from scr.gpu_modal.retrieval_server.engine import Engine, verify_weights


@pytest.fixture
def weights(tmp_path, monkeypatch):
    root = tmp_path / 'weights'
    root.mkdir()
    files = {}
    for name in ('config.json', 'tokenizer.json', 'tokenizer_config.json', 'special_tokens_map.json', 'model.safetensors'):
        raw = b'synthetic-artifact'
        (root / name).write_bytes(raw)
        files[name] = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(module, 'reranker_spec', lambda: {'files': files})
    return root


@pytest.mark.parametrize('damage', ['changed', 'missing', 'extra-pickle', 'extra-code', 'extra-dir', 'symlink', 'root-symlink'])
def test_artifact_inventory_refuses_before_ml_import(weights, monkeypatch, damage):
    if damage == 'changed':
        (weights / 'model.safetensors').write_bytes(b'changed')
    elif damage == 'missing':
        (weights / 'tokenizer.json').unlink()
    elif damage == 'extra-pickle':
        (weights / 'pytorch_model.bin').write_bytes(b'pickle')
    elif damage == 'extra-code':
        (weights / 'model.py').write_text('unreviewed')
    elif damage == 'extra-dir':
        (weights / 'empty').mkdir()
    elif damage == 'symlink':
        (weights / 'config.json').unlink()
        (weights / 'config.json').symlink_to(weights / 'tokenizer.json')
    else:
        linked = weights.with_name('linked')
        linked.symlink_to(weights, target_is_directory=True)
        weights = linked
    original = builtins.__import__

    def guarded(name, *args, **kwargs):
        if name.split('.')[0] in {'torch', 'transformers'}:
            pytest.fail('ML imported before inventory verification')
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', guarded)
    with pytest.raises(ValueError):
        Engine(weights, 256)


def test_complete_verified_inventory(weights):
    verify_weights(weights)


class Tokens(dict):
    def to(self, _device):
        return self


class Template(dict):
    def __init__(self):
        super().__init__(input_ids=[0, 10, 2, 2, 11, 2])

    def sequence_ids(self):
        return [None, 0, None, None, 1, None]


class Tokenizer:
    def num_special_tokens_to_add(self, **_kwargs): return 4
    def encode(self, text, **_kwargs): return list(text.encode())
    def __call__(self, *_args, **_kwargs): return Template()
    def pad(self, pairs, **_kwargs):
        return Tokens(input_ids=[pair['input_ids'] for pair in pairs])


class Vector:
    def __init__(self, values): self.values = values
    def reshape(self, *_args): return self
    def float(self): return self
    def cpu(self): return self
    def tolist(self): return self.values
    def numel(self): return len(self.values)


class Torch:
    inference_mode = staticmethod(nullcontext)

    @staticmethod
    def isfinite(logits):
        return SimpleNamespace(all=lambda: all(math.isfinite(v) for v in logits.values))

    @staticmethod
    def sigmoid(logits):
        return Vector([1 / (1 + math.exp(-v)) for v in logits.values])


class Model:
    def __init__(self): self.sizes = []
    def __call__(self, input_ids):
        self.sizes.append(len(input_ids))
        return SimpleNamespace(logits=Vector([sum(row) / 10000 for row in input_ids]))


def engines():
    cloud, local = object.__new__(Engine), object.__new__(LocalEngine)
    cloud.tokenizer = local.rerank_tokenizer = Tokenizer()
    cloud.max_length = local.rerank_max_length = 256
    cloud.torch = local.torch = Torch()
    cloud.model = local._reranker = Model()
    local.device = 'cpu'
    return cloud, local


@pytest.mark.parametrize('query,documents', [('short', ['one', 'two']), ('q' * 800 + 'ENDQUERY', ['d' * 1000 + 'ENDPASSAGE']),
    ('short', ['long' * 500] * 20)])
def test_tokenization_and_scores_equal_local_policy(query, documents):
    cloud, local = engines()
    actual = cloud.tokens(query, documents)
    assert actual == local._rerank_tokens(query, documents)
    assert all(len(row) <= 256 for row in actual['input_ids'])
    assert cloud.infer(query, documents) == local.infer('rerank', documents, query)
    if len(documents) == 20:
        assert cloud.model.sizes == [8, 8, 4, 8, 8, 4]


def test_nonfinite_engine_logits_refused():
    cloud, _local = engines()
    cloud.model = lambda **_kwargs: SimpleNamespace(logits=Vector([float('nan')]))
    with pytest.raises(ValueError, match='invalid reranker output'):
        cloud.infer('synthetic query', ['synthetic document'])


@pytest.mark.parametrize('incomplete', [False, True])
def test_loading_is_cuda_safetensors_only_offline_and_reranker_only(weights, monkeypatch, incomplete):
    import sys

    calls = []
    model = SimpleNamespace(config=SimpleNamespace(num_labels=1))
    model.float = model.eval = lambda: model
    model.to = lambda device: calls.append(('device', device)) or model

    def tokenizer(path, **kwargs):
        calls.append(('tokenizer', path, kwargs))
        return object()

    def load(path, **kwargs):
        calls.append(('model', path, kwargs))
        return model, {'missing_keys': ['weight'] if incomplete else []}

    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: True)))
    monkeypatch.setitem(sys.modules, 'transformers', SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=tokenizer),
        AutoModelForSequenceClassification=SimpleNamespace(from_pretrained=load)))
    monkeypatch.setitem(sys.modules, 'transformers.utils', SimpleNamespace(logging=SimpleNamespace(set_verbosity_error=lambda: None)))
    if incomplete:
        with pytest.raises(ValueError, match='incomplete reranker weights'): Engine(weights, 256)
        assert all(call[0] != 'device' for call in calls)
    else:
        Engine(weights, 256)
        assert calls[-1] == ('device', 'cuda:0')
    model_call = next(call for call in calls if call[0] == 'model')
    assert model_call[2] == {'local_files_only': True, 'trust_remote_code': False, 'use_safetensors': True, 'output_loading_info': True}
