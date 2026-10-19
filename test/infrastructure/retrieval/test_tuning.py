"""CPU tuning verified with deterministic fake models, without torch wheels."""
import asyncio
import math
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from infrastructure.retrieval.models import Engine
from infrastructure.retrieval.scheduler import Scheduler, single_process


class Tokens(dict):
    def sequence_ids(self):
        return [None, 0, None, None, 1, None]

    def to(self, _device):
        return self


class Tokenizer:
    def num_special_tokens_to_add(self, **_kwargs):
        return 4

    def encode(self, value, **_kwargs):
        return [ord(c) for c in value]

    def __call__(self, *_args, **_kwargs):
        return Tokens(input_ids=[1, 120, 2, 2, 120, 2])

    def pad(self, rows, **_kwargs):
        return Tokens(input_ids=[row['input_ids'] for row in rows])


class Tensor:
    def __init__(self, values): self.values = values
    def reshape(self, *_args): return self
    def float(self): return self
    def cpu(self): return self
    def tolist(self): return self.values
    def numel(self): return len(self.values)


def fake_engine():
    engine = Engine.__new__(Engine)
    engine.rerank_tokenizer, engine.rerank_max_length, engine.device = Tokenizer(), 256, 'cpu'
    engine.colbert_linear = None
    engine.torch = SimpleNamespace(inference_mode=nullcontext,
        isfinite=lambda values: SimpleNamespace(all=lambda: all(math.isfinite(v) for v in values.values)),
        sigmoid=lambda values: Tensor([1 / (1 + math.exp(-v)) for v in values.values]))
    batches = []
    def model(**tokens):
        batches.append(tokens['input_ids'])
        return SimpleNamespace(logits=Tensor([sum(row) / 10000 for row in tokens['input_ids']]))
    engine._reranker = model
    return engine, batches


def test_twenty_pairs_use_eight_eight_four_and_keep_sigmoid_order():
    engine, batches = fake_engine()
    documents = ['passage-' + str(index) for index in range(20)]
    result = engine.infer('rerank', documents, 'query')
    assert [len(batch) for batch in batches] == [8, 8, 4]
    assert [row['index'] for row in result] == list(range(20))
    expected = [1 / (1 + math.exp(-sum([1, *map(ord, 'query'), 2, 2, *map(ord, doc), 2]) / 10000)) for doc in documents]
    assert [row['relevance_score'] for row in result] == pytest.approx(expected)
    separate = [engine.infer('rerank', [doc], 'query')[0]['relevance_score'] for doc in documents]
    assert separate == pytest.approx(expected)


def test_query_and_passage_head_tail_fit_combined_256_budget():
    engine, batches = fake_engine()
    engine.infer('rerank', ['B' + 'm' * 1000 + 'Z'], 'A' + 'q' * 1000 + 'Y')
    ids = batches[0][0]
    assert len(ids) == 256
    assert ids[0] == 1 and ids[-1] == 2
    assert all(ord(char) in ids for char in 'AYBZ')
    assert len([n for n in ids if n == ord('q')]) < len([n for n in ids if n == ord('m')])


def test_reranker_loaded_once_on_first_use(monkeypatch):
    import sys

    calls = []
    model = SimpleNamespace(config=SimpleNamespace(num_labels=1))
    model.float = model.eval = lambda: model
    model.to = lambda _device: model
    loader = SimpleNamespace(from_pretrained=lambda *args, **kwargs: (calls.append((args, kwargs)) or model, {}))
    monkeypatch.setitem(sys.modules, 'transformers', SimpleNamespace(AutoModelForSequenceClassification=loader))
    engine, _ = fake_engine()
    engine._reranker, engine._reranker_dir, engine._safe, engine._dtype = None, '/verified/offline', {'local_files_only': True}, 'fp32'
    assert not calls
    assert engine.reranker is engine.reranker is model
    assert len(calls) == 1 and calls[0][1]['local_files_only']


def test_single_process_default_cpu_and_explicit_modes(monkeypatch):
    monkeypatch.delenv('RETRIEVAL_SINGLE_PROCESS', raising=False)
    monkeypatch.setenv('RETRIEVAL_DEVICE', 'cpu')
    assert single_process()
    monkeypatch.setenv('RETRIEVAL_DEVICE', 'cuda:0')
    assert not single_process()
    monkeypatch.setenv('RETRIEVAL_SINGLE_PROCESS', '1')
    assert single_process()
    monkeypatch.setenv('RETRIEVAL_SINGLE_PROCESS', 'invalid')
    with pytest.raises(ValueError): single_process()


def test_shared_worker_never_suspends_and_prioritizes_interactive_between_documents():
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        order = []
        class Lane:
            async def infer(self, _operation, inputs, _query):
                order.append(inputs[0])
                if inputs[0] == 'batch-one':
                    started.set()
                    await release.wait()
                return [{'index': 0}]
            def pause(self): pytest.fail('shared model process suspended')
            def resume(self): pytest.fail('shared model process resumed')
            def close(self): pass
        lane = Lane()
        scheduler = Scheduler(lane, lane)
        await scheduler.start()
        first = asyncio.create_task(scheduler.submit('batch', 'embedding', ['batch-one']))
        await started.wait()
        second = asyncio.create_task(scheduler.submit('batch', 'embedding', ['batch-two']))
        interactive = asyncio.create_task(scheduler.submit('interactive', 'rerank', ['interactive']))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second, interactive)
        assert order == ['batch-one', 'interactive', 'batch-two']
        await scheduler.close()
    asyncio.run(scenario())
