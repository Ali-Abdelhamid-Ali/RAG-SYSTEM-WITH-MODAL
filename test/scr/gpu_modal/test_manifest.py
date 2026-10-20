"""Registry credentials are named, never embedded, and never replace digest pins."""
from dataclasses import replace

import pytest

from scr.gpu_modal.manifest import load_manifest


@pytest.mark.parametrize('registry', ['ghcr.io', 'registry.invalid', 'docker.io.evil.invalid', 'localhost:5000', 'docker.io:5000'])
def test_non_public_registry_requires_pull_secret(registry):
    manifest = replace(load_manifest(), image_ref=f'{registry}/university/generation@sha256:' + 'b' * 64)
    with pytest.raises(ValueError, match='image_pull_secret is required'):
        manifest.require_ready()
    replace(manifest, image_pull_secret='generation-registry').require_ready()


@pytest.mark.parametrize('image', ['docker.io/university/generation', 'public.ecr.aws/university/generation',
                                   'nvcr.io/university/generation', 'university/generation', 'generation'])
def test_public_registry_secret_is_optional(image):
    replace(load_manifest(), image_ref=image + '@sha256:' + 'b' * 64).require_ready()


@pytest.mark.parametrize('secret', [' ', 'bad/name', 'name=value', 'line\nbreak', 123, None])
def test_invalid_secret_name_is_refused(secret):
    with pytest.raises(ValueError):
        replace(load_manifest(), image_pull_secret=secret).validate()


@pytest.mark.parametrize('image', ['ghcr.io/bdcbiz/generation:latest', 'ghcr.io/bdcbiz/generation@sha256:' + 'd' * 64])
def test_secret_does_not_relax_digest_pinning(image):
    with pytest.raises(ValueError, match='content pinned'):
        replace(load_manifest(), image_ref=image, image_pull_secret='generation-registry').require_ready()
