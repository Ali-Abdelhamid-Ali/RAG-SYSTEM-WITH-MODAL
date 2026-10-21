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


def on_demand(**changes):
    return replace(load_manifest(), cold_start_policy='min0-snapshot-wake',
                   cold_start_approval_version='cost-approval-1', **changes)


def test_capacity_defaults_preserve_production():
    policy = load_manifest()
    assert (policy.min_containers, policy.max_containers, policy.buffer_containers) == (1, 4, 0)
    assert policy.cold_start_policy == 'warm-floor'
    assert policy.gpu_fallback == []
    assert not policy.enable_memory_snapshot and not policy.enable_gpu_snapshot
    assert policy.plan()['memory_snapshots'] is False


@pytest.mark.parametrize('minimum', [0, 1])
@pytest.mark.parametrize('maximum', [1, 2, 4])
def test_approved_on_demand_capacity(minimum, maximum):
    on_demand(min_containers=minimum, max_containers=maximum).require_ready()


@pytest.mark.parametrize('changes', [
    dict(min_containers=0), dict(max_containers=1), dict(max_containers=2),
    dict(cold_start_policy='min0'), dict(cold_start_approval_version='unpaired'),
    dict(gpu_fallback=['L4', 'L40S']), dict(enable_memory_snapshot=True),
    dict(enable_memory_snapshot='true'), dict(enable_gpu_snapshot=1),
    dict(snapshot_policy_version='unpaired'),
])
def test_unapproved_capacity_or_snapshot_refused(changes):
    with pytest.raises(ValueError):
        replace(load_manifest(), **changes).validate()


@pytest.mark.parametrize('field', ['approval_version', 'cold_start_approval_version'])
@pytest.mark.parametrize('value', ['', ' ', None, 1])
def test_on_demand_approval_cannot_be_missing_or_malformed(field, value):
    policy = on_demand(min_containers=0)
    with pytest.raises(ValueError):
        replace(policy, **{field: value}).validate()


@pytest.mark.parametrize('field', ['min_containers', 'max_containers', 'scaledown_window'])
@pytest.mark.parametrize('value', [True, 1.0, '1', None])
def test_capacity_limits_are_strict_integers(field, value):
    with pytest.raises(ValueError):
        replace(on_demand(), **{field: value}).validate()


@pytest.mark.parametrize('changes', [dict(min_containers=-1), dict(min_containers=2), dict(max_containers=0),
                                   dict(max_containers=3), dict(max_containers=5), dict(buffer_containers=1)])
def test_on_demand_capacity_remains_bounded(changes):
    with pytest.raises(ValueError):
        replace(on_demand(), **changes).validate()


@pytest.mark.parametrize('value', [2, 600, 1200])
def test_scaledown_inclusive_bounds(value):
    replace(load_manifest(), scaledown_window=value).validate()


@pytest.mark.parametrize('value', [-1, 0, 1, 1201])
def test_scaledown_outside_bounds_refused(value):
    with pytest.raises(ValueError):
        replace(load_manifest(), scaledown_window=value).validate()


@pytest.mark.parametrize('gpus', [['L4'], ['L4', 'L40S']])
def test_explicit_fp8_allocation_order(gpus):
    policy = on_demand(gpu_fallback=gpus)
    policy.require_ready()
    assert policy.plan()['gpu_fallback'] == gpus


@pytest.mark.parametrize('gpus', ['L4', None, ['L4', 'T4'], ['L4', 'A10G'], ['L4', 'H100'],
                                ['L40S', 'L4'], ['L4', 'L4'], ['l4'], ['L4', None], ['L4', []]])
def test_unapproved_or_malformed_gpu_fallback_refused(gpus):
    with pytest.raises(ValueError):
        on_demand(gpu_fallback=gpus).validate()


def test_snapshot_contract_requires_clean_policy_and_both_switches():
    policy = on_demand(enable_memory_snapshot=True, enable_gpu_snapshot=True,
                       snapshot_policy_version='clean-capture-1')
    policy.require_ready()
    assert policy.plan()['memory_snapshots'] is True
    for changes in (dict(snapshot_policy_version=''), dict(snapshot_policy_version=' '),
                    dict(enable_gpu_snapshot=False), dict(enable_memory_snapshot=False)):
        with pytest.raises(ValueError):
            replace(policy, **changes).validate()
