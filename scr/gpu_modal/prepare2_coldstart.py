"""Offline cold-start arithmetic from metadata-only operator observations.

Never call Modal or generate a prompt. Allocation/boot timestamps come from
platform observations, not HTTP retries; unknown first-token timing stays null.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

SCHEMA = 'university-modal-coldstart-observation-v1'
EVENTS = ('wake', 'allocated', 'init_started', 'engine_ready', 'http_ready', 'generation_sent', 'first_token')


def summarize(value: dict, manifest) -> dict:
    fields = {'schema', 'deployment_id', 'runtime_image_digest', 'memory_snapshot', 'snapshot_observation', 'events_ms'}
    if not isinstance(value, dict) or set(value) != fields or value['schema'] != SCHEMA:
        raise ValueError('invalid cold-start observation fields')
    if (value['deployment_id'] != manifest.deployment_id
            or value['runtime_image_digest'] != manifest.runtime_image_digest
            or type(value['memory_snapshot']) is not bool
            or value['memory_snapshot'] != manifest.memory_snapshot):
        raise ValueError('cold-start observation does not match the deployment')
    observation = value['snapshot_observation']
    if observation not in ('disabled', 'captured', 'restored', 'unconfirmed') or (
            (observation == 'disabled') != (not manifest.memory_snapshot)):
        raise ValueError('invalid snapshot observation')
    events = value['events_ms']
    if not isinstance(events, dict) or set(events) != set(EVENTS):
        raise ValueError('cold-start observation requires explicit phase timestamps')
    prior = 0
    for phase in EVENTS:
        timestamp = events[phase]
        if timestamp is None and phase in ('generation_sent', 'first_token'):
            continue
        if type(timestamp) not in (int, float) or not math.isfinite(timestamp) or timestamp < prior:
            raise ValueError('cold-start timestamps must be finite and ordered')
        prior = timestamp
    if events['first_token'] is not None and events['generation_sent'] is None:
        raise ValueError('first token requires a generation send timestamp')

    def seconds(start, end):
        return None if events[end] is None or events[start] is None else round((events[end] - events[start]) / 1000, 6)

    return {**value, 'schema': 'university-modal-coldstart-evidence-v1',
        'source': 'operator_observations', 'platform_verified_by_helper': False,
        'gpu': manifest.gpu, 'compute_region': manifest.compute_region,
        'content_manifest_sha256': manifest.content_manifest_sha256, 'tokenizer_sha256': manifest.tokenizer_sha256,
        'complete': events['first_token'] is not None,
        'seconds': {'capacity_wait': seconds('wake', 'allocated'),
            'container_boot': seconds('allocated', 'init_started'),
            'restore_or_weights_load': seconds('init_started', 'engine_ready'),
            'transport_ready': seconds('engine_ready', 'http_ready'),
            'cold_to_ready': seconds('wake', 'http_ready'),
            'ready_to_generation': seconds('http_ready', 'generation_sent'),
            'first_token': seconds('generation_sent', 'first_token')}}


def record(timeline: Path, output: Path, manifest, *, repository: Path) -> dict:
    # Resolve parents too: a symlink must not redirect evidence into Git.
    if any(path.resolve().is_relative_to(repository.resolve()) for path in (timeline, output)):
        raise ValueError('cold-start inputs and evidence must be outside the repository')
    try:
        if timeline.stat().st_size > 8192:
            raise ValueError('cold-start observation exceeds metadata limit')
        value = summarize(json.loads(timeline.read_text()), manifest)
    except (OSError, ValueError, TypeError, OverflowError):
        # No input content, paths or parser exceptions in operator output.
        raise ValueError('invalid or unavailable cold-start metadata') from None
    # Never overwrite prior evidence or follow a symlink. Do not create broad
    # directories or modify the operator's runtime credential files.
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(json.dumps(value, sort_keys=True, indent=2) + '\n')
    return value
