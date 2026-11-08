from hashlib import sha256
from types import SimpleNamespace
import pytest
from tokenizers import Tokenizer, models, pre_tokenizers
from scr.stores.library.semantic_ingestion import build_library_ingestion_graph
from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION


def _configure(tmp_path, monkeypatch):
    tokenizer = Tokenizer(models.WordLevel({'[UNK]': 0}, unk_token='[UNK]'))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    tokenizer.enable_truncation(2)
    path = tmp_path / 'tokenizer.json'
    tokenizer.save(str(path))
    for key, value in {
        'RAVEN_LIBRARY_CHUNKING_MODE':'semantic',
        'RAVEN_LIBRARY_SEMANTIC_TOKENIZER_PATH':str(path),
        'RAVEN_LIBRARY_SEMANTIC_TOKENIZER_SHA256':sha256(path.read_bytes()).hexdigest(),
        'RAVEN_LIBRARY_SEMANTIC_TOKENIZER_REVISION':MODEL_REVISION,
        'RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS':'2',
        'RAVEN_LIBRARY_SEMANTIC_MAX_TOKENS':'12',
    }.items(): monkeypatch.setenv(key, value)
    return path


class Embedder:
    def __init__(self): self.calls=[]
    def embed_texts(self, texts, **kwargs):
        self.calls.append((texts, kwargs))
        return [SimpleNamespace(dense=[1.0, 0.0]) for _ in texts]


def test_semantic_graph_uses_signed_provider_and_untruncated_pinned_tokenizer(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    source = tmp_path / 'source.txt'
    original = 'Close objects appear clear. Distant objects appear blurry. Children are diagnosed between eight and twelve years.'
    source.write_text(original)
    provider=Embedder()
    graph=build_library_ingestion_graph(hybrid_embedder=provider, embedding_timeout_seconds=40)
    # Graph construction must not awaken the model.
    assert provider.calls == []
    result=graph.invoke({'source':str(source), 'content_type':'text/plain'})
    chunks=result['chunks']
    assert ''.join(chunk.page_content for chunk in chunks) == original
    assert chunks
    assert all(chunk.metadata['chunking']['algorithm'] == 'langchain-experimental-semantic-v1' for chunk in chunks)
    assert all(chunk.metadata['chunking']['policy']['breakpoint_threshold_type'] == 'percentile' for chunk in chunks)
    assert all(chunk.metadata['token_count'] <= 12 for chunk in chunks)
    assert provider.calls and all(len(texts)<=8 and settings['timeout_seconds']==40 for texts,settings in provider.calls)


def test_semantic_mode_cannot_silently_fallback_without_hybrid_provider(tmp_path, monkeypatch):
    _configure(tmp_path,monkeypatch)
    with pytest.raises(ValueError,match='requires the signed'):
        build_library_ingestion_graph(hybrid_embedder=None)


def test_changed_tokenizer_fails_before_any_model_call(tmp_path, monkeypatch):
    path=_configure(tmp_path,monkeypatch)
    path.write_text(path.read_text()+' ')
    provider=Embedder()
    with pytest.raises(ValueError,match='hash mismatch'):
        build_library_ingestion_graph(hybrid_embedder=provider)
    assert not provider.calls


def test_legacy_distance_setting_is_rejected_not_reinterpreted(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_DISTANCE', '0.45')
    with pytest.raises(ValueError, match='incompatible'):
        build_library_ingestion_graph(hybrid_embedder=Embedder())


def test_semantic_document_timeout_defaults_and_override_are_policy_bound(tmp_path, monkeypatch):
    import scr.stores.library.semantic_ingestion as ingestion
    _configure(tmp_path, monkeypatch)
    monkeypatch.delenv('RAVEN_LIBRARY_SEMANTIC_DOCUMENT_TIMEOUT_SECONDS', raising=False)
    received_timeouts = []
    monkeypatch.setattr(
        ingestion,
        'build_document_ingestion_graph',
        lambda *, chunker, processing_timeout_seconds: (received_timeouts.append(processing_timeout_seconds), chunker)[1],
    )
    provider = Embedder()
    baseline = ingestion.build_library_ingestion_graph(hybrid_embedder=provider)
    assert baseline.policy.timeout_seconds == 600.0
    assert received_timeouts == [600.0]
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_DOCUMENT_TIMEOUT_SECONDS', '600')
    same = ingestion.build_library_ingestion_graph(hybrid_embedder=provider)
    assert same.fingerprint == baseline.fingerprint
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_DOCUMENT_TIMEOUT_SECONDS', '1800')
    experiment = ingestion.build_library_ingestion_graph(hybrid_embedder=provider)
    assert experiment.policy.timeout_seconds == 1800.0
    assert experiment.provenance['policy']['timeout_seconds'] == 1800.0
    assert experiment.fingerprint != baseline.fingerprint
    assert received_timeouts == [600.0, 600.0, 1800.0]
    assert provider.calls == []


@pytest.mark.parametrize('value', ['0', '-1', '7200.1', '7201', 'nan', 'inf', '-inf', '', 'true', 'not-a-timeout'])
def test_semantic_document_timeout_invalid_fails_without_provider(tmp_path, monkeypatch, value):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_DOCUMENT_TIMEOUT_SECONDS', value)
    provider = Embedder()
    with pytest.raises(ValueError, match='semantic document timeout'):
        build_library_ingestion_graph(hybrid_embedder=provider)
    assert provider.calls == []


def test_large_document_semantic_limits_are_explicit_and_fingerprinted(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr('scr.stores.library.semantic_ingestion.build_document_ingestion_graph',
                        lambda *, chunker, processing_timeout_seconds: chunker)
    baseline = build_library_ingestion_graph(hybrid_embedder=Embedder())
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_MAX_UNITS', '100000')
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_MAX_CHARACTERS', '50000000')
    larger = build_library_ingestion_graph(hybrid_embedder=Embedder())
    assert larger.policy.max_units == 100000
    assert larger.policy.max_characters == 50000000
    assert larger.fingerprint != baseline.fingerprint
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_MAX_UNITS', '0')
    with pytest.raises(ValueError, match='resource limit'):
        build_library_ingestion_graph(hybrid_embedder=Embedder())


def test_semantic_adapter_splits_large_utf8_envelopes_before_signing():
    from scr.stores.library.semantic_ingestion import _SemanticEmbeddingAdapter
    from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
    from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES
    provider = Embedder()
    texts = ['ع' * 4000 + str(i) for i in range(16)]
    assert ModalBGEHybridEmbeddingProvider.request_body_size(texts) > MAX_SIGNED_BODY_BYTES
    guards = []
    result = _SemanticEmbeddingAdapter(provider, 60).embed_with_dispatch_guard(
        texts, before_dispatch=lambda: guards.append(True))
    assert len(result) == len(texts)
    assert len(provider.calls) > 1
    assert [v for batch, _ in provider.calls for v in batch] == texts
    assert all(ModalBGEHybridEmbeddingProvider.request_body_size(batch) <= MAX_SIGNED_BODY_BYTES for batch, _ in provider.calls)
    assert len(guards) == len(provider.calls)


def test_minimum_mode_setting_defaults_to_merge_and_is_fingerprinted(tmp_path, monkeypatch):
    """F9: ``RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS_MODE`` (merge|advisory), read once at the edge."""

    _configure(tmp_path, monkeypatch)
    monkeypatch.delenv('RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS_MODE', raising=False)
    monkeypatch.setattr('scr.stores.library.semantic_ingestion.build_document_ingestion_graph',
                        lambda *, chunker, processing_timeout_seconds: chunker)
    merged = build_library_ingestion_graph(hybrid_embedder=Embedder())
    assert merged.policy.min_tokens_mode == 'merge'
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS_MODE', ' Advisory ')
    advisory = build_library_ingestion_graph(hybrid_embedder=Embedder())
    assert advisory.policy.min_tokens_mode == 'advisory'
    assert advisory.fingerprint != merged.fingerprint
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS_MODE', 'strict')
    with pytest.raises(ValueError, match='advisory or merge'):
        build_library_ingestion_graph(hybrid_embedder=Embedder())


def test_short_text_is_one_chunk_without_a_model_call(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.delenv('RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS_MODE', raising=False)
    source = tmp_path / 'notes.txt'
    original = 'Path line.\n\nIntro. The code is X1.'  # 10 tokens: within the fixture's 12
    source.write_text(original)
    provider = Embedder()
    chunks = build_library_ingestion_graph(hybrid_embedder=provider).invoke(
        {'source': str(source), 'content_type': 'text/plain'})['chunks']
    assert [chunk.page_content for chunk in chunks] == [original]
    assert chunks[0].metadata['boundary_reason'] == 'whole_document'
    assert provider.calls == []


def test_semantic_settings_are_typed_once_at_construction(monkeypatch):
    """D3: env strings become typed values when the settings are built."""
    from scr.stores.library.semantic_ingestion import LibrarySemanticIngestionSettings

    for name in ('RAVEN_LIBRARY_CHUNKING_MODE', 'RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS', 'RAVEN_LIBRARY_SEMANTIC_MAX_TOKENS'):
        monkeypatch.delenv(name, raising=False)
    settings = LibrarySemanticIngestionSettings.from_environment()
    assert settings.chunking_mode == 'legacy'
    assert (settings.min_tokens, settings.max_tokens, settings.buffer_size) == (64, 256, 1)
    assert settings.document_timeout_seconds == 600.0 and settings.breakpoint_threshold_amount == 95.0
    assert (settings.max_units, settings.max_characters) == (10_000, 4_000_000)
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_MAX_TOKENS', 'many')
    with pytest.raises(ValueError, match='RAVEN_LIBRARY_SEMANTIC_MAX_TOKENS must be an integer'):
        LibrarySemanticIngestionSettings.from_environment()
    monkeypatch.setenv('RAVEN_LIBRARY_SEMANTIC_MAX_TOKENS', '256')
    monkeypatch.setenv('RAVEN_LIBRARY_CHUNKING_MODE', 'fancy')
    with pytest.raises(ValueError, match='legacy or semantic'):
        LibrarySemanticIngestionSettings.from_environment()
    # A raw expected value compares in its typed form (the preflight gate).
    assert LibrarySemanticIngestionSettings.coerce('document_timeout_seconds', '600') == 600.0
