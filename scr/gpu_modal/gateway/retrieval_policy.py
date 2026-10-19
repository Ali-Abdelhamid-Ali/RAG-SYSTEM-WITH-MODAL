"""Opt-in university Modal retrieval, under the generation class approvals.

A separate hash-pinned retrieval manifest binds its image, deployment, models,
origins and data class. This never authorizes a native resource: the trusted
caller must first consume its scope/text-rerank checkpoint.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException

from scr.gpu_modal.manifest import load_manifest


def cloud_configuration():
    raw = Path(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != os.environ.get('ASSISTANT_RETRIEVAL_MANIFEST_SHA256'):
        raise ValueError('retrieval cloud manifest pin required')
    configuration = json.loads(raw)
    cloud = configuration['cloud']
    policy = load_manifest()
    policy.require_ready()
    if policy.profile != 'production' or cloud['data_class'] not in policy.approved_data_classes:
        raise ValueError('retrieval cloud class refused')
    for field, expected in (('workspace_id', policy.workspace), ('compute_region', policy.compute_region),
                            ('routing_region', policy.routing_region), ('approval_version', policy.approval_version),
                            ('policy_digest', policy.policy_digest)):
        if cloud[field] != expected:
            raise ValueError('retrieval cloud approval mismatch')
    if not re.fullmatch('[0-9a-f]{64}', cloud['image_digest']) or not re.fullmatch('[A-Za-z0-9_.:-]+', cloud['deployment_id']):
        raise ValueError('retrieval cloud deployment pin required')
    for role in ('embedding', 'reranker'):
        url = cloud.get(role + '_url')
        if not url:
            continue
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or not parsed.hostname.startswith(policy.workspace + '--')
                or not parsed.hostname.endswith('.modal.run') or parsed.port is not None or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError('approved university retrieval origin required')
    return configuration


def validate_cloud_request(request, body, role):
    """Verify the signed class and pins before admission or upstream I/O."""
    try:
        if request.app.state.settings.service_auth_mode != 'signed':
            raise ValueError
        configuration = cloud_configuration()
        if body.get('cloud_approval') != configuration['cloud']:
            raise ValueError
        pin = configuration[role]
        if any(body.get(key) != pin[key] for key in ('model', 'model_digest', 'tokenizer_digest')):
            raise ValueError
        if role == 'embedding' and body.get('normalization') != pin['normalization']:
            raise ValueError
    except (KeyError, OSError, ValueError, TypeError):
        raise HTTPException(403, 'Retrieval cloud approval refused') from None
    return {key: value for key, value in body.items() if key != 'cloud_approval'}
