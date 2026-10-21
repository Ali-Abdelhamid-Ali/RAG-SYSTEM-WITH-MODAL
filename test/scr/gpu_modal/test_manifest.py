"""Registry credentials are named, never embedded, and never replace digest pins."""
from dataclasses import replace

import pytest

from scr.gpu_modal.manifest import load_manifest


@pytest.mark.parametrize('value', [0, 1, 'true', 'false', None, []])
def test_snapshot_requires_a_real_boolean(value):
    with pytest.raises(ValueError, match='boolean'):
        replace(load_manifest(), memory_snapshot=value).validate()


def test_snapshot_defaults_off_and_appears_in_plan(approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace('memory_snapshot = false\n', ''))
    assert load_manifest().memory_snapshot is False
    assert load_manifest().plan()['memory_snapshots'] is False
    approved_manifest.write_text(approved_manifest.read_text() + '\nmemory_snapshot = true\n')
    assert load_manifest().plan()['memory_snapshot'] is True
    assert load_manifest().plan()['memory_snapshots'] is True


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


@pytest.mark.parametrize('workspace,region', [('university', 'eu-west'), ('bdcenter-ai', 'us-east')])
def test_sdk_server_direct_origin_is_bound_to_reviewed_identity(workspace, region):
    policy = replace(load_manifest(), workspace=workspace, routing_region=region, compute_region=region)
    url = f'https://{workspace}--{policy.app_name}-server.{region}.modal.direct'
    replace(policy, modal_url=url).require_ready()
    policy.validate_modal_url(f'https://{workspace}--legacy-label.modal.run')


@pytest.mark.parametrize('tail', [
    'generation.eu-west.modal.direct',  # wrong Server label
    'university-assistant-generation-prod-server.us-east.modal.direct',
    'university-assistant-generation-prod-server.modal.direct',
    'university-assistant-generation-prod-server.eu-west.extra.modal.direct',
    'university-assistant-generation-prod-server.eu-west.modal.direct.evil',
    'university-assistant-generation-prod-server.eu-west.modal.run',
    'university-assistant-generation-prod-server.EU-WEST.modal.direct',
    'university-assistant-generation-prod-Server.eu-west.modal.direct',
    'a.b.modal.run', '-a.modal.run', 'a-.modal.run', 'a_.modal.run',
])
def test_noncanonical_modal_hosts_refused(tail):
    with pytest.raises(ValueError, match='Modal URL'):
        load_manifest().validate_modal_url('https://university--' + tail)


@pytest.mark.parametrize('form', ['generation.modal.run', 'university-assistant-generation-prod-server.eu-west.modal.direct'])
@pytest.mark.parametrize('damage', ['workspace', 'http', 'port', 'empty-port', 'userinfo', 'path', 'query', 'fragment',
                                  'empty-query', 'empty-fragment', 'newline', 'space', 'trailing-dot'])
def test_both_modal_forms_refuse_ambiguous_or_unapproved_urls(form, damage):
    url = 'https://university--' + form
    if damage == 'workspace':
        url = url.replace('university--', 'other--')
    elif damage == 'http':
        url = url.replace('https:', 'http:')
    elif damage == 'userinfo':
        url = url.replace('https://', 'https://user:password@')
    else:
        url += {'port': ':443', 'empty-port': ':', 'path': '/', 'query': '?x=1', 'fragment': '#x',
                'empty-query': '?', 'empty-fragment': '#', 'newline': '\n', 'space': ' ', 'trailing-dot': '.'}[damage]
    with pytest.raises(ValueError, match='Modal URL'):
        load_manifest().validate_modal_url(url)
