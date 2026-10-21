"""Offline deployment approval used only by scoped tests."""
import re
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def approved_manifest(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[3] / 'infrastructure/modal/manifest.toml'
    text = source.read_text().replace('image_source = "modal_build"', 'image_source = "registry"')
    for field in ('dockerfile_sha256', 'requirements_sha256', 'build_context_sha256'):
        text = re.sub(r'^' + field + r' = .*$', field + ' = ""', text, flags=re.M)
    values = {'compute_region': 'eu-west', 'routing_region': 'eu-west', 'workspace': 'university',
              'modal_url': 'https://university--generation.modal.run', 'approved_data_classes': '["academic"]',
              'approval_version': 'approval-1', 'deployment_id': 'release-1', 'policy_version': 'policy-1',
              'policy_digest': 'a' * 64, 'image_digest': 'b' * 64, 'template_digest': 'c' * 64, 'image_ref': 'docker.io/university/generation@sha256:'+'b'*64}
    for key, value in values.items():
        # Operator approvals may already be filled in the checked-out policy.
        # Always isolate the fixture from those production values.
        replacement = f'{key} = {value}' if key == 'approved_data_classes' else f'{key} = "{value}"'
        text, count = re.subn(r'^' + re.escape(key) + r'\s*=.*$', replacement, text, flags=re.M)
        assert count == 1, key
    target = tmp_path / 'manifest.toml'
    target.write_text(text)
    monkeypatch.setenv('ASSISTANT_MODAL_MANIFEST', str(target))
    monkeypatch.delenv('ASSISTANT_MODAL_PROFILE', raising=False)
    return target
