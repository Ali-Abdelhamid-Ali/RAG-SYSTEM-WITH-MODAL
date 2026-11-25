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


def test_checkpoint_ttl_quota_and_version_cleanup(tmp_path, monkeypatch):
    import os
    from scr.stores.library.semantic_checkpoint import CheckpointSettings
    policy = CheckpointSettings(ttl_seconds=5, max_bytes=350)
    cache = SemanticCheckpoint(tmp_path, 'profile', settings=policy)
    with checkpoint_scope('old', 'digest'):
        cache.write(['old'], [[1.0, 2.0]])
        old = cache.path(['old'])
    os.utime(old, (1, 1))
    monkeypatch.setattr('scr.stores.library.semantic_checkpoint.time', lambda: 100)
    with checkpoint_scope('new', 'digest'):
        cache.write(['new'], [[1.0, 2.0]])
        new = cache.path(['new'])
    assert not old.exists() and new.exists()
    for index in range(10):
        with checkpoint_scope(str(index), 'digest'):
            cache.write([str(index)], [[1.0, 2.0]])
    assert sum(path.stat().st_size for path in tmp_path.rglob('*.json')) <= policy.max_bytes
    cache.remove_version('new', 'digest')
    assert not new.exists()


def test_abandoned_checkpoints_expire_during_idle_maintenance(tmp_path, monkeypatch):
    import os
    from scr.stores.library.semantic_checkpoint import CheckpointSettings
    cache = SemanticCheckpoint(tmp_path, 'profile', settings=CheckpointSettings(ttl_seconds=5, max_bytes=1000))
    with checkpoint_scope('abandoned', 'digest'):
        cache.write(['text'], [[1.0, 2.0]])
        path = cache.path(['text'])
    os.utime(path, (1, 1))
    monkeypatch.setattr('scr.stores.library.semantic_checkpoint.time', lambda: 100)
    cache.maintain()
    assert not path.exists()
    assert not path.parent.exists()
