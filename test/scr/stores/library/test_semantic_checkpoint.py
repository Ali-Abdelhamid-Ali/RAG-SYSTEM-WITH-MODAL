from types import SimpleNamespace
import pytest
from scr.stores.library.semantic_checkpoint import SemanticCheckpoint, checkpoint_scope
from scr.stores.library.semantic_ingestion import _SemanticEmbeddingAdapter


def test_resume_after_failure_and_restart_preserves_order_and_isolation(tmp_path):
    class Provider:
        calls = 0
        def embed_texts(self, texts, **kwargs):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError('interrupted')
            return [SimpleNamespace(dense=[float(int(t)+1), 1.0]) for t in texts]
    p=Provider(); cache=SemanticCheckpoint(tmp_path,'model-tokenizer-v1')
    texts=[str(i) for i in range(17)]
    with checkpoint_scope('version-a','digest'):
        with pytest.raises(RuntimeError):
            _SemanticEmbeddingAdapter(p,60,checkpoint=cache)(texts)
        cached=list(tmp_path.rglob('*.json'))
        assert len(cached)==1
        p.calls=2
        result=_SemanticEmbeddingAdapter(p,60,checkpoint=SemanticCheckpoint(tmp_path,'model-tokenizer-v1'))(texts)
        assert p.calls==3
        assert result==[[float(i+1),1.0] for i in range(17)]
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in tmp_path.rglob('*.json'))
    with checkpoint_scope('version-b','digest'):
        assert cache.read(texts[:16]) is None
    with checkpoint_scope('version-a','digest'):
        assert SemanticCheckpoint(tmp_path,'other-model').read(texts[:16]) is None
        path=cache.path(texts[:16]);path.write_text('{}')
        with pytest.raises((KeyError, ValueError)):
            cache.read(texts[:16])
