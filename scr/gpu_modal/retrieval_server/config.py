"""Reviewed reranker deployment and shared gateway wire pins, read offline."""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit

from scr.gpu_modal.manifest import PUBLIC_REGISTRIES, load_manifest, load_retrieval_manifest

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_MANIFEST = ROOT / 'infrastructure/modal/retrieval-manifest.toml'
MODEL_PINS = ROOT / 'infrastructure/retrieval/MODEL_PINS.json'
MODEL = 'bge-reranker-v2-m3'
PINS_SHA256 = '0dca209ea35eadefd43b195ae3ca8fe1100c219b3232c2ad559559f0785b1ee2'
WEIGHTS_PATH = Path('/weights/reranker') / MODEL
VOLUME = 'university-assistant-reranker-weights'


def reranker_spec() -> dict:
    raw = MODEL_PINS.read_bytes()
    if hashlib.sha256(raw).hexdigest() != PINS_SHA256:
        raise ValueError('reviewed retrieval model pins changed')
    return json.loads(raw)['models'][MODEL]


def wire_pins() -> dict[str, str]:
    files = reranker_spec()['files']
    return {'model': MODEL, 'model_digest': hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
            'tokenizer_digest': files['tokenizer.json']}


@dataclass(frozen=True)
class RetrievalManifest:
    app_name: str
    server_class: str
    model_id: str
    model_pins_sha256: str
    gpu: str
    min_containers: int
    max_containers: int
    buffer_containers: int
    target_concurrency: int
    max_concurrency: int
    scaledown_window: int
    startup_timeout: int
    request_timeout: int
    request_bytes: int
    rerank_max_length: int
    compute_region: str
    routing_region: str
    workspace: str
    modal_url: str
    data_class: str
    approval_version: str
    policy_digest: str
    deployment_id: str
    image_digest: str
    image_ref: str
    image_pull_secret: str = ''

    def validate(self) -> None:
        integers = {'min_containers', 'max_containers', 'buffer_containers', 'target_concurrency', 'max_concurrency',
                    'scaledown_window', 'startup_timeout', 'request_timeout', 'request_bytes', 'rerank_max_length'}
        if any(type(value) is not (int if name in integers else str) for name, value in vars(self).items()):
            raise ValueError('invalid retrieval deployment field types')
        if self.image_pull_secret and not re.fullmatch('[A-Za-z0-9_.-]{1,253}', self.image_pull_secret):
            raise ValueError('image_pull_secret must be a Modal Secret name')
        if (self.app_name, self.server_class, self.model_id) != ('university-assistant-reranker-prod', 'Server', MODEL):
            raise ValueError('unapproved reranker identity')
        # L4 is the baseline. T4 is a cheaper commissioning candidate, not a
        # claim of equal throughput; both require an approved image and trials.
        if self.gpu not in {'L4', 'T4'}:
            raise ValueError('reranker GPU must be L4 or T4')
        if not 1 <= self.min_containers <= self.max_containers <= 2 or self.buffer_containers != 0:
            raise ValueError('reranker requires min1, at most max2, buffer0')
        if (self.target_concurrency, self.max_concurrency) != (1, 1):
            raise ValueError('reranker concurrency must be 1')
        if not 2 <= self.scaledown_window <= 1200 or not 1 <= self.startup_timeout <= 1800 or not 1 <= self.request_timeout <= 660:
            raise ValueError('invalid bounded retrieval timeouts')
        if not 1 <= self.request_bytes <= 262144 or not 16 <= self.rerank_max_length <= 512:
            raise ValueError('invalid bounded retrieval request policy')
        if self.model_pins_sha256 != PINS_SHA256:
            raise ValueError('retrieval model inventory pin mismatch')
        reranker_spec()

    def require_ready(self, *, workspace: str | None = None) -> dict:
        self.validate()
        generation = load_manifest()
        generation.require_ready()
        if generation.profile != 'production':
            raise ValueError('retrieval requires production cloud approvals')
        for name in ('workspace', 'compute_region', 'routing_region', 'approval_version', 'policy_digest'):
            if getattr(self, name) != getattr(generation, name):
                raise ValueError('retrieval and generation cloud approvals differ')
        if self.data_class not in generation.approved_data_classes:
            raise ValueError('retrieval data class is not approved')
        if workspace is not None and workspace != self.workspace:
            raise ValueError('active Modal account is not the approved university workspace')
        parsed = urlsplit(self.modal_url)
        if (parsed.scheme != 'https' or not parsed.hostname or not parsed.hostname.startswith(self.workspace + '--')
                or not parsed.hostname.endswith('.modal.run') or parsed.port is not None or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError('approved university reranker origin required')
        if not re.fullmatch('[A-Za-z0-9_.:-]+', self.deployment_id) or not re.fullmatch('[0-9a-f]{64}', self.image_digest):
            raise ValueError('retrieval deployment and image pins required')
        if not self.image_ref.endswith('@sha256:' + self.image_digest):
            raise ValueError('retrieval image must be content pinned')
        first = self.image_ref.split('/', 1)[0]
        host = first if '/' in self.image_ref and ('.' in first or ':' in first or first == 'localhost') else 'docker.io'
        if host not in PUBLIC_REGISTRIES and not self.image_pull_secret:
            raise ValueError('image_pull_secret is required for registries outside the public allowlist')
        try:
            raw = Path(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE']).read_bytes()
            if hashlib.sha256(raw).hexdigest() != os.environ['ASSISTANT_RETRIEVAL_MANIFEST_SHA256']:
                raise ValueError
            configuration = json.loads(raw)
            expected = {'workspace_id': self.workspace, 'compute_region': self.compute_region, 'routing_region': self.routing_region,
                        'data_class': self.data_class, 'approval_version': self.approval_version, 'policy_digest': self.policy_digest,
                        'deployment_id': self.deployment_id, 'image_digest': self.image_digest, 'reranker_url': self.modal_url}
            if any(configuration['cloud'][key] != value for key, value in expected.items()):
                raise ValueError
            if any(configuration['reranker'][key] != value for key, value in wire_pins().items()):
                raise ValueError
        except (KeyError, OSError, ValueError, TypeError):
            raise ValueError('shared retrieval manifest approval or pins mismatch') from None
        return configuration

    def plan(self) -> dict:
        return {**asdict(self), **wire_pins(), 'transport': 'Server', 'unauthenticated': False,
                'prompt_logging': False, 'memory_snapshots': False, 'persistent_prompt_cache': False,
                'volumes': {'/weights/reranker': VOLUME}, 'routes': ['/v1/rerank', '/health', '/readyz']}


def read_manifest(path: Path | str | None = None) -> RetrievalManifest:
    try:
        values = load_retrieval_manifest(path)
        manifest = RetrievalManifest(**values)
        manifest.validate()
        return manifest
    except TypeError:
        raise ValueError('retrieval deployment manifest is missing or invalid') from None
