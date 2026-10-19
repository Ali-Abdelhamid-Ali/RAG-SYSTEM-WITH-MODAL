"""Offline safetensors inference with tiny random XLM-R models, never Hub files."""
from __future__ import annotations

import builtins
import hashlib
import json
from pathlib import Path

import pytest

from infrastructure.retrieval.models import PINS, REVIEWED_PINS, Engine, verify_models
from test.infrastructure.retrieval.test_server import manifest


def write_manifest(root):
    models = {}
    for name, (repository, revision) in PINS.items():
        files = {p.relative_to(root / name).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in (root / name).rglob('*') if p.is_file()}
        models[name] = {'repository': repository, 'revision': revision, 'files': files}
    raw = json.dumps({'format': 'rag-retrieval-models/1', 'models': models}).encode()
    (root / 'manifest.json').write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def synthetic_models(tmp_path):
    torch = pytest.importorskip('torch', reason='shared Python 3.12 environment has no torch; synthetic inference requires the CPU runtime')
    from safetensors.torch import save_file
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace
    from tokenizers.processors import RobertaProcessing
    from transformers import PreTrainedTokenizerFast, XLMRobertaConfig, XLMRobertaForSequenceClassification, XLMRobertaModel

    torch.manual_seed(42)
    config = XLMRobertaConfig(vocab_size=12, hidden_size=16, intermediate_size=24, num_hidden_layers=1,
                             num_attention_heads=2, max_position_embeddings=514, type_vocab_size=1,
                             num_labels=1, bos_token_id=0, pad_token_id=1, eos_token_id=2,
                             hidden_dropout_prob=0, attention_probs_dropout_prob=0)
    vocab = {'<s>': 0, '<pad>': 1, '</s>': 2, '<unk>': 3, '<mask>': 4,
             'hello': 5, 'world': 6, 'document': 7, 'query': 8, 'synthetic': 9, 'a': 10, 'b': 11}
    backend = Tokenizer(WordLevel(vocab, unk_token='<unk>'))
    backend.pre_tokenizer = Whitespace()
    backend.post_processor = RobertaProcessing(('</s>', 2), ('<s>', 0))
    tokenizer = PreTrainedTokenizerFast(tokenizer_object=backend, bos_token='<s>', eos_token='</s>',
                                      pad_token='<pad>', unk_token='<unk>', mask_token='<mask>',
                                      model_input_names=['input_ids', 'attention_mask'])
    for name, model in [('bge-m3', XLMRobertaModel(config)), ('bge-reranker-v2-m3', XLMRobertaForSequenceClassification(config))]:
        directory = tmp_path / name
        model.save_pretrained(directory, safe_serialization=True)
        tokenizer.save_pretrained(directory)
    for name, size in [('sparse_linear', 1), ('colbert_linear', 16)]:
        save_file({'weight': (torch.randn(size, 16) * .01).half(), 'bias': torch.ones(size).half()},
                  str(tmp_path / 'bge-m3' / f'{name}.safetensors'), metadata={'format': 'pt'})
    return tmp_path, write_manifest(tmp_path)


@pytest.fixture
def engine(synthetic_models, monkeypatch):
    import torch

    def refuse_pickle(*args, **kwargs):
        pytest.fail('runtime attempted torch.load (pickle)')

    monkeypatch.setattr(torch, 'load', refuse_pickle)
    return Engine(*synthetic_models)


def test_dense_cls_normalized_and_sparse_max_pool_match_bge(engine):
    torch = engine.torch
    text = 'hello world hello mystery'
    row = engine.infer('embedding', [text])[0]
    tokens = engine.tokenizer([text], return_tensors='pt')
    with torch.inference_mode():
        hidden = engine.embedding(**tokens).last_hidden_state
        expected_dense = torch.nn.functional.normalize(hidden[0, 0], dim=0)
        raw_weights = torch.relu(engine.sparse_linear(hidden))[0, :, 0].tolist()
    assert row['embedding'] == pytest.approx(expected_dense.tolist())
    assert sum(x * x for x in row['embedding']) == pytest.approx(1.0, abs=1e-6)
    expected = {}
    for token_id, weight in zip(tokens['input_ids'][0].tolist(), raw_weights, strict=True):
        if token_id not in engine.special_ids and weight > 0:
            expected[token_id] = max(expected.get(token_id, 0), weight)
    sparse = row['sparse_embedding']
    assert sparse['indices'] == sorted(expected)
    assert sparse['values'] == pytest.approx([expected[k] for k in sorted(expected)])
    assert set(sparse['indices']).isdisjoint(engine.special_ids)
    assert sparse['indices'].count(5) == 1  # repeated hello is max-pooled
    assert 'colbert_vectors' not in row
    assert engine.colbert_linear is None
    assert next(engine.embedding.parameters()).dtype == torch.float32
    assert engine.sparse_linear.weight.dtype == torch.float32


def test_sparse_relu_and_special_only_inputs(engine):
    torch = engine.torch
    with torch.no_grad():
        engine.sparse_linear.weight.zero_()
        engine.sparse_linear.bias.fill_(-1)
    assert engine.infer('embedding', ['hello'])[0]['sparse_embedding'] == {'indices': [], 'values': []}
    with torch.no_grad():
        engine.sparse_linear.bias.fill_(2)
    rows = engine.infer('embedding', ['mystery', 'hello hello world'])
    assert rows[0]['sparse_embedding'] == {'indices': [], 'values': []}
    assert rows[1]['sparse_embedding'] == {'indices': [5, 6], 'values': [2, 2]}
    assert [row['index'] for row in rows] == [0, 1]


def test_reranker_sigmoid_preserves_document_order_and_singleton(engine):
    torch = engine.torch
    documents = ['hello world', 'document']
    tokens = engine.rerank_tokenizer([['query', d] for d in documents], padding=True, return_tensors='pt')
    with torch.inference_mode():
        expected = torch.sigmoid(engine.reranker(**tokens).logits.reshape(-1)).tolist()
    scores = engine.infer('rerank', documents, 'query')
    assert [row['index'] for row in scores] == [0, 1]
    assert [row['relevance_score'] for row in scores] == pytest.approx(expected)
    assert all(0 <= row['relevance_score'] <= 1 for row in scores)
    assert len(engine.infer('rerank', ['document'], 'query')) == 1


def test_colbert_opt_in_and_disabled_refusal(engine, synthetic_models):
    with pytest.raises(ValueError, match='colbert unavailable'):
        engine.infer('embedding', ['hello'], return_colbert=True)
    enabled = Engine(*synthetic_models, enable_colbert=True)
    row = enabled.infer('embedding', ['hello world'], return_colbert=True)[0]
    assert len(row['colbert_vectors']) == 3  # two tokens + EOS, no CLS
    for vector in row['colbert_vectors']:
        assert len(vector) == 16
        assert sum(x * x for x in vector) == pytest.approx(1, abs=1e-6)


def test_dynamic_int8_is_explicit_and_keeps_both_inference_paths(synthetic_models, monkeypatch):
    import torch

    monkeypatch.setattr(torch, 'load', lambda *a, **k: pytest.fail('pickle loaded'))
    quantized = Engine(*synthetic_models, dtype='int8')
    assert any(isinstance(layer, torch.ao.nn.quantized.dynamic.Linear) for layer in quantized.embedding.modules())
    assert any(isinstance(layer, torch.ao.nn.quantized.dynamic.Linear) for layer in quantized.reranker.modules())
    assert len(quantized.infer('embedding', ['hello'])[0]['embedding']) == 16
    assert 0 <= quantized.infer('rerank', ['document'], 'query')[0]['relevance_score'] <= 1
    with pytest.raises(ValueError, match='CPU only'):
        Engine(*synthetic_models, dtype='int8', device='cuda:0')


@pytest.mark.parametrize('head', ['sparse_linear', 'colbert_linear'])
def test_invalid_head_shape_refuses_startup(synthetic_models, head):
    import torch
    from safetensors.torch import save_file

    root, _ = synthetic_models
    save_file({'weight': torch.zeros(1, 2), 'bias': torch.zeros(1)}, str(root / 'bge-m3' / f'{head}.safetensors'))
    with pytest.raises(ValueError, match='invalid model head'):
        Engine(root, write_manifest(root), enable_colbert=True)


def test_incomplete_backbone_refuses_random_weight_fallback(synthetic_models):
    from safetensors.torch import load_file, save_file

    root, _ = synthetic_models
    path = root / 'bge-m3/model.safetensors'
    weights = load_file(str(path))
    weights.pop('embeddings.word_embeddings.weight')
    save_file(weights, str(path), metadata={'format': 'pt'})
    with pytest.raises(ValueError, match='incomplete model weights'):
        Engine(root, write_manifest(root))


def test_long_text_truncated_to_512_tokens_and_unknown_operation_refused(engine):
    assert len(engine.infer('embedding', ['hello ' * 600])[0]['embedding']) == 16
    with pytest.raises(ValueError, match='unsupported inference operation'):
        engine.infer('chat', ['hello'])


def test_nonfinite_outputs_refused(engine):
    torch = engine.torch
    with torch.no_grad():
        engine.sparse_linear.bias.fill_(float('nan'))
    with pytest.raises(ValueError, match='invalid embedding output'):
        engine.infer('embedding', ['hello'])
    with torch.no_grad():
        engine.reranker.classifier.out_proj.bias.fill_(float('inf'))
    with pytest.raises(ValueError, match='invalid reranker output'):
        engine.infer('rerank', ['document'], 'query')


@pytest.mark.parametrize('suffix', ['.bin', '.pt', '.pth', '.pkl', '.pickle', '.BIN', '.PT', '.py'])
@pytest.mark.parametrize('location', ['', 'bge-m3', 'unreviewed/nested'])
def test_pickle_and_code_forbidden_anywhere_in_root(tmp_path, suffix, location):
    digest = manifest(tmp_path)
    directory = tmp_path / location
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ('artifact' + suffix)).write_bytes(b'not loaded')
    with pytest.raises(ValueError, match='unsafe model artifact'):
        verify_models(tmp_path, digest)


@pytest.mark.parametrize('damage', ['missing-head', 'root-extra', 'directory-extra', 'manifest-symlink', 'directory-symlink', 'extra-model', 'traversal', 'absolute', 'wrong-format', 'missing-model'])
def test_manifest_refusals(tmp_path, damage):
    digest = manifest(tmp_path)
    path = tmp_path / 'manifest.json'
    value = json.loads(path.read_bytes())
    if damage == 'missing-head':
        (tmp_path / 'bge-m3/sparse_linear.safetensors').unlink()
    elif damage == 'root-extra':
        (tmp_path / 'unreviewed.json').write_text('{}')
    elif damage == 'directory-extra':
        (tmp_path / 'unreviewed').mkdir()
    elif damage == 'manifest-symlink':
        target = tmp_path.parent / (tmp_path.name + '-manifest.json')
        path.rename(target)
        path.symlink_to(target)
    elif damage == 'directory-symlink':
        target = tmp_path.parent / (tmp_path.name + '-model')
        (tmp_path / 'bge-m3').rename(target)
        (tmp_path / 'bge-m3').symlink_to(target, target_is_directory=True)
    else:
        if damage == 'extra-model':
            value['models']['unreviewed'] = {}
        elif damage in {'traversal', 'absolute'}:
            value['models']['bge-m3']['files']['../escape' if damage == 'traversal' else '/escape'] = 'a' * 64
        elif damage == 'wrong-format':
            value['format'] = 'unreviewed'
        else:
            value['models'].pop('bge-m3')
        path.write_text(json.dumps(value))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        verify_models(tmp_path, digest)


def test_bad_manifest_refuses_before_optional_libraries_imported(tmp_path, monkeypatch):
    manifest(tmp_path)
    original = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name.split('.')[0] in {'torch', 'transformers', 'safetensors', 'FlagEmbedding'}:
            pytest.fail('ML library imported before verification')
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', guarded_import)
    with pytest.raises(ValueError, match='manifest digest mismatch'):
        Engine(tmp_path, '0' * 64)


def test_reviewed_release_pins_and_pickle_runtime_absent():
    assert REVIEWED_PINS['manifest_sha256'] == '28879ae3c86a860044c173c389d1f656fe14f0850362eb2ee05cb2f6087c73cd'
    files = REVIEWED_PINS['models']['bge-m3']['files']
    assert files['model.safetensors'] == '993b2248881724788dcab8c644a91dfd63584b6e5604ff2037cb5541e1e38e7e'
    assert files['colbert_linear.safetensors'] == '54ba4b81b391b1c1cc5d83dfa02fa759926805b515c23a01b74958ff0381a846'
    assert files['sparse_linear.safetensors'] == 'ab8c9d57e2f2546418d5729a073764ab35e3f5c559c4346913651db32d9980d3'
    source = Path('infrastructure/retrieval/models.py').read_text()
    requirements = Path('infrastructure/retrieval/requirements-input.txt').read_text()
    assert 'FlagEmbedding' not in source + requirements
    assert 'torch.load(' not in source


def test_symlinked_model_root_refused(tmp_path):
    directory = tmp_path / 'models'
    directory.mkdir()
    digest = manifest(directory)
    linked = tmp_path / 'linked'
    linked.symlink_to(directory, target_is_directory=True)
    with pytest.raises(ValueError, match='unsafe model artifact'):
        verify_models(linked, digest)
