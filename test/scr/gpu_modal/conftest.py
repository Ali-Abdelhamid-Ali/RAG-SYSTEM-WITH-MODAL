"""Offline deployment approval used only by scoped tests."""
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def approved_manifest(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[3] / 'infrastructure/modal/manifest.toml'
    text = source.read_text()
    values = {'compute_region': 'eu-west', 'routing_region': 'eu-west', 'workspace': 'university',
              'modal_url': 'https://university--generation.modal.run', 'approved_data_classes': '["academic"]',
              'approval_version': 'approval-1', 'deployment_id': 'release-1', 'policy_version': 'policy-1',
              'policy_digest': 'a' * 64, 'image_digest': 'b' * 64, 'template_digest': 'c' * 64, 'image_ref': 'registry.invalid/university/generation@sha256:'+'b'*64}
    for key, value in values.items():
        text = text.replace(f'{key} = []' if key == 'approved_data_classes' else f'{key} = ""',
                            f'{key} = {value}' if key == 'approved_data_classes' else f'{key} = "{value}"')
    target = tmp_path / 'manifest.toml'
    target.write_text(text)
    monkeypatch.setenv('ASSISTANT_MODAL_MANIFEST', str(target))
    monkeypatch.delenv('ASSISTANT_MODAL_PROFILE', raising=False)
    return target
