"""The runner's manifest controls both relevance decisions; no remote I/O."""
import json
from types import SimpleNamespace

import pytest

from scr.stores.library import v2_runtime
from scr.stores.library.tuple_schema import RetrievalRefused
from test.scr.v2_support import pins


@pytest.mark.parametrize('relevance', [{}, {'min_dense_score': '0.6', 'min_rerank_score': '0.75'},
                                    None, {'unknown': 1}, {'min_rerank_score': True}, {'min_dense_score': 'nan'},
                                    {'min_dense_score': 'wrong'}])
def test_retrieval_manifest_wires_cutoffs_and_refuses_invalid_policy(tmp_path, monkeypatch, relevance):
    configuration = {'embedding': {'model': 'bge-m3', 'model_digest': pins().embedding_digest, 'tokenizer_digest': 'a' * 64},
        'reranker': {'model': 'bge-reranker-v2-m3', 'model_digest': pins().reranker_digest, 'tokenizer_digest': 'b' * 64},
        'approved_origin': 'https://retrieval.invalid', 'relevance': relevance}
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps(configuration))
    token = tmp_path / 'synthetic-token'
    token.write_text('TEST-only')
    for name, value in {'ASSISTANT_RETRIEVAL_MANIFEST_FILE': str(manifest), 'RETRIEVAL_BASE_URL': 'https://retrieval.invalid',
        'RETRIEVAL_TOKEN_FILE': str(token), 'RAVEN_LIBRARY_QDRANT_API_KEY_FILE': str(token),
        'RAVEN_LIBRARY_QDRANT_URL': 'https://vectors.invalid', 'ASSISTANT_TEXT_KEY_FILE': str(token), 'RAVEN_CHAT_SITE': 'university.test',
        'RETRIEVAL_RERANK_BACKEND': 'local', 'RETRIEVAL_EMBEDDING_BACKEND': 'local'}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(v2_runtime, 'LocalRetrievalClient', lambda **kwargs: SimpleNamespace(pins=kwargs['pins']))
    monkeypatch.setattr(v2_runtime, 'QdrantClient', lambda **_kwargs: object())
    def lookup(_site):
        return 'TEST-key', None
    lookup.decrypt_keys = lambda _site: {}
    monkeypatch.setattr(v2_runtime, 'load_keys', lambda _path: lookup)
    monkeypatch.setattr(v2_runtime, 'SQLChunkRepository', lambda _begin: object())
    monkeypatch.setattr(v2_runtime, 'EncryptedTextStore', lambda **_kwargs: object())
    sessions = SimpleNamespace(kw={'bind': SimpleNamespace(begin=lambda: None)})
    if relevance not in ({}, {'min_dense_score': '0.6', 'min_rerank_score': '0.75'}):
        with pytest.raises(RetrievalRefused, match='relevance_threshold_invalid'):
            v2_runtime.build_ports(session_factory=sessions, permit_consumer=None, pins=pins())
    else:
        runner = v2_runtime.build_ports(session_factory=sessions, permit_consumer=None, pins=pins())['retrieval']
        assert runner.min_dense_score == float(relevance.get('min_dense_score', .425))
        assert runner.min_rerank_score == float(relevance.get('min_rerank_score', .5))
