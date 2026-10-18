import hashlib
import json
import time

import pytest

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.shared.model_files import verify_model_content


@pytest.mark.parametrize('filename', ['weights.safetensors', 'tokenizer.json'])
def test_model_and_tokenizer_tampering_is_refused_at_startup(tmp_path, filename):
    root = tmp_path / 'weights'
    root.mkdir()
    files = {'weights.safetensors': b'synthetic-weights', 'tokenizer.json': b'synthetic-tokenizer'}
    for name, data in files.items():
        (root / name).write_bytes(data)
    content = tmp_path / 'content.json'
    content.write_text(json.dumps({'repository': 'synthetic/model', 'revision': 'a'*40,
        'expected_files': {name: {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()} for name, data in files.items()}}))
    pin = hashlib.sha256(content.read_bytes()).hexdigest()
    verify_model_content(root, content, expected_sha256=pin, deadline=time.monotonic()+60)
    (root / filename).write_bytes(b'modified')
    with pytest.raises(RuntimeError, match='verification failed'):
        verify_model_content(root, content, expected_sha256=pin, deadline=time.monotonic()+60)


@pytest.mark.parametrize('field', ['content_manifest_sha256', 'tokenizer_sha256'])
def test_manifest_digest_substitution_refused(approved_manifest, field):
    policy = load_manifest()
    old = getattr(policy, field)
    approved_manifest.write_text(approved_manifest.read_text().replace(old, 'f'*64))
    with pytest.raises(ValueError, match='digest mismatch'):
        load_manifest()
